# SPEC-066: the report stops flagging amounts and card answers it can already verify

Status: verified
Owner: agent
Created: 2026-12-26

## Problem

The 2026-12-26 report carried two findings that were not real mistakes:

1. **«مبلغی در پاسخ که در نتیجهٔ ابزار نبود»** — the player forwarded his bank
   SMS «مبلغ واریزی: ۶،۰۰۰،۰۰۰- ریال»; the bot correctly filed a 600,000-toman
   payment declaration (`propose_financial_change` with `amount: 600000`) and
   answered «مبلغ ۶٬۰۰۰٬۰۰۰ ریال یعنی ۶۰۰ هزار تومان …».  `review._amounts` did not
   recognise the SMS format because it uses the Arabic comma «،» as the thousands
   separator and a dash before «ریال», so the input contributed no amount and the
   answer's copy of the player's own figure looked fabricated.
2. **«سؤال داده‌ای که بدون خواندن دیتابیس جواب گرفت»** — «شماره کارت بفرست» was
   answered with the card number and payment note without a tool call.  Those
   values are injected into every prompt from `settings` (`app/agent.py`,
   `snapshot['settings']`), so the answer is grounded, not a guess; the detector
   only knew about tool results and attached cards (SPEC-058).

## Goal

The report's two detectors no longer flag a number the user wrote himself in a
bank-SMS format, nor a card/payment answer that restates the settings the model
always receives, while still flagging a guessed balance and an amount that truly
appears nowhere.

## Scope

- `review.MONEY_CONTEXT` / `review._amounts` accept «،» inside a grouped number
  and an optional dash (or space) between the digits and the currency word, so
  «۶،۰۰۰،۰۰۰- ریال» yields `6_000_000`.
- `review._missing_read(turns, trusted='')` skips a turn whose money-sized
  numbers all appear in the prompt-carried settings facts (card, payment note,
  default location/fees), read from `settings` by `detect`.
- No other detector, threshold, or report wording changes.

## Non-goals

- No change to what counts as a data word (`DATA_WORDS`).
- No change to the bot's prompt, to `settings`, or to any financial path.
- No attempt to verify free text in an answer — only numbers.

## Contracts

- `_amounts('۶،۰۰۰،۰۰۰- ریال') == {6000000}` and
  `_amounts('۶٬۰۰۰٬۰۰۰ ریال') == {6000000}`.
- A `missing_read` turn is still reported when its answer carries a number not
  present in the trusted facts (or carries no number at all), e.g. a guessed
  balance.
- `detect(db_path, days)` keeps its signature and ordering.

## Acceptance Criteria

- [x] AC-001: an incoming bank SMS amount with the Arabic comma and a dash before «ریال» counts as an input amount, so the answer that repeats it raises no `unverified_number`.
- [x] AC-002: a card-number question answered from the stored `card` setting with no tool call raises no `missing_read`.
- [x] AC-003: a balance claim whose number is not one of the settings facts is still reported as `missing_read`.

## Test Mapping

- AC-001 -> `tests/test_spec_066.py::ReportFalseAlarmTests::test_a_rial_amount_in_the_transfer_sms_matches_the_answer`
- AC-002 -> `tests/test_spec_066.py::ReportFalseAlarmTests::test_a_card_number_from_the_prompt_is_not_a_missing_read`
- AC-003 -> `tests/test_spec_066.py::ReportFalseAlarmTests::test_a_guessed_balance_is_still_a_missing_read`

## Safety Constraints

- The trusted facts are read from the same database read-only connection pattern
  the other detectors use; nothing is written and no user data leaves the report.
- Loosening the amount parser does not lower the threshold for a number to be
  money: it still needs a currency word and at least four digits.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

- Decision: trust only the values the prompt snapshot actually carries
  (`card`, `payment_note`, `default_*`), not arbitrary settings, so a wrong or
  unread setting cannot whitelist an invented number.

## Validation Result

- `.venv/bin/python -m unittest discover -s tests -t .`: 647 tests, OK (3 new
  `ReportFalseAlarmTests`).
- `.venv/bin/python -m compileall -q app tests`: OK.
- `git diff --check`: clean.
- Checked against the live database (`data/sans.sqlite3`, read-only):
  `review.detect(..., 1)` returns no findings (both 2026-12-26 false alarms gone)
  and `review.health()` reports every check سالم.
- Deployment: same restart as SPEC-065 (10:41:00–10:41:05 UTC).
