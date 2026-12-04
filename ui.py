"""
ui.py — screen text, inline keyboards and live status cards (Zev style)

Fancy fonts are for headers and labels only; numbers, names and IDs stay plain.
Button colours: green = main action, blue = navigation, red = erases or stops.
"""
from __future__ import annotations

import math
import os
from enum import Enum

from pyrogram.enums import ButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config as cfg

BRAND = os.getenv("BOT_NAME", "").strip() or "Zev Transfer"

def contact_url(value: str) -> str:
    """A @username or a full link, as a button URL."""
    return value if value.startswith("http") else "https://t.me/" + value.lstrip("@")


# Change it in your .env so people reach you and not the author.
CONTACT_URL = contact_url(os.getenv("CONTACT_LINK", "").strip() or "https://t.me/meencurry")

GO, NAV, RED = ButtonStyle.SUCCESS, ButtonStyle.PRIMARY, ButtonStyle.DANGER

# Callback data for screens added in the rebuild (older ones stay inline literals).
CB_ADVANCED   = "advanced_menu"
CB_RESET_YES  = "reset_offset_yes"
CB_WIPE_AGAIN = "wipe_again"
CB_SETUP_ASK  = "setup_ask"
CB_SHOW_LIVE  = "show_live"     # turn this message back into the running job's live card

_SMALL_CAPS = dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ"))


def small_caps(s: str) -> str:
    return "".join(_SMALL_CAPS.get(c.lower(), c) for c in s)


def bold(s: str) -> str:
    """Sans-serif bold letters and digits: 'Zev' -> 𝗭𝗲𝘃."""
    out = []
    for c in s:
        if "A" <= c <= "Z":
            c = chr(0x1D5D4 + ord(c) - 65)
        elif "a" <= c <= "z":
            c = chr(0x1D5EE + ord(c) - 97)
        elif "0" <= c <= "9":
            c = chr(0x1D7EC + ord(c) - 48)
        out.append(c)
    return "".join(out)


def _plain(value) -> str:
    """Drop markdown markers from engine/user text so it cannot break the card."""
    return str(value).replace("**", "").replace("__", "").replace("`", "'")


def _btn(text: str, data: str, style=None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data, style=style)


def _header(icon: str, title: str) -> str:
    return f"{icon} **{small_caps(title)}**"


class TransferState(str, Enum):
    """Transfer/card status vocabulary. Inherits str so every existing
    ==/in/dict-key comparison against a plain string literal keeps working
    unchanged whether callers pass a member or a raw string."""
    RUNNING = "running"
    PAUSED  = "paused"
    STOPPED = "stopped"
    DONE    = "done"
    FAILED  = "failed"


# ══════════════════════════════════════════════════════════════════════════════
#  PROGRESS CARD HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _progress_bar(pct: float, width: int = 12) -> str:
    filled = max(0, min(width, int(round(pct / 100 * width))))
    return "▰" * filled + "▱" * (width - filled)


