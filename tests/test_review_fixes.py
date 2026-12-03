"""Regression tests for the Dec 2026 review fixes: live sync survives a restart,
the owner is told about lost history and unposted files, the single-send
fallback skips ledgered files, and secrets are scrubbed from logs."""
from types import SimpleNamespace

import pytest
from test_album_fill import _run, _setup, _string_docs
from test_monitor_pipeline import FakeStream, _async_value
from test_screens_smoke import USER, _query, world  # noqa: F401  (fixture)
from test_transfer_pipeline import FakeWorker

import config as cfg
import mdb
import monitor
import transfer
import ui


# ── 1. live sync is remembered and turned back on after a restart ────────────
@pytest.mark.asyncio
async def test_live_sync_setting_is_saved_on_and_off(world):  # noqa: F811
    q = lambda d: mdb._cb_handler_inner(world.rec, _query(world.rec, d))
    await q("monitor_start")
    assert world.state["user"]["monitor_on"] is True
    cfg.active_monitors[USER] = True
    await q("monitor_stop")
    assert world.state["user"]["monitor_on"] is False


@pytest.mark.asyncio
async def test_restart_turns_live_sync_back_on(world, monkeypatch):  # noqa: F811
    user = dict(world.state["user"], monitor_on=True)
    monkeypatch.setattr(mdb, "get_all_configured_users", _async_value([user]))
    monkeypatch.setattr(mdb, "load_state", _async_value({"last_id": None, "offset": 0}))
    monkeypatch.setattr(mdb.asyncio, "sleep", _async_value(None))
    await mdb._boot_auto_resume()
    assert world.launched == ["monitor"]


@pytest.mark.asyncio
async def test_restart_with_cut_off_transfer_asks_first_and_mentions_live_sync(world, monkeypatch):  # noqa: F811
    user = dict(world.state["user"], monitor_on=True)
    monkeypatch.setattr(mdb, "get_all_configured_users", _async_value([user]))
    monkeypatch.setattr(mdb, "load_state", _async_value({"last_id": None, "offset": 3000}))
    monkeypatch.setattr(mdb.asyncio, "sleep", _async_value(None))
    await mdb._boot_auto_resume()
    assert world.launched == []                       # one job at a time: the user picks
    assert "Live sync was on" in world.rec.shown[-1][0]


@pytest.mark.asyncio
async def test_restart_leaves_live_sync_off_when_it_was_off(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mdb, "get_all_configured_users", _async_value([dict(world.state["user"])]))
    monkeypatch.setattr(mdb, "load_state", _async_value({"last_id": None, "offset": 0}))
    await mdb._boot_auto_resume()
    assert world.launched == []


# ── 2 + 3. the owner hears about lost history and unposted files ─────────────
class _Admin:
    def __init__(self):
        self.dms = []

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.dms.append(text)
        return SimpleNamespace(id=1)

    async def edit_message_text(self, *a, **k):
        return None


class _Col:
    def __init__(self, first_error=None, changes=()):
        self.calls, self.first_error, self.changes = 0, first_error, list(changes)

    def watch(self, *a, **k):
        self.calls += 1
        if self.calls == 1:                 # support check
            return FakeStream([])
        if self.calls == 2 and self.first_error:
            raise self.first_error
        return FakeStream(self.changes if self.calls <= 3 else [])


def _monitor_env(monkeypatch, user_id, sleeps_before_stop=2):
    cleared, ledger = [], set()
    left = {"n": sleeps_before_stop}

    async def sleep(*a):
        left["n"] -= 1
        if left["n"] <= 0:
            cfg.active_monitors.pop(user_id, None)

    async def mark(db, ids):
        ledger.update(ids)
        return True

    monkeypatch.setattr(monitor.target_resolve, "resolve_target_chat_id", _async_value(-1001))
    monkeypatch.setattr(monitor, "load_monitor_resume_token", _async_value({"_data": "old"}))
    monkeypatch.setattr(monitor, "filter_already_sent", _async_value(set()))
    monkeypatch.setattr(monitor, "mark_as_sent", mark)
    monkeypatch.setattr(monitor, "save_monitor_resume_token", _async_value(None))
    async def clear_token(db):
        cleared.append(1)

    monkeypatch.setattr(monitor, "clear_monitor_resume_token", clear_token)
    monkeypatch.setattr(monitor.asyncio, "sleep", sleep)
    return cleared, ledger


