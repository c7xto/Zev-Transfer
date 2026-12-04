"""Offline tap-through: every button and command goes through the real
dispatcher with Telegram and MongoDB faked. Each reply must parse as
Telegram markdown and carry only buttons that resolve to a handler."""
import asyncio
from types import SimpleNamespace

import pytest
from pyrogram import enums
from pyrogram.parser import Parser

import config as cfg
import mdb
import ui

USER = 955001
CONFIGURED = {"_id": USER, "is_configured": True, "api_id": 1, "api_hash": "a" * 32,
              "bot_token": "1:x", "mongo_uri": "mongodb://u:p@db.example.com/",
              "db_name": "A", "col_name": "file", "target": "-1001", "speed_delay": 3.5}


class Recorder:
    """Collects every text/keyboard the bot would show."""

    def __init__(self):
        self.shown = []      # (text, markup)
        self.answers = []

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.shown.append((text, reply_markup))
        return SimpleNamespace(id=7, delete=_noop, edit=_noop)

    async def edit_message_text(self, chat_id, msg_id, text, reply_markup=None, **kw):
        self.shown.append((text, reply_markup))


async def _noop(*a, **k):
    return None


def _query(rec, data):
    async def edit_text(text, reply_markup=None, **kw):
        rec.shown.append((text, reply_markup))

    async def edit_reply_markup(reply_markup=None):
        rec.shown.append(("", reply_markup))

    async def answer(text="", show_alert=False):
        rec.answers.append(text)

    return SimpleNamespace(
        from_user=SimpleNamespace(id=USER, username="u"), data=data, answer=answer,
        message=SimpleNamespace(id=5, edit_text=edit_text, edit_reply_markup=edit_reply_markup))


class _Msg:
    def __init__(self, rec, text):
        self.rec, self.text = rec, text
        self.from_user = SimpleNamespace(id=USER, username="u")
        self.chat = SimpleNamespace(id=USER)

    async def reply(self, text, reply_markup=None, **kw):
        self.rec.shown.append((text, reply_markup))
        return SimpleNamespace(id=8, delete=_noop, edit=_noop)

    async def delete(self):
        return None


@pytest.fixture
def world(monkeypatch):
    rec = Recorder()
    state = {"user": dict(CONFIGURED)}
    launched = []

    async def get_or_create_user(uid, name):
        return dict(state["user"])

    async def get_user(uid):
        return dict(state["user"])

    async def update_fields(uid, fields):
        state["user"].update(fields)

    async def update_field(uid, field, value):
        state["user"][field] = value

    async def value(v=None):
        return v

    def track(coro, user_id, kind):
        coro.close()
        launched.append(kind)

    monkeypatch.setattr(mdb, "app", rec)
    monkeypatch.setattr(mdb, "get_or_create_user", get_or_create_user)
    monkeypatch.setattr(mdb, "get_user", get_user)
    monkeypatch.setattr(mdb, "update_user_fields", update_fields)
    monkeypatch.setattr(mdb, "update_user_field", update_field)
    monkeypatch.setattr(mdb, "_get_user_stats", lambda u: value(
        {"total_files": 12480, "sent_files": 12000, "remaining": 480, "last_id": None}))
    monkeypatch.setattr(mdb, "_get_state_db", lambda u: value(object()))
    monkeypatch.setattr(mdb, "count_sent_ids", lambda db: value(12000))
    monkeypatch.setattr(mdb, "get_channel_index_count", lambda db: value(0))
    for name in ("clear_sent_ids", "clear_channel_index", "clear_state", "clear_monitor_resume_token"):
        monkeypatch.setattr(mdb, name, lambda db: value())
    monkeypatch.setattr(mdb, "reset_user_config", lambda uid: value())
    monkeypatch.setattr(mdb, "mark_user_configured",
                        lambda uid: update_fields(uid, {"is_configured": True, "setup_step": None}))
    monkeypatch.setattr(mdb, "list_user_databases", lambda uri: value(["A", "B"]))
    monkeypatch.setattr(mdb, "list_user_collections", lambda uri, db: value(["file"]))
    monkeypatch.setattr(mdb, "get_all_configured_users", lambda: value([CONFIGURED]))
    monkeypatch.setattr(mdb, "_track_task", track)
    monkeypatch.setattr(cfg, "HOST_ADMIN_ID", USER)
    for d in (cfg.active_transfers, cfg.paused_transfers, cfg.active_monitors,
              cfg.progress_msg_ids, cfg.transfer_progress):
        d.pop(USER, None)
    yield SimpleNamespace(rec=rec, state=state, launched=launched)
    for d in (cfg.active_transfers, cfg.paused_transfers, cfg.active_monitors,
              cfg.progress_msg_ids, cfg.transfer_progress):
        d.pop(USER, None)


