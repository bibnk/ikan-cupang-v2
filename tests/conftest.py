"""
Shared pytest configuration for centralize-imap-success-master spec tests.

Ensures the project root is on sys.path so `import imap_engine` works.
"""
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Driving _worker with default settings calls record_live_to_already(), which
# writes to the real master list on disk -- so every test run appended its own
# fixtures (a@ok.test, alice@example.com) to the production file, and the next
# union sync carried them back into the cluster. Make that write a no-op for the
# whole session.
os.environ.setdefault("IMAP_NO_MASTER_WRITE", "1")

import pytest


@pytest.fixture(autouse=True)
def isolated_databases(tmp_path, monkeypatch):
    """Keep every test away from production config/already data and sync writes."""
    import imap_config
    import imap_engine
    import vps_monitoring
    for name in ("IMAP_CONFIG_PATH", "IMAP_SUCCESS_PATH", "IMAP_UNUSABLE_PATH",
                 "_local_cfg_path", "_local_unusable_path"):
        monkeypatch.setattr(imap_config, name, str(tmp_path / name))
    master = str(tmp_path / "imap_success.json")
    monkeypatch.setattr(imap_engine, "MASTER_IMAP_SUCCESS_PATH", master)
    monkeypatch.setattr(imap_engine, "MASTER_IMAP_SUCCESS_LOCK_PATH", master + ".lock")
    monkeypatch.setattr(imap_engine, "record_config_to_master", lambda *a: None)
    monkeypatch.setattr(imap_engine, "load_already_accounts", lambda: set())
    monkeypatch.setattr(vps_monitoring, "run_sync_all", lambda: None)
