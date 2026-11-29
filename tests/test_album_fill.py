"""Album fill: scattered fresh files from many batches go out as full albums,
and the saved cursor never moves past a file that has not been sent."""
import pytest
from bson import ObjectId

import config as cfg
import transfer
from test_transfer_pipeline import FakeAdmin, FakeSourceDB, FakeWorker


def _value(v):
    async def inner(*a, **k):
        return v
    return inner


def _setup(monkeypatch, sent: set, saves: list, start_state=None, stop_after_albums=None, user_id=0):
    albums_done = []

    async def filter_sent(db, ids):
        return set(ids) & sent

    async def mark(db, ids):
        sent.update(ids)
        albums_done.append(list(ids))
        if stop_after_albums and len(albums_done) >= stop_after_albums:
            cfg.active_transfers.pop(user_id, None)   # user presses Stop
        return True

    async def save_state(db, last_id=None, **kw):
        saves.append({"last_id": last_id, **kw})

    async def count_sent(db):
        return len(sent)

    cleared = []

    async def clear_state(db):
        cleared.append(True)

    monkeypatch.setattr(transfer.target_resolve, "resolve_target_chat_id", _value(-1001))
    monkeypatch.setattr(transfer, "load_state", _value(start_state or {"last_id": None, "offset": 0}))
    monkeypatch.setattr(transfer, "count_sent_ids", count_sent)
    monkeypatch.setattr(transfer, "filter_already_sent", filter_sent)
    monkeypatch.setattr(transfer, "clear_channel_index", _value(None))
    monkeypatch.setattr(transfer, "mark_as_sent", mark)
    monkeypatch.setattr(transfer, "save_state", save_state)
    monkeypatch.setattr(transfer, "clear_state", clear_state)
    monkeypatch.setattr(transfer.asyncio, "sleep", _value(None))
    return cleared


async def _run(worker, docs, user_id):
    cfg.active_transfers[user_id] = True
    await transfer.run_transfer(
        worker, FakeAdmin(),
        {"_id": user_id, "col_name": "f", "target": "-1001", "speed_delay": 3.5},
        FakeSourceDB(docs), object())


def _string_docs(n):
    return [{"_id": f"BQAD{i:05d}", "file_name": f"{i}.mkv"} for i in range(n)]


@pytest.mark.asyncio
async def test_scattered_new_files_go_out_as_full_albums(monkeypatch):
    docs = _string_docs(3000)                      # 3 batches of 1000
    fresh = {d["_id"] for d in docs[::120]}        # 25 new files spread over all batches
    sent = {d["_id"] for d in docs} - fresh
    saves = []
    cleared = _setup(monkeypatch, sent, saves, user_id=9301)
    worker = FakeWorker()
    await _run(worker, docs, 9301)

    assert [len(g) for g in worker.groups] == [10, 10, 5]   # was 25 albums of 1
    posted = [fid for g in worker.groups for fid in g]
    assert sorted(posted) == sorted(fresh) and len(posted) == len(set(posted))
    assert cleared                                           # finished normally


@pytest.mark.asyncio
async def test_stop_then_resume_never_skips_or_repeats(monkeypatch):
    docs = _string_docs(2000)
    fresh_ids = [d["_id"] for d in docs[0:1000:66]] + [d["_id"] for d in docs[1000::200]]  # 16 + 5
    sent = {d["_id"] for d in docs} - set(fresh_ids)
    saves = []
    _setup(monkeypatch, sent, saves, stop_after_albums=1, user_id=9302)
    w1 = FakeWorker()
    await _run(w1, docs, 9302)

    first = [fid for g in w1.groups for fid in g]
    assert len(first) == 10
    # 6 files from batch 1 and 5 from batch 2 are still unsent: the saved
    # cursor must point back at batch 1 so a resume finds them again.
    assert saves[-1]["offset"] == 0

    saves2 = []
    _setup(monkeypatch, sent, saves2, start_state={"last_id": None, **saves[-1]}, user_id=9302)
    w2 = FakeWorker()
    await _run(w2, docs, 9302)
    second = [fid for g in w2.groups for fid in g]
    assert sorted(first + second) == sorted(fresh_ids)       # nothing skipped
    assert not set(first) & set(second)                      # nothing posted twice


@pytest.mark.asyncio
async def test_keyset_mode_fills_albums_and_finishes(monkeypatch):
    docs = [{"_id": ObjectId(), "file_id": f"BQADk{i:05d}", "file_name": f"{i}.mkv"} for i in range(2500)]
    fresh = {d["file_id"] for d in docs[::250]}              # 10 new files across 3 batches
    sent = {d["file_id"] for d in docs} - fresh
    saves = []
    cleared = _setup(monkeypatch, sent, saves, user_id=9303)
    worker = FakeWorker()
    await _run(worker, docs, 9303)

    assert [len(g) for g in worker.groups] == [10]
    assert {fid for g in worker.groups for fid in g} == fresh
    assert cleared


@pytest.mark.asyncio
async def test_stop_between_albums_keeps_the_unsent_album(monkeypatch):
    """Stop lands after album 1; album 2 (same batch, nothing else pending)
    must stay resumable instead of being dropped past the cursor."""
    docs = _string_docs(1500)
    fresh_ids = [d["_id"] for d in docs[0:1000:50]]          # 20 new files, all in batch 1
    sent = {d["_id"] for d in docs} - set(fresh_ids)
    saves = []
    _setup(monkeypatch, sent, saves, stop_after_albums=1, user_id=9304)
    w1 = FakeWorker()
    await _run(w1, docs, 9304)
    assert sum(len(g) for g in w1.groups) == 10
    assert saves[-1]["offset"] == 0

    _setup(monkeypatch, sent, [], start_state={"last_id": None, **saves[-1]}, user_id=9304)
    w2 = FakeWorker()
    await _run(w2, docs, 9304)
    assert sorted(f for g in w1.groups + w2.groups for f in g) == sorted(fresh_ids)


@pytest.mark.asyncio
async def test_repeated_file_id_far_apart_is_sent_once(monkeypatch):
    docs = [{"_id": f"row{i:05d}", "file_id": f"BQADr{i:05d}", "file_name": f"{i}.mkv"} for i in range(2000)]
    docs[1500]["file_id"] = docs[5]["file_id"]               # same file listed twice, batches apart
    fresh = {docs[5]["file_id"], docs[700]["file_id"]}
    sent = {d["file_id"] for d in docs} - fresh
    _setup(monkeypatch, sent, [], user_id=9305)
    worker = FakeWorker()
    await _run(worker, docs, 9305)
    posted = [f for g in worker.groups for f in g]
    assert sorted(posted) == sorted(fresh)