def _fmt_eta(seconds: float) -> str:
    if seconds <= 0 or not math.isfinite(seconds):
        return "working it out…"
    d = int(seconds // 86400)
    h = int((seconds % 86400) // 3600)
    m = int((seconds % 3600) // 60)
    parts: list[str] = []
    if d: parts.append(f"{d} day{'s' if d != 1 else ''}")
    if h: parts.append(f"{h} h")
    if m or not parts: parts.append(f"{m} min")
    return "about " + " ".join(parts)


def _fmt_elapsed(seconds: float) -> str:
    d = int(seconds // 86400)
    h = int((seconds % 86400) // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if d: return f"{d}d {h}h {m}m"
    if h: return f"{h}h {m}m {s}s"
    if m: return f"{m}m {s}s"
    return f"{s}s"


_TRANSFER_HEADERS = {
    "running": ("📤", "Sending missing files"),
    "paused":  ("⏸", "Paused"),
    "stopped": ("⏹", "Stopped — your place is saved"),
    "done":    ("✅", "Done"),
    "failed":  ("❌", "Stopped by a problem"),
    "restarting": ("♻️", "Paused for a bot restart"),
}


def build_progress_card(
        count:   int,
        total:   int,
        elapsed: float,
        failed:  int = 0,
        state:   TransferState | str = TransferState.RUNNING,
        *,
        sent: int | None = None,
        skipped: int = 0,
        send_total: int | None = None,
        delivery_rate: float | None = None,
        eta_seconds: float | None = None,
        status: str | None = None,
) -> str:
    """Build the live transfer card. state: running|paused|stopped|done|failed."""
    lines = [_header(*_TRANSFER_HEADERS.get(state, _TRANSFER_HEADERS["running"]))]
    live = state in ("running", "paused")

    if total == 0:
        lines += [f"`{_progress_bar(0)}`", "Getting ready…"]
        if not live:
            lines.append(f"Took: **{_fmt_elapsed(elapsed)}**")
        if status:
            lines.append(f"__{_plain(status)}__")
        return "\n".join(lines)

    # Duplicate skips can run at thousands per second, so the ETA comes from
    # real Telegram sends (delivery_rate), never from count / elapsed.
    detailed = sent is not None and send_total is not None
    if detailed:
        done = min(send_total, max(0, sent) + max(0, failed))
        pct = (done / send_total * 100) if send_total else 100.0
        rate = max(0.0, delivery_rate or 0.0)
        eta_secs = eta_seconds or 0.0
        lines += [
            f"`{_progress_bar(pct)}`  **{pct:.0f}%**",
            f"Sent: **{max(0, sent):,}** of **{send_total:,}**",
            f"Checked: **{count:,}** of **{total:,}**",
            f"Speed: **{rate * 60:.0f}** files a minute" if rate > 0
            else "Speed: working it out…",
        ]
    else:
        pct = count / total * 100
        rate = count / elapsed if elapsed > 0 else 0.0
        eta_secs = (total - count) / rate if rate > 0 else 0.0
        lines += [
            f"`{_progress_bar(pct)}`  **{pct:.0f}%**",
            f"Checked: **{count:,}** of **{total:,}**",
        ]

    if live:
        lines.append(f"Time left: **{_fmt_eta(eta_secs)}**")
    lines.append(f"{'Running' if live else 'Took'}: **{_fmt_elapsed(elapsed)}**")
    lines.append(f"Problems: **{failed:,}**" if failed else "Problems: none")
    if status:
        lines.append(f"__{_plain(status)}__")
    return "\n".join(lines)


def build_progress_snapshot_card(
        progress: dict,
        state: TransferState | str = TransferState.RUNNING,
) -> str:
    """Render a transfer snapshot shared by live edits and control buttons."""
    return build_progress_card(
        progress.get("count", 0),
        progress.get("total", 0),
        progress.get("elapsed", 0.0),
        progress.get("failed", 0),
        state,
        sent=progress.get("sent"),
        skipped=progress.get("skipped", 0),
        send_total=progress.get("send_total"),
        delivery_rate=progress.get("delivery_rate"),
        eta_seconds=progress.get("eta_seconds"),
        status=progress.get("status"),
    )


def build_prescan_card(progress: dict, state: str = "running") -> str:
    """Render the live three-stage channel check card."""
    headers = {
        "running": ("🔎", "Checking the channel"),
        "stopped": ("⏹", "Channel check stopped"),
        "done":    ("✅", "Channel check done"),
        "failed":  ("❌", "Channel check failed"),
    }
    current = max(0, int(progress.get("current", 0) or 0))
    total = max(0, int(progress.get("total", 0) or 0))
    pct = min(100.0, current / total * 100) if total else 0.0
    step = int(progress.get("step", 0) or 0)
    elapsed = float(progress.get("elapsed", 0.0) or 0.0)
    lines = [
        _header(*headers.get(state, headers["running"])),
        f"__{_plain(progress.get('phase', 'Getting ready…'))}__",
    ]
    if step:
        lines.append(f"Step: **{step} of 3**")
    if total:
        lines.append(f"`{_progress_bar(pct)}`  **{pct:.0f}%**  ({current:,} of {total:,})")
    elif current:
        lines.append(f"Done so far: **{current:,}**")

    for key, label in (("messages", "Channel posts read"), ("keys", "Files found in channel"),
                       ("checked", "Database files checked"), ("skippable", "Already in channel"),
                       ("fresh", "Still to send")):
        if progress.get(key) is not None:
            lines.append(f"{label}: **{int(progress[key]):,}**")
    if progress.get("error"):
        lines.append(f"⚠️ Reason: {str(progress['error'])[:180]}")
    lines.append(f"Running: **{_fmt_elapsed(elapsed)}**")
    if state == "running" and step == 1:
        lines.append("__Telegram may pause the check for a moment now and then.__")
    return "\n".join(lines)


def build_monitor_card(progress: dict, state: str = "running") -> str:
    """Render the persistent live-sync card."""
    headers = {
        "running":  ("🟢", "Live sync is on"),
        "starting": ("⏳", "Live sync is starting"),
        "waiting":  ("⏳", "Live sync is waiting"),
        "stopped":  ("⚪", "Live sync is off"),
        "failed":   ("❌", "Live sync stopped by a problem"),
    }
    lines = [
        _header(*headers.get(state, headers["running"])),
        f"__{_plain(progress.get('status', 'Getting ready…'))}__",
        f"Sent: **{int(progress.get('sent', 0) or 0):,}**",
        f"Problems: **{int(progress.get('failed', 0) or 0):,}**",
        f"Running: **{_fmt_elapsed(float(progress.get('elapsed', 0.0) or 0.0))}**",
    ]
    if progress.get("error"):
        lines.append(f"⚠️ Reason: {str(progress['error'])[:180]}")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
#  SCREENS
# ══════════════════════════════════════════════════════════════════════════════

def _running(user_id: int, kind: str) -> bool:
    task = cfg.active_tasks.get(f"{kind}:{user_id}")
    return bool(task and not task.done())


def _monitor_on(user_id: int) -> bool:
    return bool(cfg.active_monitors.get(user_id)) or _running(user_id, "monitor")


def home_card_text(stats: dict, user_id: int) -> str:
    left = stats["remaining"]
    if cfg.paused_transfers.get(user_id):
        transfer = "⏸ Transfer: paused"
    elif cfg.active_transfers.get(user_id):
        transfer = "📤 Transfer: sending now"
    elif _running(user_id, "prescan"):
        transfer = "🔎 Channel check: running"
    else:
        transfer = "⚪ Transfer: idle"
    lines = [
        f"🗄 **{bold(BRAND)}**",
        small_caps("All files are in the channel") + " ✅" if left == 0
        else small_caps(f"{left:,} files still to send"),
        "",
        f"📦 In database: **{stats['total_files']:,}**",
        f"✅ Sent to channel: **{stats['sent_files']:,}**",
        f"⏳ Left to send: **{left:,}**",
        "",
        "🟢 Live sync: on" if _monitor_on(user_id) else "⚪ Live sync: off",
        transfer,
    ]
    return "\n".join(lines)


def home_menu(user_id: int) -> InlineKeyboardMarkup:
    busy = (cfg.active_transfers.get(user_id) or _monitor_on(user_id)
            or _running(user_id, "prescan"))
    rows = [
        [_btn("▶ Send missing files", "start_transfer", GO)],
        [_btn("🟢 Live sync: on — tap to turn off", "monitor_stop", RED)
         if _monitor_on(user_id) else _btn("⚪ Live sync: off — tap to turn on", "monitor_start", GO)],
        [_btn("🔄 Refresh", "go_home", NAV), _btn("⚙️ Settings", "settings_menu", NAV)],
        [_btn("❓ Help", "help_1", NAV), InlineKeyboardButton("✉️ Contact", url=CONTACT_URL)],
    ]
    if busy:
        rows.append([_btn("📊 Show progress", CB_SHOW_LIVE, NAV),
                     _btn("⏹ Stop everything", "ctrl_stop", RED)])
    if user_id == cfg.HOST_ADMIN_ID:
        rows.append([_btn("🛠 Admin", "admin_panel", NAV)])
    return InlineKeyboardMarkup(rows)


def settings_text(user: dict) -> str:
    db, col = user.get("db_name") or "—", user.get("col_name") or "—"
    return "\n".join([
        _header("⚙️", "Settings"),
        f"📂 Source: `{_plain(db)} › {_plain(col)}`",
        f"📡 Channel: `{_plain(user.get('target') or '—')}`",
        f"🤖 Sender bot: **{'set' if user.get('bot_token') else 'not set'}**",
        f"⚡ Speed: **{_speed_name(user.get('speed_delay', 3.5))}**",
        "",
        "Tap what you want to change.",
    ])


def settings_menu(user: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("📂 Source", "explore_dbs", NAV), _btn("📡 Channel", "set_target", NAV)],
        [_btn("🤖 Sender bot", "set_bot_token", NAV), _btn("⚡ Speed", "speed_settings", NAV)],
        [_btn("🧰 Advanced", CB_ADVANCED, NAV)],
        [_btn("⬅ Back", "go_home", NAV)],
    ])


ADVANCED_TEXT = (
    f"{_header('🧰', 'Advanced')}\n"
    "Rarely needed. The red buttons ask before they do anything."
)


def advanced_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("🔑 API ID & hash", "set_api_id", NAV), _btn("🗄 MongoDB link", "set_mongo_uri", NAV)],
        [_btn("🔎 Check channel first", "prescan_channel", NAV)],
        [_btn("↩ Start from the beginning", "reset_offset", RED)],
        [_btn("🧹 Erase sent history", "wipe_data_confirm", RED)],
        [_btn("🔧 Run setup again", CB_SETUP_ASK, RED)],
        [_btn("⬅ Back", "settings_menu", NAV)],
    ])


