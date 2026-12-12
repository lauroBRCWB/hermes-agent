"""Disposable archive lifecycle and overlapping-writer contracts (REQ-KANBAN-ATOMIC-005–006)."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_revision as revision_module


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
        conn.execute("INSERT INTO tasks (id,title,status,created_at) VALUES ('t_one','One','blocked',1)")
        yield home, path, conn


def response(conn):
    return revision_module.respond_task(conn, "t_one", "owner", "Exact response", revision_module.task_decision_revision(conn, "t_one"))


def aggregate(conn):
    return tuple(tuple(tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1"))
                 for table in ("tasks", "task_comments", "task_events", "task_runs", "task_response_receipts"))


def test_managed_scratch_removed_only_after_commit(board, monkeypatch):
    home, _, conn = board
    work = home / "kanban" / "workspaces" / "t_one"
    work.mkdir(parents=True)
    (work / "marker").write_text("disposable")
    conn.execute("UPDATE tasks SET workspace_kind='scratch',workspace_path=? WHERE id='t_one'", (str(work),))
    original = kb._cleanup_workspace
    observed = []

    def cleanup(connection, task_id):
        observed.append(connection.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0])
        assert connection.execute("SELECT count(*) FROM task_response_receipts WHERE task_id=?", (task_id,)).fetchone()[0] == 1
        return original(connection, task_id)

    monkeypatch.setattr(kb, "_cleanup_workspace", cleanup)
    receipt = response(conn)
    assert receipt["ok"] and receipt["status"] == "archived"
    assert observed == ["archived"]
    assert not work.exists()
    assert conn.execute("SELECT body FROM task_comments").fetchone()[0] == "Exact response"
    assert [row[0] for row in conn.execute("SELECT kind FROM task_events ORDER BY id")] == ["commented", "archived"]
    before = aggregate(conn)
    expected = conn.execute("SELECT expected_revision FROM task_response_receipts").fetchone()[0]
    assert revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)["replayed"]
    assert observed == ["archived"]
    assert aggregate(conn) == before


def test_stale_response_does_not_touch_disposable_workspace(board, monkeypatch):
    home, _, conn = board
    work = home / "kanban" / "workspaces" / "t_one"
    work.mkdir(parents=True)
    (work / "marker").write_text("disposable")
    conn.execute("UPDATE tasks SET workspace_kind='scratch',workspace_path=? WHERE id='t_one'", (str(work),))
    stale = revision_module.task_decision_revision(conn, "t_one")
    conn.execute("UPDATE tasks SET title='changed' WHERE id='t_one'")
    before = aggregate(conn)
    monkeypatch.setattr(kb, "_cleanup_workspace", lambda *_: pytest.fail("stale cleanup"))
    with pytest.raises(revision_module.StaleDecisionRevision):
        revision_module.respond_task(conn, "t_one", "owner", "Exact response", stale)
    assert aggregate(conn) == before
    assert (work / "marker").read_text() == "disposable"


@pytest.mark.parametrize("mode", ["unmanaged", "shared", "worktree"])
def test_archive_cleanup_preserves_unsafe_workspace(board, mode):
    home, _, conn = board
    if mode == "unmanaged":
        work = home / "other" / "t_one"
    else:
        work = home / "kanban" / "workspaces" / "t_one"
    work.mkdir(parents=True)
    (work / "marker").write_text("disposable")
    kind = "worktree" if mode == "worktree" else "scratch"
    conn.execute("UPDATE tasks SET workspace_kind=?,workspace_path=? WHERE id='t_one'", (kind, str(work)))
    if mode == "shared":
        conn.execute("INSERT INTO tasks (id,title,status,created_at,workspace_kind,workspace_path) "
                     "VALUES ('t_other','Other','ready',1,'scratch',?)", (str(work),))
    result = response(conn)
    assert result["ok"] and result["status"] == "archived"
    assert (work / "marker").read_text() == "disposable"
    assert conn.execute("SELECT count(*) FROM task_response_receipts").fetchone()[0] == 1
    if mode == "shared":
        assert conn.execute("SELECT count(*) FROM task_events WHERE kind='workspace_cleanup_deferred_shared'").fetchone()[0] == 1

def test_shared_cleanup_deferral_keeps_exact_replay_receipt(board):
    home, _, conn = board
    work = home / "kanban" / "workspaces" / "t_one"
    work.mkdir(parents=True)
    (work / "marker").write_text("disposable")
    conn.execute("UPDATE tasks SET workspace_kind='scratch',workspace_path=? WHERE id='t_one'", (str(work),))
    conn.execute("INSERT INTO tasks (id,title,status,created_at,workspace_kind,workspace_path) "
                 "VALUES ('t_other','Other','ready',1,'scratch',?)", (str(work),))
    expected = revision_module.task_decision_revision(conn, "t_one")
    first = revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)
    assert (work / "marker").read_text() == "disposable"
    assert [row[0] for row in conn.execute("SELECT kind FROM task_events WHERE task_id='t_one' ORDER BY id")] == [
        "commented", "archived", "workspace_cleanup_deferred_shared",
    ]
    before = aggregate(conn)
    replay = revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)
    assert replay == {**first, "replayed": True}
    assert aggregate(conn) == before
    assert conn.execute("SELECT count(*) FROM task_comments WHERE task_id='t_one'").fetchone()[0] == 1
    assert first["revision"] == revision_module.task_decision_revision(conn, "t_one")
    conn.execute("INSERT INTO task_events(task_id,kind,created_at) VALUES('t_one','independent',2)")
    after_external_change = aggregate(conn)
    with pytest.raises(revision_module.StaleDecisionRevision, match="intervening"):
        revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)
    assert aggregate(conn) == after_external_change

@pytest.mark.parametrize("timing", ["before_cleanup", "after_cleanup"])
def test_other_writer_between_core_commit_and_cleanup_receipt_stales_replay(board, monkeypatch, timing):
    home, path, conn = board
    work = home / "kanban" / "workspaces" / "t_one"
    work.mkdir(parents=True)
    (work / "marker").write_text("disposable")
    conn.execute("UPDATE tasks SET workspace_kind='scratch',workspace_path=? WHERE id='t_one'", (str(work),))
    conn.execute("INSERT INTO tasks (id,title,status,created_at,workspace_kind,workspace_path) "
                 "VALUES ('t_other','Other','ready',1,'scratch',?)", (str(work),))
    expected = revision_module.task_decision_revision(conn, "t_one")
    original = kb._cleanup_workspace
    writer_go = threading.Event()
    writer_done = threading.Event()
    failures = []

    def writer():
        try:
            assert writer_go.wait(10)
            with kbc.connect_closing(path) as other:
                with kbc.write_txn(other):
                    other.execute("UPDATE tasks SET title='independent edit' WHERE id='t_one'")
        except BaseException as exc:
            failures.append(exc)
        finally:
            writer_done.set()

    worker = threading.Thread(target=writer)
    worker.start()

    def cleanup(connection, task_id):
        assert connection.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0] == "archived"
        if timing == "before_cleanup":
            writer_go.set()
            assert writer_done.wait(10) and not failures
        original(connection, task_id)
        if timing == "after_cleanup":
            writer_go.set()
            assert writer_done.wait(10) and not failures

    monkeypatch.setattr(kb, "_cleanup_workspace", cleanup)
    try:
        first = revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)
    finally:
        writer_go.set()
        worker.join(12)
        assert not worker.is_alive() and not failures
    assert first["ok"] and not first["replayed"]
    assert (work / "marker").read_text() == "disposable"
    assert conn.execute("SELECT count(*) FROM task_events WHERE kind='workspace_cleanup_deferred_shared'").fetchone()[0] == 1
    before = aggregate(conn)
    with pytest.raises(revision_module.StaleDecisionRevision, match="intervening"):
        revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)
    assert aggregate(conn) == before


def test_cleanup_failure_cannot_undo_committed_response(board, monkeypatch):
    _, _, conn = board
    monkeypatch.setattr(kb, "_cleanup_workspace", lambda *_: (_ for _ in ()).throw(OSError("disposable failure")))
    receipt = response(conn)
    assert receipt["ok"] and receipt["status"] == "archived"
    assert conn.execute("SELECT status FROM tasks WHERE id='t_one'").fetchone()[0] == "archived"
    assert conn.execute("SELECT count(*) FROM task_comments").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM task_events").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM task_response_receipts").fetchone()[0] == 1
    expected = conn.execute("SELECT expected_revision FROM task_response_receipts").fetchone()[0]
    assert revision_module.respond_task(conn, "t_one", "owner", "Exact response", expected)["replayed"]


def _join(threads, release):
    release.set()
    for thread in threads:
        thread.join(12)
        assert not thread.is_alive(), "SQLite overlap test worker remained blocked"


def test_writer_commits_during_response_lock_wait_stales_revision(board):
    _, path, conn = board
    expected = revision_module.task_decision_revision(conn, "t_one")
    writer_holds = threading.Event()
    responder_attempted = threading.Event()
    release = threading.Event()
    responder_done = threading.Event()
    outcomes = []
    failures = []

    def writer():
        try:
            with kbc.connect_closing(path) as other:
                with kbc.write_txn(other):
                    other.execute("UPDATE tasks SET title='writer won' WHERE id='t_one'")
                    writer_holds.set()
                    assert release.wait(10), "writer release timed out"
        except BaseException as exc:
            failures.append(exc)
            writer_holds.set()

    def responder():
        try:
            with kbc.connect_closing(path) as other:
                other.set_trace_callback(lambda sql: responder_attempted.set() if sql.upper().startswith("BEGIN IMMEDIATE") else None)
                outcomes.append(revision_module.respond_task(other, "t_one", "owner", "Exact response", expected))
        except BaseException as exc:
            outcomes.append(exc)
        finally:
            responder_done.set()

    first = threading.Thread(target=writer)
    second = threading.Thread(target=responder)
    first.start()
    try:
        assert writer_holds.wait(10) and not failures
        second.start()
        assert responder_attempted.wait(10), "response did not attempt BEGIN IMMEDIATE while writer held it"
        assert not responder_done.is_set()
        assert conn.execute("SELECT title,status FROM tasks WHERE id='t_one'").fetchone()[0] == "One"
    finally:
        _join((first, second) if second.ident is not None else (first,), release)
    assert not failures
    assert len(outcomes) == 1 and isinstance(outcomes[0], revision_module.StaleDecisionRevision), outcomes
    assert conn.execute("SELECT title,status FROM tasks WHERE id='t_one'").fetchone()[:] == ("writer won", "blocked")
    assert conn.execute("SELECT count(*) FROM task_comments").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM task_events").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM task_response_receipts").fetchone()[0] == 0


def test_writer_cannot_interleave_once_response_owns_immediate_transaction(board, monkeypatch):
    _, path, conn = board
    expected = revision_module.task_decision_revision(conn, "t_one")
    response_holds = threading.Event()
    writer_attempted = threading.Event()
    release = threading.Event()
    writer_done = threading.Event()
    outcomes = []
    failures = []
    original = revision_module.task_decision_revision

    def held_revision(connection, task_id):
        digest = original(connection, task_id)
        if threading.current_thread() is responder_thread and not response_holds.is_set():
            response_holds.set()
            assert release.wait(10), "response release timed out"
        return digest

    monkeypatch.setattr(revision_module, "task_decision_revision", held_revision)

    def responder():
        try:
            with kbc.connect_closing(path) as other:
                outcomes.append(revision_module.respond_task(other, "t_one", "owner", "Exact response", expected))
        except BaseException as exc:
            failures.append(exc)
            response_holds.set()

    def writer():
        try:
            with kbc.connect_closing(path) as other:
                other.set_trace_callback(lambda sql: writer_attempted.set() if sql.upper().startswith("BEGIN IMMEDIATE") else None)
                with kbc.write_txn(other):
                    other.execute("UPDATE tasks SET title='writer followed' WHERE id='t_one'")
        except BaseException as exc:
            failures.append(exc)
        finally:
            writer_done.set()

    responder_thread = threading.Thread(target=responder)
    writer_thread = threading.Thread(target=writer)
    responder_thread.start()
    try:
        assert response_holds.wait(10) and not failures
        writer_thread.start()
        assert writer_attempted.wait(10), "writer did not attempt BEGIN IMMEDIATE during response"
        assert not writer_done.is_set()
        assert conn.execute("SELECT title,status FROM tasks WHERE id='t_one'").fetchone()[:] == ("One", "blocked")
    finally:
        _join((responder_thread, writer_thread) if writer_thread.ident is not None else (responder_thread,), release)
    assert not failures
    assert writer_done.is_set()
    assert len(outcomes) == 1 and outcomes[0]["ok"] and outcomes[0]["status"] == "archived"
    assert conn.execute("SELECT title,status FROM tasks WHERE id='t_one'").fetchone()[:] == ("writer followed", "archived")
    assert [row[0] for row in conn.execute("SELECT kind FROM task_events ORDER BY id")] == ["commented", "archived"]
    assert conn.execute("SELECT count(*) FROM task_comments").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM task_response_receipts").fetchone()[0] == 1
