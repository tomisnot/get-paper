"""First-round transaction pilots run against isolated real SQLite databases."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


@pytest.mark.parametrize("name,args,domain_op", [
    ("set_paper_state", {"arxiv_id": "2610.00001", "starred": True}, "set_paper_state"),
    ("write_linear", {"title": "pilot", "entries": [
        {"arxiv_id": "2610.00001", "why": "first"}]}, "write_linear"),
])
@pytest.mark.parametrize("fault", ["after_business", "after_event", "before_commit"])
def test_pilots_roll_back_data_and_events(stack, paper, monkeypatch, name, args, domain_op, fault):
    paper("2610.00001")
    notified = []
    stack.history.subscribe(notified.append)
    original = stack.repo.record

    def record(**kwargs):
        if kwargs["op"] == domain_op:
            # Even the transaction owner sees the committed History view.
            assert not any(e.op == domain_op for e in stack.history.events())
            if fault == "after_business":
                raise RuntimeError("after business write")
            value = original(**kwargs)
            assert not any(e.op == domain_op for e in stack.history.events())
            if fault == "after_event":
                raise RuntimeError("after event write")
            return value
        return original(**kwargs)
    monkeypatch.setattr(stack.repo, "record", record)
    if fault == "before_commit":
        def fail_commit():
            raise RuntimeError("before commit")
        monkeypatch.setattr(stack.repo.conn, "_commit_transaction", fail_commit)
    with pytest.raises(RuntimeError):
        stack.invoke(name, args)
    assert stack.repo.paper_view("2610.00001")["reading"]["starred"] is False
    assert stack.repo.draft_by_title("pilot") is None
    assert stack.repo.events(op_prefix=domain_op) == []
    assert not any(e.op == domain_op for e in stack.history.events())
    assert not any(e.op == domain_op for e in notified)
    audits = stack.repo.events(op_prefix="command.")
    assert audits and audits[0]["after"]["ok"] is False


def test_committed_pilot_publishes_direct_domain_event_with_same_identity(stack, paper):
    aid = paper()
    seen = []
    def observe(event):
        if event.op == "set_paper_state":
            assert stack.repo.paper_view(aid)["reading"]["starred"] is True
            seen.append(event)
    stack.history.subscribe(observe)
    stack.history.subscribe(lambda event: 1 / 0)
    receipt = stack.invoke_human("set_paper_state", arxiv_id=aid, starred=True)
    assert receipt["is_error"] is False
    assert len(seen) == 1
    assert seen[0].operation_id == receipt["operation_id"]
    assert seen[0].actor == "human"
    assert seen[0].before == {"starred": False}
    assert seen[0].after == {"starred": True}
    rows = stack.repo.events()
    history = stack.history.events()
    assert [e.seq for e in history] == sorted(row["seq"] for row in rows)


def test_concurrent_incremental_drafts_keep_both_committed_changes(stack, paper):
    first, second = paper("2610.00001"), paper("2610.00002")
    start = threading.Barrier(2)
    def write(aid, side):
        start.wait(timeout=5)
        return stack.invoke("write_linear", {"title": "shared", "entries": [
            {"arxiv_id": aid, "why": aid}]}, side=side)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, first, "ai"), pool.submit(write, second, "human")]
        assert all(not f.result(timeout=10)["is_error"] for f in futures)
    entries = stack.repo.draft_by_title("shared")["payload"]["entries"]
    assert {e["arxiv_id"] for e in entries} == {first, second}
    assert len(stack.repo.events(op_prefix="write_linear")) == 2


def test_other_thread_cannot_commit_a_failed_pilot(stack, paper, monkeypatch):
    first, second = paper("2610.00001"), paper("2610.00002")
    entered, release = threading.Event(), threading.Event()
    original = stack.repo.record
    def record(**kwargs):
        if kwargs["op"] == "set_paper_state" and kwargs["target"] == first:
            entered.set()
            assert release.wait(5)
            raise RuntimeError("failed first transaction")
        return original(**kwargs)
    monkeypatch.setattr(stack.repo, "record", record)
    with ThreadPoolExecutor(max_workers=2) as pool:
        failed = pool.submit(stack.invoke_human, "set_paper_state", arxiv_id=first, starred=True)
        assert entered.wait(5)
        succeeded = pool.submit(stack.invoke_human, "set_paper_state", arxiv_id=second, starred=True)
        assert not succeeded.done()
        release.set()
        with pytest.raises(RuntimeError):
            failed.result(timeout=10)
        assert not succeeded.result(timeout=10)["is_error"]
    assert stack.repo.paper_view(first)["reading"]["starred"] is False
    assert stack.repo.paper_view(second)["reading"]["starred"] is True


def test_borrowed_log_does_not_close_project_database(stack):
    stack.close()
    assert stack.repo.conn.execute("SELECT 1").fetchone()[0] == 1
