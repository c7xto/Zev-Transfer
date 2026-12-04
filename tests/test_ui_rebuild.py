from types import SimpleNamespace

import pytest

import config as cfg
import mdb
import ui

USER = 912345


def _all_keyboards():
    user = {"db_name": "A", "col_name": "file", "target": "-1001", "speed_delay": 3.5}
    boards = [
        ui.home_menu(USER), ui.settings_menu(user), ui.advanced_menu(),
        ui.monitor_menu(USER), ui.speed_menu(3.5), ui.wipe_confirm_menu(),
        ui.wipe_final_menu(), ui.reset_confirm_menu(), ui.setup_confirm_menu(),
        ui.resume_prompt_menu(USER), ui.help_nav("help_1"),
        ui.db_list_menu(["A", "B", "C"]), ui.col_list_menu(["file"]),
        ui.back_button(),
    ]
    boards += [ui.live_controls(s) for s in ui.TransferState]
    boards += [ui.monitor_status_controls(s, USER) for s in ("running", "stopped")]
    boards += [ui.prescan_controls(s) for s in ("running", "done")]
    return boards


def test_every_button_has_a_handler_and_fits_telegram_limit():
    for board in _all_keyboards():
        for row in board.inline_keyboard:
            for button in row:
                if button.url:
                    continue
                data = button.callback_data
                assert len(data.encode()) <= 64, data
                assert mdb._resolve_cb_handler(data) is not mdb._cb_unknown, data


def test_erase_needs_two_confirms():
    def datas(board):
        return {b.callback_data for row in board.inline_keyboard for b in row}

    assert "wipe_confirmed" not in datas(ui.wipe_confirm_menu())
    assert ui.CB_WIPE_AGAIN in datas(ui.wipe_confirm_menu())
    assert "wipe_confirmed" in datas(ui.wipe_final_menu())


def test_home_shows_stop_only_when_something_runs():
    def has_stop():
        return any(b.callback_data == "ctrl_stop"
                   for row in ui.home_menu(USER).inline_keyboard for b in row)

    assert not has_stop()
    cfg.active_monitors[USER] = True
    try:
        assert has_stop()
        assert "Live sync: on" in ui.home_card_text(
            {"total_files": 10, "sent_files": 10, "remaining": 0}, USER)
    finally:
        cfg.active_monitors.pop(USER, None)


class _Msg:
    def __init__(self, text):
        self.text = text
        self.from_user = SimpleNamespace(id=USER, username="u")
        self.replies = []
        self.deleted = False

    async def reply(self, text, **kw):
        # kurigram quotes the original message; Telegram rejects quoting a deleted one
        assert not self.deleted, "replied to an already-deleted message"
        self.replies.append(text)
        return SimpleNamespace(id=1, edit=self._noop, delete=self._noop)

    async def delete(self):
        self.deleted = True

    async def _noop(self, *a, **k):
        return None


@pytest.mark.asyncio
async def test_old_stopmonitor_alias_turns_off_live_sync(monkeypatch):
    async def get_user(uid, name):
        return {"_id": USER, "is_configured": True}

    monkeypatch.setattr(mdb, "get_or_create_user", get_user)
    cfg.active_monitors[USER] = True
    msg = _Msg("/stopmonitor")
    msg.chat = SimpleNamespace(id=USER)

    async def send_message(chat_id, text, **kw):   # commands answer with a fresh message
        msg.replies.append(text)
        return SimpleNamespace(id=1)

    try:
        await mdb._msg_handler_inner(SimpleNamespace(send_message=send_message), msg)
        assert USER not in cfg.active_monitors
        assert "live sync" in msg.replies[0].lower()
    finally:
        cfg.active_monitors.pop(USER, None)


@pytest.mark.asyncio
async def test_secret_step_deletes_message_and_settings_edit_stops_after_it(monkeypatch):
    saved = {}
    configured = []

    async def validate(token):
        return True, "senderbot"

    async def update_user_field(uid, field, value):
        saved[field] = value

    async def mark_user_configured(uid):
        configured.append(uid)

    monkeypatch.setattr(mdb, "validate_bot_token", validate)
    monkeypatch.setattr(mdb, "update_user_field", update_user_field)
    monkeypatch.setattr(mdb, "mark_user_configured", mark_user_configured)
    monkeypatch.setattr(mdb.ui, "home_menu", lambda uid: None)

    msg = _Msg("123:abc")
    user = {"_id": USER, "is_configured": True}
    await mdb._process_wizard_input(None, msg, user, "bot_token")

    assert msg.deleted                      # token removed from the chat
    assert saved == {"bot_token": "123:abc"}  # did not move on to the Mongo step
    assert configured == [USER]


@pytest.mark.asyncio
async def test_rejected_secret_is_still_deleted_after_the_error_reply():
    msg = _Msg("not-a-hash")
    await mdb._process_wizard_input(None, msg, {"_id": USER}, "api_hash")
    assert msg.replies and "32" in msg.replies[0]
    assert msg.deleted
