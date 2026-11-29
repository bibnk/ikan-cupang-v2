"""Offline regressions: configured domains outrank automatic blacklist."""
import asyncio
import imaplib
from queue import Queue
from unittest.mock import AsyncMock

import pytest
import imap_config as config
import fast_checker as fast
import imap_engine as legacy
import get_email_engine as getmail


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    cfg = {"configured.test": {"server": "imap.configured.test", "port": 993}}
    monkeypatch.setattr(config, "DEFAULT_IMAP_CONFIG", cfg)
    monkeypatch.setattr(legacy, "DEFAULT_IMAP_CONFIG", cfg)
    monkeypatch.setattr(config, "DEFAULT_IMAP_UNUSABLE", {"configured.test", "blocked.test"})
    for name in ("IMAP_CONFIG_PATH", "IMAP_SUCCESS_PATH", "IMAP_UNUSABLE_PATH", "_local_cfg_path", "_local_unusable_path"):
        monkeypatch.setattr(config, name, str(tmp_path / name))
    monkeypatch.setattr(legacy, "_load_skip_domains", lambda: [])
    monkeypatch.setattr(legacy, "_load_subject_exclusion_list", lambda: [])
    monkeypatch.setattr(legacy.ImapChecker, "_load_imap_success_config", lambda self: {})
    monkeypatch.setattr(legacy.ImapChecker, "_update_imap_config", lambda *a: None)
    monkeypatch.setattr(legacy, "record_config_to_master", lambda *a: None)
    monkeypatch.setattr(legacy, "load_already_accounts", lambda: set())
    monkeypatch.setattr(getmail, "load_imap_success_config", lambda: {})
    return cfg


def test_config_overrides_automatic_blacklist(isolated):
    assert config.lookup_imap_config("configured.test") == isolated["configured.test"]
    assert config.lookup_imap_config("sub.configured.test") == isolated["configured.test"]
    assert not config.is_unusable_domain("configured.test")
    assert config.is_unusable_domain("blocked.test")
    assert config.lookup_imap_config("unknown.test") is None


class Reader:
    def __init__(self, lines):
        self.lines = iter(lines)

    async def readline(self):
        value = next(self.lines, b"")
        if isinstance(value, Exception):
            raise value
        return value


class Writer:
    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


@pytest.mark.parametrize("protocol,stage", [(p, s) for p in ("imap", "pop3") for s in ("connect", "banner", "login", "search", "invalid")])
def test_fast_timeout_limit_not_die(tmp_path, monkeypatch, isolated, protocol, stage):
    cfg = dict(isolated["configured.test"], protocol=protocol, port=995 if protocol == "pop3" else 993)
    events = []
    engine = fast.FastImapEngine([{"email": "a@configured.test", "password": "fixture"}],
        {"configured.test": cfg}, str(tmp_path), unusable_domains={"configured.test"},
        target_senders=["sender.test"], subject_exclusion_patterns=[], on_progress=events.append)
    async def connect(*args):
        if stage == "connect":
            raise TimeoutError()
        greeting = b"+OK ready\r\n" if protocol == "pop3" else b"* OK IMAP ready\r\n"
        ok = [b"+OK\r\n", b"+OK\r\n"] if protocol == "pop3" else [b"A1 OK login\r\n"]
        bad = [b"+OK\r\n", b"-ERR invalid password\r\n"] if protocol == "pop3" else [b"A1 NO invalid password\r\n"]
        lines = [TimeoutError()] if stage == "banner" else [greeting] + (bad if stage == "invalid" else [TimeoutError()] if stage == "login" else ok + [TimeoutError()])
        return Reader(lines), Writer()
    monkeypatch.setattr(engine, "_connect_imap", connect)
    # Skip retry delays without changing run()'s event-loop scheduling.
    real_sleep = asyncio.sleep
    async def sleep(delay):
        await real_sleep(0)
    monkeypatch.setattr(fast.asyncio, "sleep", sleep)
    asyncio.run(engine.run(silent=True))
    category = "die" if stage == "invalid" else "limit"
    assert events == [category]
    assert engine.checked == 1
    assert getattr(engine, category + "_count") == 1
    assert (tmp_path / (category + ".txt")).read_text().strip() == "a@configured.test:fixture"
    assert not (tmp_path / "domain_skipped.txt").read_text().strip()


