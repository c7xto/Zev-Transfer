"""UX rebuild: buttons edit the message they are on (no pile-up), commands keep
one control message, and a transfer cut off by a restart carries on by itself."""
import asyncio
from types import SimpleNamespace

import pytest
from pyrogram import enums

import config as cfg
import mdb
import monitor
import transfer
import ui
from test_album_fill import _run, _setup, _string_docs
from test_monitor_pipeline import _async_value
from test_screens_smoke import USER, _query, world  # noqa: F401  (fixture)
from test_transfer_pipeline import FakeWorker


def _count_new_messages(world):  # noqa: F811
    sent = []
    real = world.rec.send_message

    async def send_message(chat_id, text, reply_markup=None, **kw):
        sent.append(text)
        return await real(chat_id, text, reply_markup=reply_markup, **kw)

    world.rec.send_message = send_message
    return sent


def _clear_cards():
    for d in (cfg.progress_msg_ids, cfg.monitor_msg_ids, cfg.prescan_msg_ids,
              cfg.active_monitors, cfg.active_transfers):
        d.pop(USER, None)


# ── 1. message pile-up ───────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    "explore_dbs", "explore_cols", "pick_db:A", "pick_col:file", "set_target",
    "set_api_hash", "start_transfer", "monitor_start", "prescan_channel",
    "setup_confirm_reset", f"xfer_resume:continue:{USER}", f"xfer_resume:fresh:{USER}",
    ui.CB_SHOW_LIVE,
])
async def test_buttons_edit_in_place_instead_of_posting(world, data):  # noqa: F811
    _clear_cards()
    sent = _count_new_messages(world)
    await mdb._cb_handler_inner(world.rec, _query(world.rec, data))
    assert sent == [], f"{data} posted a new message"
    assert world.rec.shown, f"{data} showed nothing"
    _clear_cards()


@pytest.mark.asyncio
async def test_started_jobs_use_the_tapped_message_as_their_card(world):  # noqa: F811
    _clear_cards()
    q = lambda d: mdb._cb_handler_inner(world.rec, _query(world.rec, d))  # noqa: E731
    await q("start_transfer")
    assert cfg.progress_msg_ids[USER] == 5
    cfg.active_transfers.pop(USER, None)
    await q("monitor_start")
    assert cfg.monitor_msg_ids[USER] == 5
    _clear_cards()


@pytest.mark.asyncio
async def test_leaving_a_live_card_detaches_it_and_show_progress_reattaches(world):  # noqa: F811
    _clear_cards()
    q = lambda d: mdb._cb_handler_inner(world.rec, _query(world.rec, d))  # noqa: E731
    cfg.active_monitors[USER] = True
    cfg.monitor_msg_ids[USER] = 5
    await q("go_home")                      # the card becomes the home screen
    assert cfg.monitor_msg_ids[USER] == cfg.CARD_DETACHED
    await q("monitor_stop")                 # acting on the job does not detach anything else
    cfg.active_monitors[USER] = True
    await q(ui.CB_SHOW_LIVE)
    assert cfg.monitor_msg_ids[USER] == 5
    _clear_cards()


class _Admin:
    def __init__(self):
        self.sent, self.edited = [], []

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.sent.append(text)
        return SimpleNamespace(id=99)

    async def edit_message_text(self, chat_id, msg_id, text, reply_markup=None, **kw):
        self.edited.append(msg_id)


@pytest.mark.asyncio
async def test_detached_monitor_card_stays_quiet_until_it_fails():
    uid = 9501
    admin = _Admin()
    cfg.monitor_msg_ids[uid] = cfg.CARD_DETACHED
    await monitor._edit_status(admin, uid, {"status": "x"}, "running")
    assert admin.sent == [] and admin.edited == []
    await monitor._edit_status(admin, uid, {"status": "x"}, "failed")
    assert len(admin.sent) == 1 and cfg.monitor_msg_ids[uid] == 99
    cfg.monitor_msg_ids.pop(uid, None)


