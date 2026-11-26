# SPEC-061: a Rial amount is a unit, not a mistake

Status: verified
Owner: agent
Created: 2026-11-26

## Problem

On 2026-11-26 «سید امین طاهری» (#20) paid **52,500,000 ریال** (5,250,000 تومان)
for himself and his linked brother «سید مجتبی طاهری» (#24), sent the receipt
photo, and then typed the amount the way his bank app shows it: `52500000`.

The bot had no way to read that as Rial:

- `Bot.parse_amount` matched only `(\d+)\s*(?:تومان)?`, so a bare `52500000` was
  read as 52,500,000 **Toman** — 10× the real payment.
- No receipt was pending at that moment, so the body went to the model, which
  compared the figure with the 5,450,000 debt, told him «احتمالاً یک صفر اضافه
  خورده» and refused it.
- He answered «واحد رسمی پول کشور، ریال هست» and then «من به تومان نمی‌نویسم، تو
  به ریال حساب کن».  The bot understood the arithmetic but kept insisting the
  form only takes Toman (`/amount 5250000`), which is exactly the shape of
  answer a player cannot act on when the receipt in his hand is in Rial.
- The end state: **no receipt row was ever created**, the admins settled both
  players by hand at 5,450,000 (200,000 تومان accepted as a discount), and the
  bot's own explanation in the admin group («فرمِ ثبت مبلغ تومان می‌خواهد و همان
  عدد ریالی را رد کرد») was the only trace of the failure.

Two separate defects: the parser has no Rial unit, and the only answer to a
figure that is 10× the debt is a refusal that blames the player's zero.

## Goal

A player can declare a payment in Rial, in any of the three ways he naturally
writes it (bare number in a caption, a text line, `/amount`), and the receipt is
recorded in Toman with the Rial figure preserved on the admin card.  A bare
figure that is far above what the player owes becomes one question about the
unit — never a rejection and never a 10× credit.

## Scope

- `Bot.parse_amount_detail(body)` returns `(toman, rial, unit)` for a body whose
  last non-empty line is a single amount, and `None` otherwise.  `unit` is
  `'rial'`, `'toman'` (also the colloquial `تومن`), or `None` when the body
  carried no unit word.
- A Rial declaration is divided by 10.  A Rial figure that is not a whole
  number of Toman (`1050005 ریال`) returns `None` — it is refused, never
  rounded.
- `Bot.parse_amount` keeps its current contract (an `int` or `None`) and now
  also reads Rial.
- `Bot.submit_amount` accepts either an integer or the raw body: a string is
  parsed with `parse_amount_detail`, so `/amount 52500000 ریال` and a caption
  both reach the same place.  The receipt is stored in Toman.
- The admin `sendPhoto`/`sendDocument` caption and the group text carry both
  figures when the player declared Rial: `۵,۲۵۰,۰۰۰ تومان (۵۲,۵۰۰,۰۰۰ ریال
  اعلامی)`.
- Fail-closed guard: a **bare** figure (no unit word) that is at least 7× the
  player's total outstanding (his own balance plus every linked partner's) is
  not recorded.  The bot states both readings and how to send each, and the
  pending photo stays usable so one retype finishes the job.
- The three amount prompts and the `/amount` usage line say «با واحد» and show
  both forms instead of «به تومان بنویسید».
- One line in the agent prompt: an over-debt figure is read as Rial first, and
  the model never answers «یک صفر اضافه خورده» or refuses a receipt itself.

## Non-goals

- No automatic division by 10 of an ambiguous figure: without the unit word the
  bot asks, it never guesses.
- No rounding of a Rial figure to a whole Toman.
- No change to the ledger, the receipt schema, `Service.submit_receipt`,
  `Service.review_receipt` or the approval rules: a receipt still needs the
  admin's click, and the amount stored is still what the player declared.
- No change to the admin-side receipt (`submit_admin_receipt`) or its wording.
- The already-approved 5,450,000 settlement of #20/#24 is **not** rewritten;
  that decision was the admins' click.

