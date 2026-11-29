import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from agents_common.db import open_pool
from agents_common.fake_orchestrator import FakeOrchestrator
from agents_common.orchestrator import OrchestratorClient
from agents_common.runs import RunStore, marker
from agents_common.runtime import LostLock
from authhelp import BOX

from agents_webhook import prompt, worker
from agents_webhook.db import endpoints, events
from agents_webhook.db.endpoints import EndpointIn
from agents_webhook.normalize import NormalizedEvent
from agents_webhook.schedule_client import ScheduleUnavailable
from agents_webhook.settings import WebhookSettings

pytestmark = pytest.mark.critical

PAYLOAD = {"pull_request": {"number": 1}, "x": "from-payload"}


def ev(key: str = "github/o/r/pr/1", **over) -> NormalizedEvent:
    base = {
        "type": "github-pr",
        "source": "github",
        "kind": "mr",
        "action": "opened",
        "repo": "o/r",
        "number": 1,
        "title": "Fix the thing",
        "body": "Body <b>",
        "comment_body": None,
        "url": "https://x/1",
        "author": "alice",
        "actor": "alice",
        "labels": ["a"],
        "delivery_id": None,
        "dedup_key": key,
        "priority": 1,
    }
    base.update(over)
    return NormalizedEvent(**base)


class Switch(httpx.AsyncBaseTransport):
    """ASGI transport to the fake that can be taken down and counts the requests it carried."""

    def __init__(self, fake: FakeOrchestrator):
        self._inner = httpx.ASGITransport(app=fake.app)
        self.down = False
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.down:
            raise httpx.ConnectError("orchestrator down", request=request)
        return await self._inner.handle_async_request(request)


@pytest.fixture
def fake() -> FakeOrchestrator:
    return FakeOrchestrator()


@pytest.fixture
def preset(fake) -> str:
    return str(fake.add_preset("dev").id)


@pytest.fixture
def switch(fake) -> Switch:
    return Switch(fake)


@pytest.fixture
async def client(fake, switch):
    async with OrchestratorClient("http://orch", fake.token, transport=switch) as c:
        yield c


@pytest.fixture
async def pool(db):
    p = await open_pool(db, max_size=6)
    try:
        yield p
    finally:
        await p.close()


@pytest.fixture
async def conn(db):
    async with await psycopg.AsyncConnection.connect(db, autocommit=True) as c:
        yield c


def make_settings(db: str, **over) -> WebhookSettings:
    values = {
        "database_url": db,
        "orchestrator_url": "http://orch",
        "orchestrator_token": "test-token",
        "poll_seconds": 0.05,
        "max_in_progress": 3,
        "max_in_progress_per_endpoint": 1,
    }
    values.update(over)
    return WebhookSettings(**values)


@pytest.fixture
def settings(db) -> WebhookSettings:
    return make_settings(db)


