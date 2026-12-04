"""
monitor.py — live MongoDB change-stream monitor
Multi-user mode: accepts user_cfg dict and a Motor db handle.
"""
from __future__ import annotations

import asyncio
import time

from pyrogram import Client
from pyrogram.errors import FloodWait

import config as cfg
import target_resolve
import ui
from source_docs import get_file_id
from user_db import (
    clear_monitor_resume_token,
    filter_already_sent,
    load_monitor_resume_token,
    mark_as_sent,
    save_monitor_resume_token,
    set_monitor_card,
)

L = cfg.logger
_UI_EDIT_INTERVAL = 10.0
_FAIL_DM_INTERVAL = 600.0   # at most one "files not posted" message per 10 min


async def _notify(admin_app: Client, user_id: int, text: str, markup=None) -> None:
    """Best-effort direct message to the owner."""
    try:
        await admin_app.send_message(user_id, text, reply_markup=markup)
    except Exception as e:
        L.warning(f"[MON] Could not message the owner  err={e}  user={user_id}")


def _not_posted_text(names: list[str]) -> str:
    shown = "\n".join(f"• `{ui._plain(n)[:60]}`" for n in names[:5])
    more = f"\n…and {len(names) - 5} more" if len(names) > 5 else ""
    return (f"⚠️ **{ui.small_caps('Live sync could not post')} {len(names)} "
            f"{'file' if len(names) == 1 else 'files'}**\n\n{shown}{more}\n\n"
            "They are not marked as sent. Turn off live sync, then tap "
            "**Send missing files** to post them.")


async def _edit_status(admin_app: Client, user_id: int, progress: dict,
                       state: str = "running", state_db=None) -> None:
    """Best-effort update of the monitor's persistent Telegram card."""
    cfg.monitor_progress[user_id] = dict(progress)
    msg_id = cfg.monitor_msg_ids.get(user_id)
    if msg_id == cfg.CARD_DETACHED and state != "failed":
        return          # the user moved to another screen; a failure still gets a message
    text = ui.build_monitor_card(progress, state)
    markup = ui.monitor_status_controls(state, user_id)
    if msg_id:
        try:
            await admin_app.edit_message_text(user_id, msg_id, text, reply_markup=markup)
            return
        except Exception as e:
            if "MESSAGE_ID_INVALID" not in str(e):   # card deleted: post a new one below
                return
    try:
        msg = await admin_app.send_message(user_id, text, reply_markup=markup)
        cfg.monitor_msg_ids[user_id] = msg.id
    except Exception:
        return
    if state_db is not None:   # so the next restart edits this card instead of posting another
        try:
            await set_monitor_card(state_db, msg.id)
        except Exception as e:
            L.warning(f"[MON] Could not save the live sync card  err={e}  user={user_id}")

_CS_NOT_SUPPORTED_MARKERS = (
    "The $changeStream stage is only supported on replica sets",
    "not supported",
    "ChangeStreamHistoryLost",
    "CommandNotFound",
    "Unrecognized pipeline stage",
    "does not support change streams",
)


def _is_cs_not_supported(err: Exception) -> bool:
    msg = str(err).lower()
    return any(m.lower() in msg for m in _CS_NOT_SUPPORTED_MARKERS)


