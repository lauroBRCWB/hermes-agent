## ADDED Requirements

### Requirement: Opaque decision revision covers the Company aggregate [REQ-KANBAN-ATOMIC-001]
The system SHALL compute the SHA256 of the existing Company aggregate serialization, not an integer trigger counter. The native CLI SHALL derive the shown revision from the task-details snapshot. Source: recovery contract attachment 123 lines 29-77; implementation `hermes_cli/kanban_db_revision.py`, `hermes_cli/kanban.py`; test `tests/hermes_cli/test_kanban_atomic_response.py`.

#### Scenario: Concurrent change invalidates the observed revision
- Given the caller captured a decision revision for a blocked task
- When another writer commits a task/comment/event/run/attachment/link or linked-task change
- Then the previous revision is stale and a response using it has no effects

#### Scenario: Exact aggregate serialization
- Given complete task, comment, event, run, attachment, link and linked-task rows
- When the decision revision is computed
- Then ordered rows are serialized as sorted-key compact UTF-8 JSON, SQLite bytes as `{"bytes_hex": hex}`, absent tables as empty arrays, and SHA256 matches the Company serializer

### Requirement: One transaction binds response to eligibility and exact body [REQ-KANBAN-ATOMIC-002]
The system SHALL atomically compare the expected revision and eligibility, insert the exact response comment and both events, archive the task and record a receipt in one immediate SQLite write transaction. Refusal SHALL have no effect. Source: attachments 123 and 128; implementation `hermes_cli/kanban_db_revision.py`; tests `tests/hermes_cli/test_kanban_atomic_response.py`.

#### Scenario: Exact successful response
- Given a blocked, unclaimed, unlinked task with no active run and its revision
- When the caller invokes `respond --action comment_archive --expected-revision <SHA256> --author <author> --json <task_id> <body>`
- Then it receives JSON `ok:true,status:archived` and exactly one exact-body comment, one archive transition and the two events

#### Scenario: Stale or ineligible response
- Given the revision changed, the task is linked/not blocked, has nonnull claim_lock/claim_expires/worker_pid/worker_started_at/current_run_id, or has a run with ended_at NULL or status running/claimed/active in any casing
- When the response is submitted
- Then no task, comment, event, run, attachment, link or receipt is modified

#### Scenario: Insert failure rolls back archive
- Given a database constraint prevents comment, event or receipt insertion
- When the response attempts to archive
- Then the entire transaction rolls back including status and revision

### Requirement: Implicit idempotency fails closed on intervening edits [REQ-KANBAN-ATOMIC-003]
The system SHALL key the receipt by task and expected revision without a new required flag. Exact replay SHALL be duplicate-free only while the archived aggregate equals the recorded post-response revision, including a verified own cleanup deferral; otherwise it SHALL fail closed. Source: attachment 128 lines 13-15; implementation `hermes_cli/kanban_db_revision.py`; tests `test_kanban_atomic_response.py` and `test_kanban_atomic_response_lifecycle.py`.

#### Scenario: Replay of unchanged archived aggregate
- Given a successful response and no later aggregate changes
- When the same exact revision, author and body are retried
- Then the original comment/event receipt is returned without any new effects

#### Scenario: Conflicting or intervened replay
- Given a prior receipt for a decision revision
- When a different body is used or the task has since changed/unarchived
- Then the call fails closed with no effect and never asserts fresh archival

#### Scenario: Own cleanup deferral is part of the original receipt
- Given a response committed and its shared managed scratch cleanup recorded exactly one deferral event without any other writer intervening
- When the exact revision, author and body are retried
- Then the original receipt is returned without a second comment, archive or event

#### Scenario: Unrelated mutation around or after cleanup
- Given a response committed with a shared managed scratch workspace
- When another connection changes the aggregate before cleanup, after cleanup but before receipt finalization, or after finalization
- Then a retry fails closed without absorbing that change into the original receipt

### Requirement: Existing native CLI caller remains unchanged [REQ-KANBAN-ATOMIC-004]
The CLI SHALL accept `--action comment_archive`, opaque SHA256 `--expected-revision`, `--author`, `--json`, task ID and exact body, with no required replay key. It SHALL return stale exit 3 and JSON success `ok:true,status:archived`; no separate comment/archive fallback is permitted. Source: attachment 123 lines 80-91; implementation `hermes_cli/kanban_parser.py`, `hermes_cli/kanban.py`; subprocess tests `tests/hermes_cli/test_kanban_atomic_response.py`.

#### Scenario: Source consumer invokes native command
- Given a revision produced by the source-provided Company serializer
- When the existing argv is passed to the native entrypoint against a disposable board
- Then it returns the required success JSON or stale exit 3 with no side effects

### Requirement: Archive-equivalent workspace lifecycle [REQ-KANBAN-ATOMIC-005]
After a successful commit, the response SHALL invoke the existing archive workspace cleanup with its containment and best-effort safeguards. Stale/refused responses and replays SHALL NOT run cleanup. A cleanup failure SHALL NOT roll back or misreport the commit.

#### Scenario: Managed scratch is removed after the response commits
- Given a blocked, unclaimed task with a disposable managed scratch workspace
- When its exact decision response commits successfully
- Then the existing archive cleanup removes the workspace after commit and preserves the committed comment, status, events and receipt

Source: `hermes_cli/kanban_db.py::archive_task`, `hermes_cli/kanban_db_workspace.py::_cleanup_workspace`, `hermes_cli/kanban_db_revision.py::respond_task`; test: `tests/hermes_cli/test_kanban_atomic_response_lifecycle.py`.

#### Scenario: Ineligible, shared, unmanaged, or failing cleanup
- Given a stale response, or an eligible task whose disposable workspace is shared, unmanaged, or encounters a cleanup failure
- When the response is attempted
- Then stale/refused requests never run cleanup; committed requests retain archival success while the existing safeguards preserve unsafe paths or best-effort cleanup failure

#### Scenario: Shared cleanup event reconciles only its own effect
- Given an eligible blocked task and another nonterminal task share a disposable managed scratch path
- When the response commits and post-commit cleanup defers removal
- Then the path remains, exactly one deferral event is recorded, and the response receipt's archived revision is advanced only if the pre-deferral aggregate is unchanged and no other connection committed since the core transaction

### Requirement: Overlapping writers serialize against the response [REQ-KANBAN-ATOMIC-006]
The response SHALL compare eligibility and the opaque revision while holding one SQLite IMMEDIATE write transaction, preventing another connection from committing an aggregate write between comparison and commit. Source: `hermes_cli/kanban_db_connect.py::write_txn`, implementation `hermes_cli/kanban_db_revision.py::respond_task`; controlled two-connection tests `tests/hermes_cli/test_kanban_atomic_response_lifecycle.py`.

#### Scenario: Competing writer owns the write transaction first
- Given the caller observed a blocked task revision and a competing connection holds an uncommitted write
- When the response overlaps that transaction and the competing writer commits before the response gets the lock
- Then the observed revision is stale and the response adds no task, comment, event or receipt effect

#### Scenario: Response owns the write transaction first
- Given the response holds an IMMEDIATE transaction while computing the revision and eligibility
- When another connection attempts an aggregate write before the response commits
- Then that writer cannot interleave with the response, the response commits its exact effect first, and the writer may proceed only after that commit