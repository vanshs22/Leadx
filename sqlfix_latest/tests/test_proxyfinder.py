"""HTTPS validation, datacenter scoring, and SQLite migration for proxyfinder."""
import importlib.util
import sqlite3
from pathlib import Path

import requests


def _load_pf(monkeypatch, tmp_path):
    db = tmp_path / "proxies.db"
    monkeypatch.setenv("PF_DB", str(db))
    path = Path(__file__).resolve().parents[1] / "tools" / "proxyfinder.py"
    spec = importlib.util.spec_from_file_location("proxyfinder_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DB = str(db)
    return mod


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


def test_https_failure_cannot_be_clean(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    scored = pf.score(200, "elite", 0, -1, -1, 0, https_ok=0, isp="Comcast Cable")
    assert scored < pf.clean_threshold()
    assert pf.is_clean(scored, https_ok=0) is False
    assert pf.is_clean(pf.score(200, "elite", 0, -1, -1, 0, https_ok=1, isp="Comcast Cable"), 1) is True


def test_datacenter_isp_is_penalized_below_residential(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    residential = pf.score(200, "elite", 0, -1, -1, 0, https_ok=1, isp="Comcast Cable")
    datacenter = pf.score(200, "elite", 0, -1, -1, 0, https_ok=1, isp="DigitalOcean, LLC")
    assert pf.is_datacenter_isp("DigitalOcean, LLC") is True
    assert pf.is_datacenter_isp("Comcast Cable") is False
    assert datacenter < residential
    assert datacenter == residential - 25


def test_validate_requires_verified_https(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    seen = []

    def fake_get(url, **kwargs):
        seen.append((url, kwargs.get("verify"), bool(kwargs.get("proxies"))))
        if str(url).startswith("https://"):
            raise requests.exceptions.SSLError("tls handshake failed")
        if str(url).endswith("/headers"):
            return _Resp(200, {"headers": {}})
        return _Resp(200, {"origin": "1.2.3.4"})

    monkeypatch.setattr(pf.requests, "get", fake_get)
    result = pf.validate("http://1.2.3.4:8080")
    assert result is not None
    assert result["https_ok"] == 0
    assert any(url.startswith("https://") and verify is True for url, verify, _ in seen)


def test_validate_accepts_working_https_proxy(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)

    def fake_get(url, **kwargs):
        if str(url).startswith("https://"):
            assert kwargs.get("verify") is True
            return _Resp(200, {"origin": "1.2.3.4"})
        if str(url).endswith("/headers"):
            return _Resp(200, {"headers": {}})
        return _Resp(200, {"origin": "1.2.3.4"})

    monkeypatch.setattr(pf.requests, "get", fake_get)
    result = pf.validate("http://1.2.3.4:8080")
    assert result["https_ok"] == 1
    assert result["anon"] == "elite"


def test_old_sqlite_db_migrates_https_ok_column(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    con = sqlite3.connect(pf.DB)
    con.execute("""CREATE TABLE proxies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        addr TEXT UNIQUE,
        scheme TEXT,
        host TEXT,
        port INTEGER,
        latency_ms INTEGER,
        anon TEXT,
        leaks_ip INTEGER,
        country TEXT,
        isp TEXT,
        abuse_score INTEGER,
        ipqs_fraud INTEGER,
        dnsbl INTEGER,
        score INTEGER,
        status TEXT DEFAULT 'unknown',
        last_checked INTEGER
    )""")
    con.execute(
        "INSERT INTO proxies (addr, scheme, host, port, score, status) VALUES (?,?,?,?,?,?)",
        ("http://1.2.3.4:8080", "http", "1.2.3.4", 8080, 90, "clean"),
    )
    con.commit()
    con.close()
    pf.init_db()
    con = sqlite3.connect(pf.DB)
    cols = {row[1] for row in con.execute("PRAGMA table_info(proxies)")}
    rows = pf.get_clean(limit=10, min_score=70)
    con.close()
    assert "https_ok" in cols
    assert rows and rows[0]["addr"] == "http://1.2.3.4:8080"


def test_get_clean_excludes_https_failures(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    pf.init_db()
    con = sqlite3.connect(pf.DB)
    con.execute(
        """INSERT INTO proxies (addr, scheme, host, port, score, status, https_ok)
           VALUES (?,?,?,?,?,?,?)""",
        ("http://1.1.1.1:8080", "http", "1.1.1.1", 8080, 95, "clean", 1),
    )
    con.execute(
        """INSERT INTO proxies (addr, scheme, host, port, score, status, https_ok)
           VALUES (?,?,?,?,?,?,?)""",
        ("http://2.2.2.2:8080", "http", "2.2.2.2", 8080, 95, "dirty", 0),
    )
    con.commit()
    con.close()
    rows = pf.get_clean(limit=10, min_score=70)
    assert [r["addr"] for r in rows] == ["http://1.1.1.1:8080"]