def _cfg(user_id):
    return {"_id": user_id, "target": "-1001", "col_name": "f", "db_name": "s"}


@pytest.mark.asyncio
async def test_lost_history_messages_the_owner(monkeypatch):
    uid = 9401
    cleared, _ = _monitor_env(monkeypatch, uid)
    admin = _Admin()
    col = _Col(first_error=RuntimeError("ChangeStreamHistoryLost: resume point gone"))
    db = type("DB", (), {"__getitem__": lambda self, k: col})()
    await monitor.run_monitor(SimpleNamespace(), admin, _cfg(uid), db, object())
    assert cleared
    assert any("Send missing files" in t and ui.small_caps("Live sync lost its place") in t for t in admin.dms)


@pytest.mark.asyncio
async def test_unposted_live_file_is_reported_and_not_ledgered(monkeypatch):
    uid = 9402
    _, ledger = _monitor_env(monkeypatch, uid, sleeps_before_stop=4)
    admin = _Admin()

    class BadWorker:
        async def send_cached_media(self, **k):
            raise RuntimeError("FILE_REFERENCE_EXPIRED")

        async def send_document(self, **k):
            raise RuntimeError("FILE_REFERENCE_EXPIRED")

    col = _Col(changes=[{"fullDocument": {"file_id": "BQADbad", "file_name": "Lost.mkv"}}])
    db = type("DB", (), {"__getitem__": lambda self, k: col})()
    await monitor.run_monitor(BadWorker(), admin, _cfg(uid), db, object())
    report = [t for t in admin.dms if ui.small_caps("Live sync could not post") in t]
    assert len(report) == 1 and "Lost.mkv" in report[0]
    assert "BQADbad" not in ledger


def test_not_posted_text_caps_the_list():
    text = monitor._not_posted_text([f"f{i}.mkv" for i in range(8)])
    assert "8 files" in text and "f4.mkv" in text and "f5.mkv" not in text and "3 more" in text


# ── 4. single-send fallback skips files the ledger already has ───────────────
@pytest.mark.asyncio
async def test_fallback_does_not_resend_ledgered_files(monkeypatch):
    docs = _string_docs(10)
    sent = set()
    _setup(monkeypatch, sent, [], user_id=9403)
    singles = []

    class AlbumFails(FakeWorker):
        async def send_media_group(self, chat_id, media):
            sent.add(docs[0]["_id"])           # e.g. recorded by another path meanwhile
            raise RuntimeError("MEDIA_GROUP_INVALID")

    async def send_single(worker, target_id, doc):
        singles.append(doc["_id"])

    monkeypatch.setattr(transfer, "_send_single", send_single)
    await _run(AlbumFails(), docs, 9403)
    assert docs[0]["_id"] not in singles
    assert sorted(singles) == sorted(d["_id"] for d in docs[1:])


# ── 6. secrets from the channel-check login never reach the logs ─────────────
def test_log_redaction_covers_login_secrets():
    raw = ("api_hash=0123456789abcdef0123456789abcdef phone +44 7700 900123 "
           "otp: 12345 phone_code=987654 chat=-1004482424351 oid=65a1b2c3d4e5f60718293a4b "
           "mongo={'code': 8000}")
    out = cfg._redact_secrets(raw)
    for secret in ("0123456789abcdef0123456789abcdef", "7700 900123", "12345", "987654"):
        assert secret not in out
    assert "-1004482424351" in out and "65a1b2c3d4e5f60718293a4b" in out
    assert "'code': 8000" in out          # MongoDB error codes stay readable