def live_controls(state: TransferState | str) -> InlineKeyboardMarkup:
    """Buttons on the live transfer card."""
    if state == "paused":
        return InlineKeyboardMarkup([[
            _btn("▶ Resume", "ctrl_resume", GO), _btn("⏹ Stop", "ctrl_stop", RED)]])
    if state in ("stopped", "done", "failed", "restarting"):
        return InlineKeyboardMarkup([[_btn("🏠 Home", "go_home", NAV)]])
    return InlineKeyboardMarkup([[
        _btn("⏸ Pause", "ctrl_pause", NAV), _btn("⏹ Stop", "ctrl_stop", RED)]])


def back_button(target: str = "settings_menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("⬅ Back", target, NAV)]])


def monitor_menu(user_id: int) -> InlineKeyboardMarkup:
    on = _monitor_on(user_id)
    return InlineKeyboardMarkup([
        [_btn("⏹ Turn off live sync", "monitor_stop", RED) if on
         else _btn("🟢 Turn on live sync", "monitor_start", GO)],
        [_btn("🏠 Home", "go_home", NAV)],
    ])


def monitor_status_controls(state: str, user_id: int) -> InlineKeyboardMarkup:
    if state in ("starting", "running", "waiting"):
        return InlineKeyboardMarkup([[
            _btn("⏹ Turn off", "monitor_stop", RED), _btn("🏠 Home", "go_home", NAV)]])
    return InlineKeyboardMarkup([[
        _btn("🟢 Turn on again", "monitor_start", GO), _btn("🏠 Home", "go_home", NAV)]])


def prescan_controls(state: str = "running") -> InlineKeyboardMarkup:
    if state == "running":
        return InlineKeyboardMarkup([[
            _btn("⏹ Stop check", "prescan_stop", RED), _btn("🏠 Home", "go_home", NAV)]])
    return InlineKeyboardMarkup([[
        _btn("🏠 Home", "go_home", NAV), _btn("🔎 Check again", "prescan_channel", NAV)]])


def _pick_menu(names: list[str], icon: str, prefix: str, back: str) -> InlineKeyboardMarkup:
    rows = [[_btn(f"{icon} {n}", f"{prefix}{n}", NAV) for n in names[i:i + 2]]
            for i in range(0, len(names), 2)]
    rows.append([_btn("⬅ Back", back, NAV)])
    return InlineKeyboardMarkup(rows)


def db_list_menu(db_names: list[str]) -> InlineKeyboardMarkup:
    return _pick_menu(db_names, "📂", "pick_db:", "settings_menu")


def col_list_menu(col_names: list[str]) -> InlineKeyboardMarkup:
    return _pick_menu(col_names, "📜", "pick_col:", "explore_dbs")


SPEEDS = {5.5: "Safe", 3.5: "Normal", 2.5: "Fast"}


def _speed_name(value) -> str:
    value = float(value)
    return f"{SPEEDS[value]} ({value:g} s)" if value in SPEEDS else f"Custom ({value:g} s)"


def speed_menu(current: float) -> InlineKeyboardMarkup:
    row = [_btn(f"{'✅ ' if float(current) == v else ''}{name} {v:g}s", f"set_speed:{v}",
                GO if float(current) == v else NAV)
           for v, name in SPEEDS.items()]
    return InlineKeyboardMarkup([row, [_btn("⬅ Back", "settings_menu", NAV)]])


SPEED_TEXT = (
    f"{_header('⚡', 'Speed')}\n"
    "How long to wait between sends.\n"
    "Safe is slowest. Fast risks Telegram making the bot wait."
)


def wipe_confirm_menu() -> InlineKeyboardMarkup:
    """First erase confirm; the second screen does the actual erase."""
    return InlineKeyboardMarkup([[
        _btn("⬅ Cancel", CB_ADVANCED, NAV), _btn("🧹 Erase", CB_WIPE_AGAIN, RED)]])


def wipe_final_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_btn("⬅ No, keep it", CB_ADVANCED, NAV)],
        [_btn("Yes, erase for good", "wipe_confirmed", RED)],
    ])