## Contracts

- `Bot.parse_amount_detail('52500000 ریال')` -> `(5250000, 52500000, 'rial')`;
  `('5250000 تومان')` -> `(5250000, None, 'toman')`; `('5250000')` ->
  `(5250000, None, None)`; `('مبلغ را 5250000 کردم')` -> `None`.
- `Bot.parse_amount(body)` == `parse_amount_detail(body)[0]` when not `None`;
  the existing SPEC-042 behaviour (a coalesced repeated line is one amount) is
  unchanged.
- `submit_amount` raises `UserError` before any write when the guard fires; the
  conversation state still holds the receipt media.
- `submit_receipt`'s stored `amount` is always Toman, and `file_key` de-duplication
  is unchanged.

## Acceptance Criteria

- [x] AC-001: A Rial declaration is converted to Toman by `parse_amount`.
- [x] AC-002: A Rial figure that is not a whole number of Toman is refused, not rounded.
- [x] AC-003: A bare or `تومان`/`تومن` amount keeps its current meaning.
- [x] AC-004: A receipt declared in Rial is stored with the Toman amount.
- [x] AC-005: The admin card shows both the Toman amount and the declared Rial figure.
- [x] AC-006: A bare figure at least 7× the outstanding records nothing and asks for the unit.
- [x] AC-007: An explicit unit passes the guard even when the figure is large.
- [x] AC-008: `/amount <figure> ریال` records the converted Toman amount.
- [x] AC-009: A player with no outstanding balance is not blocked by the guard.

## Test Mapping

- AC-001 -> `tests/test_spec_061.py::RialAmountTests::test_rial_declaration_is_converted`
- AC-002 -> `tests/test_spec_061.py::RialAmountTests::test_rial_fraction_is_refused`
- AC-003 -> `tests/test_spec_061.py::RialAmountTests::test_bare_and_toman_amounts_are_unchanged`
- AC-004 -> `tests/test_spec_061.py::RialReceiptFlowTests::test_rial_receipt_is_stored_in_toman`
- AC-005 -> `tests/test_spec_061.py::RialReceiptFlowTests::test_admin_card_shows_both_figures`
- AC-006 -> `tests/test_spec_061.py::RialReceiptFlowTests::test_bare_tenfold_figure_asks_for_the_unit`
- AC-007 -> `tests/test_spec_061.py::RialReceiptFlowTests::test_explicit_toman_passes_the_guard`
- AC-008 -> `tests/test_spec_061.py::RialReceiptFlowTests::test_amount_command_accepts_rial`
- AC-009 -> `tests/test_spec_061.py::RialReceiptFlowTests::test_no_outstanding_balance_is_not_blocked`

## Safety Constraints

- Invalid or unauthorized requests fail closed: an unparseable or fractional
  amount records nothing and the media stays pending.
- No new schema column, no ledger rule change, no automatic approval.
- The amount reaching the ledger is still the player's own declaration, in
  Toman, with the Rial figure visible to the admin who approves it.
- No new data is exposed to the model: the conversion happens in the bot, and
  the guard compares against balances the bot already reports.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

The 7× threshold is a question trigger, not a validation: any explicit unit
(`… تومان`, `… ریال`) is recorded as declared, and a settled player (balance 0)
has nothing to compare against, so he is never blocked.  The live incident's
5,250,000-vs-5,450,000 gap was an admin discount, not a bug to repair here.

## Validation Result

- Full suite: `.venv/bin/python -m unittest discover -s tests -t .` — **623 tests, OK** (9 of them new in `tests/test_spec_061.py`).
- `.venv/bin/python -m compileall -q app tests` — clean; `git diff --check` — clean.
- Deployed: database backup written by `backup_db.py`, `systemctl restart sans-bot`, poller back up (`Bot started; polling enabled`).
- Not exercised live: a real player sending `… ریال` end to end (the incident's player had already been settled by hand).  The conversion, the guard, the `/amount` path and the admin caption are covered by tests only.