class FakeSchedule:
    """Stands in for ScheduleClient: records chain calls; `fail` lists targets that refuse."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail: set[uuid.UUID] = set()
        self.gone: set[uuid.UUID] = set()
        self.known: set[uuid.UUID] = set()
        self.down = False

    async def get_schedule(self, schedule_id: uuid.UUID) -> bool:
        if self.down:
            raise ScheduleUnavailable("down")
        return schedule_id in self.known

    async def chain(self, schedule_id, *, source_ref, previous_name, previous_session_slug,
                    previous_result) -> None:  # fmt: skip
        if self.down or schedule_id in self.fail:
            raise ScheduleUnavailable("refused")
        self.calls.append(
            {
                "target": schedule_id,
                "source_ref": source_ref,
                "previous_name": previous_name,
                "previous_session_slug": previous_session_slug,
                "previous_result": previous_result,
            }
        )


@pytest.fixture
def schedule() -> FakeSchedule:
    return FakeSchedule()


@pytest.fixture
def make_worker(pool, client, settings, schedule):
    def make(**over) -> worker.Worker:
        s = settings.model_copy(update=over) if over else settings
        return worker.Worker(s, pool, client, schedule=schedule)

    return make


@pytest.fixture
async def make_endpoint(conn, preset):
    async def make(
        template: str | None = None,
        preset_id: str | None = None,
        then: list[uuid.UUID] | None = None,
    ):
        ep, _ = await endpoints.create(
            conn,
            EndpointIn(
                type="github-pr",
                preset_id=preset_id or preset,
                prompt_template=template,
                then_schedule_ids=then or [],
            ),
            min_password_length=16,
            box=BOX,
        )
        return ep

    return make


async def rec(conn, endpoint, event: NormalizedEvent | None = None) -> int:
    recorded = await events.record(
        conn, endpoint, event or ev(), PAYLOAD, ignore_reason=None, max_queue=1000
    )
    assert recorded.status == "new"
    return recorded.id


async def row(conn, id: int) -> events.Event:
    event = await events.get_event(conn, id)
    assert event is not None
    return event


async def statuses(conn, ids) -> list[str]:
    return [(await row(conn, i)).status for i in ids]


def session_of(fake: FakeOrchestrator, slug: str) -> dict:
    found = [c for c in fake.sessions.values() if c["slug"] == slug]
    assert len(found) == 1, f"{len(found)} sessions with slug {slug}"
    return found[0]


def messages_of(fake: FakeOrchestrator, session_id: str) -> list[dict]:
    return [m for m in fake.messages.values() if m["session_id"] == session_id]


# --- happy path -----------------------------------------------------------------------------


async def test_happy_path_new_in_progress_handled(conn, fake, preset, make_endpoint, make_worker):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    w = make_worker()

    await w.tick()

    r = await row(conn, id)
    assert r.status == "in-progress"
    assert r.session_slug == f"wh-{id}"
    session = session_of(fake, f"wh-{id}")
    assert r.session_id == session["id"]
    assert session["preset_id"] == preset
    msgs = messages_of(fake, session["id"])
    assert len(msgs) == 1
    assert r.message_id == str(msgs[0]["id"])
    expected = prompt.render(events.to_normalized(r), None)
    assert msgs[0]["text"] == f"{expected}\n\n{marker('webhook:event', id)}"
    assert "<!-- agents-webhook:event:" in msgs[0]["text"]

    await w.tick()
    assert (await row(conn, id)).status == "in-progress"

    fake.complete_turn(msgs[0]["id"], "done")
    await w.tick()
    r = await row(conn, id)
    assert r.status == "handled"
    assert r.reason is None
    assert r.finished_at is not None
    assert len(fake.sessions) == 1


async def test_happy_path_posts_the_endpoint_template(conn, fake, make_endpoint, make_worker):
    ep = await make_endpoint(template="Please fix {{ title }} in {{ repo }} ({{ payload.x }})")
    id = await rec(conn, ep)

    await make_worker().tick()

    session = session_of(fake, f"wh-{id}")
    [msg] = messages_of(fake, session["id"])
    assert msg["text"] == (
        f"Please fix Fix the thing in o/r (from-payload)\n\n{marker('webhook:event', id)}"
    )


async def test_happy_notify_wakes_the_loop(db, conn, fake, pool, client, make_endpoint):
    ep = await make_endpoint()
    stop = asyncio.Event()
    task = asyncio.create_task(
        worker.run_worker(make_settings(db, poll_seconds=60), pool, client, stop)
    )
    try:
        await asyncio.sleep(0.5)
        id = await rec(conn, ep)
        await conn.execute("SELECT pg_notify('webhook_events', %s)", (str(id),))
        await _until(lambda: _status(conn, id), "in-progress", timeout=5)
        session_of(fake, f"wh-{id}")
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)


# --- caps -----------------------------------------------------------------------------------


async def test_caps_overall_fourth_waits_fifo(conn, fake, make_endpoint, make_worker):
    eps = [await make_endpoint() for _ in range(5)]
    ids = [await rec(conn, ep) for ep in eps]
    w = make_worker(max_in_progress=3, max_in_progress_per_endpoint=1)

    await w.tick()
    assert await statuses(conn, ids) == ["in-progress"] * 3 + ["new", "new"]

    await w.tick()
    assert await statuses(conn, ids) == ["in-progress"] * 3 + ["new", "new"]

    second = await row(conn, ids[1])
    fake.complete_turn(int(second.message_id), "ok")
    await w.tick()
    assert await statuses(conn, ids) == [
        "in-progress",
        "handled",
        "in-progress",
        "in-progress",
        "new",
    ]
    assert len(fake.sessions) == 4


async def test_caps_per_endpoint_one_after_the_other(conn, fake, make_endpoint, make_worker):
    ep = await make_endpoint()
    first = await rec(conn, ep, ev("github/o/r/pr/1"))
    second = await rec(conn, ep, ev("github/o/r/pr/2", number=2))
    w = make_worker(max_in_progress=3, max_in_progress_per_endpoint=1)

    await w.tick()
    assert await statuses(conn, [first, second]) == ["in-progress", "new"]

    fake.complete_turn(int((await row(conn, first)).message_id), "ok")
    await w.tick()
    assert await statuses(conn, [first, second]) == ["handled", "in-progress"]
    session_of(fake, f"wh-{second}")


# --- same key, reuse off --------------------------------------------------------------------


async def test_same_key_waits_then_starts_its_own_session(conn, fake, make_endpoint, make_worker):
    ep = await make_endpoint()
    first = await rec(conn, ep)
    w = make_worker(max_in_progress=5, max_in_progress_per_endpoint=5)
    await w.tick()
    second = await rec(conn, ep, ev(action="synchronize"))

    await w.tick()
    assert await statuses(conn, [first, second]) == ["in-progress", "new"]

    fake.complete_turn(int((await row(conn, first)).message_id), "ok")
    await w.tick()
    assert await statuses(conn, [first, second]) == ["handled", "in-progress"]
    a, b = await row(conn, first), await row(conn, second)
    assert b.session_slug == f"wh-{second}"
    assert b.session_id != a.session_id
    assert b.update_of is None
    assert len(fake.sessions) == 2


# --- restart --------------------------------------------------------------------------------


def test_run_stores_record_the_session(make_worker):
    """The stores the worker hands agents-common are its RunStore; set_session records it."""
    w = make_worker()
    assert isinstance(w.run_store, RunStore) and isinstance(w._fallback_store, RunStore)


@pytest.mark.parametrize("store", ["run_store", "_fallback_store"])
async def test_run_store_set_session_records_session(conn, make_endpoint, make_worker, store):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    await events.claim_next(conn, max_in_progress=9, max_per_endpoint=9, reuse_endpoints=set())
    await getattr(make_worker(), store).set_session(id, "s1")
    r = await row(conn, id)
    assert (r.session_id, r.session_slug) == ("s1", f"wh-{id}")


class Crash(Exception):
    pass


async def test_restart_after_create_makes_no_second_session(
    conn, fake, make_endpoint, make_worker, monkeypatch
):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    original = events.EventStore.set_session

    async def crash(self, run_id, session_id, *, slug=None):
        raise Crash("killed after create")

    monkeypatch.setattr(events.EventStore, "set_session", crash)
    with pytest.raises(Crash):
        await make_worker().tick()
    assert len(fake.sessions) == 1
    r = await row(conn, id)
    assert (r.status, r.session_id, r.message_id) == ("in-progress", None, None)

    monkeypatch.setattr(events.EventStore, "set_session", original)
    await make_worker().tick()

    assert len(fake.sessions) == 1
    r = await row(conn, id)
    assert r.session_id == session_of(fake, f"wh-{id}")["id"]
    assert len(fake.messages) == 1
    assert r.message_id == str(next(iter(fake.messages)))


async def test_restart_after_post_makes_no_second_message(
    conn, fake, make_endpoint, make_worker, monkeypatch
):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    original = events.EventStore.set_message

    async def crash(self, run_id, message_id):
        raise Crash("killed after post")

    monkeypatch.setattr(events.EventStore, "set_message", crash)
    with pytest.raises(Crash):
        await make_worker().tick()
    r = await row(conn, id)
    assert r.session_id is not None and r.message_id is None
    assert len(fake.messages) == 1

    monkeypatch.setattr(events.EventStore, "set_message", original)
    await make_worker().tick()

    r = await row(conn, id)
    assert len(fake.sessions) == 1
    assert len(fake.messages) == 1
    assert r.message_id == str(next(iter(fake.messages)))
    fake.complete_turn(int(r.message_id), "ok")
    await make_worker().tick()
    assert (await row(conn, id)).status == "handled"


async def test_restart_resumes_before_new_claims(conn, fake, make_endpoint, make_worker):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    async with conn.transaction():
        claimed = await events.claim_next(
            conn, max_in_progress=1, max_per_endpoint=1, reuse_endpoints=set()
        )
    assert claimed is not None and claimed.event.id == id
    other = await rec(conn, await make_endpoint())

    await make_worker(max_in_progress=1).tick()

    assert await statuses(conn, [id, other]) == ["in-progress", "new"]
    assert (await row(conn, id)).message_id is not None
    assert len(fake.sessions) == 1


# --- failed paths ---------------------------------------------------------------------------


async def test_failed_preset_missing(conn, fake, make_endpoint, make_worker):
    ep = await make_endpoint(preset_id=str(uuid.uuid4()))
    id = await rec(conn, ep)

    await make_worker().tick()

    r = await row(conn, id)
    assert (r.status, r.reason) == ("failed", "preset_not_found")
    assert r.finished_at is not None
    assert fake.sessions == {}


# --- usage quota ----------------------------------------------------------------------------


def near(a: datetime | None, b: datetime, seconds: float = 2) -> bool:
    return a is not None and abs((a - b).total_seconds()) < seconds


async def test_usage_quota_refusal_holds_the_event_until_the_window_resets(
    conn, fake, make_endpoint, make_worker, caplog
):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    seq = (await row(conn, id)).seq
    resets = datetime.now(UTC) + timedelta(hours=2)
    fake.refuse_usage(resets, metric="seven_day", percent=91.0, limit=80)
    caplog.set_level(logging.INFO, logger="agents_webhook.worker")

    await make_worker().tick()

    r = await row(conn, id)
    assert (r.status, r.seq, r.reason) == ("new", seq, None)
    assert near(r.not_before, resets + timedelta(seconds=60))
    assert fake.sessions == {} and fake.messages == {}
    assert await statuses(conn, [id]) == ["new"]
    cur = await conn.execute("SELECT count(*) FROM events WHERE status = 'failed'")
    assert (await cur.fetchone())[0] == 0
    held = [m for m in caplog.messages if f"event {id} held until" in m]
    assert len(held) == 1
    assert "usage_quota seven_day 91% >= 80%" in held[0]


@pytest.mark.parametrize("code", ["usage_quota", "usage_soft_quota"])
async def test_usage_refusal_holds_event(code, conn, fake, make_endpoint, make_worker, caplog):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    resets = datetime.now(UTC) + timedelta(hours=2)
    fake.refuse_usage(resets, metric="seven_day", percent=85.0, limit=80, code=code)
    caplog.set_level(logging.INFO, logger="agents_webhook.worker")

    await make_worker().tick()

    r = await row(conn, id)
    assert (r.status, r.reason) == ("new", None)
    assert near(r.not_before, resets + timedelta(seconds=60))
    assert fake.sessions == {}
    assert any(f"event {id} held until" in m and f"{code} seven_day" in m for m in caplog.messages)


async def test_held_event_is_not_claimed_until_not_before_passes_then_dispatched(
    conn, fake, make_endpoint, make_worker
):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    fake.refuse_usage(datetime.now(UTC) + timedelta(hours=2))
    w = make_worker()

    await w.tick()
    posts = len(fake.requests)
    await w.tick()
    assert (await row(conn, id)).status == "new"
    assert len(fake.requests) == posts + 1  # only the preset read, no create attempt

    await conn.execute("UPDATE events SET not_before = now() - interval '1 second'")
    await w.tick()
    r = await row(conn, id)
    assert r.status == "in-progress" and r.message_id is not None
    assert len(fake.sessions) == 1


async def test_second_refusal_holds_the_event_again(conn, fake, make_endpoint, make_worker):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    fake.refuse_usage(datetime.now(UTC) + timedelta(minutes=30))
    w = make_worker()
    await w.tick()
    await conn.execute("UPDATE events SET not_before = now() - interval '1 second'")
    later = datetime.now(UTC) + timedelta(hours=5)
    fake.refuse_usage(later)

    await w.tick()

    r = await row(conn, id)
    assert r.status == "new" and r.reason is None
    assert near(r.not_before, later + timedelta(seconds=60))
    assert fake.sessions == {}


async def test_newer_delivery_folds_into_the_held_event_and_keeps_not_before(
    conn, fake, make_endpoint, make_worker
):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    resets = datetime.now(UTC) + timedelta(hours=2)
    fake.refuse_usage(resets)
    await make_worker().tick()
    held_until = (await row(conn, id)).not_before

    newer = await events.record(
        conn, ep, ev(title="Newer"), PAYLOAD, ignore_reason=None, max_queue=1000
    )

    assert (newer.status, newer.duplicate_of) == ("ignored", id)
    r = await row(conn, id)
    assert (r.status, r.title, r.not_before) == ("new", "Newer", held_until)


async def test_plain_release_leaves_not_before_null(conn, fake, switch, make_endpoint, make_worker):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    switch.down = True  # the preset cannot be read: the claimed row is released unchanged

    await make_worker().tick()

    r = await row(conn, id)
    assert (r.status, r.not_before) == ("new", None)


async def test_failed_4xx_on_create_or_post_records_the_code(
    conn, fake, make_endpoint, make_worker
):
    first = await rec(conn, await make_endpoint())
    second = await rec(conn, await make_endpoint())
    fake.fail_next("create_session", 422)
    fake.fail_next("post_message", 400)

    await make_worker(max_in_progress=1).tick()
    await make_worker(max_in_progress=1).tick()

    a, b = await row(conn, first), await row(conn, second)
    assert (a.status, a.reason) == ("failed", "internal")
    assert (b.status, b.reason) == ("failed", "internal")
    assert b.session_id is not None
    assert fake.messages == {}


async def test_failed_turn(conn, fake, make_endpoint, make_worker):
    id = await rec(conn, await make_endpoint())
    w = make_worker()
    await w.tick()

    fake.fail_turn(int((await row(conn, id)).message_id))
    await w.tick()

    r = await row(conn, id)
    assert r.status == "failed"
    assert r.reason == "message_failed"


@pytest.mark.parametrize("gone", ["while_tracking", "before_post"])
async def test_missing_session_reason(conn, fake, make_endpoint, make_worker, monkeypatch, gone):
    """The run's session disappears: the event fails `session_not_found`."""
    id = await rec(conn, await make_endpoint())
    if gone == "before_post":  # the session is recorded, the worker dies before the post
        original = events.EventStore.set_message

        async def crash(self, run_id, message_id):
            raise Crash("killed after post")

        monkeypatch.setattr(events.EventStore, "set_message", crash)
        with pytest.raises(Crash):
            await make_worker().tick()
        monkeypatch.setattr(events.EventStore, "set_message", original)
    else:
        await make_worker().tick()
    r = await row(conn, id)
    assert r.session_id is not None
    fake.remove_session(r.session_id)

    await make_worker().tick()

    r = await row(conn, id)
    assert (r.status, r.reason) == ("failed", "session_not_found")
    assert r.finished_at is not None
    assert fake.sessions == {}


