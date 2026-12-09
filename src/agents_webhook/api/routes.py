"""Routes of the UI API: endpoints, events, template preview and meta."""

import asyncio
import logging
import uuid
from typing import Annotated, Any, Literal

from agents_common.orchestrator import (
    NotFound,
    OrchestratorClient,
    OrchestratorError,
    OrchestratorUnavailable,
    OverridesRefused,
)
from fastapi import APIRouter, Query, Response
from psycopg_pool import AsyncConnectionPool

from agents_webhook import filters, prompt
from agents_webhook.api import schemas
from agents_webhook.db import endpoints, events
from agents_webhook.db.endpoints import Endpoint, Stale, SuffixTaken
from agents_webhook.ingest.app import async_verdict
from agents_webhook.normalize import TypeMismatch, Unsupported, normalize
from agents_webhook.schedule_client import ScheduleClient, ScheduleUnavailable
from agents_webhook.secrets_box import SecretBox
from agents_webhook.settings import WebhookSettings

log = logging.getLogger(__name__)

PREFIX = "/webhooks/api/v1"
INGEST_PREFIX = "/webhook/"
NO_STORE = {"Cache-Control": "no-store"}
# The provider header `normalize` needs to recognise an example of each type.
_PREVIEW_HEADERS = {
    "github-pr": {"X-GitHub-Event": "pull_request"},
    "github-issue": {"X-GitHub-Event": "issues"},
    "gitlab-mr": {"X-Gitlab-Event": "Merge Request Hook"},
    "gitlab-issue": {"X-Gitlab-Event": "Issue Hook"},
    "grafana-alert": {},
    "raw": {},
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _stale() -> ApiError:
    return ApiError(409, "conflict", "the endpoint changed while the request was checked; retry")


def _invalid(message: str) -> ApiError:
    return ApiError(422, "invalid_request", message)


def build_router(  # noqa: C901, PLR0915
    settings: WebhookSettings,
    pool: AsyncConnectionPool,
    client: OrchestratorClient,
    box: SecretBox,
    schedule: ScheduleClient | None = None,
    written_by: Literal["user", "agent"] = "user",
) -> APIRouter:
    """`written_by` is who the writes through this router are: the UI listener is a user, the
    token-gated admin listener (reached only through the orchestrator relay) an agent."""
    router = APIRouter(prefix=PREFIX)

    def view(endpoint: Endpoint) -> dict[str, Any]:
        return {
            **vars(endpoint),
            "url": f"{settings.public_base_url}{INGEST_PREFIX}{endpoint.suffix}",
        }

    def check_template(template: str | None) -> None:
        if template is None:
            return
        try:
            prompt.validate_template(template)
        except ValueError as exc:
            raise _invalid(f"prompt_template: {exc}") from exc

    @router.get("/endpoints", response_model=list[schemas.EndpointView])
    async def list_endpoints() -> list[dict[str, Any]]:
        async with pool.connection() as conn:
            return [view(e) for e in await endpoints.list_all(conn)]

    def preset_error(exc: Exception, preset_id: str) -> ApiError:
        """The API error for an orchestrator call about a preset that failed: unknown preset,
        or a reason outside the request."""
        if isinstance(exc, NotFound):
            return ApiError(422, "unknown_preset", f"preset_id: unknown preset {preset_id}")
        if isinstance(exc, OrchestratorError) and exc.status in (401, 403):
            log.error("api: orchestrator refused the service token (%s)", exc.status)
            return ApiError(
                502, "orchestrator_auth", "orchestrator rejected the service credentials"
            )
        log.warning("api: orchestrator unavailable (%s)", type(exc).__name__)
        return ApiError(503, "orchestrator_unavailable", "orchestrator unavailable")

    async def check_preset(preset_id: str) -> None:
        try:
            await client.get_preset(preset_id)
        except (OrchestratorError, OrchestratorUnavailable) as exc:  # NotFound is one
            raise preset_error(exc, preset_id) from exc

    async def check_overrides(
        preset_id: str, overrides: dict[str, Any] | None, by: Literal["user", "agent"]
    ) -> None:
        """Fail at save what the orchestrator would refuse at create (its 422 or 403 code)."""
        if not overrides:
            return
        try:
            await client.check_overrides(preset_id, overrides, by)
        except OverridesRefused as exc:
            fields = f" ({', '.join(exc.fields)})" if exc.fields else ""
            raise ApiError(exc.status, exc.code, f"overrides: {exc.message}{fields}") from exc
        except (OrchestratorError, OrchestratorUnavailable) as exc:
            raise preset_error(exc, preset_id) from exc

    async def check_targets(ids: list[uuid.UUID]) -> None:
        """Every chain target must exist in agents-schedule; an empty list needs nothing."""
        if not ids:
            return
        if schedule is None:
            raise ApiError(
                422, "chaining_unconfigured", "then_schedule_ids: chaining is not configured"
            )
        for target in ids:
            try:
                known = await schedule.get_schedule(target)
            except ScheduleUnavailable as exc:
                log.warning("api: agents-schedule unavailable (%s)", type(exc).__name__)
                raise ApiError(503, "schedule_unavailable", "agents-schedule unavailable") from exc
            if not known:
                raise ApiError(
                    422, "chain_target_unknown", f"then_schedule_ids: unknown schedule {target}"
                )

    def issued(endpoint: Endpoint, creds: endpoints.Credentials | None) -> dict[str, Any]:
        """The view plus the credentials shown once (null when none were issued)."""
        return {
            **view(endpoint),
            "password": creds.password if creds else None,
            "secret": creds.secret if creds else None,
        }

    @router.post("/endpoints", status_code=201, response_model=schemas.EndpointCreated)
    async def create_endpoint(body: schemas.EndpointIn, response: Response) -> dict[str, Any]:
        check_template(body.prompt_template)
        await check_preset(body.preset_id)
        await check_targets(body.then_schedule_ids)
        overrides = body.overrides.stored() if body.overrides else None
        await check_overrides(body.preset_id, overrides, written_by)
        data = endpoints.EndpointIn(
            **body.model_dump(exclude={"overrides"}),
            overrides=overrides,
            overrides_by=written_by if overrides else None,
        )
        try:
            async with pool.connection() as conn:
                endpoint, creds = await endpoints.create(
                    conn, data, min_password_length=settings.min_password_length, box=box
                )
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        except SuffixTaken as exc:
            raise ApiError(409, "suffix_taken", f"suffix: already taken: {exc.suffix}") from exc
        response.headers.update(NO_STORE)
        log.info(
            "api: endpoint created id=%s type=%s mode=%s",
            endpoint.id,
            endpoint.type,
            endpoint.auth_mode,
        )
        return issued(endpoint, creds)

    async def check_patched_overrides(id: int, fields: dict[str, Any]) -> Endpoint | None:
        """Re-check what the patch changes, as the caller, and stamp the caller as the writer:
        new overrides, or the stored ones carried onto a changed preset (an agent never
        carries user-approved overrides onto another preset). Overrides equal to the stored
        ones are left alone, so the stored writer stays and an unrelated edit works after the
        preset tightened. Returns the row the check was made against (None: nothing checked,
        or no such endpoint), for the write to confirm it is unchanged."""
        if "overrides" not in fields and "preset_id" not in fields:
            return None
        async with pool.connection() as conn:
            current = await endpoints.get(conn, id)
        if current is None:
            return None
        if "overrides" in fields:
            given = fields["overrides"]
            fields["overrides"] = given.stored() if given else None
            if fields["overrides"] == current.overrides:
                del fields["overrides"]
        if "overrides" not in fields and fields.get("preset_id") not in (None, current.preset_id):
            fields["overrides"], fields["overrides_by"] = current.overrides, written_by
        if fields.get("overrides"):
            fields["overrides_by"] = written_by
            await check_overrides(
                fields.get("preset_id") or current.preset_id, fields["overrides"], written_by
            )
        return current

    @router.patch("/endpoints/{id}", response_model=schemas.EndpointCreated)
    async def patch_endpoint(
        id: int, body: schemas.EndpointPatch, response: Response
    ) -> dict[str, Any]:
        fields = {name: getattr(body, name) for name in body.model_fields_set}
        if body.filters is not None:
            fields["filters"] = body.filters.model_dump()
        if fields.get("then_schedule_ids") is None:
            fields.pop("then_schedule_ids", None)  # null: unchanged
        else:
            await check_targets(fields["then_schedule_ids"])
        if fields.get("preset_id") is not None:
            await check_preset(fields["preset_id"])
        checked = await check_patched_overrides(id, fields)
        check_template(fields.get("prompt_template"))
        try:
            async with pool.connection() as conn:
                patched = await endpoints.patch(
                    conn,
                    id,
                    fields,
                    min_password_length=settings.min_password_length,
                    box=box,
                    expect=checked,
                )
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        except Stale as exc:
            raise _stale() from exc
        except SuffixTaken as exc:
            raise ApiError(409, "suffix_taken", f"suffix: already taken: {exc.suffix}") from exc
        if patched is None:
            raise ApiError(404, "not_found", "endpoint not found")
        if patched.credentials is not None:
            response.headers.update(NO_STORE)
        log.info(
            "api: endpoint patched id=%s fields=%s reissued=%s",
            id,
            ",".join(sorted(fields)),
            patched.credentials is not None,
        )
        return issued(patched.endpoint, patched.credentials)

    @router.post("/endpoints/{id}/clone", status_code=201, response_model=schemas.EndpointCreated)
    async def clone_endpoint(
        id: int, response: Response, body: schemas.CloneIn | None = None
    ) -> dict[str, Any]:
        body = body or schemas.CloneIn()
        if body.preset_id is not None:
            await check_preset(body.preset_id)
        async with pool.connection() as conn:
            source = await endpoints.get(conn, id)
        if source is not None and source.overrides:
            await check_overrides(body.preset_id or source.preset_id, source.overrides, written_by)
        try:
            async with pool.connection() as conn:
                cloned = await endpoints.clone(
                    conn,
                    id,
                    suffix=body.suffix,
                    preset_id=body.preset_id,
                    overrides_by=written_by,
                    expect=source,
                    min_password_length=settings.min_password_length,
                    box=box,
                )
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        except Stale as exc:
            raise _stale() from exc
        except SuffixTaken as exc:
            raise ApiError(409, "suffix_taken", f"suffix: already taken: {exc.suffix}") from exc
        if cloned is None:
            raise ApiError(404, "not_found", "endpoint not found")
        endpoint, creds = cloned
        response.headers.update(NO_STORE)
        log.info("api: endpoint cloned id=%s from=%s mode=%s", endpoint.id, id, endpoint.auth_mode)
        return issued(endpoint, creds)

    @router.put("/endpoints/{id}/filters", response_model=schemas.EndpointView)
    async def put_filters(id: int, body: schemas.Filters) -> dict[str, Any]:
        try:
            async with pool.connection() as conn:
                endpoint = await endpoints.set_filters(conn, id, body.model_dump())
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        if endpoint is None:
            raise ApiError(404, "not_found", "endpoint not found")
        log.info("api: endpoint filters replaced id=%s", id)
        return view(endpoint)

    @router.post("/endpoints/{id}/rotate", response_model=schemas.EndpointCreated)
    async def rotate_endpoint(
        id: int, response: Response, body: schemas.RotateIn | None = None
    ) -> dict[str, Any]:
        body = body or schemas.RotateIn()
        try:
            async with pool.connection() as conn:
                creds = await endpoints.rotate(
                    conn,
                    id,
                    username=body.username,
                    password=body.password,
                    min_password_length=settings.min_password_length,
                    box=box,
                )
                endpoint = await endpoints.get(conn, id) if creds else None
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        if creds is None or endpoint is None:
            raise ApiError(404, "not_found", "endpoint not found")
        response.headers.update(NO_STORE)
        log.info("api: endpoint credentials rotated id=%s", id)
        return issued(endpoint, creds)

    @router.delete("/endpoints/{id}", status_code=204)
    async def delete_endpoint(id: int) -> Response:
        async with pool.connection() as conn:
            deleted = await endpoints.delete(conn, id)
        if not deleted:
            raise ApiError(404, "not_found", "endpoint not found")
        log.info("api: endpoint deleted id=%s", id)
        return Response(status_code=204)

    @router.get("/events", response_model=list[schemas.EventView])
    async def list_events(
        status: str | None = None,
        endpoint_id: int | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        before_id: int | None = None,
    ) -> list[events.Event]:
        async with pool.connection() as conn:
            return await events.list_events(
                conn, status=status, endpoint_id=endpoint_id, limit=limit, before_id=before_id
            )

    @router.get("/events/{id}", response_model=schemas.EventDetail)
    async def get_event(id: int) -> events.Event:
        async with pool.connection() as conn:
            event = await events.get_event(conn, id)
        if event is None:
            raise ApiError(404, "not_found", "event not found")
        return event

    @router.post("/templates/preview", response_model=schemas.PreviewOut)
    async def preview_template(body: schemas.PreviewIn) -> dict[str, Any]:
        """Render a template and/or evaluate filters against an example; nothing is stored."""
        if body.template is None and body.filters is None:
            raise _invalid("template or filters: required")
        if body.type not in endpoints.TYPES:
            raise _invalid(f"type: must be one of {', '.join(endpoints.TYPES)}")
        try:
            event = normalize(body.type, _PREVIEW_HEADERS[body.type], body.example)
        except (TypeMismatch, Unsupported) as exc:
            raise _invalid(f"example: not a {body.type} payload ({exc})") from exc
        result = None
        if body.filters is not None:
            try:
                canonical = await asyncio.to_thread(
                    filters.validate, body.type, body.filters.model_dump()
                )
            except ValueError as exc:
                raise _invalid(str(exc)) from exc
            reason = await async_verdict(event, canonical, settings, "source=preview")
            result = {"passed": reason is None, "reason": reason}
        text = None
        if body.template is not None:
            payload = body.example if isinstance(body.example, dict) else None
            try:
                text = await prompt.preview_async(
                    body.template,
                    payload,
                    event,
                    timeout=settings.template_timeout_seconds,
                    memory_mb=settings.template_memory_mb,
                )
            except (ValueError, prompt.TemplateError) as exc:
                raise _invalid(f"template: {exc}") from exc
        return {"prompt": text, "filters": result}

    @router.get("/meta", response_model=schemas.Meta)
    async def meta() -> dict[str, Any]:
        return {
            "public_base_url": settings.public_base_url,
            "ingest_path_prefix": INGEST_PREFIX,
            "types": list(endpoints.TYPES),
            "filter_fields": {name: list(fields) for name, fields in filters.FIELDS.items()},
            "limits": {name: getattr(settings, name) for name in schemas.Limits.model_fields},
        }

    return router