@pytest.mark.asyncio
async def test_deleted_monitor_card_is_replaced():
    uid = 9502
    admin = _Admin()

    async def gone(*a, **k):
        raise RuntimeError("[400 MESSAGE_ID_INVALID]")

    admin.edit_message_text = gone
    cfg.monitor_msg_ids[uid] = 41
    await monitor._edit_status(admin, uid, {"status": "x"}, "running")
    assert len(admin.sent) == 1 and cfg.monitor_msg_ids[uid] == 99
    cfg.monitor_msg_ids.pop(uid, None)


@pytest.mark.asyncio
async def test_command_keeps_one_control_message(world, monkeypatch):  # noqa: F811
    world.state["user"]["panel_msg_id"] = 30
    deleted = []

    async def delete_messages(chat_id, ids):
        deleted.extend(ids)

    world.rec.delete_messages = delete_messages

    class Msg:
        id, text = 31, "/start"
        from_user = SimpleNamespace(id=USER, username="u")
        chat = SimpleNamespace(id=USER, type=enums.ChatType.PRIVATE)

        async def reply(self, text, **kw):
            raise AssertionError("a reply would quote the command that is deleted")

    async def send_message(chat_id, text, reply_markup=None, **kw):
        world.rec.shown.append((text, reply_markup))
        return SimpleNamespace(id=32)

    world.rec.send_message = send_message
    await mdb.msg_handler(world.rec, Msg())
    assert sorted(deleted) == [30, 31]                  # the typed command and the old panel
    assert world.state["user"]["panel_msg_id"] == 32


@pytest.mark.asyncio
async def test_command_never_deletes_a_live_card(world):  # noqa: F811
    world.state["user"]["panel_msg_id"] = 30
    cfg.progress_msg_ids[USER] = 30
    deleted = []

    async def delete_messages(chat_id, ids):
        deleted.extend(ids)

    world.rec.delete_messages = delete_messages
    reply = SimpleNamespace(id=32)
    msg = SimpleNamespace(id=31, from_user=SimpleNamespace(id=USER))
    await mdb._tidy_after_command(world.rec, msg, reply)
    assert deleted == [31]
    cfg.progress_msg_ids.pop(USER, None)


# ── 2. restarts ──────────────────────────────────────────────────────────────
def _markers(monkeypatch):
    calls = []

    async def marker(db, **fields):
        calls.append(fields)

    monkeypatch.setattr(transfer, "set_transfer_marker", marker)
    return calls


@pytest.mark.asyncio
async def test_finished_transfer_clears_the_running_marker(monkeypatch):
    docs = _string_docs(15)
    _setup(monkeypatch, set(), [], user_id=9601)
    calls = _markers(monkeypatch)
    await _run(FakeWorker(), docs, 9601)
    assert calls[0]["running"] is True
    assert calls[-1] == {"running": False, "paused": False, "card_msg_id": None, "auto_resumes": 0}


@pytest.mark.asyncio
async def test_shutdown_lets_the_album_finish_and_keeps_the_marker(monkeypatch):
    uid = 9602
    docs = _string_docs(30)
    saves, sent = [], set()
    _setup(monkeypatch, sent, saves, user_id=uid)
    calls = _markers(monkeypatch)
    cfg.progress_msg_ids[uid] = 70
    edits = []

    class Admin:
        async def send_message(self, *a, **k):
            return None

        async def edit_message_text(self, chat_id, msg_id, text, reply_markup=None, **k):
            edits.append(text)

    class Worker(FakeWorker):
        async def send_media_group(self, chat_id, media):
            await super().send_media_group(chat_id, media)
            cfg.shutting_down = True              # restart begins mid-album
            cfg.active_transfers.pop(uid, None)

    cfg.active_transfers[uid] = True
    await transfer.run_transfer(Worker(), Admin(), {"_id": uid, "col_name": "f", "target": "-1001",
                                                    "speed_delay": 3.5},
                                __import__("test_transfer_pipeline").FakeSourceDB(docs), object())
    assert len(sent) == 10                        # the album in flight was sent AND recorded
    assert not any(c.get("running") is False for c in calls)
    assert ui.small_caps("Paused for a bot restart") in edits[-1] or "restart" in edits[-1].lower()
    assert saves and saves[-1]["offset"] == 0     # resume point still covers the unsent 20
    cfg.progress_msg_ids.pop(uid, None)


