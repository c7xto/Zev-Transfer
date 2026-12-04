"""
╔══════════════════════════════════════════════════════════════════╗
║      ⚡  Z E V   M O N G O D B   T R A N S F E R                  ║
║          Multi-User · SaaS-style · MongoDB                       ║
╠══════════════════════════════════════════════════════════════════╣
║  HOST ENV VARS (.env):                                           ║
║    BOT_TOKEN  TELEGRAM_API_ID  TELEGRAM_API_HASH                 ║
║    MONGO_URI  (Master Atlas cluster for user settings)           ║
║    ADMIN_ID   (optional — seeds first user from .env on boot)    ║
║                                                                  ║
║  PER-USER CONFIG (stored in Master DB via /setup):               ║
║    api_id  api_hash  bot_token  mongo_uri                        ║
║    db_name  col_name  target  speed_delay                        ║
╚══════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations

import asyncio
import functools
import os
import sys

# ── Windows event-loop policy (must run before creating any loop) ──
# Selects the loop *implementation* needed on Windows for Proactor/selector
# compatibility. Must be set before the jumpstart block below creates a
# loop, so that loop is actually built with this policy.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# ── Event loop jumpstart (must run before importing pyrogram) ──
# Pyrogram's own pyrogram/sync.py calls asyncio.get_event_loop() at import
# time (building sync wrappers for every async method) — and Python 3.14
# removed get_event_loop()'s old fallback of silently creating a loop when
# none exists for the thread; it now raises RuntimeError instead. That
# import-time call happens before any of our code runs, so it has to be
# pre-empted right here, before `from pyrogram import ...` below.
try:
    asyncio.get_event_loop()
except RuntimeError:
    _jumpstart_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_jumpstart_loop)

# ── Third-Party Imports ──
import aiohttp
from aiohttp import web
from pyrogram import Client, enums, idle
from pyrogram.errors import FloodWait
from pyrogram.types import BotCommand, CallbackQuery, Message

import config as cfg
import ui
from db import (
    close_all_user_motor_clients,
    get_all_configured_users,
    get_or_create_user,
    get_user,
    get_user_motor_db,
    get_user_state_db,
    init_master_db,
    list_user_collections,
    list_user_databases,
    mark_user_configured,
    reset_user_config,
    run_user_motor_client_eviction_loop,
    update_user_field,
    update_user_fields,
    validate_bot_token,
    validate_mongo_uri,
)
from monitor import run_monitor
from prescan import run_prescan
from transfer import run_transfer
from user_db import (
    clear_channel_index,
    clear_monitor_resume_token,
    clear_sent_ids,
    clear_state,
    count_sent_ids,
    get_channel_index_count,
    get_stats,
    init_user_db,
    load_monitor_card,
    load_state,
    set_monitor_card,
    set_transfer_marker,
)

# ── Parent bot client ─────────────────────────────────────────────────────────
# This single Pyrogram client is the public-facing Zev Transfer bot.
# Per-user worker clients are managed in cfg.active_workers.
app = Client(
    "C7_ParentBot",
    api_id=cfg.HOST_API_ID,
    api_hash=cfg.HOST_API_HASH,
    bot_token=cfg.PARENT_BOT_TOKEN,
    in_memory=True,
    workdir=cfg.SESSIONS_DIR)


# ── Per-user worker client factory ────────────────────────────────────────────
async def get_or_start_worker(user_cfg: dict) -> Client:
    """
    Return a started Pyrogram worker client for the given user.
    Creates and starts a new one if not already cached.
    Uses the USER's own bot_token + api_id/api_hash.
    """
    user_id = user_cfg["_id"]
    if user_id in cfg.active_workers:
        worker = cfg.active_workers[user_id]
        if worker.is_connected:
            return worker
        # Reconnect if disconnected
        await safe_start_client(worker, f"C7 Worker [{user_id}] (reconnect)")
        return worker

    worker = Client(
        f"C7_Worker_{user_id}",
        api_id=user_cfg["api_id"],
        api_hash=user_cfg["api_hash"],
        bot_token=user_cfg["bot_token"],
        in_memory=True,
        workdir=cfg.SESSIONS_DIR)
    await safe_start_client(worker, f"C7 Worker [{user_id}]")
    cfg.active_workers[user_id] = worker
    cfg.logger.info(f"[WORKER] Client started  user={user_id}")
    return worker


async def stop_worker(user_id: int) -> None:
    """Stop and remove a user's cached worker client."""
    worker = cfg.active_workers.pop(user_id, None)
    if worker:
        try:
            await worker.stop()
        except Exception:
            pass
        cfg.logger.info(f"[WORKER] Client stopped  user={user_id}")


async def stop_all_workers() -> None:
    for uid in list(cfg.active_workers.keys()):
        await stop_worker(uid)


async def safe_start_client(client: Client, name: str = "Client") -> None:
    """
    Start a Pyrogram client, handling FloodWait with a visible ticking countdown.
    Retries automatically after the required wait — never crashes on rate-limit.
    """
    while True:
        try:
            await client.start()
            return
        except FloodWait as e:
            wait = e.value
            cfg.logger.warning(f"[FLOOD] {name} hit rate limit — pausing {wait}s before retry")
            for remaining in range(wait, 0, -1):
                if remaining % 10 == 0 or remaining <= 5:
                    cfg.logger.warning(f"[FLOOD] {name} resuming in {remaining}s…")
                await asyncio.sleep(1)
            cfg.logger.info(f"[FLOOD] Reconnecting {name} now…")


# ── Setup wizard state machine ────────────────────────────────────────────────
# Maps setup_step value → human prompt + field name to write
WIZARD_STEPS = {
    "api_id": {
        "prompt": (
            "🔧 Step 1 of 3 · Sender bot\n\n"
            "Open https://my.telegram.org → **App configuration** and send your "
            "**API ID** (a number)."),
        "field": "api_id",
        "next":  "api_hash",
    },
    "api_hash": {
        "prompt": (
            "🔧 Step 1 of 3 · Sender bot\n\n"
            "Now send the **API hash** from the same page (32 letters and numbers).\n"
            "__I delete your message as soon as I read it.__"),
        "field": "api_hash",
        "next":  "bot_token",
    },
    "bot_token": {
        "prompt": (
            "🔧 Step 1 of 3 · Sender bot\n\n"
            "Send the **token of the bot that will post the files** (from @BotFather). "
            "It must own the file IDs in your database.\n"
            "__I delete your message as soon as I read it.__"),
        "field": "bot_token",
        "next":  "mongo_uri",
    },
    "mongo_uri": {
        "prompt": (
            "🔧 Step 2 of 3 · Database\n\n"
            "Send your **MongoDB link** (MongoDB Atlas → Connect → Drivers). "
            "Allow `0.0.0.0/0` under Network Access.\n"
            "__I delete your message as soon as I read it.__"),
        "field": "mongo_uri",
        "next":  "db_name",
    },
    "db_name": {
        "prompt": (
            "🔧 Step 2 of 3 · Database\n\n"
            "Pick your **database** below, or type its name."),
        "field": "db_name",
        "next":  "col_name",
    },
    "col_name": {
        "prompt": (
            "🔧 Step 2 of 3 · Database\n\n"
            "Pick the **collection** that lists your files, or type its name."),
        "field": "col_name",
        "next":  "target",
    },
    "target": {
        "prompt": (
            "🔧 Step 3 of 3 · Channel\n\n"
            "Add your sender bot as **admin** in the channel first.\n"
            "Then send the channel ID (starts with `-100`), its @name or its link. "
            "Forward a channel post to @userinfobot to see the ID."),
        "field": "target",
        "next":  None,   # wizard complete
    },
}

# Steps whose message holds a secret; the user's message is deleted on read.
_SECRET_STEPS = ("api_hash", "bot_token", "mongo_uri")
# Editing one of these from Settings also asks for its partner field.
_PAIRED_STEPS = ("api_id", "mongo_uri", "db_name")


async def _send_wizard_step(client: Client, chat_id: int, step: str, user: dict,
                            edit=None, lead: str = ""):
    """Show the prompt for a setup wizard step. With `edit` (the message a button
    was tapped on) the prompt replaces that message instead of adding a new one."""
    step_cfg = WIZARD_STEPS[step]
    head, _, body = step_cfg["prompt"].partition("\n")
    text     = f"**{ui.small_caps(head)}**\n{body}"

    text     = lead + text
    kb = None
    # For db_name step, show browse button if mongo_uri is already set
    if step == "db_name" and user.get("mongo_uri"):
        kb = ui.InlineKeyboardMarkup([[
            ui._btn("📂 Pick database", "explore_dbs", ui.GO),
        ]])
    elif step == "col_name" and user.get("db_name"):
        kb = ui.InlineKeyboardMarkup([[
            ui._btn("📜 Pick collection", "explore_cols", ui.GO),
        ]])
    return await _show(client, chat_id, text, kb, edit)


