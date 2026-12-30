"""Every route that takes a tenant id in its path must carry an auth dependency."""
from fastapi.routing import APIRoute

from app.app_service import app

GUARDS = {"require_tenant", "require_admin", "require_writer", "require_control_plane", "require_platform_admin"}
# Senders that cannot log in; each route checks a signature over the body instead (tests/test_bookings.py).
SIGNED = {"POST /crm/webhooks/cal/{tenant_id}"}


def _dep_names(dependant, acc):
    for sub in dependant.dependencies:
        acc.add(getattr(sub.call, "__name__", ""))
        _dep_names(sub, acc)
    return acc


def test_every_tenant_path_route_is_guarded():
    open_routes = [
        f"{sorted(r.methods)[0]} {r.path}"
        for r in app.routes
        if isinstance(r, APIRoute)
        and ("{tenant_id}" in r.path or "{tenant}" in r.path)
        and not (_dep_names(r.dependant, set()) & GUARDS)
    ]
    assert not set(open_routes) - SIGNED, open_routes
