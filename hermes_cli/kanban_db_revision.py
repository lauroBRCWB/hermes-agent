"""Opaque decision revision and atomic Kanban response (REQ-KANBAN-ATOMIC-001–006).

The serializer matches the existing Company decision-reconciliation caller.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time


class StaleDecisionRevision(ValueError):
    """The observed task aggregate is no longer current (CLI exit 3)."""


def install_revision_schema(conn: sqlite3.Connection) -> None:
    """Add durable implicit replay receipts after legacy table migrations."""
    conn.execute("CREATE TABLE IF NOT EXISTS task_response_receipts ("
                 "task_id TEXT NOT NULL, expected_revision TEXT NOT NULL, "
                 "author TEXT NOT NULL, body TEXT NOT NULL, comment_id INTEGER NOT NULL, "
                 "archived_revision TEXT NOT NULL, "
                 "PRIMARY KEY (task_id, expected_revision))")
    conn.execute("CREATE TRIGGER IF NOT EXISTS kanban_response_receipt_task_delete "
                 "AFTER DELETE ON tasks BEGIN "
                 "DELETE FROM task_response_receipts WHERE task_id = OLD.id; END")


def _revision_value(value):
    if isinstance(value, bytes):
        return {"bytes_hex": value.hex()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def task_decision_revision(conn: sqlite3.Connection, task_id: str, *,
                           _ignore_event_id: int | None = None) -> str:
    """Hash the exact Company aggregate serialization, from one SQLite snapshot."""
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise ValueError("unknown task")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    payload: dict[str, object] = {"task": {key: _revision_value(task[key]) for key in task.keys()}}
    for table, foreign_key, order_key in (
        ("task_comments", "task_id", "id"),
        ("task_events", "task_id", "id"),
        ("task_runs", "task_id", "id"),
        ("task_attachments", "task_id", "id"),
    ):
        rows = (
            conn.execute(f"SELECT * FROM {table} WHERE {foreign_key} = ? ORDER BY {order_key}",
                         (task_id,)).fetchall()
            if table in tables else []
        )
        payload[table] = [
            {key: _revision_value(row[key]) for key in row.keys()} for row in rows
            if table != "task_events" or row["id"] != _ignore_event_id
        ]
    if "task_links" in tables:
        links = conn.execute(
            "SELECT * FROM task_links WHERE parent_id = ? OR child_id = ? ORDER BY parent_id, child_id",
            (task_id, task_id),
        ).fetchall()
        payload["task_links"] = [{key: _revision_value(row[key]) for key in row.keys()} for row in links]
        linked_ids = sorted({
            str(row[key]) for row in links for key in ("parent_id", "child_id")
            if row[key] and str(row[key]) != task_id
        })
        linked_tasks = []
        for linked_id in linked_ids:
            linked = conn.execute("SELECT * FROM tasks WHERE id = ?", (linked_id,)).fetchone()
            if linked is not None:
                linked_tasks.append({key: _revision_value(linked[key]) for key in linked.keys()})
        payload["linked_tasks"] = linked_tasks
    else:
        payload["task_links"] = []
        payload["linked_tasks"] = []
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _reconcile_cleanup_receipt(conn: sqlite3.Connection, task_id: str,
                               expected_revision: str, archived_revision: str,
                               last_event_id: int, data_version: int,
                               workspace_path: str | None) -> str:
    """Accept only this response's own deferral; never absorb another writer's edit."""
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        # data_version changes for other connections' commits, not for our own
        # cleanup event. Capture it inside the core writer lock, before commit.
        if conn.execute("PRAGMA data_version").fetchone()[0] != data_version:
            return archived_revision
        new_events = conn.execute(
            "SELECT id, kind, payload FROM task_events WHERE task_id=? AND id>? ORDER BY id",
            (task_id, last_event_id),
        ).fetchall()
        if len(new_events) != 1 or new_events[0]["kind"] != "workspace_cleanup_deferred_shared":
            return archived_revision
        event = new_events[0]
        if json.loads(event["payload"] or "null") not in (
            {"path": workspace_path, "reason": "shared"},
            {"path": workspace_path, "reason": "unknown"},
        ) or task_decision_revision(conn, task_id, _ignore_event_id=event["id"]) != archived_revision:
            return archived_revision
        after_cleanup = task_decision_revision(conn, task_id)
        updated = conn.execute(
            "UPDATE task_response_receipts SET archived_revision=? "
            "WHERE task_id=? AND expected_revision=? AND archived_revision=?",
            (after_cleanup, task_id, expected_revision, archived_revision),
        )
        if updated.rowcount != 1:
            raise StaleDecisionRevision("intervening change after response")
        return after_cleanup


def respond_task(conn: sqlite3.Connection, task_id: str, author: str, body: str,
                 expected_revision: str) -> dict:
    """Single writer transaction; a refused response leaves no effects."""
    from hermes_cli import kanban_db as kb

    if not isinstance(expected_revision, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_revision):
        raise ValueError("opaque SHA256 expected revision required")
    if not isinstance(author, str) or not author.strip() or not isinstance(body, str) or not body.strip():
        raise ValueError("nonblank author and body are required")
    with kb.write_txn(conn):
        current = task_decision_revision(conn, task_id)
        previous = conn.execute(
            "SELECT author, body, comment_id, archived_revision FROM task_response_receipts "
            "WHERE task_id=? AND expected_revision=?", (task_id, expected_revision),
        ).fetchone()
        if previous:
            if (previous["author"], previous["body"]) != (author, body):
                raise ValueError("conflicting response for decision revision")
            archived = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not archived or archived["status"] != "archived" or current != previous["archived_revision"]:
                raise StaleDecisionRevision("intervening change after response")
            return {"ok": True, "status": "archived", "comment_id": previous["comment_id"],
                    "revision": previous["archived_revision"], "replayed": True}
        if current != expected_revision:
            raise StaleDecisionRevision("stale task decision revision")
        row = conn.execute(
            "SELECT status, claim_lock, claim_expires, worker_pid, worker_started_at, current_run_id "
            "FROM tasks WHERE id=?", (task_id,),
        ).fetchone()
        if (row["status"] != "blocked" or any(row[field] is not None for field in (
            "claim_lock", "claim_expires", "worker_pid", "worker_started_at", "current_run_id",
        ))):
            raise ValueError("task is not blocked and unclaimed")
        if conn.execute(
            "SELECT 1 FROM task_runs WHERE task_id=? AND "
            "(ended_at IS NULL OR lower(status) IN ('running','claimed','active')) LIMIT 1",
            (task_id,),
        ).fetchone() or conn.execute(
            "SELECT 1 FROM task_links WHERE parent_id=? OR child_id=? LIMIT 1", (task_id, task_id),
        ).fetchone():
            raise ValueError("active run or task link prevents atomic response")
        changed = conn.execute("UPDATE tasks SET status='archived' WHERE id=? AND status='blocked' "
                               "AND claim_lock IS NULL AND claim_expires IS NULL AND worker_pid IS NULL "
                               "AND worker_started_at IS NULL AND current_run_id IS NULL", (task_id,))
        if changed.rowcount != 1:
            raise StaleDecisionRevision("stale task decision revision")
        comment = conn.execute(
            "INSERT INTO task_comments(task_id, author, body, created_at) VALUES (?,?,?,?)",
            (task_id, author, body, int(time.time())),
        )
        # sqlite3 types lastrowid as Optional; an executed INSERT always sets it.
        comment_id = int(comment.lastrowid)  # ty: ignore[invalid-argument-type]
        kb._append_event(conn, task_id, "commented", {"author": author, "len": len(body)})
        kb._append_event(conn, task_id, "archived")
        archived_revision = task_decision_revision(conn, task_id)
        conn.execute(
            "INSERT INTO task_response_receipts "
            "(task_id, expected_revision, author, body, comment_id, archived_revision) "
            "VALUES (?,?,?,?,?,?)",
            (task_id, expected_revision, author, body, comment_id, archived_revision),
        )
        last_event_id = conn.execute(
            "SELECT max(id) FROM task_events WHERE task_id=?", (task_id,),
        ).fetchone()[0]
        data_version = conn.execute("PRAGMA data_version").fetchone()[0]
        workspace_path = conn.execute(
            "SELECT workspace_path FROM tasks WHERE id=?", (task_id,),
        ).fetchone()[0]
        result = {"ok": True, "status": "archived", "comment_id": comment_id,
                  "revision": archived_revision, "replayed": False}
    # Match archive_task's post-commit workspace lifecycle. This helper owns
    # scratch containment, shared-use deferral and safe worktree handling; a
    # cleanup failure cannot undo or misreport a committed decision response.
    try:
        kb._cleanup_workspace(conn, task_id)
    except Exception:  # health: allow BLE001 -- post-commit; logged with traceback, must not undo the response
        kb._log.exception("Post-archive workspace cleanup failed for task %s", task_id)
    else:
        try:
            result["revision"] = _reconcile_cleanup_receipt(
                conn, task_id, expected_revision, archived_revision,
                last_event_id, data_version, workspace_path,
            )
        except Exception:  # health: allow BLE001 -- post-commit; logged with traceback, must not undo the response
            kb._log.exception("Post-archive receipt reconciliation failed for task %s", task_id)
    return result