async def _show(client, chat_id: int, text: str, markup=None, edit=None, **kw):
    """Edit `edit` (the message a button was tapped on) in place; post a new
    message only when there is nothing to edit or the edit fails."""
    if edit is not None:
        try:
            await edit.edit_text(text, reply_markup=markup, **kw)
            return edit
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return edit
    return await client.send_message(chat_id, text, reply_markup=markup, **kw)


async def _process_wizard_input(
        client: Client,
        message: Message,
        user: dict,
        step: str,
) -> None:
    # Delete secrets only after every reply: kurigram's reply() quotes the
    # user's message, and quoting a deleted message is rejected by Telegram.
    try:
        await _process_wizard_value(client, message, user, step)
    finally:
        if step in _SECRET_STEPS:
            try:
                await message.delete()   # keep secrets out of the chat history
            except Exception:
                pass


async def _process_wizard_value(
        client: Client,
        message: Message,
        user: dict,
        step: str,
) -> None:
    """
    Validate and save user input for the current setup wizard step.
    Advances to the next step on success, or re-prompts on failure.
    """
    user_id = user["_id"]
    text    = message.text.strip() if message.text else ""

    if not text:
        await message.reply("⚠️ Please send a text value.")
        return

    # ── Per-field validation ──────────────────────────────────────────────────
    if step == "api_id":
        if not text.isdigit():
            await message.reply("❌ API ID must be a number. Try again:")
            return
        value = int(text)

    elif step == "api_hash":
        if len(text) != 32 or not all(c in "0123456789abcdef" for c in text.lower()):
            await message.reply("❌ API Hash must be a 32-character hex string. Try again:")
            return
        value = text.lower()

    elif step == "bot_token":
        wait_msg = await message.reply("⏳ Verifying token with Telegram…")
        ok, result = await validate_bot_token(text)
        if not ok:
            await wait_msg.delete()
            await message.reply(f"❌ Invalid token: `{result}`\nTry again:")
            return
        await wait_msg.edit(f"✅ Token verified — bot: **@{result}**")
        value = text

    elif step == "mongo_uri":
        wait_msg = await message.reply("⏳ Pinging your MongoDB cluster…")
        ok, err, sanitized_uri = await validate_mongo_uri(text)
        if not ok:
            await wait_msg.delete()
            await message.reply(
                f"❌ Cannot connect to MongoDB:\n`{err}`\n\n"
                f"Check your URI and whitelist `0.0.0.0/0` in Atlas Network Access. Try again:")
            return
        await wait_msg.edit("✅ MongoDB connection successful!")
        value = sanitized_uri

    elif step == "target":
        cleaned = text.strip()
        if not cleaned.lstrip("-").isdigit() and not cleaned.startswith("@") and "t.me" not in cleaned:
            await message.reply(
                "❌ Send a numeric channel ID (e.g. `-1001234567890`), "
                "@username, or invite link. Try again:")
            return
        value = cleaned

    else:
        # db_name, col_name — accept as-is
        value = text

    # ── Save the field ────────────────────────────────────────────────────────
    field = WIZARD_STEPS[step]["field"]
    await update_user_field(user_id, field, value)

    next_step = WIZARD_STEPS[step]["next"]
    if user.get("is_configured") and step not in _PAIRED_STEPS:
        next_step = None   # a single edit from Settings, not the full setup

    if next_step is None:
        # Wizard complete
        await mark_user_configured(user_id)
        await message.reply(
            f"✅ **{ui.small_caps('Saved')}**\n\n"
            "Everything is set. Tap **Send missing files** to start.",
            reply_markup=ui.home_menu(user_id))
    else:
        # Advance wizard
        await update_user_field(user_id, "setup_step", next_step)
        updated_user = await get_user(user_id)
        await _send_wizard_step(client, user_id, next_step, updated_user)


# ══════════════════════════════════════════════════════════════════════════════
#  MESSAGE HANDLER
# ══════════════════════════════════════════════════════════════════════════════
@app.on_message()
async def msg_handler(client: Client, message: Message) -> None:
    # Only handle private chats (manual check — more reliable than filters.private
    # across Pyrogram 2.x patch versions on Linux containers)
    if not message.chat or message.chat.type != enums.ChatType.PRIVATE:
        return
    try:
        reply = await _msg_handler_inner(client, message)
        if reply is not None and (message.text or "").startswith("/"):
            await _tidy_after_command(client, message, reply)
    except Exception as exc:
        cfg.logger.exception(f"[SYSTEM] Unhandled error in msg_handler  err={exc}")
        try:
            await message.reply("❌ An internal error occurred. Please try again.")
        except Exception:
            pass


async def _msg_handler_inner(client: Client, message: Message) -> None:
    if not message.text or not message.from_user:
        return

    user_id  = message.from_user.id
    username = message.from_user.username
    text     = message.text.strip()

    # ── Route scan auth input (pre-scan interactive login) ────────────────────
    if user_id in cfg.scan_auth_futures:
        fut = cfg.scan_auth_futures.get(user_id)
        if fut and not fut.done():
            fut.set_result(text)
            return

    # ── Ensure user record exists in master DB ────────────────────────────────
    user = await get_or_create_user(user_id, username)

    # ── Route setup wizard input ──────────────────────────────────────────────
    step = user.get("setup_step")
    if step and not text.startswith("/"):
        await _process_wizard_input(client, message, user, step)
        return

    # ── Commands ──────────────────────────────────────────────────────────────
    # Command replies are plain messages, not quotes: the typed command is deleted afterwards.
    say = functools.partial(client.send_message, message.chat.id)

    # /start — match bare command or with arguments/bot-username suffix
    cmd = text.split()[0].split("@")[0].lower() if text else ""
    # Old command names stay as quiet aliases so nobody gets stuck.
    cmd = {"/stats": "/status", "/config": "/settings",
           "/stopmonitor": "/stop", "/stopprescan": "/stop"}.get(cmd, cmd)

    if cmd == "/help":
        return await say(
            ui.HELP_PAGES["help_1"], reply_markup=ui.help_nav("help_1"),
            disable_web_page_preview=True)

    if cmd in ("/start", "/status"):
        if not user.get("is_configured"):
            return await say(
                f"🗄 **{ui.bold(ui.BRAND)}**\n\n"
                "I copy the files listed in your MongoDB collection into your "
                "Telegram channel, and keep it up to date.\n\n"
                "Setup takes 3 steps: your sender bot, your database, your channel.\n"
                "Send /setup to begin.")
        stats = await _get_user_stats(user)
        return await say(
            ui.home_card_text(stats, user_id),
            reply_markup=ui.home_menu(user_id))

    # /setup
    elif cmd == "/setup":
        busy = _blocking_operation(user_id)
        if busy:
            return await say(f"⚠️ Stop {busy} first, then run setup.")
        if user.get("is_configured"):
            return await say(_SETUP_CONFIRM_TEXT, reply_markup=ui.setup_confirm_menu())
        await reset_user_config(user_id)
        fresh_user = await get_user(user_id)
        return await _send_wizard_step(client, user_id, "api_id", fresh_user)

    # /transfer
    elif cmd == "/transfer":
        if not user.get("is_configured"):
            return await say(_NOT_SET_UP)
        async with _get_launch_lock(user_id):
            busy = _blocking_operation(user_id)
            if busy:
                return await say(f"⚠️ Stop {busy} first.")
            cfg.active_transfers[user_id] = True
            cfg.paused_transfers.pop(user_id, None)
        card_msg = await say(
            ui.build_progress_card(
                0, 0, 0.0, 0, ui.TransferState.RUNNING,
                status="Starting the sender bot"),
            reply_markup=ui.live_controls(ui.TransferState.RUNNING))
        cfg.progress_msg_ids[user_id] = card_msg.id
        _track_task(_launch_transfer(user), user_id, "transfer")
        return card_msg

    # /stop — stops whatever is running (only one job runs at a time)
    elif cmd == "/stop":
        if cfg.active_transfers.get(user_id):
            cfg.active_transfers.pop(user_id, None)
            cfg.paused_transfers.pop(user_id, None)
            await _set_marker(user_id, running=False, paused=False)   # a restart must not undo the stop
            # Card will be updated to "stopped" by the transfer loop's finally block
            return await say("⏹ **Stopping the transfer.** Your place is saved.")
        if cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor"):
            cfg.active_monitors.pop(user_id, None)
            _cancel_task(user_id, "monitor")
            await _remember_monitor(user_id, False)
            return await say("⏹ **Turning off live sync.**")
        if _cancel_task(user_id, "prescan"):
            return await say("⏹ **Stopping the channel check.**")
        await _set_marker(user_id, running=False, paused=False)   # a transfer left from before a restart
        return await say("Nothing is running.")

    # /prescan
    elif cmd == "/prescan":
        if not user.get("is_configured"):
            return await say(_NOT_SET_UP)
        busy = _blocking_operation(user_id)
        if busy:
            return await say(f"⚠️ Stop {busy} first.")
        card = await say(ui.build_prescan_card(_PRESCAN_START),
                                   reply_markup=ui.prescan_controls("running"))
        cfg.prescan_msg_ids[user_id] = card.id     # the reply is the live card
        _track_task(_launch_prescan(user), user_id, "prescan")
        return card

    # /monitor
    elif cmd == "/monitor":
        if not user.get("is_configured"):
            return await say(_NOT_SET_UP)
        if cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor"):
            return await say("Live sync is already on.")
        busy = _blocking_operation(user_id)
        if busy:
            return await say(f"⚠️ Stop {busy} first.")
        card = await say(ui.build_monitor_card(_MONITOR_START, "starting"),
                                   reply_markup=ui.monitor_status_controls("starting", user_id))
        cfg.monitor_msg_ids[user_id] = card.id     # the reply is the live card
        _track_task(_launch_monitor(user), user_id, "monitor")
        await _remember_monitor(user_id, True)
        return card

    # /wipe
    elif cmd == "/wipe":
        if not user.get("is_configured"):
            return await say(_NOT_SET_UP)
        busy = _blocking_operation(user_id)
        if busy:
            return await say(f"⚠️ Stop {busy} first.")
        text_, _ = await _wipe_counts_text(user)
        return await say(text_, reply_markup=ui.wipe_confirm_menu())

    # /settings
    elif cmd == "/settings":
        if not user.get("is_configured"):
            return await say(_NOT_SET_UP)
        return await say(ui.settings_text(user), reply_markup=ui.settings_menu(user))


