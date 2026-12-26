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
    assert datacenter <= 55
    assert datacenter < 70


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


def test_ip_type_classification_and_datacenter_cap(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    assert pf.classify_ip_type({"isp": "Comcast Cable", "hosting": False, "mobile": False}) == "residential"
    assert pf.classify_ip_type({"isp": "Example Fiber", "org": "City ISP", "hosting": False}) == "isp"
    assert pf.classify_ip_type({"mobile": True, "isp": "T-Mobile"}) == "mobile"
    assert pf.classify_ip_type({"hosting": True, "isp": "Comcast Cable"}) == "datacenter"
    assert pf.classify_ip_type({"isp": "DigitalOcean, LLC"}) == "datacenter"
    capped = pf.score(120, "elite", 0, -1, -1, 0, https_ok=1, isp="Amazon.com", ip_type="datacenter")
    assert capped <= 55
    assert pf.is_clean(capped, 1, ip_type="datacenter") is False
    pf.init_db()
    con = sqlite3.connect(pf.DB)
    con.execute(
        """INSERT INTO proxies (addr, scheme, host, port, score, status, https_ok, ip_type)
           VALUES (?,?,?,?,?,?,?,?)""",
        ("http://8.8.8.8:8080", "http", "8.8.8.8", 8080, 55, "dirty", 1, "datacenter"),
    )
    con.execute(
        """INSERT INTO proxies (addr, scheme, host, port, score, status, https_ok, ip_type)
           VALUES (?,?,?,?,?,?,?,?)""",
        ("http://9.9.9.9:8080", "http", "9.9.9.9", 8080, 88, "clean", 1, "residential"),
    )
    con.commit()
    con.close()
    rows = pf.get_clean(limit=10, min_score=70)
    assert [r["addr"] for r in rows] == ["http://9.9.9.9:8080"]
    assert pf.get_clean(limit=10, min_score=70, residential_only=True)[0]["ip_type"] == "residential"


def test_tls_verify_failure_is_rejected_immediately(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    seen = []

    def fake_get(url, **kwargs):
        seen.append(url)
        if str(url).startswith("https://"):
            raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED self signed certificate")
        if str(url).endswith("/headers"):
            return _Resp(200, {"headers": {}})
        return _Resp(200, {"origin": "1.2.3.4"})

    monkeypatch.setattr(pf.requests, "get", fake_get)
    assert pf.check_https({"http": "http://1.2.3.4:8080", "https": "http://1.2.3.4:8080"}) == 0
    https_calls = [u for u in seen if str(u).startswith("https://")]
    assert len(https_calls) == 1
    result = pf.validate("http://1.2.3.4:8080")
    assert result["https_ok"] == 0
    assert pf.is_clean(90, result["https_ok"]) is False


def test_update_flushes_alive_proxies_incrementally(monkeypatch, tmp_path):
    pf = _load_pf(monkeypatch, tmp_path)
    addrs = {f"http://1.1.1.{i}:8080" for i in range(1, 4)}
    monkeypatch.setattr(pf, "scrape", lambda: addrs)
    monkeypatch.setattr(pf, "FLUSH_EVERY", 1)
    monkeypatch.setattr(pf, "validate", lambda addr: {
        "addr": addr, "scheme": "http", "host": addr.split("://", 1)[1].split(":")[0],
        "port": 8080, "latency": 120, "anon": "elite", "leaks": 0, "exit_ip": "8.8.8.8", "https_ok": 1,
    })
    monkeypatch.setattr(pf, "check_dnsbl", lambda ip: 0)
    monkeypatch.setattr(pf, "check_abuseipdb", lambda ip: -1)
    monkeypatch.setattr(pf, "check_ipqs", lambda ip: -1)
    monkeypatch.setattr(pf, "geolookup", lambda ip: {
        "country": "US", "isp": "Comcast Cable", "org": "Comcast", "as": "AS7922", "mobile": False, "hosting": False,
    })
    flushes = []
    real_store = pf._store_alive

    def wrapped(con, row, now):
        ok = real_store(con, row, now)
        flushes.append(con.execute("SELECT COUNT(*) FROM proxies").fetchone()[0])
        return ok

    monkeypatch.setattr(pf, "_store_alive", wrapped)
    pf.update(max_workers=1)
    assert flushes == [1, 2, 3]
    rows = pf.get_clean(limit=10, min_score=70, residential_only=True)
    assert len(rows) == 3
    assert all(r["ip_type"] == "residential" for r in rows)
