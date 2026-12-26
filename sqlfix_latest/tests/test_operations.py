"""Settings reach the production containers, error reports carry no personal data, and a bad deploy goes back by itself."""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# Never for the live server: local login, logged-in scraping, private network access, second names of the Supabase key, and settings of other programs.
NOT_LIVE = re.compile(r"^(LOCAL_|LINKEDIN_|INSTAGRAM_)|^(ALLOW_PRIVATE_OUTBOUND|JWT_SECRET|SUPABASE_KEY|SUPABASE_SERVICE_KEY|LEADX_ALLOW_LOGGED_IN_SCRAPING"
                      r"|LEADX_ENABLE_LINKEDIN_COOKIE_SCRAPER|LEADX_RUNTIME_LI_AT|ENABLE_LINKEDIN|SEARXNG_SECRET|WORKER_HEALTH_FILE|STAGING_TENANT_ID|STRIPE_API_BASE|LEADX_DUCKDB_HOME"
                      r"|PF_DB|ABUSEIPDB_KEY|IPQS_KEY)$")


def test_every_example_setting_reaches_the_production_containers():
    names = set(re.findall(r"^#? ?([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(), re.M))
    services = yaml.safe_load((ROOT / "docker-compose.production.yml").read_text())["services"]
    api, worker = services["api"]["environment"], services["worker"]["environment"]
    portal = {n for n in names if n.startswith("NEXT_PUBLIC_")}
    wanted = {n for n in names - portal if not NOT_LIVE.search(n)}
    everywhere = set(api) | set(worker)
    assert not wanted - everywhere, "add these to x-optional-settings"
    assert {n for n in everywhere if NOT_LIVE.search(n)} <= {"LOCAL_AUTHENTICATION_FLAG", "LOCAL_VALIDATION_MODE"}
    assert portal <= set(services["portal"]["build"]["args"])
    dockerfile = (ROOT / "lead-crm-portal/Dockerfile").read_text()
    assert all(f"ARG {n}=" in dockerfile and f"{n}=${{{n}}}" in dockerfile for n in portal)
    assert api["ENVIRONMENT"] == worker["ENVIRONMENT"] == "production" and api["TRUST_PROXY_HEADERS"] == "1"


def test_error_reports_send_the_type_and_place_but_never_the_text(monkeypatch):
    import sentry_sdk
    from sentry_sdk.transport import Transport

    from app.services import error_reports
    sent = []

    class Capture(Transport):
        def capture_envelope(self, envelope):
            sent.append(envelope.serialize().decode())

    monkeypatch.delenv("ERROR_REPORT_DSN", raising=False)
    assert error_reports.start("api") is False
    error_reports.report(ValueError("nothing is set up"))
    monkeypatch.setenv("ERROR_REPORT_DSN", "https://key@errors.example.test/1")
    try:
        assert error_reports.start("worker", transport=Capture)
        try:
            owner_email = "@".join(["jane", "private-dental.example"])
            raise ValueError(f"cannot save {owner_email}")
        except ValueError as exc:
            error_reports.report(exc, request_id="r-1", job_kind="bulk.fill")
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_global_scope().set_client(None)
    assert len(sent) == 1
    assert "ValueError" in sent[0] and "test_operations" in sent[0] and "bulk.fill" in sent[0]
    assert "jane@private" not in sent[0] and "server_name" not in sent[0]


@pytest.fixture
def server(tmp_path):
    """A small repository with two versions and a stand-in for docker: the version named in `bad` never gets healthy."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}
    repo, tools = tmp_path / "repo", tmp_path / "bin"
    (repo / "deploy").mkdir(parents=True)
    tools.mkdir()
    (repo / "deploy/deploy.sh").write_text((ROOT / "deploy/deploy.sh").read_text())
    docker = tools / "docker"
    docker.write_text(f'#!/bin/sh\necho "$LEADX_RELEASE $*" >> "{tmp_path}/calls"\n'
                      f'case "$*" in *" up "*) [ "$LEADX_RELEASE" != "$(cat "{tmp_path}/bad" 2>/dev/null)" ];; esac\n')
    docker.chmod(0o755)
    settings = tmp_path / "production.env"
    settings.write_text("")
    env |= {"PATH": f"{tools}:{env['PATH']}", "LEADX_ENV_FILE": str(settings)}

    def run(*args):
        return subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True)
    assert run("git", "init", "-q").returncode == 0
    assert Path(run("git", "rev-parse", "--show-toplevel").stdout.strip()).resolve() == repo.resolve()
    commits = []
    for n in "12":
        (repo / "version").write_text(n)
        run("git", "add", ".")
        assert run("git", "commit", "-qm", n).returncode == 0
        commits.append(run("git", "rev-parse", "HEAD").stdout.strip())
    run("git", "checkout", "-q", commits[0])
    return repo, tmp_path, commits, run


def test_a_healthy_version_goes_live(server):
    repo, tmp, (old, new), run = server
    result = run("bash", "deploy/deploy.sh", new)
    assert result.returncode == 0 and f"LIVE {new}" in result.stdout, result
    assert "--scale worker=2" in (tmp / "calls").read_text() and run("git", "rev-parse", "HEAD").stdout.strip() == new


def test_an_unhealthy_version_is_rolled_back(server):
    repo, tmp, (old, new), run = server
    (tmp / "bad").write_text(run("git", "rev-parse", "--short", new).stdout)
    result = run("bash", "deploy/deploy.sh", new)
    assert result.returncode == 1 and f"ROLLED BACK to {old}" in result.stdout, result
    assert run("git", "rev-parse", "HEAD").stdout.strip() == old


def test_nothing_happens_with_local_changes_or_an_unknown_version(server):
    repo, tmp, (old, new), run = server
    assert run("bash", "deploy/deploy.sh", "no-such-version").returncode == 1
    (repo / "version").write_text("edited")
    assert run("bash", "deploy/deploy.sh", new).returncode == 1
    assert not (tmp / "calls").exists() and (repo / "version").read_text() == "edited"