@pytest.mark.parametrize("kind,expected", [("explicit", "skip"), ("blocked", "skip"), ("unknown", "unreg")])
def test_fast_existing_gates(tmp_path, monkeypatch, isolated, kind, expected):
    domain = {"explicit": "configured.test", "blocked": "blocked.test", "unknown": "unknown.test"}[kind]
    events = []
    engine = fast.FastImapEngine([{"email": "a@" + domain, "password": "fixture"}], isolated, str(tmp_path),
        skip_domains=["configured"] if kind == "explicit" else [], unusable_domains={"blocked.test", "configured.test"},
        subject_exclusion_patterns=[], on_progress=events.append)
    monkeypatch.setattr(engine, "_probe_domain_imap", AsyncMock(return_value=None))
    monkeypatch.setattr(engine, "_connect_imap", AsyncMock(side_effect=AssertionError("Network forbidden")))
    asyncio.run(engine.run(silent=True))
    assert events == [expected]


@pytest.mark.parametrize("failure,category", [(TimeoutError(), "limit"), (imaplib.IMAP4.error("invalid password"), "die")])
def test_legacy_worker(tmp_path, monkeypatch, failure, category):
    checker = legacy.ImapChecker("fixture", str(tmp_path), [{"email": "a@configured.test", "password": "fixture"}], use_already=False)
    monkeypatch.setattr(legacy, "imap_via_proxy", lambda *a, **kw: (_ for _ in ()).throw(failure))
    monkeypatch.setattr(checker, "_try_imap_variants", lambda *a, **kw: None)
    q = Queue()
    q.put(checker.accounts[0])
    checker._worker(q)
    assert checker.get_progress()[category] == 1
    assert checker.get_progress()["checked"] == 1
    assert (tmp_path / (category + ".txt")).read_text().strip() == "a@configured.test:fixture"


def test_getmail_configured_timeout_not_rediscovered(monkeypatch):
    def timeout(*a, **kw):
        raise TimeoutError()
    monkeypatch.setattr(getmail.imaplib, "IMAP4_SSL", timeout)
    monkeypatch.setattr(getmail, "try_imap_variants", lambda *a: pytest.fail("Configured timeout must not rediscover"))
    mail, error = getmail.connect_imap("a@configured.test", "fixture")
    assert mail is None
    assert "limit" in error.lower()


def test_limit_status_history_download(tmp_path, monkeypatch):
    import json
    import app as web
    monkeypatch.setattr(web, "JOBS_DIR", str(tmp_path))
    monkeypatch.setattr(web, "jobs", {})
    job = tmp_path / "offline"
    job.mkdir()
    (job / "limit.txt").write_text("a@configured.test:fixture\n")
    client = web.app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
        session["is_admin"] = True
    response = client.get("/api/status/offline")
    progress = json.loads(response.get_data(as_text=True).removeprefix("data: ").strip())
    assert progress["limit"] == progress["checked"] == progress["total"] == 1
    assert client.get("/api/jobs").get_json()[0]["limit"] == 1
    response = client.get("/api/download/offline/limit")
    assert response.status_code == 200
    assert response.get_data(as_text=True).strip() == "a@configured.test:fixture"