@pytest.mark.asyncio
async def test_cancelled_transfer_saves_its_place_and_keeps_the_marker(monkeypatch):
    uid = 9603
    docs = _string_docs(30)
    saves = []
    _setup(monkeypatch, set(), saves, user_id=uid)
    calls = _markers(monkeypatch)
    started = asyncio.Event()

    class Worker(FakeWorker):
        async def send_media_group(self, chat_id, media):
            started.set()
            await asyncio.Event().wait()          # stuck in a send when the restart comes

    cfg.active_transfers[uid] = True
    task = asyncio.ensure_future(transfer.run_transfer(
        Worker(), FakeAdminQuiet(), {"_id": uid, "col_name": "f", "target": "-1001", "speed_delay": 3.5},
        __import__("test_transfer_pipeline").FakeSourceDB(docs), object()))
    await started.wait()
    n = len(saves)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(saves) > n                         # place saved on the way out
    assert not any(c.get("running") is False for c in calls)


class FakeAdminQuiet:
    async def send_message(self, *a, **k):
        return None

    async def edit_message_text(self, *a, **k):
        return None


@pytest.mark.asyncio
async def test_boot_resumes_a_cut_off_transfer_on_its_old_card(world, monkeypatch):  # noqa: F811
    _clear_cards()
    markers = []

    async def marker(db, **fields):
        markers.append(fields)

    edited = []

    async def edit_message_text(chat_id, msg_id, text, reply_markup=None, **k):
        edited.append(msg_id)

    world.rec.edit_message_text = edit_message_text
    user = dict(world.state["user"], monitor_on=True)
    monkeypatch.setattr(mdb, "set_transfer_marker", marker)
    monkeypatch.setattr(mdb, "get_all_configured_users", _async_value([user]))
    monkeypatch.setattr(mdb, "load_state", _async_value(
        {"running": True, "card_msg_id": 77, "auto_resumes": 0, "offset": 2000}))
    monkeypatch.setattr(mdb.asyncio, "sleep", _async_value(None))
    await mdb._boot_auto_resume()
    assert world.launched == ["transfer"]
    assert edited == [77] and cfg.progress_msg_ids[USER] == 77
    assert {"auto_resumes": 1} in markers
    assert not any("cut off" in t for t, _ in world.rec.shown)   # no question asked
    _clear_cards()


@pytest.mark.asyncio
async def test_boot_asks_after_repeated_cut_offs_without_progress(world, monkeypatch):  # noqa: F811
    _clear_cards()
    markers = []

    async def marker(db, **fields):
        markers.append(fields)

    monkeypatch.setattr(mdb, "set_transfer_marker", marker)
    monkeypatch.setattr(mdb, "get_all_configured_users", _async_value([dict(world.state["user"])]))
    monkeypatch.setattr(mdb, "load_state", _async_value(
        {"running": True, "card_msg_id": 77, "auto_resumes": 3, "offset": 2000}))
    monkeypatch.setattr(mdb.asyncio, "sleep", _async_value(None))
    await mdb._boot_auto_resume()
    assert world.launched == []
    assert {"running": False, "auto_resumes": 0} in markers
    assert ui.small_caps("A transfer was cut off") in world.rec.shown[-1][0]


@pytest.mark.asyncio
async def test_resumed_transfer_turns_live_sync_back_on_when_done(world, monkeypatch):  # noqa: F811
    for name in ("get_or_start_worker", "_get_user_db", "_get_state_db", "init_user_db",
                 "run_transfer"):
        monkeypatch.setattr(mdb, name, _async_value(object()))
    monkeypatch.setattr(mdb, "load_state", _async_value({"running": False, "last_id": None, "offset": 0}))
    await mdb._launch_transfer(dict(world.state["user"]), then_monitor=True)
    assert world.launched == ["monitor"]


