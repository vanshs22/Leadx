"""The operator API must never be open unless dev bypass is explicit AND the environment is a dev name."""
import pytest

from app.middleware import service_auth


@pytest.mark.parametrize(
    "env,bypass,expected_open",
    [
        ("development", "1", True),
        ("local", "true", True),
        ("development", "", False),   # dev name alone is not enough
        ("development", "0", False),
        ("uat", "1", False),           # unknown environment names fail closed
        ("live", "1", False),
        ("", "1", False),              # unset ENVIRONMENT fails closed
        ("production", "1", False),
        ("staging", "1", False),
    ],
)
def test_open_mode_requires_flag_and_dev_environment(monkeypatch, env, bypass, expected_open):
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("LEAD_ENGINE_DEV_AUTH_BYPASS", bypass)
    assert service_auth._open_mode() is expected_open