async def test_failed_timeout(conn, fake, make_endpoint, make_worker):
    id = await rec(conn, await make_endpoint())
    w = make_worker(run_timeout_seconds=3600)
    await w.tick()
    await conn.execute(
        "UPDATE events SET started_at = now() - interval '2 hours' WHERE id = %s", (id,)
    )

    await w.tick()

    r = await row(conn, id)
    assert (r.status, r.reason) == ("failed", "timeout")


async def test_failed_template_error(conn, fake, make_endpoint, make_worker):
    id = await rec(conn, await make_endpoint(template="{{ no_such_variable }}"))

    await make_worker().tick()

    r = await row(conn, id)
    assert (r.status, r.reason) == ("failed", "template_error")
    assert fake.sessions == {}


async def test_failed_orchestrator_down_leaves_rows_then_recovers(
    conn, fake, switch, make_endpoint, make_worker, caplog
):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    w = make_worker()
    switch.down = True
    caplog.set_level(logging.WARNING, logger="agents_webhook.worker")

    await w.tick()
    await w.tick()

    # The endpoint's preset cannot be read: its rows are not claimed this tick.
    r = await row(conn, id)
    assert (r.status, r.reason, r.session_id, r.message_id) == ("new", None, None, None)
    assert fake.sessions == {}
    unavailable = [m for m in caplog.messages if "unavailable" in m and f"endpoint {ep.id}" in m]
    assert len(unavailable) == 1

    switch.down = False
    await w.tick()
    r = await row(conn, id)
    assert r.message_id is not None

    switch.down = True
    await w.tick()
    assert (await row(conn, id)).status == "in-progress"

    switch.down = False
    fake.complete_turn(int(r.message_id), "ok")
    await w.tick()
    assert (await row(conn, id)).status == "handled"
    assert len(fake.sessions) == 1 and len(fake.messages) == 1


