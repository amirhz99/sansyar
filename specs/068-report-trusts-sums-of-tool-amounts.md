# SPEC-068: the report trusts a sum or difference of amounts the tools returned

Status: verified
Owner: agent
Created: 2026-12-26

## Problem

The 30-day report still shows four «مبلغی در پاسخ که در نتیجهٔ ابزار نبود» flags
from 2026-11-26/27 (chat `288997314`).  The cleanest one: two `query_database`
results returned 2,700,000 and 2,750,000 and the model answered «جمع بدهی خودت و
مجتبی روی هم ۵,۴۵۰,۰۰۰ تومانه» — a correct sum the detector treats as an
unverified amount because 5,450,000 does not appear literally in the tool
results.

The detector's job is to catch an invented amount, not to forbid arithmetic on
amounts the tools already returned (the bot's own prompt asks the model to
combine balances in a few places).

## Goal

An amount in the answer that equals the sum or the absolute difference of two
amounts from the trusted evidence (tool results, the attached card, the user's
own message) is not reported.  An amount that appears nowhere and cannot be
derived from trusted amounts is still reported.

## Scope

- `review._unverified_numbers` computes `_amount_combinations(trusted)` — every
  pairwise sum and absolute difference of the trusted amounts — and skips the
  finding when the unknown amounts all fall in that set.

## Non-goals

- No change to which amounts are extracted (`_amounts`, `MONEY_CONTEXT`) or to
  the trusted sources (tool results, card, input).
- No change to any other detector, to the report wording or to the health block.

## Contracts

- Trusted amounts are the union of `_amounts(results)`, `_amounts(card)` and
  `_amounts(input)`.
- A candidate amount equal to `a + b` or `abs(a - b)` for trusted `a`, `b` is
  grounded.
- A candidate amount not in the trusted set and not such a combination is still
  a finding, exactly as before.
- The check uses only the trusted set — numbers from the answer never feed back
  into it.

## Acceptance Criteria

- [x] AC-001: an answer that states the sum of two tool-returned amounts raises no `unverified_number`.
- [x] AC-002: an answer that states the difference of two tool-returned amounts raises no `unverified_number`.
- [x] AC-003: an amount that is neither in the evidence nor a combination of trusted amounts is still reported.

## Test Mapping

- AC-001 -> `tests/test_spec_068.py::AmountCombinationTests::test_a_sum_of_two_tool_amounts_is_not_reported`
- AC-002 -> `tests/test_spec_068.py::AmountCombinationTests::test_a_difference_of_two_tool_amounts_is_not_reported`
- AC-003 -> `tests/test_spec_068.py::AmountCombinationTests::test_an_underived_amount_is_still_reported`

## Safety Constraints

- The detector remains a candidate list for a human, and it does not loosen the
  extraction of amounts or trust the answer's own numbers.
- Only pairwise combinations of already-trusted amounts are accepted; the answer
  cannot introduce a new base amount.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

- Decision: pairwise sums/differences rather than any subset sum: the observed
  case is one addition, and pairwise keeps the check O(n²) and easy to reason
  about (no blow-up on a 30-row card).
- The remaining 2026-11-26 flags mention a receipt amount (5,250,000) that came
  from an earlier message of the same conversation, which this detector does not
  read; they will age out of the 30-day window.

## Validation Result

- `.venv/bin/python -m unittest discover -s tests -t .`: 654 tests, OK (3 new
  `AmountCombinationTests`).
- `.venv/bin/python -m compileall -q app tests`: OK.
- `git diff --check`: clean.
- Live check (`review.detect('data/sans.sqlite3', 30)`): the 2026-11-26 sum flag
  (5,450,000 from 2,700,000 + 2,750,000) is gone; the 30-day findings count for
  `unverified_number` dropped from 4 to 3 (the rest come from conversation
  history).
- Deployment: backup `data/backups/sans-auto-20261226-132348.sqlite3`, restart
  13:23:48–13:23:52 UTC («Bot started; polling enabled»).