async def _check_screens(rec):
    parser = Parser(None)
    for text, markup in rec.shown:
        if text:
            await parser.parse(text, enums.ParseMode.DEFAULT)   # raises on bad markup
            assert "**" not in (await parser.parse(text, enums.ParseMode.DEFAULT))["message"], text
        if markup is not None:
            for row in markup.inline_keyboard:
                for b in row:
                    assert b.url or mdb._resolve_cb_handler(b.callback_data) is not mdb._cb_unknown, b.callback_data


ALL_BUTTONS = sorted(set(mdb._CB_EXACT_HANDLERS) | {
    "pick_db:A", "pick_col:file", "set_speed:5.5", "help_1",
    f"xfer_resume:continue:{USER}", f"xfer_resume:fresh:{USER}"})


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ALL_BUTTONS)
async def test_every_button_shows_a_valid_screen(world, data):
    await mdb._cb_handler_inner(world.rec, _query(world.rec, data))
    assert world.rec.shown or world.rec.answers, f"{data} gave no feedback at all"
    await _check_screens(world.rec)


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["/start", "/status", "/stats", "/help", "/settings", "/config",
                                 "/stop", "/stopmonitor", "/stopprescan", "/wipe", "/setup",
                                 "/transfer", "/monitor", "/prescan", "/start@C7bot"])
async def test_every_command_replies_with_a_valid_screen(world, cmd):
    await mdb._msg_handler_inner(world.rec, _Msg(world.rec, cmd))
    assert world.rec.shown, f"{cmd} gave no reply"
    await _check_screens(world.rec)


@pytest.mark.asyncio
async def test_unconfigured_user_gets_welcome_and_setup(world):
    world.state["user"] = {"_id": USER, "is_configured": False}
    await mdb._msg_handler_inner(world.rec, _Msg(world.rec, "/start"))
    assert "/setup" in world.rec.shown[-1][0]
    await mdb._msg_handler_inner(world.rec, _Msg(world.rec, "/setup"))
    assert "Step 1 of 3".upper() in world.rec.shown[-1][0].upper() or \
        ui.small_caps("Step 1 of 3") in world.rec.shown[-1][0]
    await _check_screens(world.rec)


@pytest.mark.asyncio
async def test_full_journey_transfer_live_sync_and_erase(world):
    rec, q = world.rec, lambda d: mdb._cb_handler_inner(rec, _query(rec, d))
    await q("start_transfer")
    assert world.launched == ["transfer"] and cfg.active_transfers.get(USER)
    await q("monitor_start")                       # blocked while a transfer runs
    assert "Stop a transfer first" in rec.answers[-1]
    await q("ctrl_pause"); assert cfg.paused_transfers.get(USER)
    await q("ctrl_resume"); assert not cfg.paused_transfers.get(USER)
    await q("ctrl_stop"); assert not cfg.active_transfers.get(USER)
    await q("monitor_start"); assert world.launched[-1] == "monitor"
    cfg.active_monitors[USER] = True
    await q("wipe_data_confirm")                   # erase blocked while live sync runs
    assert "Stop live sync first" in rec.answers[-1]
    await q("monitor_stop"); assert USER not in cfg.active_monitors
    await q("wipe_data_confirm"); await q(ui.CB_WIPE_AGAIN)
    assert ui.small_caps("Last check") in rec.shown[-1][0]
    await q("wipe_confirmed")
    assert ui.small_caps("Sent history erased") in rec.shown[-1][0]
    await _check_screens(rec)


@pytest.mark.asyncio
async def test_settings_edit_round_trip(world):
    rec, q = world.rec, lambda d: mdb._cb_handler_inner(rec, _query(rec, d))
    await q("settings_menu"); await q("speed_settings"); await q("set_speed:5.5")
    assert world.state["user"]["speed_delay"] == 5.5
    await q("explore_dbs"); await q("pick_db:B"); await q("pick_col:file")
    assert world.state["user"]["db_name"] == "B" and world.state["user"]["setup_step"] is None
    await q("set_target")
    assert world.state["user"]["setup_step"] == "target"
    await mdb._msg_handler_inner(rec, _Msg(rec, "-1009999"))
    assert world.state["user"]["target"] == "-1009999"
    await _check_screens(rec)