def reset_confirm_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        _btn("⬅ Cancel", CB_ADVANCED, NAV), _btn("↩ Start over", CB_RESET_YES, RED)]])


def setup_confirm_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        _btn("⬅ Cancel", "go_home", NAV), _btn("🔧 Yes, clear and restart", "setup_confirm_reset", RED)]])


def resume_prompt_menu(user_id: int) -> InlineKeyboardMarkup:
    """
    Boot-time prompt shown when an interrupted transfer is detected for
    `user_id`. callback_data embeds the owning user_id so cb_handler can
    verify the tap came from the transfer's actual owner before acting.
    """
    return InlineKeyboardMarkup([
        [_btn("▶ Continue where it stopped", f"xfer_resume:continue:{user_id}", GO)],
        [_btn("↩ Start from the beginning (no repeats)", f"xfer_resume:fresh:{user_id}", NAV)],
    ])


HELP_PAGES = {
    "help_1": (
        f"{_header('❓', 'How it works')}\n"
        "The bot reads the files listed in your MongoDB collection and posts them "
        "to your channel through your sender bot. It remembers what it sent, so "
        "nothing is posted twice.\n\n"
        "▶ **Send missing files**: posts everything not yet in the channel.\n"
        "🟢 **Live sync**: posts new files as soon as they are added.\n"
        "⚙️ **Settings**: source, channel, sender bot and speed.\n\n"
        "**Commands**\n"
        "/start · home\n/status · live numbers\n/stop · stop what is running\n"
        "/settings · change settings\n/help · this page\n\n"
        "**Setting up**\n"
        "1. API ID and hash: [my.telegram.org](https://my.telegram.org) → App configuration.\n"
        "2. Sender bot: make one in @BotFather and add it as admin in your channel.\n"
        "3. MongoDB link: [MongoDB Atlas](https://cloud.mongodb.com) → Connect → Drivers.\n"
        "4. Channel: forward a channel post to @userinfobot to get its ID (starts with -100)."
    ),
}


def help_nav(page_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("🏠 Home", "go_home", NAV),
                                  InlineKeyboardButton("✉️ Contact", url=CONTACT_URL)]])