async def test_failed_create_unavailable_leaves_the_row_in_progress(
    conn, fake, make_endpoint, make_worker
):
    id = await rec(conn, await make_endpoint())
    w = make_worker()
    fake.fail_next("create_session", 503)

    await w.tick()
    r = await row(conn, id)
    assert (r.status, r.reason, r.session_id, r.message_id) == ("in-progress", None, None, None)
    assert fake.sessions == {}

    await w.tick()
    r = await row(conn, id)
    assert r.session_id == session_of(fake, f"wh-{id}")["id"] and r.message_id is not None


# --- route hook -----------------------------------------------------------------------------


async def test_route_hook_true_skips_first_dispatch(
    conn, fake, pool, client, settings, make_endpoint
):
    seen: list[int] = []

    class Routed(worker.Worker):
        async def route(self, claimed: events.Claimed) -> bool:
            seen.append(claimed.event.id)
            return True

    id = await rec(conn, await make_endpoint())
    await Routed(settings, pool, client).tick()

    assert seen == [id]
    assert fake.sessions == {}
    assert (await row(conn, id)).status == "in-progress"


async def test_route_hook_default_is_first_dispatch(make_worker, conn, make_endpoint):
    w = make_worker()
    id = await rec(conn, await make_endpoint())
    async with conn.transaction():
        claimed = await events.claim_next(
            conn, max_in_progress=1, max_per_endpoint=1, reuse_endpoints=set()
        )
    assert claimed is not None and claimed.event.id == id
    assert await w.route(claimed) is False


