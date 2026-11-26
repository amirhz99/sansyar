# SPEC-063: an amount that carries a label is still an amount

Status: verified
Owner: agent
Created: 2026-11-26

## Problem

SPEC-042 accepts an amount only when the **last** non-empty line is a bare
numeric token (optionally followed by «تومان»).  Players write the number with a
label in front of it, and the whole payment is then refused as unreadable.

Live evidence from the message log:

- 2026-11-07 18:10:58, «سید امین طاهری» (#20), while a receipt photo was
  pending: `مبلغ رسید: ۵۲۵۰۰۰۰ تومان`.  The bot answered «مبلغ رسید را فقط به
  تومان و به صورت یک عدد بنویسید» three times in a row; he gave up and the
  payment was never recorded.  Nineteen days later the same 5,250,000 claim came
  back in the admin group and was settled by hand.
- The refusal also fires on «نتیجه بررسی چی شد؟» and «آقا حساب ما چقدر شد؟» —
  those *should* be refused, which is why the fix must be a label, not a looser
  "find a number anywhere" rule.

## Goal

`مبلغ رسید: 5250000 تومان`, `مبلغ: 5250000`, `واریز 5250000` and
`پرداخت 5250000 ریال` are read as amounts, while a sentence that merely mentions
a number («مبلغ را 1050000 کردم») is still refused.

## Scope

- `Bot.parse_amount_detail` strips one leading label from the last line before
  matching: `مبلغ`, `مبلغ رسید`, `رسید`, `واریز`, `واریزی`, `پرداخت`, each with
  an optional `:` or `=`.
- The unit rules of SPEC-061 are unchanged after the label: Rial is divided by
  10, a Rial fraction is refused, «تومن» counts as Toman.
- Nothing else changes: the last-line rule stays, and a body whose last line is
  prose (with or without a number inside it) is still not an amount.

## Non-goals

- No search for a number on an earlier line, and no reading of a number inside a
  sentence: `650000\nبدهی حبیب خراسانی\nپرداخت شد` keeps today's behaviour (the
  player retyped the amount and the receipt was recorded).
- No change to the prompt texts, the guard, or the receipt flow.
- No change to `parse_vision_amount`, which already tolerates a label because it
  scans the model's one line.

## Contracts

- `Bot.parse_amount_detail('مبلغ رسید: ۵۲۵۰۰۰۰ تومان')` -> `(5250000, None, 'toman')`.
- `Bot.parse_amount_detail('مبلغ رسید: 52500000 ریال')` -> `(5250000, 52500000, 'rial')`.
- `Bot.parse_amount_detail('مبلغ را 1050000 کردم')` -> `None`.
- The public `Bot.parse_amount` contract (int or `None`) is unchanged.

## Acceptance Criteria

- [x] AC-001: A labelled Toman amount is read as the amount.
- [x] AC-002: A labelled Rial amount is converted to Toman.
- [x] AC-003: A sentence that mentions a number is still refused.
- [x] AC-004: A labelled amount completes a pending receipt end to end.

## Test Mapping

- AC-001 -> `tests/test_spec_063.py::LabelledAmountTests::test_labelled_toman_is_an_amount`
- AC-002 -> `tests/test_spec_063.py::LabelledAmountTests::test_labelled_rial_is_converted`
- AC-003 -> `tests/test_spec_063.py::LabelledAmountTests::test_sentence_with_a_number_is_refused`
- AC-004 -> `tests/test_spec_063.py::LabelledReceiptTests::test_labelled_amount_records_the_receipt`

## Safety Constraints

- The label list is closed; an unknown prefix is not stripped.
- A number inside prose is never read as a payment.
- Financial behaviour is unchanged: the receipt is still created `pending` and
  needs the admin's click.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

The label is stripped before the fullmatch, so the SPEC-061 unit branch and the
SPEC-062 vision reader keep working on the same value.

## Validation Result

- Full suite: `.venv/bin/python -m unittest discover -s tests -t .` — **642 tests, OK** (4 new here, 3 in SPEC-064).
- `.venv/bin/python -m compileall -q app tests` clean; `git diff --check` clean.
- Deployed with `backup_db.py` + `systemctl restart sans-bot`; poller back up.
- Not exercised live: a player typing the labelled form again.  The production message that was refused on 2026-11-07 is now a test case.
