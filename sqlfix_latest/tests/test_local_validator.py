"""The stack's stand-in checker decides what the quality numbers look like, so it must not invent dead addresses."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("validator", Path(__file__).parent.parent / "scripts/local_stack/test_email_validator.py")
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


def test_a_failed_mail_lookup_is_unknown_not_invalid(monkeypatch):
    class NoAnswer(Exception):
        pass

    class NXDOMAIN(Exception):
        pass

    def raising(kind):
        return type("R", (), {"resolve": staticmethod(lambda *a, **k: (_ for _ in ()).throw(kind()))})

    monkeypatch.setattr(validator, "R", raising(NoAnswer))
    assert validator.verdict("info@real-business.com")["status"] == "unknown"
    monkeypatch.setattr(validator, "R", raising(NXDOMAIN))
    assert validator.verdict("info@gone.com")["status"] == "invalid"
