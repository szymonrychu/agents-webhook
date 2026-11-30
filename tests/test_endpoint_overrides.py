"""Endpoint overrides of the preset (S-128): save-time checks, the writer, dispatch, no reuse."""

import secrets

import httpx
import psycopg
import pytest
from agents_common.db import open_pool
from agents_common.fake_orchestrator import FakeOrchestrator
from agents_common.orchestrator import OrchestratorClient
from test_worker import make_settings as worker_settings
from test_worker import rec, row, session_of
from test_worker_reuse import REUSE, ev, start_first

from agents_webhook import worker
from agents_webhook.api.app import create_admin_app, create_api_app
from agents_webhook.db import endpoints
from agents_webhook.db.endpoints import EndpointIn

from .authhelp import BOX
from .test_api import make_settings

P = "/webhooks/api/v1"
TOKEN = secrets.token_urlsafe(24)
FULL = {
    "replicas": 2,
    "max_replicas": 4,
    "start_prompt": "Review this change.",
    "start_prompt_append": "Be brief.",
    "model": "opus",
    "effort": "high",
    "usage_quota": {"five_hour_pct": 40, "seven_day_pct": 60},
    "resources": {"requests": {"cpu": "1"}, "limits": {"memory": "2Gi"}},
}
AGENT = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def conn(db):
    async with await psycopg.AsyncConnection.connect(db, autocommit=True) as c:
        yield c


@pytest.fixture
async def pool(db):
    p = await open_pool(db, max_size=6)
    try:
        yield p
    finally:
        await p.close()


@pytest.fixture
def fake() -> FakeOrchestrator:
    return FakeOrchestrator()


@pytest.fixture
def preset(fake) -> str:
    return str(fake.add_preset("dev").id)


@pytest.fixture
async def orch(fake):
    async with OrchestratorClient(
        "http://orch", fake.token, transport=httpx.ASGITransport(app=fake.app)
    ) as c:
        yield c


@pytest.fixture
async def user(pool, orch):
    app = create_api_app(make_settings(), pool, orch, BOX)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://u") as c:
        yield c


@pytest.fixture
async def agent(pool, orch):
    app = create_admin_app(make_settings(), pool, orch, BOX, [TOKEN])
    transport = httpx.ASGITransport(app=app, client=("10.9.9.9", 4242))
    async with httpx.AsyncClient(transport=transport, base_url="http://a") as c:
        yield c


async def create(client, preset, headers=None, **body):
    return await client.post(
        f"{P}/endpoints", json={"type": "github-pr", "preset_id": preset, **body}, headers=headers
    )


@pytest.mark.parametrize("who", ["user", "agent"])
async def test_every_field_round_trips_and_is_checked_as_its_writer(who, user, agent, preset, fake):
    client, headers = (user, None) if who == "user" else (agent, AGENT)
    resp = await create(client, preset, headers, overrides=FULL)
    assert resp.status_code == 201, resp.text
    assert (resp.json()["overrides"], resp.json()["overrides_by"]) == (FULL, who)
    assert fake.override_checks == [{"overrides": FULL, "written_by": who}]
    listed = (await client.get(f"{P}/endpoints", headers=headers)).json()
    assert (listed[0]["overrides"], listed[0]["overrides_by"]) == (FULL, who)


async def test_empty_overrides_store_nothing_and_skip_the_check(user, preset, fake):
    body = (await create(user, preset, overrides={})).json()
    assert (body["overrides"], body["overrides_by"]) == (None, None)
    assert fake.override_checks == []


@pytest.mark.parametrize(
    ("overrides", "named"),
    [
        ({"wrapper": {"hooks": []}}, "wrapper"),
        ({"image": "x:1", "env": {}}, "image"),
        ({"usage_quota": {"five_hour_pct": 5, "evil": 1}}, "usage_quota.evil"),
        ({"resources": {"requests": {"cpu": "1"}, "volumes": []}}, "resources.volumes"),
        ({"resources": {"requests": {"cpu": "1", "gpu": "1"}}}, "resources.requests.gpu"),
    ],
)
async def test_core_and_unknown_keys_are_refused_not_dropped(
    overrides, named, user, agent, preset, conn
):
    for client, headers in ((user, None), (agent, AGENT)):
        resp = await create(client, preset, headers, overrides=overrides)
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "override_field_not_allowed"
        assert named in resp.json()["error"]["message"]
    assert await endpoints.list_all(conn) == []


