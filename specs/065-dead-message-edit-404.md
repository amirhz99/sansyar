# SPEC-065: a markup edit for a missing message is dropped like any dead edit

Status: verified
Owner: agent
Created: 2026-12-26

## Problem

The daily report on 2026-12-26 marked the outbox as FAIL: one row (`outbox.id = 1`,
`editMessageReplyMarkup` for chat `1716443743`, message `3550`, empty keyboard)
had failed 259 times.  Message 3550 was the first of two duplicate payment
declaration cards; when the second card arrived the first was expired and
`Bot.expire_proposal` queued an edit to remove its keyboard.  Bale answers that
edit with **HTTP 404** because the message can no longer be edited.

`flush_outbox` (SPEC-056) drops a permanently rejected `editMessageReplyMarkup`
only for HTTP 400/403.  A 404 falls into the generic retry branch, so the row is
retried forever, and because the queue is drained `ORDER BY id LIMIT 1` it stalls
every later message behind it whenever its backoff elapses.  The report's advice
to check the Bale connection and token is wrong for this case: the connection is
fine and the row is simply dead.

## Goal

An `editMessageReplyMarkup` that the provider rejects with HTTP 404 is dropped
the same way a 400/403 one is: the row is deleted, a warning is logged, and the
messages queued behind it are still delivered.

## Scope

- `flush_outbox` in `app/main.py` treats `exc.code == 404` like `400/403` for
  the `editMessageReplyMarkup` drop branch.

## Non-goals

- No change to `editMessageText`, `sendMessage` or `answerCallbackQuery` drop
  rules, and no change to the retry/backoff policy for transient errors.
- No schema change, no new column, no change to `Bot.expire_proposal`.
- No change to the health check's wording or thresholds.

## Contracts

- A `404` on `editMessageReplyMarkup` deletes the outbox row and does not
  increment `attempts`.
- A row that becomes due after that deletion is handled in the same `flush_outbox`
  loop (up to `limit`), exactly as before.
- Other methods keep retrying on 404 (a deleted chat/message for a send is not
  this spec's concern).

## Acceptance Criteria

- [x] AC-001: a queued `editMessageReplyMarkup` answered with HTTP 404 is deleted from the outbox instead of being scheduled for retry.
- [x] AC-002: a `sendMessage` queued behind such a row is still delivered in the same flush.

## Test Mapping

- AC-001 -> `tests/test_spec_065.py::DeadMarkupEditTests::test_a_404_markup_edit_is_dropped`
- AC-002 -> `tests/test_spec_065.py::DeadMarkupEditTests::test_the_queue_does_not_stall_behind_it`

## Safety Constraints

- Presentation only: no player, session, receipt, ledger or pending row is
  touched by dropping the edit.
- The drop branch only matches `editMessageReplyMarkup` with HTTP 404.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

- Decision: extend SPEC-056's drop branch rather than special-casing this row,
  because any expired card the provider no longer considers editable produces the
  same 404.

## Validation Result

- `.venv/bin/python -m unittest discover -s tests -t .`: 647 tests, OK (2 new
  `DeadMarkupEditTests`).
- `.venv/bin/python -m compileall -q app tests`: OK.
- `git diff --check`: clean.
- Deployment: backup `data/backups/sans-auto-20261226-104100.sqlite3`, restart
  10:41:00–10:41:05 (about five seconds down, «Bot started; polling enabled»).
- Live proof: the stuck row `outbox.id = 1` (261 attempts, HTTP 404) was dropped
  by the restarted bot at 10:43:46 on its next due attempt
  (`Outbox 1 editMessageReplyMarkup dropped (HTTP 404)`), leaving the outbox
  empty and the health check «صف ارسال: سالم».