# --- singleton ------------------------------------------------------------------------------


async def _status(conn, id: int) -> str:
    return (await row(conn, id)).status


async def _until(probe, expected, timeout: float) -> None:
    async with asyncio.timeout(timeout):
        while (value := await probe()) != expected:
            await asyncio.sleep(0.05)
    assert value == expected


async def test_singleton_only_one_worker_dispatches(db, conn, fake, make_endpoint):
    ep = await make_endpoint()
    first_pool = await open_pool(db, max_size=4)
    second_pool = await open_pool(db, max_size=4)
    first_switch, second_switch = Switch(fake), Switch(fake)
    first_client = OrchestratorClient("http://orch", fake.token, transport=first_switch)
    second_client = OrchestratorClient("http://orch", fake.token, transport=second_switch)
    first_stop, second_stop = asyncio.Event(), asyncio.Event()
    settings = make_settings(db, max_in_progress=5, max_in_progress_per_endpoint=5)
    try:
        first = asyncio.create_task(
            worker.run_worker(settings, first_pool, first_client, first_stop)
        )
        await asyncio.sleep(0.3)
        second = asyncio.create_task(
            worker.run_worker(settings, second_pool, second_client, second_stop)
        )
        ids = [await rec(conn, ep, ev(f"k{i}")) for i in range(3)]
        for id in ids:
            await _until(lambda id=id: _status(conn, id), "in-progress", timeout=5)
        await asyncio.sleep(0.3)
        assert len(fake.sessions) == 3
        assert second_switch.calls == 0
        assert first_switch.calls > 0

        first_stop.set()
        await asyncio.wait_for(first, 5)
        late = await rec(conn, ep, ev("late"))
        await _until(lambda: _status(conn, late), "in-progress", timeout=5)
        assert second_switch.calls > 0
        assert len(fake.sessions) == 4
        second_stop.set()
        await asyncio.wait_for(second, 5)
    finally:
        first_stop.set()
        second_stop.set()
        await first_client.aclose()
        await second_client.aclose()
        await first_pool.close()
        await second_pool.close()