async def test_orchestrator_refusal_is_the_save_error_and_nothing_is_stored(
    agent, preset, fake, conn
):
    fake.refuse_overrides(403, "override_not_tighter", ["usage_quota"])
    resp = await create(agent, preset, AGENT, overrides={"usage_quota": {"five_hour_pct": 99}})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "override_not_tighter"
    assert "usage_quota" in resp.json()["error"]["message"]
    assert await endpoints.list_all(conn) == []


async def test_patch_keeps_clears_and_flips_the_writer_with_the_last_writer(
    user, agent, preset, fake
):
    id = (await create(user, preset, overrides={"model": "opus"})).json()["id"]
    url = f"{P}/endpoints/{id}"

    kept = (await agent.patch(url, json={"prompt_template": "x"}, headers=AGENT)).json()
    assert (kept["overrides"], kept["overrides_by"]) == ({"model": "opus"}, "user")

    flipped = (await agent.patch(url, json={"overrides": {"effort": "low"}}, headers=AGENT)).json()
    assert (flipped["overrides"], flipped["overrides_by"]) == ({"effort": "low"}, "agent")
    assert fake.override_checks[-1] == {"overrides": {"effort": "low"}, "written_by": "agent"}

    back = (await user.patch(url, json={"overrides": {"model": "opus"}})).json()
    assert back["overrides_by"] == "user"

    for clear in (None, {}):
        again = (await user.patch(url, json={"overrides": {"model": "x"}})).json()
        assert again["overrides"] == {"model": "x"}
        cleared = (await user.patch(url, json={"overrides": clear})).json()
        assert (cleared["overrides"], cleared["overrides_by"]) == (None, None)


async def test_unchanged_overrides_keep_their_writer_and_skip_the_check(user, agent, preset, fake):
    id = (await create(user, preset, overrides={"model": "opus"})).json()["id"]
    fake.override_checks.clear()
    fake.refuse_overrides(403, "override_not_tighter", [])  # the preset tightened since
    same = await agent.patch(
        f"{P}/endpoints/{id}", json={"overrides": {"model": "opus"}}, headers=AGENT
    )
    assert same.status_code == 200
    assert (same.json()["overrides"], same.json()["overrides_by"]) == ({"model": "opus"}, "user")
    assert fake.override_checks == []


async def test_nested_empties_normalise_away_and_empty_model_is_refused(user, preset, fake):
    empty = {"usage_quota": {}, "resources": {"requests": {}, "limits": {}}}
    body = (await create(user, preset, overrides=empty)).json()
    assert (body["overrides"], body["overrides_by"]) == (None, None)
    assert fake.override_checks == []
    assert (await create(user, preset, overrides={"model": ""})).status_code == 422


async def test_patch_to_a_new_preset_rechecks_the_stored_overrides_as_their_writer(
    agent, preset, fake
):
    id = (await create(agent, preset, AGENT, overrides={"replicas": 2})).json()["id"]
    other = str(fake.add_preset("other").id)
    fake.override_checks.clear()
    fake.refuse_overrides(422, "overrides_replicas_above_max", [])
    resp = await agent.patch(f"{P}/endpoints/{id}", json={"preset_id": other}, headers=AGENT)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "overrides_replicas_above_max"
    assert fake.override_checks == [{"overrides": {"replicas": 2}, "written_by": "agent"}]


async def test_agent_cannot_carry_user_overrides_onto_another_preset(user, agent, preset, fake):
    id = (await create(user, preset, overrides={"replicas": 2})).json()["id"]
    other = str(fake.add_preset("other").id)
    fake.override_checks.clear()
    fake.refuse_overrides(403, "override_not_tighter", ["replicas"])  # the agent ceilings
    resp = await agent.patch(f"{P}/endpoints/{id}", json={"preset_id": other}, headers=AGENT)
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "override_not_tighter"
    assert fake.override_checks == [{"overrides": {"replicas": 2}, "written_by": "agent"}]

    fake.accept_overrides()
    moved = (
        await agent.patch(f"{P}/endpoints/{id}", json={"preset_id": other}, headers=AGENT)
    ).json()
    assert (moved["preset_id"], moved["overrides_by"]) == (other, "agent")


@pytest.mark.parametrize("new_preset", [False, True])
async def test_clone_checks_the_overrides_as_the_caller_and_stamps_them(
    new_preset, user, agent, preset, fake
):
    id = (await create(user, preset, overrides={"model": "opus"})).json()["id"]
    body = {"preset_id": str(fake.add_preset("other").id)} if new_preset else None
    fake.override_checks.clear()
    cloned = (await agent.post(f"{P}/endpoints/{id}/clone", json=body, headers=AGENT)).json()
    assert (cloned["overrides"], cloned["overrides_by"]) == ({"model": "opus"}, "agent")
    assert fake.override_checks == [{"overrides": {"model": "opus"}, "written_by": "agent"}]

    fake.refuse_overrides(403, "override_not_tighter", [])
    refused = await agent.post(f"{P}/endpoints/{id}/clone", json=body, headers=AGENT)
    assert refused.status_code == 403


