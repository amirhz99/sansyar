# SPEC-067: a debt detail view needs the user's own request, and the card rides in the answer

Status: verified
Owner: agent
Created: 2026-12-26

## Problem

The operator reported two behaviours in debt answers:

1. **Long report without being asked.** `query_database(target='debt')` returned
   the `DETAILS` view (30-row ledger walk, per-session outstanding list, note and
   payment note) whenever the *model* passed `detail='full'`.  `agent_logs` shows
   the model doing that on ordinary messages such as «هفته قبلو حساب نکردی که»,
   «این چی شد؟» and «الان چند نفر مهمان برای خودشون ثبت بشه».  Sometimes the
   answer then had the ledger and the per-session list together
   (2026-11-28, chat 288997314; 2026-11-16, chat 1590533468).
   SPEC-049 made the short view the default in the prompt only; the model could
   still choose the long one on its own.
2. **A debt answer without the card.**  On 2026-12-24 (chat 1949752537) the bot
   answered «بدهی‌ات الآن ۴۰۰٬۰۰۰ تومانه (سانس ۲۷ آذر هم نهایی شده). رسید
   ۴۰۰٬۰۰۰ تومانی‌ات هم در انتظار تأیید ادمینه …» — no card number, although the
   tool result carried it.  Relying on the model to copy the card line into the
   answer drops it whenever the model composes its own sentence.

## Goal

The full debt report is returned only when the user's current message explicitly
asks for details (the existing detail words plus the plain-Persian ways of asking
for the report/history).  A debt answer about a positive balance always shows the
configured card number, even when the model forgets it.

## Scope

- `app/agent.py` gains `_asked_details(message)` — true when the normalised user
  message contains a `DETAIL_WORDS` token or one of the detail phrases
  (`گردش`, `گزارش`, `کدام سانس`, `چه سانس`, `لیست سانس`, `همه سانس`).
- `query_database(target='debt')` returns `ResponseLevel.DETAILS` only when the
  model passed a detail word *and* `_asked_details(current_message)` is true;
  otherwise it returns `SUMMARY` even if `detail='full'` was passed.
- When that tool answers about a player with a positive balance and a card is
  configured, it records `effects['debt_card'] = 'کارت: <card>'`.
- `SansAgent._finalize_reply` appends `effects['debt_card']` to the reply when
  the reply (Persian or Latin digits, any separators) does not already carry the
  card number.
- `DETAIL_WORDS` gains the «جزییات» spelling so `/debt جزییات` and the tool gate
  both accept it.
- `AGENT_SYSTEM_PROMPT` states that the detail view is only for an explicit
  request in the user's own message, and that a debt answer with money owed must
  include the card and the payment note.
- `Bot.message`'s `/debt` path is unchanged: `/debt` is the short view, `/debt
  ریز` (or `/debt جزییات`) the detail view, because the user typed the word.

## Non-goals

- No change to `Service.debt`'s output, its default level, the balance rule, the
  ledger or the schema.
- No change to the admin `/report` command or to `query_database(target='debt')`
  with no reference for an admin (that is the admin overview path).
- No answer-length trimming of other topics.

## Contracts

- `_asked_details('بدهی من چقدره')` is false; `_asked_details('ریز بدهیمو بده')`
  and `_asked_details('با جزییات بگو')` are true.
- An empty `current_message` (tool invoked without turn context) never unlocks
  the detail view.
- `query_database(target='debt')` with no detail request returns the `SUMMARY`
  text: it contains no `گردش حساب` and still carries `کارت:` when the balance is
  positive.
- `_finalize_reply` returns the reply unchanged when the card digits already
  appear; otherwise it appends exactly one `کارت: …` line, and adds nothing when
  `effects` has no `debt_card`.
- The card line is read from `settings['card']` only; the model never authors it.

## Acceptance Criteria

- [x] AC-001: `query_database(target='debt', detail='full')` on an ordinary debt question returns the short view with no ledger walk.
- [x] AC-002: the same call with a detail request in the user's message returns the detail view.
- [x] AC-003: a debt reply that omits the card gets the configured card line appended once; a reply that already has the card number is untouched.
- [x] AC-004: a settled account produces no `debt_card` and the answer is left alone.

## Test Mapping

- AC-001 -> `tests/test_spec_067.py::DebtDetailGateTests::test_an_unrequested_detail_flag_still_answers_summary`
- AC-002 -> `tests/test_spec_067.py::DebtDetailGateTests::test_a_detail_request_in_the_message_unlocks_the_full_view`
- AC-003 -> `tests/test_spec_067.py::DebtDetailGateTests::test_a_debt_answer_without_the_card_gets_it_appended`
- AC-004 -> `tests/test_spec_067.py::DebtDetailGateTests::test_a_settled_account_gets_no_card_block`

## Safety Constraints

- Presentation and context only: no balance, ledger row, receipt or pending state
  changes.
- The gate fails closed: missing turn context means summary, never details.
- The card comes from the admin-approved `settings` row, never from the model.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

- Decision: enforce the level in the tool rather than trusting the prompt,
  because the prompt-only rule (SPEC-049) left the choice to the model and the
  model chose `detail='full'` on ordinary messages.
- The phrases include «گزارش» and «گردش» so the ways people actually ask for the
  long report keep working; the detail words stay the single catalogue shared
  with `/debt`.
- Companion change: `tests/test_spec_049.py`'s tool test now passes a detail
  request in `current_message`, matching SPEC-049's refined AC-004.

## Validation Result

- `.venv/bin/python -m unittest discover -s tests -t .`: 651 tests, OK (4 new
  `DebtDetailGateTests`; `test_spec_049`'s tool test updated for the gate).
- `.venv/bin/python -m compileall -q app tests`: OK.
- `git diff --check`: clean.
- Deployment: backup `data/backups/sans-auto-20261226-105838.sqlite3`, restart
  10:58:39–10:58:43 UTC («Bot started; polling enabled»); no schema change.
- Live behaviour not yet exercised with a real player message after the restart;
  the gate and the card append are covered by the unit tests and the tool/card
  effects are logged in `agent_logs` for the next review report.
