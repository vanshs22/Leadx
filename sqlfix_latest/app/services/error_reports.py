"""Sends unexpected errors to Sentry or GlitchTip when ERROR_REPORT_DSN is set. Never sends personal data.

An error's text often quotes the lead or the request that caused it, so only its type and the code position leave the server.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger("lead_engine.error_reports")


def _clean(event: dict[str, Any], _hint: Any = None) -> dict[str, Any]:
    kept = {k: event[k] for k in ("event_id", "timestamp", "level", "platform", "release", "environment", "tags", "exception", "sdk") if k in event}
    for error in (kept.get("exception") or {}).get("values") or []:
        error["value"] = "[removed]"
        error.pop("mechanism", None)
        for frame in (error.get("stacktrace") or {}).get("frames") or []:
            frame.pop("vars", None)
    return kept


def start(process: str, *, transport: Any = None) -> bool:
    dsn = os.getenv("ERROR_REPORT_DSN", "").strip()
    if not dsn:
        return False
    import sentry_sdk
    # No integrations: they would attach requests, log lines and local variables. Only report() below sends anything.
    sentry_sdk.init(dsn=dsn, environment=os.getenv("ENVIRONMENT", "development"), release=os.getenv("LEADX_RELEASE") or None,
                    default_integrations=False, auto_enabling_integrations=False,
                    max_breadcrumbs=0, before_send=_clean, **({"transport": transport} if transport else {}))
    sentry_sdk.set_tag("process", process)
    return True


def report(exc: BaseException, *, request_id: Optional[str] = None, job_kind: Optional[str] = None) -> None:
    """Never raises: reporting an error must not cause another one."""
    try:
        import sentry_sdk
        if not sentry_sdk.is_initialized():
            return
        with sentry_sdk.new_scope() as scope:
            for name, value in (("request_id", request_id), ("job_kind", job_kind)):
                if value:
                    scope.set_tag(name, value)
            scope.capture_exception(exc)
    except Exception as failed:
        logger.warning("error report not sent: %s", type(failed).__name__)