async def test_a_change_between_the_check_and_the_write_is_a_conflict(
    user, preset, fake, orch, conn, monkeypatch
):
    id = (await create(user, preset, overrides={"model": "opus"})).json()["id"]
    other = str(fake.add_preset("other").id)
    check = orch.check_overrides

    async def racing(*args, **kwargs):
        await check(*args, **kwargs)
        await conn.execute(
            'UPDATE endpoints SET overrides = \'{"model": "x"}\' WHERE id = %s', (id,)
        )

    monkeypatch.setattr(orch, "check_overrides", racing)
    resp = await user.patch(f"{P}/endpoints/{id}", json={"preset_id": other})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "conflict"
    assert (await endpoints.get(conn, id)).preset_id == preset


async def test_one_invalid_field_beside_an_extra_key_is_a_plain_invalid_request(user, preset):
    resp = await create(user, preset, overrides={"wrapper": 1, "replicas": 0})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"
    assert "wrapper" in resp.json()["error"]["message"]
    assert "replicas" in resp.json()["error"]["message"]


# --- worker ---------------------------------------------------------------------------------


@pytest.fixture
def wclient(fake, orch):
    return orch


@pytest.fixture
def make_worker(db, pool, orch):
    def make(**over) -> worker.Worker:
        values = {"max_in_progress": 5, "max_in_progress_per_endpoint": 5, **over}
        return worker.Worker(worker_settings(db, **values), pool, orch)

    return make


async def make_endpoint(conn, preset_id, overrides=None, by="agent"):
    ep, _ = await endpoints.create(
        conn,
        EndpointIn(type="github-pr", preset_id=preset_id, overrides=overrides, overrides_by=by),
        min_password_length=16,
        box=BOX,
    )
    return ep


async def test_dispatch_sends_the_entrypoint_block_of_the_endpoint(conn, fake, preset, make_worker):
    ep = await make_endpoint(conn, preset, {"model": "opus", "replicas": 2}, "agent")
    id = await rec(conn, ep)
    await make_worker().tick()
    assert session_of(fake, f"wh-{id}")["entrypoint"] == {
        "kind": "webhook",
        "ref": str(ep.id),
        "overrides": {"model": "opus", "replicas": 2},
        "written_by": "agent",
    }


async def test_endpoint_without_overrides_sends_no_entrypoint(conn, fake, preset, make_worker):
    ep = await make_endpoint(conn, preset)
    id = await rec(conn, ep)
    await make_worker().tick()
    assert session_of(fake, f"wh-{id}")["entrypoint"] is None


async def test_refused_overrides_fail_the_event_with_the_reason_once(
    conn, fake, preset, make_worker
):
    ep = await make_endpoint(conn, preset, {"replicas": 9}, "user")
    fake.refuse_overrides(422, "overrides_replicas_above_max", [])
    id = await rec(conn, ep)
    w = make_worker()
    await w.tick()
    r = await row(conn, id)
    assert r.status == "failed"
    assert r.reason.startswith("overrides_replicas_above_max")
    posts = [q for q in fake.requests if q.method == "POST" and q.url.path == "/api/v1/sessions"]
    await w.tick()
    assert len(
        [q for q in fake.requests if q.method == "POST" and q.url.path == "/api/v1/sessions"]
    ) == len(posts)


async def test_endpoint_with_overrides_never_reuses_a_running_agent(conn, fake, make_worker):
    preset = str(fake.add_preset("dev", spec=REUSE).id)
    plain = await make_endpoint(conn, preset)
    w = make_worker()
    first, _ = await start_first(conn, fake, w, plain)
    second = await rec(conn, plain, ev(action="synchronize"))
    await w.tick()
    assert (await row(conn, second)).update_of == first.id

    with_overrides = await make_endpoint(conn, preset, {"model": "opus"})
    a, _ = await start_first(conn, fake, w, with_overrides, "github/o/r/pr/7")
    b = await rec(conn, with_overrides, ev("github/o/r/pr/7", action="synchronize"))
    await w.tick()
    assert (await row(conn, b)).status == "new"  # held until the first ends, never delivered
    fake.complete_turn(int(a.message_id), "ok")
    await w.tick()
    later = await row(conn, b)
    assert (later.update_of, later.session_slug) == (None, f"wh-{b}")
    assert later.session_id != a.session_id