_NOT_SET_UP = "⚠️ Not set up yet. Send /setup first."

_MONITOR_START = {"status": "Connecting to databases", "sent": 0, "failed": 0, "elapsed": 0.0}
_PRESCAN_START = {"phase": "Connecting to databases", "step": 0, "current": 0,
                  "total": 0, "elapsed": 0.0}


def _live_card_ids(user_id: int) -> set:
    return {d.get(user_id) for d in
            (cfg.progress_msg_ids, cfg.monitor_msg_ids, cfg.prescan_msg_ids)} - {None, 0}


async def _tidy_after_command(client, message, reply) -> None:
    """Keep one control message: delete the command the user typed and the
    previous control message (never a live progress card), then remember the
    new one. Best effort: Telegram may refuse to delete old messages."""
    user_id = message.from_user.id
    try:
        old = (await get_user(user_id) or {}).get("panel_msg_id")
        doomed = [message.id]
        if old and old != getattr(reply, "id", None) and old not in _live_card_ids(user_id):
            doomed.append(old)
        try:
            await client.delete_messages(user_id, doomed)
        except Exception:
            pass
        if getattr(reply, "id", None):
            await update_user_field(user_id, "panel_msg_id", reply.id)
    except Exception as e:
        cfg.logger.warning(f"[SYSTEM] Chat tidy-up skipped  user={user_id}  err={e}")

_SETUP_CONFIRM_TEXT = (
    "⚠️ **Run setup again?**\n\n"
    "This clears your sender bot, database and channel settings, then asks for them again.\n"
    "Your sent history is kept, so nothing will be posted twice.")


async def _wipe_counts_text(user: dict) -> tuple[str, int]:
    """First erase confirm: say exactly what would be lost."""
    try:
        wdb = await _get_state_db(user)
        sent_cnt = await count_sent_ids(wdb)
    except Exception:
        sent_cnt = 0
    return (
        f"⚠️ **{ui.small_caps('Erase sent history?')}**\n\n"
        f"The bot will forget the **{sent_cnt:,}** files it already sent.\n"
        "The next transfer could post all of them to the channel again.",
        sent_cnt)


# ── Callback query handler ────────────────────────────────────────────────────
@app.on_callback_query()
async def cb_handler(client: Client, query: CallbackQuery) -> None:
    try:
        await _cb_handler_inner(client, query)
    except Exception as exc:
        cfg.logger.exception(f"[SYSTEM] Unhandled error in cb_handler  data={query.data!r}  err={exc}")
        try:
            await query.answer("❌ An internal error occurred. Please try again.", show_alert=True)
        except Exception:
            pass


# ── Callback query handlers ───────────────────────────────────────────────────
# Uniform signature (client, query, user, user_id, data, answer). Each body is
# a verbatim copy of the elif-branch it replaces — see _resolve_cb_handler for
# the dispatch table this feeds, and _cb_handler_inner for the thin dispatcher.

async def _cb_go_home(client, query, user, user_id, data, answer):
    await answer()
    stats = await _get_user_stats(user)
    try:
        await query.message.edit_text(
            ui.home_card_text(stats, user_id),
            reply_markup=ui.home_menu(user_id))
    except Exception as exc:
        # Re-tapping Home on an already-current dashboard is a successful
        # no-op, not an internal bot error.
        if "MESSAGE_NOT_MODIFIED" not in str(exc):
            raise


async def _cb_show_stats(client, query, user, user_id, data, answer):
    await _cb_go_home(client, query, user, user_id, data, answer)


async def _cb_settings_menu(client, query, user, user_id, data, answer):
    await answer()
    await query.message.edit_text(ui.settings_text(user), reply_markup=ui.settings_menu(user))


async def _cb_advanced_menu(client, query, user, user_id, data, answer):
    await answer()
    await query.message.edit_text(ui.ADVANCED_TEXT, reply_markup=ui.advanced_menu())


async def _cb_setup_ask(client, query, user, user_id, data, answer):
    await answer()
    await query.message.edit_text(_SETUP_CONFIRM_TEXT, reply_markup=ui.setup_confirm_menu())


async def _cb_set_field(client, query, user, user_id, data, answer):
    field_to_step = {
        "set_api_id":    "api_id",
        "set_api_hash":  "api_hash",
        "set_bot_token": "bot_token",
        "set_mongo_uri": "mongo_uri",
        "set_target":    "target",
    }
    step = field_to_step[data]
    await update_user_field(user_id, "setup_step", step)
    await answer()
    await _send_wizard_step(client, user_id, step, user, edit=query.message)


async def _cb_explore_dbs(client, query, user, user_id, data, answer):
    await answer("Loading your databases…")
    mongo_uri = user.get("mongo_uri")
    back = ui.back_button("settings_menu")
    if not mongo_uri:
        await _show(client, user_id,
                    "⚠️ Set your MongoDB link first: Settings › Advanced › MongoDB link.",
                    back, query.message)
        return
    try:
        dbs = await list_user_databases(mongo_uri)
    except Exception as e:
        await _show(client, user_id, f"❌ Could not fetch databases:\n`{e}`", back, query.message)
        return
    if not dbs:
        await _show(client, user_id, "⚠️ No databases found (or all are system DBs).",
                    back, query.message)
        return
    await _show(client, user_id, f"📂 **Pick your database** ({len(dbs)} found):",
                ui.db_list_menu(dbs), query.message)


async def _cb_pick_db(client, query, user, user_id, data, answer):
    db_name = data.split(":", 1)[1]
    await update_user_fields(user_id, {"db_name": db_name, "col_name": None, "setup_step": "col_name"})
    await answer(f"✅ DB: {db_name}")
    updated = await get_user(user_id)
    await _send_wizard_step(client, user_id, "col_name", updated, edit=query.message)


async def _cb_explore_cols(client, query, user, user_id, data, answer):
    await answer("Loading collections…")
    mongo_uri = user.get("mongo_uri")
    db_name   = user.get("db_name")
    back = ui.back_button("explore_dbs")
    if not mongo_uri or not db_name:
        await _show(client, user_id, "⚠️ Pick your database first.", back, query.message)
        return
    try:
        cols = await list_user_collections(mongo_uri, db_name)
    except Exception as e:
        await _show(client, user_id, f"❌ Could not fetch collections:\n`{e}`", back, query.message)
        return
    if not cols:
        await _show(client, user_id, "⚠️ No collections found in this database.",
                    back, query.message)
        return
    await _show(client, user_id,
                f"📜 **Pick the collection** in `{db_name}` ({len(cols)} found):",
                ui.col_list_menu(cols), query.message)


