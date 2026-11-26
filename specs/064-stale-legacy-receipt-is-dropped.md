# SPEC-064: a receipt photo from a finished conversation is not pending

Status: verified
Owner: agent
Created: 2026-11-26

## Problem

SPEC-042 keeps a receipt photo that has no `at` timestamp, because a photo
stored before that column existed might belong to a player who is filling in the
amount right now.  The rule never expires, so one photo from 2026-10-29 stayed
"pending" for four weeks and hijacked every later message in that chat.

Live evidence: «محمد مهدی موحد» (#15) sent a receipt photo on 2026-10-29 09:24.
His account was settled by hand the same morning (audit `adjustment`
`c2d2449702414be4`), so the photo had no amount to give.  On 2026-11-12 09:13 he
wrote «مسئول» — an ordinary message — and the bot answered «مبلغ رسید را فقط به
تومان و به صورت یک عدد بنویسید», because the four-week-old photo was still
waiting in his conversation state.  Any number he typed would have been filed as
the amount of that old photo.

## Goal

A receipt without a timestamp is pending only while its conversation is alive:
once the chat has been silent longer than `RECEIPT_TTL_SECONDS`, the sweep drops
the photo silently.  A live conversation keeps it exactly as SPEC-042 requires.

## Scope

- `Bot.receipt_is_stale(chat_id, now)` compares the newest `chat_messages` row of
  that chat with `now - RECEIPT_TTL_SECONDS` as an ISO string, so no timezone
  arithmetic is involved.
- `Bot.sweep_receipts` drops a timestamp-less receipt whose chat is stale and
  saves the state; it cards nothing and sends nothing to anyone.
- A timestamp-less receipt in a chat with recent activity is left untouched, as
  SPEC-042 decided.

## Non-goals

- No change for receipts that *do* carry `at`: SPEC-042's TTL and SPEC-062's
  20-minute carding still own them.
- No message to the player and no card to the admins: this is a cleanup of a
  step nobody is filling in, not a decision.
- No change to the schema, the receipt rows or the ledger.

## Contracts

- `Bot.receipt_is_stale(chat_id, now)` -> `True` when the chat's last stored
  message is older than `RECEIPT_TTL_SECONDS`, `False` when there is no message
  history at all (nothing to prove staleness with) or the chat is recent.
- `sweep_receipts` returns the number of *carded* receipts, so a dropped legacy
  photo does not change the count.

## Acceptance Criteria

- [x] AC-001: A timestamp-less receipt in a chat that has been silent for longer than the TTL is dropped.
- [x] AC-002: A timestamp-less receipt in a chat with recent activity is kept.
- [x] AC-003: A chat with no stored messages keeps its receipt.

## Test Mapping

- AC-001 -> `tests/test_spec_064.py::StaleLegacyReceiptTests::test_silent_chat_drops_the_legacy_photo`
- AC-002 -> `tests/test_spec_064.py::StaleLegacyReceiptTests::test_live_chat_keeps_the_legacy_photo`
- AC-003 -> `tests/test_spec_064.py::StaleLegacyReceiptTests::test_chat_without_history_keeps_the_receipt`

## Safety Constraints

- Dropping a stale photo writes no financial row and tells nobody; the only
  effect is that the next message is handled as an ordinary message again.
- A recent conversation is never touched, so a player mid-flow is not interrupted.
- The check is read-only apart from the state save.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

The comparison uses `chat_messages.created_at`, which is stored as
`YYYY-MM-DD HH:MM:SS` in UTC by SQLite's `CURRENT_TIMESTAMP`, so a string compare
against a `time.gmtime` cutoff is exact and timezone-proof.

## Validation Result

- Full suite: `.venv/bin/python -m unittest discover -s tests -t .` — **642 tests, OK**.
- Deployed with `backup_db.py` + `systemctl restart sans-bot`.  The sweep runs on
  the five-minute interval, so the 2026-10-29 photo in «محمد مهدی موحد»'s
  conversation was dropped on the first pass after the restart (verified: his
  conversation state no longer carries a `receipt`).
- Not exercised live: a *fresh* timestamp-less receipt (only one such row ever
  existed and it was the stale one); the keep-branch is covered by tests only.