@pytest.mark.asyncio
async def test_shutdown_signals_transfers_then_waits(monkeypatch):
    uid = 9604
    finished = []

    async def fake_transfer():
        while cfg.active_transfers.get(uid):
            await asyncio.sleep(0.01)
        finished.append(cfg.shutting_down)

    cfg.active_transfers[uid] = True
    task = asyncio.ensure_future(fake_transfer())
    cfg.active_tasks[f"transfer:{uid}"] = task
    monkeypatch.setattr(mdb, "stop_all_workers", _async_value(None))
    monkeypatch.setattr(mdb, "close_all_user_motor_clients", lambda: None)
    monkeypatch.setattr(mdb, "app", SimpleNamespace(is_connected=False))
    try:
        await mdb._shutdown()
    finally:
        cfg.active_tasks.pop(f"transfer:{uid}", None)
    assert finished == [True]                    # ended by the signal, not by cancel


# ── 3. what the user chose survives a restart (Fable review) ─────────────────
def _mdb_markers(monkeypatch):
    calls = []

    async def marker(db, **fields):
        calls.append(fields)

    monkeypatch.setattr(mdb, "set_transfer_marker", marker)
    return calls


def _boot_with(world, monkeypatch, state):  # noqa: F811
    monkeypatch.setattr(mdb, "get_all_configured_users", _async_value([dict(world.state["user"])]))
    monkeypatch.setattr(mdb, "load_state", _async_value(state))
    monkeypatch.setattr(mdb.asyncio, "sleep", _async_value(None))
    return mdb._boot_auto_resume()


@pytest.mark.asyncio
async def test_pause_resume_and_stop_are_saved(world, monkeypatch):  # noqa: F811
    _clear_cards()
    calls = _mdb_markers(monkeypatch)
    q = lambda d: mdb._cb_handler_inner(world.rec, _query(world.rec, d))  # noqa: E731
    cfg.active_transfers[USER] = True
    await q("ctrl_pause")
    await q("ctrl_resume")
    await q("ctrl_stop")
    assert calls == [{"paused": True}, {"paused": False}, {"running": False, "paused": False}]
    _clear_cards()
    cfg.paused_transfers.pop(USER, None)


@pytest.mark.asyncio
async def test_boot_asks_about_a_paused_transfer_instead_of_resuming(world, monkeypatch):  # noqa: F811
    _clear_cards()
    _mdb_markers(monkeypatch)
    await _boot_with(world, monkeypatch, {"running": True, "paused": True, "offset": 2000})
    assert world.launched == []
    assert ui.small_caps("A transfer is paused") in world.rec.shown[-1][0]


@pytest.mark.asyncio
async def test_boot_leaves_a_stopped_transfer_stopped(world, monkeypatch):  # noqa: F811
    _clear_cards()
    await _boot_with(world, monkeypatch, {"running": False, "offset": 2000})
    assert world.launched == [] and world.rec.shown == []


@pytest.mark.asyncio
async def test_boot_asks_after_cut_offs_even_with_no_saved_place(world, monkeypatch):  # noqa: F811
    _clear_cards()
    _mdb_markers(monkeypatch)
    await _boot_with(world, monkeypatch, {"running": True, "auto_resumes": 3, "last_id": None})
    assert world.launched == []
    assert ui.small_caps("A transfer was cut off") in world.rec.shown[-1][0]


@pytest.mark.asyncio
async def test_shutdown_keeps_the_paused_flag(monkeypatch):
    uid = 9605
    cfg.active_transfers[uid] = True
    cfg.paused_transfers[uid] = True
    monkeypatch.setattr(mdb, "stop_all_workers", _async_value(None))
    monkeypatch.setattr(mdb, "close_all_user_motor_clients", lambda: None)
    monkeypatch.setattr(mdb, "app", SimpleNamespace(is_connected=False))
    await mdb._shutdown()
    assert cfg.paused_transfers.pop(uid, None) is True and uid not in cfg.active_transfers