async def _cb_pick_col(client, query, user, user_id, data, answer):
    col_name = data.split(":", 1)[1]
    await answer(f"✅ Collection: {col_name}")
    if user.get("target"):
        await update_user_fields(user_id, {
            "col_name": col_name, "setup_step": None, "is_configured": True
        })
        await _show(client, user_id,
                    f"✅ Source set to `{user.get('db_name')} › {col_name}`.",
                    ui.home_menu(user_id), query.message)
    else:
        await update_user_fields(user_id, {"col_name": col_name, "setup_step": "target"})
        updated = await get_user(user_id)
        await _send_wizard_step(client, user_id, "target", updated, edit=query.message)


async def _cb_speed_settings(client, query, user, user_id, data, answer):
    await answer()
    current = float(user.get("speed_delay", 3.5))
    await query.message.edit_text(ui.SPEED_TEXT, reply_markup=ui.speed_menu(current))


async def _cb_set_speed(client, query, user, user_id, data, answer):
    val = float(data.split(":", 1)[1])
    await update_user_field(user_id, "speed_delay", val)
    await answer(f"Speed: {ui._speed_name(val)}")
    await query.message.edit_reply_markup(reply_markup=ui.speed_menu(val))


async def _cb_wipe_data_confirm(client, query, user, user_id, data, answer):
    busy = _blocking_operation(user_id)
    if busy:
        return await answer(f"⚠️ Stop {busy} first.", alert=True)
    await answer()
    text, _ = await _wipe_counts_text(user)
    await query.message.edit_text(text, reply_markup=ui.wipe_confirm_menu())


async def _cb_wipe_again(client, query, user, user_id, data, answer):
    """Second, last erase confirm."""
    busy = _blocking_operation(user_id)
    if busy:
        return await answer(f"⚠️ Stop {busy} first.", alert=True)
    await answer()
    _, sent_cnt = await _wipe_counts_text(user)
    await query.message.edit_text(
        f"🛑 **{ui.small_caps('Last check')}**\n\n"
        f"Erase the record of **{sent_cnt:,}** sent files? This cannot be undone.",
        reply_markup=ui.wipe_final_menu())


async def _cb_wipe_confirmed(client, query, user, user_id, data, answer):
    busy = _blocking_operation(user_id)
    if busy:
        return await answer(f"⚠️ Stop {busy} first.", alert=True)
    user_db = await _get_state_db(user)
    await clear_sent_ids(user_db)
    await clear_channel_index(user_db)
    await clear_state(user_db)
    await clear_monitor_resume_token(user_db)
    await answer("Sent history erased")
    cfg.logger.info(f"[ADMIN] All transfer data wiped  user={user_id}")
    await query.message.edit_text(
        f"🧹 **{ui.small_caps('Sent history erased')}**\n\n"
        "The bot no longer remembers what it sent.",
        reply_markup=ui.back_button("settings_menu"))


async def _cb_start_transfer(client, query, user, user_id, data, answer):
    if not user.get("is_configured"):
        return await answer(_NOT_SET_UP, alert=True)
    async with _get_launch_lock(user_id):
        busy = _blocking_operation(user_id)
        if busy:
            return await answer(f"⚠️ Stop {busy} first.", alert=True)
        cfg.active_transfers[user_id] = True
        cfg.paused_transfers.pop(user_id, None)
    await answer("Starting…")
    card_msg = await _show(
        app, user_id,
        ui.build_progress_card(
            0, 0, 0.0, 0, ui.TransferState.RUNNING,
            status="Starting the sender bot"),
        ui.live_controls(ui.TransferState.RUNNING), query.message)
    cfg.progress_msg_ids[user_id] = card_msg.id     # this message becomes the live card
    _track_task(_launch_transfer(user), user_id, "transfer")


async def _cb_ctrl_pause(client, query, user, user_id, data, answer):
    if not cfg.active_transfers.get(user_id):
        return await answer("No transfer is running.", alert=True)
    if cfg.paused_transfers.get(user_id):
        return await answer("Transfer is already paused.", alert=True)
    cfg.paused_transfers[user_id] = True
    await _set_marker(user_id, paused=True)
    prog = cfg.transfer_progress.get(user_id, {})
    _cnt = prog.get("count", 0); _tot = prog.get("total", 1)
    _pct = _cnt / _tot * 100 if _tot else 0
    await answer(f"Paused at {_pct:.0f}% · your place is saved", alert=False)
    try:
        await query.message.edit_text(
            ui.build_progress_snapshot_card(prog, ui.TransferState.PAUSED),
            reply_markup=ui.live_controls(ui.TransferState.PAUSED))
    except Exception:
        pass


async def _cb_ctrl_resume(client, query, user, user_id, data, answer):
    if not cfg.active_transfers.get(user_id):   # e.g. a card left from before a restart
        return await answer("No transfer is running.", alert=True)
    cfg.paused_transfers.pop(user_id, None)
    await _set_marker(user_id, paused=False)
    prog = cfg.transfer_progress.get(user_id, {})
    _cnt = prog.get("count", 0); _tot = prog.get("total", 1)
    _pct = _cnt / _tot * 100 if _tot else 0
    await answer(f"Resuming from {_pct:.0f}%", alert=False)
    try:
        await query.message.edit_text(
            ui.build_progress_snapshot_card(prog, ui.TransferState.RUNNING),
            reply_markup=ui.live_controls(ui.TransferState.RUNNING))
    except Exception:
        pass


