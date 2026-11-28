"""The committed OpenAPI document matches the app (design D14)."""

from __future__ import annotations

from pathlib import Path

from agents_webhook.api import openapi

ROOT = Path(__file__).resolve().parent.parent


def test_openapi_json_drift() -> None:
    committed = (ROOT / "openapi.json").read_text(encoding="utf-8")
    assert committed == openapi.export(), (
        "run: uv run python -m agents_webhook.api.openapi > openapi.json"
    )
    assert committed.endswith("\n")