@pytest.mark.asyncio
async def test_transfer_that_finishes_during_shutdown_clears_the_marker(monkeypatch):
    uid = 9606
    docs = _string_docs(10)
    _setup(monkeypatch, set(), [], user_id=uid)
    calls = _markers(monkeypatch)

    class Worker(FakeWorker):
        async def send_media_group(self, chat_id, media):
            await super().send_media_group(chat_id, media)
            cfg.shutting_down = True              # restart begins during the last album
            cfg.active_transfers.pop(uid, None)

    cfg.active_transfers[uid] = True
    await transfer.run_transfer(Worker(), FakeAdminQuiet(),
                                {"_id": uid, "col_name": "f", "target": "-1001", "speed_delay": 3.5},
                                __import__("test_transfer_pipeline").FakeSourceDB(docs), object())
    assert calls[-1]["running"] is False          # done, so nothing to resume after the restart


@pytest.mark.asyncio
async def test_replacement_live_sync_card_is_saved(monkeypatch):
    uid = 9503
    admin = _Admin()
    saved = []

    async def gone(*a, **k):
        raise RuntimeError("[400 MESSAGE_ID_INVALID]")

    async def save(db, msg_id):
        saved.append((db, msg_id))

    admin.edit_message_text = gone
    monkeypatch.setattr(monitor, "set_monitor_card", save)
    cfg.monitor_msg_ids[uid] = 41
    await monitor._edit_status(admin, uid, {"status": "x"}, "running", state_db="db")
    assert saved == [("db", 99)]
    cfg.monitor_msg_ids.pop(uid, None)


@pytest.mark.asyncio
async def test_show_progress_removes_the_old_card_and_saves_the_new_one(world, monkeypatch):  # noqa: F811
    _clear_cards()
    calls = _mdb_markers(monkeypatch)
    deleted = []

    async def delete_messages(chat_id, ids):
        deleted.append(ids)

    world.rec.delete_messages = delete_messages
    cfg.active_transfers[USER] = True
    cfg.progress_msg_ids[USER] = 40
    await mdb._cb_handler_inner(world.rec, _query(world.rec, ui.CB_SHOW_LIVE))
    assert deleted == [40] and cfg.progress_msg_ids[USER] == 5
    assert {"card_msg_id": 5} in calls
    _clear_cards()


# ── 4. Fable re-review ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_live_sync_comes_back_after_restart_even_with_a_stopped_transfer(world, monkeypatch):  # noqa: F811
    _clear_cards()
    world.state["user"]["monitor_on"] = True
    await _boot_with(world, monkeypatch, {"running": False, "offset": 2000})
    assert world.launched == ["monitor"] and world.rec.shown == []
    _clear_cards()


@pytest.mark.asyncio
async def test_stale_card_resume_claims_nothing_and_stop_clears_the_marker(world, monkeypatch):  # noqa: F811
    _clear_cards()
    calls = _mdb_markers(monkeypatch)
    q = lambda d: mdb._cb_handler_inner(world.rec, _query(world.rec, d))  # noqa: E731
    await q("ctrl_resume")                         # nothing runs after the restart
    assert calls == []
    await q("ctrl_stop")
    assert calls == [{"running": False, "paused": False}]


@pytest.mark.asyncio
async def test_show_progress_tracks_the_new_message_when_the_edit_fails(world, monkeypatch):  # noqa: F811
    _clear_cards()
    _mdb_markers(monkeypatch)
    cfg.active_transfers[USER] = True

    async def show(client, chat_id, text, markup=None, edit=None, **kw):
        return SimpleNamespace(id=88)               # edit failed, a new message was posted

    monkeypatch.setattr(mdb, "_show", show)
    world.rec.delete_messages = _async_value(None)
    await mdb._cb_handler_inner(world.rec, _query(world.rec, ui.CB_SHOW_LIVE))
    assert cfg.progress_msg_ids[USER] == 88
    _clear_cards()