async def _cb_ctrl_stop(client, query, user, user_id, data, answer):
    transfer_running = bool(cfg.active_transfers.get(user_id))
    monitor_running = bool(
        cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor"))
    prescan_running = _task_running(user_id, "prescan")
    if not (transfer_running or monitor_running or prescan_running):
        await _set_marker(user_id, running=False, paused=False)   # a card left from before a restart
        return await answer("Nothing is running.", alert=True)

    stopped = []
    if monitor_running:
        cfg.active_monitors.pop(user_id, None)
        _cancel_task(user_id, "monitor")
        await _remember_monitor(user_id, False)
        stopped.append("live sync")
    if prescan_running:
        _cancel_task(user_id, "prescan")
        stopped.append("channel check")

    if not transfer_running:
        return await answer(
            f"Stopping {' and '.join(stopped)}…",
            alert=False)

    # Signal the loop to exit
    cfg.active_transfers.pop(user_id, None)
    cfg.paused_transfers.pop(user_id, None)
    await _set_marker(user_id, running=False, paused=False)   # a restart must not undo the stop
    prog = cfg.transfer_progress.get(user_id, {})
    _sent = prog.get("sent", 0)
    suffix = f" · also stopping {' and '.join(stopped)}" if stopped else ""
    await answer(
        f"Stopped · {_sent:,} files sent · your place is saved{suffix}",
        alert=False)
    # Build terminal card immediately; pop msg_id so the loop's finally block
    # doesn't attempt a second edit on the same message.
    msg_id = cfg.progress_msg_ids.pop(user_id, None)
    if msg_id:
        try:
            await app.edit_message_text(
                user_id,
                msg_id,
                ui.build_progress_snapshot_card(prog, ui.TransferState.STOPPED),
                reply_markup=ui.live_controls(ui.TransferState.STOPPED))
        except Exception:
            pass


async def _cb_reset_offset(client, query, user, user_id, data, answer):
    if cfg.active_transfers.get(user_id):
        return await answer("⚠️ Stop the transfer first.", alert=True)
    await answer()
    await query.message.edit_text(
        f"↩ **{ui.small_caps('Start from the beginning?')}**\n\n"
        "The next transfer checks every file in the database again from the start.\n"
        "Nothing is posted twice: files already sent are skipped.",
        reply_markup=ui.reset_confirm_menu())


async def _cb_reset_offset_yes(client, query, user, user_id, data, answer):
    if cfg.active_transfers.get(user_id):
        return await answer("⚠️ Stop the transfer first.", alert=True)
    user_db = await _get_state_db(user)
    await clear_state(user_db)
    await answer("Done · the next transfer starts from the beginning")
    await query.message.edit_text(ui.ADVANCED_TEXT, reply_markup=ui.advanced_menu())


async def _cb_monitor_menu(client, query, user, user_id, data, answer):
    await answer()
    await query.message.edit_text(
        f"🟢 **{ui.small_caps('Live sync')}**\n\n"
        "Posts new files to your channel as soon as they are added to the database.",
        reply_markup=ui.monitor_menu(user_id))


async def _cb_monitor_start(client, query, user, user_id, data, answer):
    if not user.get("is_configured"):
        return await answer(_NOT_SET_UP, alert=True)
    if cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor"):
        return await answer("Live sync is already on.", alert=True)
    busy = _blocking_operation(user_id)
    if busy:
        return await answer(f"⚠️ Stop {busy} first.", alert=True)
    card = await _show(app, user_id, ui.build_monitor_card(_MONITOR_START, "starting"),
                       ui.monitor_status_controls("starting", user_id), query.message)
    cfg.monitor_msg_ids[user_id] = card.id     # this message becomes the live card
    _track_task(_launch_monitor(user), user_id, "monitor")
    await _remember_monitor(user_id, True)
    await answer("Turning on live sync…")


async def _cb_monitor_stop(client, query, user, user_id, data, answer):
    if not (cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor")):
        return await answer("Live sync is already off.", alert=True)
    cfg.active_monitors.pop(user_id, None)
    _cancel_task(user_id, "monitor")
    await _remember_monitor(user_id, False)
    await answer("Turning off live sync…")


async def _cb_prescan_channel(client, query, user, user_id, data, answer):
    if not user.get("is_configured"):
        return await answer(_NOT_SET_UP, alert=True)
    busy = _blocking_operation(user_id)
    if busy:
        return await answer(f"⚠️ Stop {busy} first.", alert=True)
    card = await _show(app, user_id, ui.build_prescan_card(_PRESCAN_START),
                       ui.prescan_controls("running"), query.message)
    cfg.prescan_msg_ids[user_id] = card.id     # this message becomes the live card
    _track_task(_launch_prescan(user), user_id, "prescan")
    await answer("Checking the channel…")


async def _cb_prescan_stop(client, query, user, user_id, data, answer):
    if not _cancel_task(user_id, "prescan"):
        return await answer("No channel check is running.", alert=True)
    await answer("Stopping the channel check…")


async def _cb_xfer_resume(client, query, user, user_id, data, answer):
    try:
        _, action, owner_id_str = data.split(":", 2)
        owner_id = int(owner_id_str)
    except (ValueError, IndexError):
        return await answer("❌ Malformed request.", alert=True)

    # Security check — only the transfer's actual owner may act on it.
    if user_id != owner_id:
        return await answer("❌ This is not your transfer.", alert=True)

    # Guarded lookup — a Mongo hiccup here must never leave the callback
    # un-answered, or the button spins forever on the client with no
    # feedback at all. Always resolve to an answer(), success or failure.
    try:
        target_user = await get_user(owner_id)
    except Exception as e:
        cfg.logger.error(f"[SYSTEM] Resume-decision lookup failed  user={owner_id}  err={e}")
        return await answer("❌ Something went wrong — try again.", alert=True)

    if not target_user or not target_user.get("is_configured"):
        return await answer("⚠️ Configuration no longer found.", alert=True)

    async with _get_launch_lock(owner_id):
        if cfg.active_transfers.get(owner_id):
            return await answer("⚠️ Transfer already running.", alert=True)
        cfg.active_transfers[owner_id] = True
        cfg.paused_transfers.pop(owner_id, None)

    try:
        if action == "continue":
            await answer("Continuing where it stopped…", alert=True)
            cfg.logger.info(
                f"[SYSTEM] ▶️ User chose Continue — resuming from saved cursor  user={owner_id}")
            card = await _show(app, owner_id, ui.build_progress_card(
                0, 0, 0.0, 0, ui.TransferState.RUNNING, status="Continuing where it stopped"),
                ui.live_controls(ui.TransferState.RUNNING), query.message)
            cfg.progress_msg_ids[owner_id] = card.id
            _track_task(_launch_transfer(target_user), owner_id, "transfer")

        elif action == "fresh":
            await answer("Starting from the beginning (no repeats)…", alert=True)
            try:
                # Reset only the resume cursor — c7_sent_ids / c7_scan_index
                # (the actual duplicate-tracking collections) are untouched,
                # so the fresh scan still skips anything already delivered.
                user_db = await _get_state_db(target_user)
                await clear_state(user_db)
                cfg.logger.info(
                    f"[SYSTEM] 🔄 User chose Start Fresh — cursor reset  user={owner_id}")
            except Exception as e:
                cfg.logger.error(f"[SYSTEM] Failed to reset cursor  user={owner_id}  err={e}")
            card = await _show(app, owner_id, ui.build_progress_card(
                0, 0, 0.0, 0, ui.TransferState.RUNNING,
                status="Starting from the beginning. Files already sent are skipped."),
                ui.live_controls(ui.TransferState.RUNNING), query.message)
            cfg.progress_msg_ids[owner_id] = card.id
            _track_task(_launch_transfer(target_user), owner_id, "transfer")

        else:
            await answer("❌ Unknown action.", alert=True)
    except Exception as e:
        # Last-resort safety net: whatever else goes wrong past this point,
        # the callback still gets answered so Telegram clears the spinner.
        # (answer() is itself exception-safe, so a harmless double-answer
        # after an already-successful one above is a silent no-op.)
        cfg.logger.exception(f"[SYSTEM] xfer_resume handling crashed  user={owner_id}  err={e}")
        await answer("❌ Something went wrong — try again.", alert=True)


async def _cb_admin_panel(client, query, user, user_id, data, answer):
    if user_id != cfg.HOST_ADMIN_ID:
        return await answer("❌ Not authorized.", alert=True)
    await answer()
    all_users = await get_all_configured_users()
    active_t  = sum(1 for v in cfg.active_transfers.values() if v)
    active_m  = sum(1 for v in cfg.active_monitors.values()  if v)
    await query.message.edit_text(
        f"🛠 **{ui.small_caps('Admin')}**\n\n"
        f"Users set up: **{len(all_users)}**\n"
        f"Transfers running: **{active_t}**\n"
        f"Live syncs on: **{active_m}**\n"
        f"Sender bots connected: **{len(cfg.active_workers)}**",
        reply_markup=ui.back_button("go_home"))


async def _cb_setup_confirm_reset(client, query, user, user_id, data, answer):
    busy = _blocking_operation(user_id)
    if busy:
        return await answer(
            f"⚠️ Stop {busy} first.", alert=True)
    await answer()
    await reset_user_config(user_id)
    fresh_user = await get_user(user_id)
    await _send_wizard_step(client, user_id, "api_id", fresh_user, edit=query.message,
                            lead="🔧 **Settings cleared.** Let's set up again.\n\n")


async def _cb_help_page(client, query, user, user_id, data, answer):
    await answer()
    await query.message.edit_text(
        ui.HELP_PAGES[data],
        reply_markup=ui.help_nav(data),
        disable_web_page_preview=True)


async def _cb_show_live(client, query, user, user_id, data, answer):
    """Turn this message back into the running job's live card."""
    msg = query.message
    cards = None
    if cfg.active_transfers.get(user_id):
        cards = cfg.progress_msg_ids
        state = (ui.TransferState.PAUSED if cfg.paused_transfers.get(user_id)
                 else ui.TransferState.RUNNING)
        text = ui.build_progress_snapshot_card(cfg.transfer_progress.get(user_id, {}), state)
        markup = ui.live_controls(state)
    elif cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor"):
        cards = cfg.monitor_msg_ids
        text = ui.build_monitor_card(cfg.monitor_progress.get(user_id, _MONITOR_START), "running")
        markup = ui.monitor_status_controls("running", user_id)
    elif _task_running(user_id, "prescan"):
        cards = cfg.prescan_msg_ids
        text = ui.build_prescan_card(cfg.prescan_progress.get(user_id, _PRESCAN_START))
        markup = ui.prescan_controls("running")
    else:
        return await _cb_go_home(client, query, user, user_id, data, answer)
    old = cards.get(user_id)
    cards[user_id] = msg.id      # before the edit, so a job update cannot slip in between
    await answer()
    msg = await _show(client, user_id, text, markup, msg)   # a new message if the edit failed
    cards[user_id] = msg.id
    if old and old != msg.id:   # the old card would sit frozen in the chat
        try:
            await client.delete_messages(user_id, old)
        except Exception:
            pass
    # a restart edits this card rather than posting another
    if cards is cfg.progress_msg_ids:
        await _set_marker(user_id, card_msg_id=msg.id)
    elif cards is cfg.monitor_msg_ids:
        try:
            await set_monitor_card(await _get_state_db({"_id": user_id}), msg.id)
        except Exception as e:
            cfg.logger.warning(f"[MON] Could not save the live sync card  user={user_id}  err={e}")


async def _cb_unknown(client, query, user, user_id, data, answer):
    await answer()


# ── Callback dispatch table ───────────────────────────────────────────────────
_CB_EXACT_HANDLERS = {
    "go_home":             _cb_go_home,
    "show_stats":          _cb_show_stats,
    "settings_menu":       _cb_settings_menu,
    "set_api_id":          _cb_set_field,
    "set_api_hash":        _cb_set_field,
    "set_bot_token":       _cb_set_field,
    "set_mongo_uri":       _cb_set_field,
    "set_target":          _cb_set_field,
    "explore_dbs":         _cb_explore_dbs,
    "explore_cols":        _cb_explore_cols,
    "speed_settings":      _cb_speed_settings,
    "wipe_data_confirm":   _cb_wipe_data_confirm,
    "wipe_confirmed":      _cb_wipe_confirmed,
    "start_transfer":      _cb_start_transfer,
    "ctrl_pause":          _cb_ctrl_pause,
    "ctrl_resume":         _cb_ctrl_resume,
    "ctrl_stop":           _cb_ctrl_stop,
    "reset_offset":        _cb_reset_offset,
    "monitor_menu":        _cb_monitor_menu,
    "monitor_start":       _cb_monitor_start,
    "monitor_stop":        _cb_monitor_stop,
    "prescan_channel":     _cb_prescan_channel,
    "prescan_stop":        _cb_prescan_stop,
    "admin_panel":         _cb_admin_panel,
    "setup_confirm_reset": _cb_setup_confirm_reset,
    # Screens added in the UI rebuild
    ui.CB_ADVANCED:        _cb_advanced_menu,
    ui.CB_RESET_YES:       _cb_reset_offset_yes,
    ui.CB_WIPE_AGAIN:      _cb_wipe_again,
    ui.CB_SETUP_ASK:       _cb_setup_ask,
    ui.CB_SHOW_LIVE:       _cb_show_live,
}

# Buttons that act on a running job. Any other button moves the user to another
# screen, so a live card it was tapped on is detached (the job stops editing it).
_LIVE_ACTIONS = {"ctrl_pause", "ctrl_resume", "ctrl_stop", "monitor_stop", "monitor_start",
                 "prescan_stop", "prescan_channel", "start_transfer", ui.CB_SHOW_LIVE}


def _detach_card(user_id: int, msg_id) -> None:
    for cards in (cfg.progress_msg_ids, cfg.monitor_msg_ids, cfg.prescan_msg_ids):
        if msg_id and cards.get(user_id) == msg_id:
            cards[user_id] = cfg.CARD_DETACHED

_CB_PREFIX_HANDLERS = [
    ("pick_db:", _cb_pick_db),
    ("pick_col:", _cb_pick_col),
    ("set_speed:", _cb_set_speed),
    ("xfer_resume:", _cb_xfer_resume),
]


def _resolve_cb_handler(data: str):
    handler = _CB_EXACT_HANDLERS.get(data)
    if handler is not None:
        return handler
    for prefix, prefix_handler in _CB_PREFIX_HANDLERS:
        if data.startswith(prefix):
            return prefix_handler
    if data in ui.HELP_PAGES:
        return _cb_help_page
    return _cb_unknown


async def _cb_handler_inner(client: Client, query: CallbackQuery) -> None:
    user_id  = query.from_user.id
    username = query.from_user.username
    data     = query.data
    user     = await get_or_create_user(user_id, username)

    async def answer(text: str = "", alert: bool = False):
        try: await query.answer(text, show_alert=alert)
        except Exception: pass

    handler = _resolve_cb_handler(data)
    if data not in _LIVE_ACTIONS and not data.startswith("xfer_resume:"):
        _detach_card(user_id, getattr(query.message, "id", None))
    await handler(client, query, user, user_id, data, answer)


# ── Background task tracking / launch locking ─────────────────────────────────
def _track_task(coro, user_id: int, kind: str) -> asyncio.Task:
    """Schedule coro as a tracked task so crashes are logged and shutdown can
    cancel + await every in-flight task instead of discarding it silently."""
    task_key = f"{kind}:{user_id}"
    existing = cfg.active_tasks.get(task_key)
    if existing is not None and not existing.done():
        if hasattr(coro, "close"):
            coro.close()
        raise RuntimeError(f"Task already running: {task_key}")
    task = asyncio.create_task(coro, name=f"{kind}-{user_id}")
    cfg.active_tasks[task_key] = task

    def _on_done(t: asyncio.Task, _key: str = task_key) -> None:
        if cfg.active_tasks.get(_key) is t:
            cfg.active_tasks.pop(_key, None)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            cfg.logger.error(
                f"[MAIN] Background task crashed  user={user_id}  "
                f"name={t.get_name()}  err={exc}")

    task.add_done_callback(_on_done)
    return task


def _task_running(user_id: int, kind: str) -> bool:
    task = cfg.active_tasks.get(f"{kind}:{user_id}")
    return bool(task and not task.done())


def _cancel_task(user_id: int, kind: str) -> bool:
    task = cfg.active_tasks.get(f"{kind}:{user_id}")
    if not task or task.done():
        return False
    task.cancel()
    return True


async def _remember_monitor(user_id: int, on: bool) -> None:
    """Save whether the user wants live sync on, so a restart can turn it back on.
    Only explicit user on/off changes it: a crash or shutdown leaves it as it was."""
    try:
        await update_user_field(user_id, "monitor_on", on)
    except Exception as e:
        cfg.logger.warning(f"[MON] Could not save the live sync setting  user={user_id}  err={e}")


async def _set_marker(user_id: int, **fields) -> None:
    """Save what the user wants for their transfer (paused, stopped), so a restart
    does not undo it. Best effort: a DB hiccup must not break the button."""
    try:
        await set_transfer_marker(await _get_state_db({"_id": user_id}), **fields)
    except Exception as e:
        cfg.logger.warning(f"[XFER] Could not save the transfer state  user={user_id}  err={e}")


def _blocking_operation(user_id: int) -> str | None:
    """Return the data operation that must finish before another can start."""
    if cfg.active_transfers.get(user_id):
        return "a transfer"
    if _task_running(user_id, "prescan"):
        return "the channel check"
    if cfg.active_monitors.get(user_id) or _task_running(user_id, "monitor"):
        return "live sync"
    return None


def _get_launch_lock(user_id: int) -> asyncio.Lock:
    """Per-user lock guarding the check-then-claim of active_transfers at
    transfer launch, so rapid double-taps on Start can't both pass the
    'already running?' check before either claims the slot."""
    lock = cfg.launch_locks.get(user_id)
    if lock is None:
        lock = cfg.launch_locks[user_id] = asyncio.Lock()
    return lock


# ── Internal launchers ────────────────────────────────────────────────────────
async def _launch_transfer(user: dict, then_monitor: bool = False) -> None:
    """Run a transfer. `then_monitor`: live sync was on before a restart cut this
    transfer off, so turn it back on once the transfer finishes."""
    user_id = user["_id"]
    try:
        worker  = await get_or_start_worker(user)
        source_db = await _get_user_db(user)
        state_db = await _get_state_db(user)
        await init_user_db(state_db)
        await run_transfer(worker, app, user, source_db, state_db)
        if then_monitor and not cfg.shutting_down:
            state = await load_state(state_db)
            if not state.get("running") and not state.get("last_id") and not state.get("offset"):
                cfg.logger.info(f"[BOOT] Transfer finished — turning live sync back on  user={user_id}")
                _track_task(_launch_monitor(user), user_id, "monitor")
    except Exception as e:
        cfg.logger.exception(f"[MAIN] Transfer launch error  user={user_id}  err={e}")
        cfg.active_transfers.pop(user_id, None)
        error_text = str(e)
        if "over your space quota" in error_text.lower() or "code': 8000" in error_text:
            status = (
                "MongoDB storage is full. No progress was lost. "
                "Free Atlas space, then press Continue again."
            )
        else:
            status = f"Could not start: {error_text[:140]}"
        progress = cfg.transfer_progress.get(user_id, {
            "count": 0,
            "total": 0,
            "elapsed": 0.0,
            "failed": 0,
        })
        progress["status"] = status
        msg_id = cfg.progress_msg_ids.pop(user_id, None)
        try:
            card_text = ui.build_progress_snapshot_card(
                progress, ui.TransferState.FAILED)
            controls = ui.live_controls(ui.TransferState.FAILED)
            if msg_id:
                await app.edit_message_text(
                    user_id, msg_id, card_text, reply_markup=controls)
            else:
                await app.send_message(user_id, card_text, reply_markup=controls)
        except Exception:
            pass
        cfg.transfer_progress.pop(user_id, None)


async def _launch_monitor(user: dict) -> None:
    user_id = user["_id"]
    try:
        if user_id not in cfg.monitor_msg_ids:
            card = await app.send_message(
                user_id,
                ui.build_monitor_card(_MONITOR_START, "starting"),
                reply_markup=ui.monitor_status_controls("starting", user_id),
            )
            cfg.monitor_msg_ids[user_id] = card.id
        worker  = await get_or_start_worker(user)
        source_db = await _get_user_db(user)
        state_db = await _get_state_db(user)
        await init_user_db(state_db)
        if cfg.monitor_msg_ids.get(user_id):
            try:   # a restart edits this card instead of posting a new one
                await set_monitor_card(state_db, cfg.monitor_msg_ids[user_id])
            except Exception as e:
                cfg.logger.warning(f"[MON] Could not save the card id  user={user_id}  err={e}")
        await run_monitor(worker, app, user, source_db, state_db)
    except asyncio.CancelledError:
        msg_id = cfg.monitor_msg_ids.get(user_id)
        if msg_id and not cfg.monitor_progress.get(user_id):
            try:
                stopped = {
                    "status": "Monitor stopped before startup completed",
                    "sent": 0,
                    "failed": 0,
                    "elapsed": 0.0,
                }
                await app.edit_message_text(
                    user_id, msg_id, ui.build_monitor_card(stopped, "stopped"),
                    reply_markup=ui.monitor_status_controls("stopped", user_id))
            except Exception:
                pass
        raise
    except Exception as e:
        cfg.logger.exception(f"[MAIN] Monitor launch error  user={user_id}  err={e}")
        cfg.active_monitors.pop(user_id, None)
        msg_id = cfg.monitor_msg_ids.get(user_id)
        if msg_id:
            try:
                failed = {
                    "status": "Monitor could not start",
                    "sent": 0,
                    "failed": 0,
                    "elapsed": 0.0,
                    "error": str(e),
                }
                await app.edit_message_text(
                    user_id, msg_id, ui.build_monitor_card(failed, "failed"),
                    reply_markup=ui.monitor_status_controls("failed", user_id))
            except Exception:
                pass
    finally:
        cfg.monitor_msg_ids.pop(user_id, None)
        cfg.monitor_progress.pop(user_id, None)


async def _launch_prescan(user: dict) -> None:
    user_id = user["_id"]
    try:
        # Publish a durable card before database setup so every potentially
        # slow phase is visible to the Telegram user.
        if user_id not in cfg.prescan_msg_ids:
            initial = {
                "phase": "Connecting to databases",
                "step": 0,
                "current": 0,
                "total": 0,
                "elapsed": 0.0,
            }
            card = await app.send_message(
                user_id,
                ui.build_prescan_card(initial),
                reply_markup=ui.prescan_controls("running"),
            )
            cfg.prescan_msg_ids[user_id] = card.id
        source_db = await _get_user_db(user)
        state_db = await _get_state_db(user)
        await init_user_db(state_db)
        await run_prescan(app, user, source_db, state_db)
    except asyncio.CancelledError:
        # run_prescan owns the terminal edit once entered. This branch covers
        # cancellation during the database-connection phase.
        msg_id = cfg.prescan_msg_ids.get(user_id)
        if msg_id and not cfg.prescan_progress.get(user_id):
            try:
                stopped = {
                    "phase": "Stopped by user before scanning began",
                    "step": 0,
                    "current": 0,
                    "total": 0,
                    "elapsed": 0.0,
                }
                await app.edit_message_text(
                    user_id, msg_id, ui.build_prescan_card(stopped, "stopped"),
                    reply_markup=ui.prescan_controls("stopped"))
            except Exception:
                pass
        raise
    except Exception as e:
        cfg.logger.exception(f"[MAIN] Prescan launch error  user={user_id}  err={e}")
        msg_id = cfg.prescan_msg_ids.get(user_id)
        if msg_id:
            try:
                failed = {
                    "phase": "Could not start pre-scan",
                    "step": 0,
                    "current": 0,
                    "total": 0,
                    "elapsed": 0.0,
                    "error": str(e),
                }
                await app.edit_message_text(
                    user_id, msg_id, ui.build_prescan_card(failed, "failed"),
                    reply_markup=ui.prescan_controls("failed"))
            except Exception:
                pass
    finally:
        cfg.prescan_msg_ids.pop(user_id, None)
        cfg.prescan_progress.pop(user_id, None)


# ── Helpers ───────────────────────────────────────────────────────────────────
async def _get_user_db(user: dict):
    """Return a Motor database handle for this user."""
    return await get_user_motor_db(user["mongo_uri"], user["db_name"], user_id=user["_id"])


async def _get_state_db(user: dict):
    """Return the host-owned runtime DB for this transfer tenant."""
    return await get_user_state_db(user["_id"])


async def _get_user_stats(user: dict) -> dict:
    try:
        source_db = await _get_user_db(user)
        state_db = await _get_state_db(user)
        return await get_stats(state_db, user["col_name"], source_db=source_db)
    except Exception:
        return {"total_files": 0, "sent_files": 0, "remaining": 0, "last_id": None}


def _mask(value: str | None, keep: int = 6) -> str:
    """Mask a sensitive string, showing only the first and last few chars."""
    if not value:
        return "❌ Not set"
    s = str(value)
    if len(s) <= keep * 2:
        return "•" * len(s)
    return s[:keep] + "•" * (len(s) - keep * 2) + s[-keep:]


# ══════════════════════════════════════════════════════════════════════════════
#  HEALTH SERVER
# ══════════════════════════════════════════════════════════════════════════════
async def start_health_server() -> None:
    async def health(request):
        active_t = sum(1 for v in cfg.active_transfers.values() if v)
        active_m = sum(1 for v in cfg.active_monitors.values()  if v)
        return web.Response(
            text=f"{ui.BRAND} | "
                 f"active_transfers={active_t} | "
                 f"active_monitors={active_m} | "
                 f"cached_workers={len(cfg.active_workers)}")

    # Pterodactyl/OptikLink inject the assigned port via PORT or SERVER_PORT —
    # never assume 8080 is free on a shared-host container.
    port = int(os.environ.get("PORT") or os.environ.get("SERVER_PORT") or 8080)

    wa = web.Application()
    wa.router.add_get("/", health)
    runner = web.AppRunner(wa)

    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        cfg.logger.info(f"[SYSTEM] Health server listening on :{port}")
    except OSError as e:
        # Address already in use / permission denied on this container — do
        # NOT crash the bot over a health-check endpoint. Log and move on.
        cfg.logger.warning(
            f"[SYSTEM] ⚠️ Health server failed to bind. Running bot without health port.  err={e}")
        try:
            await runner.cleanup()
        except Exception:
            pass


# ══════════════════════════════════════════════════════════════════════════════
#  BOOT AUTO-RESUME (interactive)
# ══════════════════════════════════════════════════════════════════════════════
async def _boot_auto_resume() -> None:
    """
    On every startup, scan every configured user's MongoDB for an unfinished
    transfer cursor (last_id ≠ null). Rather than silently relaunching the
    transfer, DM the owner an interactive Continue / Start Fresh prompt —
    the actual launch happens later from the `xfer_resume:*` callback below,
    once the user picks an option.

    The whole scan is wrapped defensively: a Mongo hiccup here must never
    raise out of this function, since main() awaits it *before* the parent
    bot settles into its listening state — an unhandled exception at this
    point would kill the process before it ever starts receiving /start.
    """
    try:
        users = await get_all_configured_users()
    except Exception as e:
        cfg.logger.error(f"[BOOT] Could not load configured users — skipping resume scan  err={e}")
        return

    cfg.logger.info(f"[BOOT] Scanning {len(users)} configured user(s) for unfinished transfers")

    prompted = 0
    for user in users:
        user_id = user["_id"]
        try:
            state_db = await _get_state_db(user)
            state = await load_state(state_db)
            running, paused = state.get("running"), state.get("paused")
            if running and not paused and await _auto_resume_transfer(user, state, state_db):
                await asyncio.sleep(1)
                continue
            has_cursor = bool(state.get("last_id") or state.get("offset"))
            # Ask when a transfer was paused, cut off too often, or left by an older
            # version (no marker). A transfer the user stopped (running=False) stays stopped.
            ask = running or (has_cursor and "running" not in state)
            if not ask:
                if user.get("monitor_on"):
                    # Live sync was on before the restart: turn it back on. It
                    # resumes from its saved checkpoint, so the downtime is covered.
                    cfg.logger.info(f"[BOOT] Turning live sync back on  user={user_id}")
                    card = await load_monitor_card(state_db)
                    if card:
                        cfg.monitor_msg_ids[user_id] = card   # edit the old card, no new message
                    _track_task(_launch_monitor(user), user_id, "monitor")
                    await asyncio.sleep(1)
                continue

            cfg.logger.info(f"[SYSTEM] ⏳ Waiting for user decision on auto-resume user={user_id}")
            monitor_note = ("\n\nLive sync was on. Turn it back on when the transfer is done."
                            if user.get("monitor_on") else "")
            head, why = (("A transfer is paused", "It was paused when the bot restarted. ")
                         if paused else
                         ("A transfer was cut off", "The bot restarted before the last transfer finished. "))
            await app.send_message(
                user_id,
                f"⚠️ **{ui.small_caps(head)}**\n\n{why}"
                f"What should it do?{monitor_note}",
                reply_markup=ui.resume_prompt_menu(user_id))
            prompted += 1
            await asyncio.sleep(1)   # stagger DMs to avoid Telegram flood limits
        except Exception as e:
            cfg.logger.error(f"[BOOT] Auto-resume prompt failed  user={user_id}  err={e}")

    if prompted:
        cfg.logger.info(f"[BOOT] {prompted} user(s) prompted for resume decision ⚡")
    else:
        cfg.logger.info("[BOOT] No unfinished transfers detected — clean boot")


_MAX_AUTO_RESUMES = 3   # restarts in a row with no file sent before asking the user


async def _auto_resume_transfer(user: dict, state: dict, state_db) -> bool:
    """Carry on a transfer that a restart cut off. Returns False when the user
    should be asked instead (it kept getting cut off without sending anything)."""
    user_id = user["_id"]
    tries = int(state.get("auto_resumes") or 0) + 1
    if tries > _MAX_AUTO_RESUMES:
        cfg.logger.warning(f"[BOOT] Transfer cut off {tries - 1} times without progress — asking  user={user_id}")
        await set_transfer_marker(state_db, running=False, auto_resumes=0)
        return False
    await set_transfer_marker(state_db, auto_resumes=tries)
    async with _get_launch_lock(user_id):
        if cfg.active_transfers.get(user_id):
            return True
        cfg.active_transfers[user_id] = True
        cfg.paused_transfers.pop(user_id, None)
    text = ui.build_progress_card(
        0, 0, 0.0, 0, ui.TransferState.RUNNING,
        status="The bot restarted. Carrying on where it stopped.")
    markup = ui.live_controls(ui.TransferState.RUNNING)
    card_id = None
    if state.get("card_msg_id"):
        try:   # reuse the old card so the chat does not fill up after restarts
            await app.edit_message_text(user_id, state["card_msg_id"], text, reply_markup=markup)
            card_id = state["card_msg_id"]
        except Exception as e:
            if "MESSAGE_NOT_MODIFIED" in str(e):
                card_id = state["card_msg_id"]
            else:
                cfg.logger.info(f"[BOOT] Old transfer card not editable, posting a new one  err={e}")
    if card_id is None:
        try:
            card_id = (await app.send_message(user_id, text, reply_markup=markup)).id
        except Exception as e:   # carry on without a card rather than leave the transfer claimed
            cfg.logger.warning(f"[BOOT] Could not post the transfer card  user={user_id}  err={e}")
    if card_id:
        cfg.progress_msg_ids[user_id] = card_id
    cfg.logger.info(f"[BOOT] Resuming a transfer cut off by a restart (try {tries})  user={user_id}")
    _track_task(_launch_transfer(user, then_monitor=bool(user.get("monitor_on"))),
                user_id, "transfer")
    return True


async def _cleanup_legacy_runtime_storage() -> None:
    """Remove disposable pre-scan collections left by older deployments.

    This runs before resume prompts, when no user operation can be active.
    Durable transfer cursors and ``c7_sent_ids`` are deliberately untouched.
    """
    try:
        users = await get_all_configured_users()
    except Exception as e:
        cfg.logger.warning(f"[DB] Runtime cleanup could not list users  err={e}")
        return

    cleaned = 0
    for user in users:
        user_id = user["_id"]
        try:
            state_db = await _get_state_db(user)
            await clear_channel_index(state_db)
            cleaned += 1
        except Exception as e:
            cfg.logger.warning(
                f"[DB] Runtime cleanup skipped  user={user_id}  err={e}")
    if cleaned:
        cfg.logger.info(
            f"[DB] Runtime cleanup checked {cleaned} user database(s); "
            "durable cursors and sent-ID ledgers preserved")


# ══════════════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════════════
async def _startup() -> None:
    """All initialisation that runs after the client is started."""
    await init_master_db()
    _track_task(run_user_motor_client_eviction_loop(),
                cfg.SYSTEM_TASK_MOTOR_EVICTION, "motor-eviction")
    cfg.logger.info("[SYSTEM] Started Motor client idle-eviction loop")
    await start_health_server()
    await _cleanup_legacy_runtime_storage()

    try:
        async with aiohttp.ClientSession() as _sess:
            _url = f"https://api.telegram.org/bot{cfg.PARENT_BOT_TOKEN}/deleteWebhook?drop_pending_updates=false"
            async with _sess.get(_url) as _resp:
                _body = await _resp.json()
                if _body.get("result"):
                    cfg.logger.info("[SYSTEM] Webhook cleared — updates will arrive via long-polling")
                else:
                    cfg.logger.warning(f"[SYSTEM] deleteWebhook returned unexpected body: {_body}")
    except Exception as _e:
        cfg.logger.warning(f"[SYSTEM] Could not clear webhook (non-fatal): {_e}")

    try:
        await app.set_bot_commands([
            BotCommand("start", "Home"),
            BotCommand("status", "Live numbers"),
            BotCommand("stop", "Stop what is running"),
            BotCommand("settings", "Change settings"),
            BotCommand("help", "How it works"),
        ])
    except Exception as e:
        cfg.logger.warning(f"[SYSTEM] Could not set the command menu (non-fatal): {e}")

    await _boot_auto_resume()
    cfg.logger.info("[SYSTEM] Listening for Telegram updates — idle()")


async def _run_main() -> None:
    """Run startup and idle while the event loop is already active.

    Pyrogram exposes sync-friendly wrappers around its async methods. Calling
    those wrappers before ``run_until_complete`` makes them consume their own
    coroutine and return ``None`` on newer Python versions. Keeping the whole
    lifecycle inside one running loop avoids that double execution.
    """
    cfg.logger.info("Starting parent bot client")
    await safe_start_client(app, "C7 ParentBot")
    cfg.logger.info(f"{ui.BRAND} online ⚡")
    await _startup()
    await idle()


_SHUTDOWN_GRACE = 8.0   # seconds a transfer gets to finish its current album


async def _shutdown() -> None:
    # Ask transfers to stop at the next album boundary (send + ledger complete),
    # so a restart never leaves a posted album unrecorded. They keep their
    # running marker and resume on the next start.
    cfg.shutting_down = True
    transfers = [t for k, t in cfg.active_tasks.items()
                 if k.startswith("transfer:") and not t.done()]
    for uid in list(cfg.active_transfers):
        cfg.active_transfers.pop(uid, None)   # paused flags stay: the transfer words its card by them
    if transfers:
        cfg.logger.info(f"Shutting down — letting {len(transfers)} transfer(s) finish their album")
        await asyncio.wait(transfers, timeout=_SHUTDOWN_GRACE)
    cfg.logger.info(
        f"Shutting down — cancelling {len(cfg.active_tasks)} tracked background task(s)")
    pending = list(cfg.active_tasks.values())
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    cfg.logger.info("Shutting down — stopping all worker clients")
    await stop_all_workers()
    close_all_user_motor_clients()
    if app.is_connected:
        cfg.logger.info("Stopping parent bot")
        await app.stop()


if __name__ == "__main__":
    # Use the event loop that already exists at import time — the same one
    # that Client.__init__ captured for app.loop and app.dispatcher.loop.
    # asyncio.run() always creates a *new* loop, which causes a loop mismatch:
    # Dispatcher.handler_worker tasks are created on the old (import-time) loop
    # and never run, so updates arrive but handlers are never invoked.
    _loop = asyncio.get_event_loop()
    try:
        _loop.run_until_complete(_run_main())
    except KeyboardInterrupt:
        pass
    finally:
        _loop.run_until_complete(_shutdown())
        _loop.close()
