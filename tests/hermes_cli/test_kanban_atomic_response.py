"""Disposable consumer-contract tests for REQ-KANBAN-ATOMIC-001–004."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_revision as kbr
from hermes_cli.kanban_db_revision import StaleDecisionRevision


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = home / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(path))
    kb.init_db(path)
    with kbc.connect_closing(path) as conn:
        conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_one', 'One', 'blocked', 1)")
        yield path, conn


def consumer_revision(conn, task_id="t_one"):
    """Independent verbatim Company serializer from attachment 123 lines 29–77."""
    def value(item):
        if isinstance(item, bytes):
            return {"bytes_hex": item.hex()}
        if item is None or isinstance(item, (str, int, float, bool)):
            return item
        return str(item)

    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    payload = {"task": {key: value(task[key]) for key in task.keys()}}
    for table, foreign_key, order_key in (
        ("task_comments", "task_id", "id"), ("task_events", "task_id", "id"),
        ("task_runs", "task_id", "id"), ("task_attachments", "task_id", "id"),
    ):
        rows = (conn.execute(f"SELECT * FROM {table} WHERE {foreign_key} = ? ORDER BY {order_key}",
                             (task_id,)).fetchall() if table in tables else [])
        payload[table] = [{key: value(row[key]) for key in row.keys()} for row in rows]
    if "task_links" in tables:
        links = conn.execute("SELECT * FROM task_links WHERE parent_id = ? OR child_id = ? "
                             "ORDER BY parent_id, child_id", (task_id, task_id)).fetchall()
        payload["task_links"] = [{key: value(row[key]) for key in row.keys()} for row in links]
        linked_ids = sorted({str(row[key]) for row in links for key in ("parent_id", "child_id")
                             if row[key] and str(row[key]) != task_id})
        linked_tasks = []
        for linked_id in linked_ids:
            linked = conn.execute("SELECT * FROM tasks WHERE id = ?", (linked_id,)).fetchone()
            if linked is not None:
                linked_tasks.append({key: value(linked[key]) for key in linked.keys()})
        payload["linked_tasks"] = linked_tasks
    else:
        payload["task_links"] = []
        payload["linked_tasks"] = []
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def snapshot(conn):
    """All aggregate/receipt rows, not only counts (including event payloads)."""
    return tuple(tuple(tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1"))
                 for table in ("tasks", "task_comments", "task_events", "task_runs",
                               "task_attachments", "task_links", "task_response_receipts"))


def respond(conn, revision, body="  Exact response  "):
    return kbr.respond_task(conn, "t_one", "owner", body, revision)


def test_exact_success_replay_conflict_and_intervening_change(board):
    _, conn = board
    revision = consumer_revision(conn)
    assert kbr.task_decision_revision(conn, "t_one") == revision
    receipt = respond(conn, revision)
    assert receipt["ok"] is True and receipt["status"] == "archived" and not receipt["replayed"]
    assert receipt["revision"] == consumer_revision(conn)
    assert conn.execute("SELECT author,body FROM task_comments").fetchone()["body"] == "  Exact response  "
    assert [row[0] for row in conn.execute("SELECT kind FROM task_events ORDER BY id")] == ["commented", "archived"]
    after = snapshot(conn)
    assert respond(conn, revision)["replayed"] is True
    assert snapshot(conn) == after
    with pytest.raises(ValueError, match="conflicting"):
        respond(conn, revision, "Another response")
    assert snapshot(conn) == after
    conn.execute("UPDATE tasks SET status='blocked' WHERE id='t_one'")
    intervened = snapshot(conn)
    with pytest.raises(StaleDecisionRevision, match="intervening"):
        respond(conn, revision)
    assert snapshot(conn) == intervened


def test_replay_after_comment_change_and_hard_delete(board):
    _, conn = board
    revision = consumer_revision(conn)
    respond(conn, revision)
    conn.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES('t_one','later','edit',2)")
    before = snapshot(conn)
    with pytest.raises(StaleDecisionRevision, match="intervening"):
        respond(conn, revision)
    assert snapshot(conn) == before
    conn.execute("DELETE FROM tasks WHERE id='t_one'")
    assert conn.execute("SELECT count(*) FROM task_response_receipts WHERE task_id='t_one'").fetchone()[0] == 0


# One mutation per covered relation of the task's own aggregate; links are built inline.
_DIRECT_CHANGES = {
    "task": "UPDATE tasks SET title='changed' WHERE id='t_one'",
    "comment": "INSERT INTO task_comments(task_id,author,body,created_at) VALUES('t_one','a','b',1)",
    "event": "INSERT INTO task_events(task_id,kind,created_at) VALUES('t_one','changed',1)",
    "run": "INSERT INTO task_runs(task_id,status,started_at,ended_at) VALUES('t_one','done',1,2)",
    "attachment": "INSERT INTO task_attachments(task_id,filename,content_type,size,stored_path,created_at) "
                  "VALUES('t_one','x','text/plain',1,'disposable',1)",
}


@pytest.mark.parametrize("change", ["task", "comment", "event", "run", "attachment", "link", "linked-task"])
def test_consumer_revision_scope_and_stale_no_effect(board, change):
    _, conn = board
    revision = consumer_revision(conn)
    direct = _DIRECT_CHANGES.get(change)
    if direct is not None:
        conn.execute(direct)
    else:
        conn.execute("INSERT INTO tasks(id,title,status,created_at) VALUES('t_other','Other','done',1)")
        conn.execute("INSERT INTO task_links(parent_id,child_id) VALUES('t_one','t_other')")
        if change == "linked-task":
            revision = consumer_revision(conn)
            conn.execute("UPDATE tasks SET title='other changed' WHERE id='t_other'")
    assert consumer_revision(conn) != revision
    before = snapshot(conn)
    with pytest.raises(StaleDecisionRevision):
        respond(conn, revision)
    assert snapshot(conn) == before


@pytest.mark.parametrize("field,value", [
    ("claim_lock", "busy"), ("claim_expires", 1), ("worker_pid", 100),
    ("worker_started_at", 1), ("current_run_id", 10), ("status", "running"),
])
def test_activity_fields_refuse_at_current_revision(board, field, value):
    _, conn = board
    conn.execute(f"UPDATE tasks SET {field}=? WHERE id='t_one'", (value,))
    before = snapshot(conn)
    with pytest.raises(ValueError, match="blocked and unclaimed"):
        respond(conn, consumer_revision(conn))
    assert snapshot(conn) == before


@pytest.mark.parametrize("status,ended_at", [("done", None), ("RUNNING", 2), ("Claimed", 2), ("ACTIVE", 2)])
def test_active_run_refuses_even_when_task_fields_are_clear(board, status, ended_at):
    _, conn = board
    conn.execute("INSERT INTO task_runs(task_id,status,started_at,ended_at) VALUES('t_one',?,1,?)",
                 (status, ended_at))
    before = snapshot(conn)
    with pytest.raises(ValueError, match="active run"):
        respond(conn, consumer_revision(conn))
    assert snapshot(conn) == before


@pytest.mark.parametrize("parent,child", [("t_one", "t_other"), ("t_other", "t_one")])
def test_links_refuse_in_both_directions(board, parent, child):
    _, conn = board
    conn.execute("INSERT INTO tasks(id,title,status,created_at) VALUES('t_other','Other','done',1)")
    conn.execute("INSERT INTO task_links(parent_id,child_id) VALUES (?,?)", (parent, child))
    before = snapshot(conn)
    with pytest.raises(ValueError, match="task link"):
        respond(conn, consumer_revision(conn))
    assert snapshot(conn) == before


@pytest.mark.parametrize("table", ["task_comments", "task_events", "task_response_receipts"])
def test_any_insert_failure_rolls_back_status_and_all_effects(board, table):
    _, conn = board
    conn.execute(f"CREATE TRIGGER refuse_response BEFORE INSERT ON {table} "
                 "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    before = snapshot(conn)
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        respond(conn, consumer_revision(conn))
    assert snapshot(conn) == before


def test_concurrent_writer_invalidates_observed_revision(board):
    path, conn = board
    revision = consumer_revision(conn)
    ready = threading.Event()
    release = threading.Event()
    failures = []

    def writer():
        try:
            with kbc.connect_closing(path) as other:
                with kbc.write_txn(other):
                    other.execute("UPDATE tasks SET title='changed' WHERE id='t_one'")
                    ready.set()
                    assert release.wait(5)
        except BaseException as exc:
            failures.append(exc)
            ready.set()

    worker = threading.Thread(target=writer)
    worker.start()
    try:
        assert ready.wait(5) and not failures
        release.set()
        worker.join(6)
        assert not worker.is_alive() and not failures
        before = snapshot(conn)
        with pytest.raises(StaleDecisionRevision):
            respond(conn, revision)
        assert snapshot(conn) == before
    finally:
        release.set()
        worker.join(6)


def test_real_cli_argv_success_stale_and_replay(board):
    path, conn = board
    revision = consumer_revision(conn)
    argv = [sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default",
            "respond", "--action", "comment_archive", "--expected-revision", revision,
            "--author", "owner", "--json", "t_one", "  Exact response  "]
    env = {**os.environ, "HERMES_KANBAN_DB": str(path), "HERMES_HOME": str(path.parent)}
    show = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default",
                           "show", "--json", "t_one"], env=env, capture_output=True, text=True, timeout=30, check=False)
    assert show.returncode == 0, show.stderr
    assert json.loads(show.stdout)["task"]["revision"] == revision
    success = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert success.returncode == 0, success.stderr
    result = json.loads(success.stdout)
    assert result["ok"] is True and result["status"] == "archived"
    after = snapshot(conn)
    replay = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert replay.returncode == 0 and json.loads(replay.stdout)["replayed"] is True
    assert snapshot(conn) == after
    wrong = argv.copy()
    wrong[wrong.index("--expected-revision") + 1] = "0" * 64
    stale = subprocess.run(wrong, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert stale.returncode == 3, stale.stderr
    assert snapshot(conn) == after

def test_racing_responders_at_one_revision_commit_exactly_one_response(board):
    """Two responders holding the same observed revision race on separate connections: the
    IMMEDIATE transaction serialises them, so exactly one comment, receipt and archive land and
    the loser is refused (its differing body is a conflict against the winner's receipt)."""
    path, conn = board
    revision = consumer_revision(conn)
    start = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def responder(body):
        try:
            with kbc.connect_closing(path) as own:
                start.wait(5)
                outcomes[body] = kbr.respond_task(own, "t_one", "owner", body, revision)
        except BaseException as exc:
            outcomes[body] = exc

    threads = [threading.Thread(target=responder, args=(body,)) for body in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not any(thread.is_alive() for thread in threads)

    winners = [body for body, out in outcomes.items() if isinstance(out, dict)]
    losers = [out for out in outcomes.values() if not isinstance(out, dict)]
    assert len(winners) == 1 and len(losers) == 1, outcomes
    assert isinstance(losers[0], ValueError), losers[0]
    assert conn.execute("SELECT status FROM tasks WHERE id='t_one'").fetchone()[0] == "archived"
    assert [row[0] for row in conn.execute("SELECT body FROM task_comments")] == winners
    assert conn.execute("SELECT body FROM task_response_receipts").fetchall()[0][0] == winners[0]
    assert conn.execute("SELECT count(*) FROM task_response_receipts").fetchone()[0] == 1
