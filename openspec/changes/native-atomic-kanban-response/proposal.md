# Native atomic Kanban response

## Why
A separate comment and archive can interleave with another writer; the installed and 2026-10-20 upstream Kanban APIs cannot bind a response to the task version the operator reviewed. Source: `hermes_cli/kanban_db.py` `add_comment`, `archive_task`, and `hermes_cli/kanban_parser.py` `comment`/`archive` at `5d35c5fffff45f52ad8956199edc08f141e149bd`.

## What changes
Provide one native revision-conditional response that appends an exact comment and archives a blocked unclaimed, unlinked task in one SQLite IMMEDIATE transaction. Preserve Company's opaque SHA256 decision revision and exact `respond --action comment_archive ... --json` caller without a required replay key. Hash task, comment, event, run, attachment, link and linked-task rows in the same decision snapshot; reject stale state without effects, and make identical unchanged-aggregate replay duplicate-free via a persisted receipt. Linked tasks and active work are conservatively refused; no post-commit promotion or cleanup is performed by this bounded operation. Source: recovery contract attachment 123 and review notes attachment 128 on cross-profile:t_13690b9a.

## Scope
Offline source-only candidate. No existing archive/comment behavior is changed; no installation or production board write is authorized. Linked-task support requires separately reviewed design before use on linked production tasks.
