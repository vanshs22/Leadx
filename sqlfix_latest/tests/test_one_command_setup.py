from __future__ import annotations

import importlib.util
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


setup = _load("leadx_setup")
banner = _load("leadx_banner")


def test_missing_credentials_are_named_and_the_service_key_alias_counts():
    assert setup.missing_env({}) == ["SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY"]
    assert setup.missing_env({"SUPABASE_URL": "u", "SUPABASE_ANON_KEY": "a", "SUPABASE_SERVICE_KEY": "k"}) == []
    assert setup.missing_env({"SUPABASE_URL": " ", "SUPABASE_ANON_KEY": "a", "SUPABASE_SERVICE_ROLE_KEY": "k"}) == ["SUPABASE_URL"]


def test_secrets_are_generated_once_kept_private_and_never_overwrite_given_values(tmp_path):
    path = tmp_path / "secrets.env"
    added = setup.ensure_secrets(path, {"UNSUBSCRIBE_SECRET": "mine-already-set-xxxxxxxxxxxxxxxxxxxxxxxx"})
    assert "UNSUBSCRIBE_SECRET" not in added and set(added) == set(setup.GENERATED) - {"UNSUBSCRIBE_SECRET"}
    first = path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert setup.ensure_secrets(path, {"UNSUBSCRIBE_SECRET": "mine-already-set-xxxxxxxxxxxxxxxxxxxxxxxx"}) == [] and path.read_text() == first  # restart keeps them
    values = [line.split("=", 1)[1] for line in first.splitlines()]
    assert all(len(v) >= 32 and all(c.isalnum() or c in "-_" for c in v) for v in values)  # long enough, and safe to `source`


def test_main_stops_with_a_message_when_credentials_are_missing(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "STATE", tmp_path)
    assert setup.main({}) == 1
    assert "SUPABASE_URL" in capsys.readouterr().err and not (tmp_path / "secrets.env").exists()


def test_main_reports_a_missing_schema_and_a_rejected_key(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "STATE", tmp_path)
    env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": "a", "SUPABASE_SERVICE_ROLE_KEY": "k"}
    monkeypatch.setattr(setup, "probe", lambda base, key, table, column="*": 404)
    assert setup.main(env) == 1 and "SUPABASE_FULL_MIGRATION.sql" in capsys.readouterr().err
    monkeypatch.setattr(setup, "probe", lambda base, key, table, column="*": 401)
    assert setup.main(env) == 1 and "service_role" in capsys.readouterr().err
    assert not (tmp_path / "secrets.env").exists()  # nothing is generated for a stack that will not start


def test_main_succeeds_and_warns_about_an_unapplied_pending_migration(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "STATE", tmp_path)
    env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": "a", "SUPABASE_SERVICE_ROLE_KEY": "k"}
    monkeypatch.setattr(setup, "probe", lambda base, key, table, column="*": 400 if table == "fetch_outcomes" else 200)
    assert setup.main(env) == 0
    out = capsys.readouterr().out
    assert "fetch_outcomes" in out and "setup ok" in out and "SERPER_API_KEY is empty" in out and (tmp_path / "secrets.env").exists()


def test_banner_shows_link_and_logins_or_says_the_tunnel_is_missing():
    assert "https://abc.trycloudflare.com" in banner.render("abc.trycloudflare.com", "Client x\nPassword y")
    text = banner.render(None, "")
    assert "not available" in text and "http://localhost:3000" in text and "LEADX_SEED_DEMO=0" in text


def test_tunnel_hostname_retries_then_gives_up():
    answers = iter([RuntimeError("down"), {"hostname": ""}, {"hostname": "h.trycloudflare.com"}])

    class R:
        def __init__(self, v): self.v = v
        def json(self): return self.v

    def fetch(url, timeout):
        v = next(answers)
        if isinstance(v, Exception):
            raise v
        return R(v)

    assert banner.tunnel_hostname(5, fetch=fetch, sleep=lambda s: None) == "h.trycloudflare.com"
    assert banner.tunnel_hostname(0.01, fetch=lambda u, timeout: R({}), sleep=lambda s: None) is None


def test_secrets_file_exists_even_when_every_secret_is_supplied(tmp_path):
    path = tmp_path / "secrets.env"
    assert setup.ensure_secrets(path, {k: "x" * 40 for k in setup.GENERATED}) == []
    assert path.exists() and path.read_text() == ""