def test_resolve_existing_config_avoids_dns_blacklist(tmp_path, monkeypatch):
    import app as web
    monkeypatch.setattr(web, "JOBS_DIR", str(tmp_path))
    monkeypatch.setattr(web, "jobs", {})
    monkeypatch.setattr(web, "cleanup_expired_jobs", lambda: None)
    monkeypatch.setattr(legacy.ImapChecker, "run", lambda self: None)
    monkeypatch.setattr(config, "query_mx", lambda *a: pytest.fail("Configured domain must not query DNS"))
    monkeypatch.setattr(config, "save_master_imap_configs", lambda *a: None)
    monkeypatch.setattr(config, "save_master_unusable_domains", lambda *a: pytest.fail("Configured domain must not blacklist"))
    job = tmp_path / "parent"
    job.mkdir()
    (job / "unreg_accounts.txt").write_text("a@configured.test:fixture\n")
    client = web.app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = session["is_admin"] = True
    response = client.post("/api/resolve-unreg/parent")
    assert response.status_code == 200
    assert response.get_json()["success"] is True


def test_frontend_limit_counter_export():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "templates/index.html").read_text(encoding="utf-8")
    js = (root / "static/app.js").read_text(encoding="utf-8")
    history = (root / "static/history.js").read_text(encoding="utf-8")
    assert 'id="stat-limit"' in html
    assert 'data-type="limit"' in html
    assert 'statLimit.textContent' in js
    assert js.count('enableDownloadLink("limit"') == 2
    assert '/limit"' in history


def test_imap_logout_timeout_not_second_outcome(tmp_path, monkeypatch, isolated):
    events = []
    engine = fast.FastImapEngine([{"email": "a@configured.test", "password": "fixture"}], isolated, str(tmp_path), subject_exclusion_patterns=[], on_progress=events.append)
    class LogoutWriter(Writer):
        def write(self, data):
            if b"LOGOUT" in data:
                raise TimeoutError()
    monkeypatch.setattr(engine, "_connect_imap", AsyncMock(return_value=(Reader([b"* OK IMAP\r\n", b"A1 NO invalid password\r\n"]), LogoutWriter())))
    asyncio.run(engine.run(silent=True))
    assert events == ["die"]
    assert engine.checked == 1


def test_checker_run_reports_limit(tmp_path, monkeypatch):
    import time
    import vps_monitoring
    monkeypatch.setattr(vps_monitoring, "run_sync_all", lambda: None)
    monkeypatch.setattr(fast.FastImapEngine, "_connect_imap", AsyncMock(side_effect=TimeoutError()))
    checker = legacy.ImapChecker("fixture", str(tmp_path), [{"email": "a@configured.test", "password": "fixture"}], record_already=False)
    checker.run()
    deadline = time.monotonic() + 10
    while checker.status == "running" and time.monotonic() < deadline:
        time.sleep(.02)
    assert checker.status == "done"
    assert checker.get_progress()["limit"] == checker.checked == 1
    assert (tmp_path / "limit.txt").read_text().strip() == "a@configured.test:fixture"


def test_loop_delete_timeout_is_limit(monkeypatch):
    import loop_delete_engine as loop
    job = loop.LoopDeleteJob("fixture", "a@configured.test", "fixture")
    monkeypatch.setattr(loop.imaplib, "IMAP4_SSL", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    assert job._run_one_cycle() == 0
    assert "limit" in job.error.lower()


def test_getmail_config_beats_builtin_skip(monkeypatch, isolated):
    isolated["interia.pl"] = isolated["configured.test"]
    class Connection:
        def login(self, *args):
            pass
    connection = Connection()
    monkeypatch.setattr(getmail.imaplib, "IMAP4_SSL", lambda *a, **kw: connection)
    assert getmail.connect_imap("a@interia.pl", "fixture") == (connection, None)


def test_fast_domain_wait_timeout_limit(tmp_path, monkeypatch, isolated):
    events = []
    engine = fast.FastImapEngine([{"email": "a@configured.test", "password": "fixture"}], isolated, str(tmp_path), subject_exclusion_patterns=[], on_progress=events.append)
    limiter = type("Limiter", (), {"acquire": AsyncMock(side_effect=TimeoutError())})()
    monkeypatch.setattr(engine, "_get_domain_limiter", lambda domain: limiter)
    asyncio.run(engine.run(silent=True))
    assert events == ["limit"]
    assert engine.checked == 1
