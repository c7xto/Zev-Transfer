import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from pyrogram.errors import FloodWait

import config as cfg
import monitor
import transfer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _async_value(value):
    async def inner(*args, **kwargs):
        return value
    return inner


def test_config_imports_without_event_loop():
    env = dict(os.environ, BOT_TOKEN="dummy", TELEGRAM_API_ID="1",
               TELEGRAM_API_HASH="dummy",
               MONGO_URI="mongodb+srv://x:y@example.mongodb.net/")
    r = subprocess.run([sys.executable, "-c", "import config"], cwd=ROOT,
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ── transfer._send_single ────────────────────────────────────────────────────
class FloodyWorker:
    def __init__(self, floods):
        self.floods = floods
        self.calls = []

    async def send_cached_media(self, chat_id, file_id, caption):
        self.calls.append("cached")
        if self.floods > 0:
            self.floods -= 1
            raise FloodWait(value=5)

    async def send_video(self, **kw):
        self.calls.append("video")

    async def send_document(self, **kw):
        self.calls.append("document")


@pytest.mark.asyncio
async def test_send_single_survives_repeated_floodwait(monkeypatch):
    sleeps = []

    async def fake_sleep(n):
        sleeps.append(n)

    monkeypatch.setattr(transfer.asyncio, "sleep", fake_sleep)
    worker = FloodyWorker(floods=2)
    await transfer._send_single(worker, -1001, {"file_id": "BQADx"})
    assert worker.calls == ["cached", "cached", "cached"]
    assert len(sleeps) == 2


@pytest.mark.asyncio
async def test_send_single_reraises_exhausted_floodwait(monkeypatch):
    """Still limited after every retry: FloodWait must surface, never fall
    through to send_video/send_document while rate-limited."""
    async def fake_sleep(n):
        pass

    monkeypatch.setattr(transfer.asyncio, "sleep", fake_sleep)
    worker = FloodyWorker(floods=99)
    with pytest.raises(FloodWait):
        await transfer._send_single(worker, -1001, {"file_id": "BQADx"})
    assert worker.calls == ["cached"] * 4


# ── transfer.run_transfer (ledger + per-doc FloodWait) ───────────────────────
from test_transfer_pipeline import FakeAdmin, FakeSourceDB, FakeWorker  # noqa: E402


def _patch_transfer(monkeypatch, mark, sleep):
    monkeypatch.setattr(transfer.target_resolve, "resolve_target_chat_id", lambda *a, **k: _async_value(-1001)())
    monkeypatch.setattr(transfer, "load_state", _async_value({"last_id": None}))
    monkeypatch.setattr(transfer, "count_sent_ids", _async_value(0))
    monkeypatch.setattr(transfer, "filter_already_sent", _async_value(set()))
    monkeypatch.setattr(transfer, "clear_channel_index", _async_value(None))
    monkeypatch.setattr(transfer, "mark_as_sent", mark)
    monkeypatch.setattr(transfer, "save_state", _async_value(None))
    monkeypatch.setattr(transfer, "clear_state", _async_value(None))
    monkeypatch.setattr(transfer.asyncio, "sleep", sleep)


async def _xfer(worker, docs, user_id):
    cfg.active_transfers[user_id] = True
    await transfer.run_transfer(
        worker, FakeAdmin(),
        {"_id": user_id, "col_name": "f", "target": "-1001", "speed_delay": 0.5},
        FakeSourceDB(docs), object())


@pytest.mark.asyncio
async def test_transfer_stops_when_ledger_refuses_and_never_resends(monkeypatch):
    """Telegram accepted the album but the ledger keeps failing: keep retrying
    the write (no further posts) until the user stops, then end FAILED without
    clearing the cursor. Never fall back to individual sends (re-posts)."""
    user_id = 9201
    writes = []
    cleared = []

    async def mark(db, ids):
        writes.append(ids)
        if len(writes) >= 3:
            cfg.active_transfers.pop(user_id, None)  # user presses Stop mid-outage
        return False

    async def clear_state(db):
        cleared.append(True)

    _patch_transfer(monkeypatch, mark, _async_value(None))
    monkeypatch.setattr(transfer, "clear_state", clear_state)
    worker = FakeWorker()
    docs = [{"_id": f"BQAD{i:03d}", "file_name": f"{i}.mkv"} for i in range(5)]  # single, final chunk
    await _xfer(worker, docs, user_id)
    assert len(worker.groups) == 1          # posted once, never re-sent individually
    assert len(writes) == 3                 # kept retrying the ledger while active
    assert not cleared                      # not treated as "completed"


@pytest.mark.asyncio
async def test_single_fallback_stops_posting_once_ledger_fails(monkeypatch):
    """Per-document fallback: after a sent file could not be ledgered (user
    stopped during the outage) no further documents may be posted."""
    user_id = 9203
    singles = []

    async def mark(db, ids):
        cfg.active_transfers.pop(user_id, None)  # outage + user stop on first write
        return False

    class W(FakeWorker):
        async def send_media_group(self, chat_id, media):
            raise RuntimeError("MEDIA_INVALID")  # force the per-document fallback

        async def send_cached_media(self, chat_id, file_id, caption):
            singles.append(file_id)

    _patch_transfer(monkeypatch, mark, _async_value(None))
    docs = [{"_id": f"BQAD{i}"} for i in range(5)]
    await _xfer(W(), docs, user_id)
    assert singles == ["BQAD0"]


@pytest.mark.asyncio
async def test_transfer_waits_after_exhausted_floodwait_in_single_fallback(monkeypatch):
    events = []

    async def sleep(n):
        events.append(("sleep", n))

    async def mark(db, ids):
        return True

    class W(FakeWorker):
        async def send_media_group(self, chat_id, media):
            raise RuntimeError("MEDIA_INVALID")  # force the per-document fallback

        async def send_cached_media(self, chat_id, file_id, caption):
            events.append(("cached", file_id))
            raise FloodWait(value=7)

    _patch_transfer(monkeypatch, mark, sleep)
    await _xfer(W(), [{"_id": "BQADa"}, {"_id": "BQADb"}], 9202)
    first_b = events.index(("cached", "BQADb"))
    assert ("sleep", 12) in events[:first_b]  # fw.value + 5 honoured before doc b


# ── monitor.run_monitor ──────────────────────────────────────────────────────
class _Stream:
    def __init__(self, changes):
        self.changes = changes
        self.resume_token = {"_data": "cp"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    def __aiter__(self):
        return self._it()

    async def _it(self):
        for c in self.changes:
            yield c


class _Col:
    def __init__(self, change):
        self.change = change
        self.calls = 0

    def watch(self, *a, **k):
        self.calls += 1
        if self.calls > 3:
            # End the run so a missing fix FAILS the assertions instead of
            # spinning forever on empty streams (asyncio.sleep is faked).
            cfg.active_monitors.clear()
        return _Stream([self.change] if self.calls == 2 else [])


class _DB:
    def __init__(self, change):
        self.col = _Col(change)

    def __getitem__(self, name):
        return self.col


class _Admin:
    async def send_message(self, *a, **k):
        return SimpleNamespace()


async def _run(monkeypatch, worker, user_id, sleeps, mark_ok=None):
    ledger = []

    async def mark(db, ids):
        if mark_ok is not None and not mark_ok():
            return False
        ledger.extend(ids)
        return True

    async def fake_sleep(n):
        sleeps.append(n)

    real_sleep = monitor.asyncio.sleep
    monkeypatch.setattr(monitor.target_resolve, "resolve_target_chat_id", _async_value(-1001))
    monkeypatch.setattr(monitor, "load_monitor_resume_token", _async_value(None))
    monkeypatch.setattr(monitor, "filter_already_sent", _async_value(set()))
    monkeypatch.setattr(monitor, "mark_as_sent", mark)
    monkeypatch.setattr(monitor, "save_monitor_resume_token", _async_value(None))
    monkeypatch.setattr(monitor.asyncio, "sleep", fake_sleep)
    counters = {}
    orig = monitor.run_monitor
    await orig(worker, _Admin(),
               {"_id": user_id, "target": "-1001", "col_name": "f", "db_name": "s"},
               _DB({"fullDocument": {"_id": "m", "file_id": "BQADnew"}}), object())
    return ledger


@pytest.mark.asyncio
async def test_monitor_floodwait_does_not_fall_back_to_send_document(monkeypatch):
    user_id = 9101
    events = []
    sleeps = []

    class W:
        n = 0

        async def send_cached_media(self, chat_id, file_id, caption):
            W.n += 1
            events.append("cached")
            if W.n == 1:
                raise FloodWait(value=5)
            cfg.active_monitors.pop(user_id, None)

        async def send_document(self, **kw):
            events.append(("document", list(sleeps)))

    async def rec_sleep(n):
        sleeps.append(n)

    ledger = await _run(monkeypatch, W(), user_id, sleeps)
    assert not [e for e in events if isinstance(e, tuple)]
    assert 8 in sleeps  # fw.value + 3
    assert ledger == ["BQADnew"]


@pytest.mark.asyncio
async def test_monitor_retries_transient_send_failure(monkeypatch):
    user_id = 9102
    sleeps = []
    calls = []

    class W:
        async def send_cached_media(self, chat_id, file_id, caption):
            calls.append("cached")
            raise RuntimeError("boom")

        async def send_document(self, **kw):
            calls.append("document")
            if calls.count("document") == 1:
                raise RuntimeError("transient")
            cfg.active_monitors.pop(user_id, None)

    ledger = await _run(monkeypatch, W(), user_id, sleeps)
    assert ledger == ["BQADnew"]
    assert 2 in sleeps
    assert calls.count("document") == 2


@pytest.mark.asyncio
async def test_monitor_survives_repeated_floodwait(monkeypatch):
    """Two FloodWaits in a row: wait each time and deliver. The old single-shot
    retry swallowed the second one and dropped the file."""
    user_id = 9104
    sleeps = []
    sends = []

    class W:
        async def send_cached_media(self, chat_id, file_id, caption):
            sends.append(file_id)
            if len(sends) <= 2:
                raise FloodWait(value=30)
            cfg.active_monitors.pop(user_id, None)

    ledger = await _run(monkeypatch, W(), user_id, sleeps)
    assert ledger == ["BQADnew"]
    assert sleeps.count(33) == 2


@pytest.mark.asyncio
async def test_monitor_skips_after_persistent_floodwait(monkeypatch):
    """Still limited after 3 waits: skip the file (not ledgered) but sleep
    first, so the next event is not sent while rate-limited."""
    user_id = 9105
    sleeps = []

    class W:
        async def send_cached_media(self, chat_id, file_id, caption):
            raise FloodWait(value=30)

    ledger = await _run(monkeypatch, W(), user_id, sleeps)
    assert ledger == []
    assert sleeps.count(33) == 4   # 3 retry waits + the final honoured wait


@pytest.mark.asyncio
async def test_monitor_ledger_retry_does_not_resend(monkeypatch):
    """Telegram accepted the file but the ledger write failed once: retry the
    write only. Re-sending would post the same file to the channel twice."""
    user_id = 9103
    sleeps = []
    sends = []
    writes = []

    class W:
        async def send_cached_media(self, chat_id, file_id, caption):
            sends.append(file_id)

    def mark_ok():
        writes.append(1)
        if len(writes) == 1:
            return False
        cfg.active_monitors.pop(user_id, None)  # stop the watch loop
        return True

    ledger = await _run(monkeypatch, W(), user_id, sleeps, mark_ok=mark_ok)
    assert ledger == ["BQADnew"]
    assert sends == ["BQADnew"]  # sent exactly once
    assert len(writes) == 2