async def test_singleton_lost_lock_stops_with_lost_lock(db, conn, pool, client, make_endpoint):
    task = asyncio.create_task(
        worker.run_worker(make_settings(db), pool, client, asyncio.Event(), heartbeat_seconds=0.1)
    )
    await asyncio.sleep(0.5)
    await conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_locks "
        "WHERE locktype = 'advisory' AND pid <> pg_backend_pid() "
        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    with pytest.raises(LostLock):
        await asyncio.wait_for(task, 5)


async def age(conn, ids, days: float, status: str | None = None) -> None:
    await conn.execute(
        "UPDATE events SET updated_at = now() - make_interval(days => %s), "
        "status = COALESCE(%s, status) WHERE id = ANY(%s)",
        (days, status, list(ids)),
    )


async def count_ids(conn, ids) -> int:
    cur = await conn.execute("SELECT count(*) FROM events WHERE id = ANY(%s)", (list(ids),))
    return (await cur.fetchone())[0]


async def test_retention_prunes_old_final_events(conn, make_endpoint, make_worker):
    ep = await make_endpoint()
    ids = [await rec(conn, ep, ev(f"k/{i}")) for i in range(8)]
    old_handled, old_ignored, old_failed, old_new, old_prog, recent, parent, child = ids
    await age(conn, [old_handled], 40, "handled")
    await age(conn, [old_ignored], 40, "ignored")
    await age(conn, [old_failed], 40, "failed")
    await age(conn, [old_new], 40)
    await age(conn, [old_prog], 40, "in-progress")
    await age(conn, [recent], 5, "handled")
    # an old final row referenced by a kept recent row, and an old final row referencing it
    await age(conn, [parent], 40, "handled")
    await age(conn, [child], 1, "handled")
    await conn.execute("UPDATE events SET duplicate_of = %s WHERE id = %s", (parent, child))
    await conn.execute("UPDATE events SET update_of = %s WHERE id = %s", (old_failed, old_ignored))

    w = make_worker(events_retention_days=30)
    await w.prune_events()

    assert await count_ids(conn, [old_handled, old_ignored, old_failed, parent]) == 0
    assert await count_ids(conn, [old_new, old_prog, recent, child]) == 4
    assert (await row(conn, child)).duplicate_of is None


async def test_retention_keeps_a_row_whose_chain_is_pending(conn, make_endpoint, make_worker):
    ep = await make_endpoint(then=[uuid.uuid4()])
    pending = await rec(conn, ep, ev("k/1"))
    done = await rec(conn, ep, ev("k/2"))
    await age(conn, [pending, done], 40, "handled")
    await events.set_chain_status(conn, done, "fired")

    await make_worker(events_retention_days=30).prune_events()

    assert await count_ids(conn, [pending]) == 1
    assert await count_ids(conn, [done]) == 0


async def test_retention_batches_and_runs_at_most_hourly(
    conn, make_endpoint, pool, client, settings
):
    ep = await make_endpoint()
    ids = [await rec(conn, ep, ev(f"k/{i}")) for i in range(5)]
    await age(conn, ids, 40, "handled")

    async with pool.connection() as c:
        assert await events.prune(c, retention_days=30, batch=2) == 2
    assert await count_ids(conn, ids) == 3

    now = [1000.0]
    w = worker.Worker(settings, pool, client, clock=lambda: now[0])
    w.prune_batch = 2
    await w.prune_events()
    assert await count_ids(conn, ids) == 0

    fresh = await rec(conn, ep, ev("k/fresh"))
    await age(conn, [fresh], 40, "handled")
    now[0] += 60
    await w.prune_events()
    assert await count_ids(conn, [fresh]) == 1
    now[0] += 3600
    await w.prune_events()
    assert await count_ids(conn, [fresh]) == 0