async def run_monitor(
        worker:    Client,
        admin_app: Client,
        user_cfg:  dict,
        source_db,
        state_db=None,
) -> None:
    """
    Live monitor — watches MongoDB for new inserts and forwards to target.
    `user_cfg` keys used: db_name, col_name, target, _id.
    """
    user_id  = user_cfg["_id"]
    admin_id = user_id
    if state_db is None:
        raise RuntimeError("Host-owned state database is required")

    async def _edit(*a, **k):
        await _edit_status(*a, state_db=state_db, **k)

    if cfg.active_monitors.get(user_id):
        L.warning(f"[MON] Monitor already running  user={user_id}")
        return

    cfg.active_monitors[user_id] = True
    counters = {"sent": 0, "failed": 0}
    unreported: list[str] = []      # failed file names not yet told to the owner
    told: set = set()               # file_ids already reported (a replay can fail again)
    last_fail_dm = -_FAIL_DM_INTERVAL

    async def _report_failed(force: bool = False) -> None:
        nonlocal last_fail_dm
        if unreported and (force or time.monotonic() - last_fail_dm >= _FAIL_DM_INTERVAL):
            await _notify(admin_app, user_id, _not_posted_text(unreported))
            unreported.clear()
            last_fail_dm = time.monotonic()
    started_at = time.monotonic()
    terminal_state = "stopped"
    progress = {
        "status": "Resolving target channel",
        "sent": 0,
        "failed": 0,
        "elapsed": 0.0,
    }

    def _progress(status: str | None = None, **updates) -> dict:
        if status is not None:
            progress["status"] = status
        progress.update(updates)
        progress["sent"] = counters["sent"]
        progress["failed"] = counters["failed"]
        progress["elapsed"] = time.monotonic() - started_at
        return dict(progress)

    try:
        await _edit(admin_app, user_id, _progress(), "starting")
        # ── Resolve target channel ────────────────────────────────────────────
        target = str(user_cfg["target"])
        target_id = await target_resolve.resolve_target_chat_id(worker, target)

        col_name = user_cfg["col_name"]

        # ── Check Change Streams support ──────────────────────────────────────
        # user_db is already connected to the right database — reuse its client.
        L.info(f"[MON] Checking Change Streams support  user={user_id}")
        await _edit(
            admin_app, user_id,
            _progress("Checking MongoDB Change Streams support"),
            "starting")
        cs_supported      = False
        cs_check_attempts = 2

        for attempt in range(cs_check_attempts):
            try:
                async with source_db[col_name].watch(
                        [{"$match": {"operationType": "insert"}}]):
                    pass
                cs_supported = True
                break
            except Exception as cs_err:
                if _is_cs_not_supported(cs_err):
                    L.error(f"[MON] Change Streams not supported  err={cs_err}  user={user_id}")
                    break
                L.warning(f"[MON] CS check attempt {attempt+1} transient fail — retrying  "
                           f"err={cs_err}  user={user_id}")
                if attempt < cs_check_attempts - 1:
                    await asyncio.sleep(3)

        if not cs_supported:
            L.error(f"[MON] Change Streams unavailable — monitor blocked  user={user_id}")
            cfg.active_monitors.pop(user_id, None)
            terminal_state = "failed"
            await _edit(admin_app, user_id, _progress(
                "Monitor cannot start",
                error=("Change Streams are unavailable. Check that the source "
                       "is an Atlas/replica-set database and the user has permission."),
            ), "failed")
            return

        col = source_db[col_name]
        L.info(f"[MON] Monitor started  col={user_cfg['db_name']}.{col_name}  "
               f"target={target_id}  user={user_id}")

        pipeline     = [{"$match": {"operationType": "insert"}}]
        resume_token = await load_monitor_resume_token(state_db)
        if resume_token:
            L.info(f"[MON] Resuming from persisted checkpoint  user={user_id}")
        await _edit(
            admin_app, user_id,
            _progress("Watching MongoDB for new files"),
            "running")
        last_ui_edit = 0.0

        while cfg.active_monitors.get(user_id):
            try:
                kw = {"full_document": "whenAvailable"}
                if resume_token:
                    kw["resume_after"] = resume_token

                async with col.watch(pipeline, **kw) as stream:
                    async for change in stream:
                        if not cfg.active_monitors.get(user_id):
                            break

                        doc     = change.get("fullDocument") or {}
                        file_id = get_file_id(doc)
                        caption = doc.get("caption") or doc.get("file_name", "New File")
                        next_token = stream.resume_token

                        if not file_id:
                            await save_monitor_resume_token(state_db, next_token)
                            resume_token = next_token
                            continue

                        if await filter_already_sent(state_db, [file_id]):
                            await save_monitor_resume_token(state_db, next_token)
                            resume_token = next_token
                            continue

                        async def _send(fid=file_id, cap=caption):
                            try:
                                await worker.send_cached_media(
                                    chat_id=target_id, file_id=str(fid),
                                    caption=f"<code>{cap}</code>")
                            except FloodWait:
                                raise
                            except Exception:
                                await worker.send_document(
                                    chat_id=target_id, document=str(fid),
                                    caption=f"<code>{cap}</code>")

                        async def _deliver(fid=file_id):
                            """Send once, then ledger. FloodWait waits (max 3) without
                            using a transient attempt; other errors retry twice. Once
                            Telegram accepted the file only the ledger write repeats —
                            a re-send would post a duplicate."""
                            floods = attempts = 0
                            while True:
                                try:
                                    await _send()
                                    break
                                except FloodWait as fw:
                                    floods += 1
                                    if floods > 3:
                                        raise
                                    L.warning(f"[MON] FloodWait {fw.value}s  file_id={fid}  user={user_id}")
                                    await _edit(
                                        admin_app, user_id,
                                        _progress(f"Telegram rate limit — retrying in {fw.value + 3}s"),
                                        "waiting")
                                    await asyncio.sleep(fw.value + 3)
                                except Exception as de:
                                    attempts += 1
                                    if attempts >= 3:
                                        raise
                                    L.warning(f"[MON] Send attempt {attempts} failed; retrying  "
                                              f"file_id={fid}  err={de}  user={user_id}")
                                    await asyncio.sleep(2 * attempts)
                            delay = 2
                            while not await mark_as_sent(state_db, [fid]):
                                if not cfg.active_monitors.get(user_id):
                                    raise RuntimeError("Monitor stopped before the sent file was ledgered")
                                L.error(f"[MON] Sent but not ledgered — retrying in {delay}s  "
                                        f"file_id={fid}  user={user_id}")
                                await asyncio.sleep(delay)
                                delay = min(delay * 2, 60)

                        try:
                            await _deliver()
                        except FloodWait as fw:
                            # Still limited after 3 waits: skip it (not ledgered, so a
                            # later /transfer recovers it) but honour the wait first.
                            counters["failed"] += 1
                            if file_id not in told:
                                told.add(file_id)
                                unreported.append(str(caption))
                            await _report_failed()
                            L.warning(f"[MON] FloodWait persisted — file skipped  "
                                      f"file_id={file_id}  wait={fw.value}s  user={user_id}")
                            await _edit(
                                admin_app, user_id,
                                _progress(f"Telegram rate limit — pausing {fw.value + 3}s",
                                          error=f"FloodWait {fw.value}s"),
                                "waiting")
                            await asyncio.sleep(fw.value + 3)
                            continue
                        except Exception as se:
                            counters["failed"] += 1
                            if file_id not in told:
                                told.add(file_id)
                                unreported.append(str(caption))
                            await _report_failed()
                            L.warning(f"[MON] Send failed  file_id={file_id}  "
                                      f"err={se}  user={user_id}")
                            await _edit(
                                admin_app, user_id,
                                _progress("Watching MongoDB for new files",
                                          error=str(se)),
                                "running")
                            continue

                        # Delivered and ledgered: count it before the checkpoint so a
                        # token-save hiccup cannot mislabel a delivered file as failed.
                        counters["sent"] += 1
                        await _report_failed()
                        resume_token = next_token
                        try:
                            await save_monitor_resume_token(state_db, next_token)
                        except Exception as te:
                            L.warning(f"[MON] Resume token not saved (file is ledgered)  "
                                      f"err={te}  user={user_id}")
                        L.info(f"[MON] Doc forwarded  file_id={file_id}  "
                               f"total_sent={counters['sent']}  user={user_id}")
                        now = time.monotonic()
                        if now - last_ui_edit >= _UI_EDIT_INTERVAL:
                            await _edit(
                                admin_app, user_id,
                                _progress("Watching MongoDB for new files"),
                                "running")
                            last_ui_edit = now

                # Stream ended without an error (cursor closed): pause before
                # re-opening so a dead cursor cannot make this loop spin.
                await asyncio.sleep(1)

            except asyncio.CancelledError:
                raise
            except Exception as stream_err:
                if not cfg.active_monitors.get(user_id):
                    break
                if "changestreamhistorylost" in str(stream_err).lower():
                    await clear_monitor_resume_token(state_db)
                    resume_token = None
                    L.error(
                        f"[MON] Resume history expired; checkpoint cleared. "
                        f"Run a reconciliation transfer to recover the gap  user={user_id}")
                    await _notify(
                        admin_app, user_id,
                        f"⚠️ **{ui.small_caps('Live sync lost its place')}**\n\n"
                        "MongoDB no longer has the history from while live sync was "
                        "offline, so files added in that time may be missing. Live sync "
                        "carries on with new files.\n\nTo catch up, turn off live sync, "
                        "tap **Send missing files**, then turn live sync back on.",
                        ui.monitor_status_controls("running", user_id))
                L.warning(f"[MON] Stream dropped — reconnecting in 5s  "
                           f"err={stream_err}  user={user_id}")
                await _edit(
                    admin_app, user_id,
                    _progress("MongoDB stream disconnected — reconnecting in 5s",
                              error=str(stream_err)),
                    "waiting")
                await asyncio.sleep(5)
                L.info(f"[MON] Stream reconnected  user={user_id}")
                progress.pop("error", None)
                await _edit(
                    admin_app, user_id,
                    _progress("Watching MongoDB for new files"),
                    "running")

    except asyncio.CancelledError:
        L.info(f"[MON] Monitor cancelled  user={user_id}")
        terminal_state = "stopped"
        raise
    except Exception as e:
        L.exception(f"[MON] Monitor error  err={e}  user={user_id}")
        terminal_state = "failed"
        progress["error"] = str(e)
    finally:
        cfg.active_monitors.pop(user_id, None)
        await _report_failed(force=True)
        L.info(f"[MON] Monitor stopped  sent={counters['sent']}  "
               f"failed={counters['failed']}  user={user_id}")
        final_status = ("Paused for a bot restart — turns back on by itself"
                        if cfg.shutting_down
                        else "Monitor stopped — checkpoint saved"
                        if terminal_state == "stopped"
                        else "Monitor stopped because of an error")
        await _edit(
            admin_app, user_id,
            _progress(final_status),
            terminal_state)
        cfg.monitor_msg_ids.pop(user_id, None)
        cfg.monitor_progress.pop(user_id, None)