async def test_worker_context_matches_preview_for_draft_and_changed(
    conn, fake, make_endpoint, make_worker
):
    template = "draft={{ draft }} changed={{ changed | join(',') }} {{ title }}"
    ep = await make_endpoint(template=template)
    event = ev(draft=True, changed=("description", "title"))
    recorded = await events.record(conn, ep, event, PAYLOAD, ignore_reason=None, max_queue=1000)
    stored = await row(conn, recorded.id)
    assert stored.draft is True and stored.changed == ["description", "title"]

    await make_worker().tick()

    session = session_of(fake, f"wh-{recorded.id}")
    [msg] = messages_of(fake, session["id"])
    expected = prompt.preview(template, PAYLOAD, event)
    assert expected == "draft=True changed=description,title Fix the thing"
    assert msg["text"] == f"{expected}\n\n{marker('webhook:event', recorded.id)}"


# --- chaining -------------------------------------------------------------------------------

T1, T2 = uuid.uuid4(), uuid.uuid4()


async def chain_status(conn, id: int) -> str | None:
    return (await row(conn, id)).chain_status


async def started(conn, fake, make_endpoint, make_worker, targets=(T1, T2), **over):
    """An endpoint with chain targets and one event dispatched; the worker, id and message."""
    ep = await make_endpoint(then=list(targets))
    id = await rec(conn, ep)
    w = make_worker(**over)
    await w.tick()
    r = await row(conn, id)
    return w, id, int(r.message_id), r.session_id


async def test_handled_event_stores_the_turns_final_text(conn, fake, make_endpoint, make_worker):
    w, id, message, _ = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "the final words")
    await w.tick()
    r = await row(conn, id)
    assert r.status == "handled" and r.result_text == "the final words"


async def test_result_text_is_capped(conn, fake, make_endpoint, make_worker):
    w, id, message, _ = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "x" * 20000)
    await w.tick()
    assert len((await row(conn, id)).result_text) == 8000


async def test_failed_event_has_no_result_text(conn, fake, make_endpoint, make_worker):
    w, id, message, _ = await started(conn, fake, make_endpoint, make_worker)
    fake.fail_turn(message)
    await w.tick()
    r = await row(conn, id)
    assert r.status == "failed" and r.result_text is None


async def test_no_chain_while_the_session_is_active(
    conn, fake, schedule, make_endpoint, make_worker
):
    w, id, message, _ = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "done")
    await w.tick()
    await w.tick()
    assert schedule.calls == []
    assert await chain_status(conn, id) == "pending"


@pytest.mark.parametrize("how", ["request_close", "discard_session", "remove_session"])
async def test_chain_fires_once_the_session_finished(
    conn, fake, schedule, make_endpoint, make_worker, how
):
    w, id, message, session = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "the result")
    await w.tick()
    getattr(fake, how)(session)

    await w.tick()
    await w.tick()

    assert [c["target"] for c in schedule.calls] == [T1, T2]
    assert {c["source_ref"] for c in schedule.calls} == {str(id)}
    assert {c["previous_name"] for c in schedule.calls} == {
        "webhook:" + (await row(conn, id)).endpoint_suffix
    }
    assert {c["previous_result"] for c in schedule.calls} == {"the result"}
    assert {c["previous_session_slug"] for c in schedule.calls} == {f"wh-{id}"}
    assert await chain_status(conn, id) == "fired"


async def test_chain_waits_for_handled_when_the_session_closes_first(
    conn, fake, schedule, make_endpoint, make_worker
):
    w, id, message, session = await started(conn, fake, make_endpoint, make_worker)
    fake.request_close(session)  # self-close inside the first turn
    await w.tick()
    assert schedule.calls == [] and await chain_status(conn, id) == "pending"
    fake.complete_turn(message, "late")
    await w.tick()
    assert len(schedule.calls) == 2 and await chain_status(conn, id) == "fired"


@pytest.mark.parametrize("kind", ["failed", "ignored"])
async def test_failed_and_ignored_events_skip_the_chain(
    conn, fake, schedule, make_endpoint, make_worker, kind
):
    ep = await make_endpoint(then=[T1])
    if kind == "failed":
        w, id, message, _ = await started(conn, fake, make_endpoint, make_worker)
        fake.fail_turn(message)
    else:
        w = make_worker()
        recorded = await events.record(
            conn, ep, ev("k/ig"), PAYLOAD, ignore_reason="filter_denied", max_queue=1000
        )
        id = recorded.id
    await w.tick()
    assert await chain_status(conn, id) == "skipped" and schedule.calls == []


async def test_duplicate_delivery_skips_its_chain(conn, schedule, make_endpoint, make_worker):
    ep = await make_endpoint(then=[T1])
    first = await rec(conn, ep)
    dup = await events.record(
        conn, ep, ev(delivery_id="d1"), PAYLOAD, ignore_reason=None, max_queue=1000
    )
    again = await events.record(
        conn, ep, ev(delivery_id="d1"), PAYLOAD, ignore_reason=None, max_queue=1000
    )
    assert again.reason == "duplicate"
    await make_worker().tick()
    assert await chain_status(conn, again.id) == "skipped"
    assert await chain_status(conn, dup.id) == "skipped"
    assert await chain_status(conn, first.id if hasattr(first, "id") else first) == "pending"


async def test_event_without_targets_never_chains(conn, fake, schedule, make_endpoint, make_worker):
    ep = await make_endpoint()
    id = await rec(conn, ep)
    w = make_worker()
    await w.tick()
    fake.complete_turn(int((await row(conn, id)).message_id), "x")
    await w.tick()
    assert schedule.calls == [] and await chain_status(conn, id) is None


async def test_update_event_fires_at_handled_without_waiting_for_the_session(
    conn, fake, schedule, make_endpoint, make_worker, monkeypatch
):
    ep = await make_endpoint(then=[T1])
    parent_id = await rec(conn, ep)
    w = make_worker()
    await w.tick()
    parent = await row(conn, parent_id)
    child_id = await rec(conn, ep, ev(action="synchronize"))
    # The child was claimed as an update of the running parent session and its message was sent.
    await conn.execute(
        "UPDATE events SET status = 'handled', update_of = %s, session_id = %s, "
        "session_slug = %s WHERE id = %s",
        (parent_id, parent.session_id, parent.session_slug, child_id),
    )

    await w.tick()

    assert [c["source_ref"] for c in schedule.calls] == [str(child_id)]
    assert await chain_status(conn, child_id) == "fired"
    assert await chain_status(conn, parent_id) == "pending"  # its own session still runs


async def test_partial_failure_retries_and_fires_once(
    conn, fake, schedule, make_endpoint, make_worker
):
    w, id, message, session = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "r")
    await w.tick()
    fake.request_close(session)
    schedule.fail = {T2}

    await w.tick()
    assert await chain_status(conn, id) == "pending"
    assert [c["target"] for c in schedule.calls] == [T1]

    schedule.fail = set()
    await w.tick()
    assert await chain_status(conn, id) == "fired"
    await w.tick()
    # T1 is offered again (the schedule side answers 200 for it); the status flips only once.
    assert sorted(str(c["target"]) for c in schedule.calls).count(str(T2)) == 1
    assert await chain_status(conn, id) == "fired"


async def test_schedule_down_keeps_the_chain_pending(
    conn, fake, schedule, make_endpoint, make_worker
):
    w, id, message, session = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "r")
    await w.tick()
    fake.request_close(session)
    schedule.down = True
    await w.tick()
    assert await chain_status(conn, id) == "pending"
    schedule.down = False
    await w.tick()
    assert await chain_status(conn, id) == "fired"


async def test_pending_chain_expires(conn, fake, schedule, make_endpoint, make_worker):
    w, id, message, session = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "r")
    await w.tick()
    fake.request_close(session)
    await conn.execute(
        "UPDATE events SET received_at = now() - interval '2 days' WHERE id = %s", (id,)
    )
    await w.tick()
    assert await chain_status(conn, id) == "expired" and schedule.calls == []


async def test_orchestrator_down_does_not_break_the_chain_pass(
    conn, fake, switch, schedule, make_endpoint, make_worker
):
    w, id, message, session = await started(conn, fake, make_endpoint, make_worker)
    fake.complete_turn(message, "r")
    await w.tick()
    switch.down = True
    await w.tick()
    assert await chain_status(conn, id) == "pending"
    switch.down = False
    fake.request_close(session)
    await w.tick()
    assert await chain_status(conn, id) == "fired"


async def test_unconfigured_chaining_leaves_pending_until_expiry(
    conn, fake, pool, client, settings, make_endpoint
):
    ep = await make_endpoint(then=[T1])
    id = await rec(conn, ep)
    w = worker.Worker(settings, pool, client)  # no schedule client
    await w.tick()
    fake.complete_turn(int((await row(conn, id)).message_id), "r")
    fake.request_close((await row(conn, id)).session_id)
    await w.tick()
    assert await chain_status(conn, id) == "pending"
