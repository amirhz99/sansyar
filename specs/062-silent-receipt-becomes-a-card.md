# SPEC-062: a receipt photo that never gets an amount becomes an admin card

Status: verified
Owner: agent
Created: 2026-11-26

## Problem

A player can send a receipt photo and then never type the amount.  SPEC-042
keeps that photo in the conversation state and asks for the amount once; after
that the photo sits there, invisible to the admins, until the 24-hour TTL drops
it.

Live example, 2026-11-26: «حسین فری پور» (#6) sent a BluBank transfer screenshot
at 21:14 and said nothing else.  The bot asked for the amount, got no answer, and
the photo stayed pending for 86 minutes.  The admins never learned a receipt was
waiting; when the operator finally asked, the amount (11,500,000 ریال = 1,150,000
تومان) had to be read off the image by hand and entered as receipt #12.  The
same silence on a Rial figure is what turned «سید امین طاهری»'s payment into a
manual settlement.

## Goal

When a player sends a receipt photo and does not declare an amount within 20
minutes, the bot itself produces the admin card: it reads the amount off the
image when it can, and otherwise builds the card from the player's outstanding
balance.  The card always says which of the two it is, and nothing is deducted
until an admin clicks «تأیید».

## Scope

- `RECEIPT_SILENCE_SECONDS = 20 * 60` and `Bot.sweep_receipts(now=None)`, called
  from the existing five-minute sweep in `app/main.py`.  It scans conversations
  whose state still holds a receipt older than the silence window.
- `clients.ReceiptReader.read(media)` fetches the photo through Bale `getFile`
  and asks the **primary** model only (a fallback model may not accept images)
  for one line: the amount and its unit.  Every failure — no file, no path,
  network, HTTP error, unreadable answer — returns `None`.
- `Bot.parse_vision_amount(text)` reads that one line with the same unit rules
  as SPEC-061: Rial is divided by 10, a Rial fraction is refused, «تومن» counts
  as Toman, and `NONE` is not an amount.
- With an amount: `Service.submit_admin_receipt(player, amount, media, 'vision')`
  and a card in the admin group saying «مبلغ از تصویر رسید خوانده شد».
- Without one: the same receipt with the player's outstanding balance and a card
  saying «بازیکن مبلغ رسید را نفرستاد؛ کارت از روی بدهی ساخته شد».
- The player gets one line: the receipt went for review, with the amount and
  which source it came from.
- A player with no outstanding balance and no readable amount gets no receipt:
  the photo goes to the group with a request to enter the amount by hand.
- Idempotent: a `receipts` row for the same `file_key` means the amount arrived
  late or the sweep already ran; the state is cleared and no second row is made.
- A photo older than `RECEIPT_TTL_SECONDS` is still dropped by SPEC-042, not
  carded.

## Non-goals

- No approval by the bot: the amount is a proposal and only an admin click
  posts to the ledger (`Service.review_receipt` unchanged).
- No reading of the image when the player *did* declare an amount — the declared
  amount wins, always.
- No new schema column, no change to `Service.submit_admin_receipt` or to the
  receipt table's shape.
- No new environment variable: the reader uses `config.ai_model`, which is the
  model already configured for the bot (verified on 2026-11-26 to accept an
  image and answer «۱۱,۵۰۰,۰۰۰ ریال»).
- No retry loop: one sweep, one attempt per photo.

## Contracts

- `Bot.sweep_receipts()` returns the number of receipts it carded, never raises
  on a malformed conversation row, and touches only rows whose state carries a
  `receipt` dict with a numeric `at`.
- `Bot(db, config, ai, vision=None)` — `vision` is any object with
  `read(media) -> str|None`; tests inject a fake, production passes
  `ReceiptReader(config)`.
- `ReceiptReader` never logs the image, the answer or the token.
- The admin card keeps the SPEC-061 shape: photo caption plus a `pay:`/`reject:`
  button pair, and the text names the amount and its source.

## Acceptance Criteria

- [x] AC-001: A silent receipt whose image is readable is carded with the amount from the image.
- [x] AC-002: A Rial figure read from the image is converted to Toman.
- [x] AC-003: When the image cannot be read, the card is built from the outstanding balance and says so.
- [x] AC-004: A receipt younger than the silence window is left alone.
- [x] AC-005: Running the sweep twice creates exactly one receipt.
- [x] AC-006: A player with no balance and no readable amount gets a manual-entry request, not a receipt.
- [x] AC-007: An amount that arrived late (a stored `file_key`) is never duplicated.
- [x] AC-008: The player is told which amount and which source went for review.

## Test Mapping

- AC-001 -> `tests/test_spec_062.py::SilentReceiptTests::test_readable_image_cards_the_amount`
- AC-002 -> `tests/test_spec_062.py::SilentReceiptTests::test_rial_reading_is_converted`
- AC-003 -> `tests/test_spec_062.py::SilentReceiptTests::test_unreadable_image_falls_back_to_the_balance`
- AC-004 -> `tests/test_spec_062.py::SilentReceiptTests::test_fresh_receipt_is_untouched`
- AC-005 -> `tests/test_spec_062.py::SilentReceiptTests::test_second_sweep_is_idempotent`
- AC-006 -> `tests/test_spec_062.py::SilentReceiptTests::test_no_balance_and_no_reading_asks_for_manual_entry`
- AC-007 -> `tests/test_spec_062.py::SilentReceiptTests::test_late_amount_is_not_duplicated`
- AC-008 -> `tests/test_spec_062.py::SilentReceiptTests::test_player_is_told_the_source`

## Safety Constraints

- Nothing is deducted before an admin click; the receipt is created `pending`.
- A failed or nonsensical vision answer degrades to the balance, never to a
  guessed number and never to an exception.
- The sweep is bounded: it reads at most one image per silent receipt and leaves
  every other conversation untouched.
- No receipt contents, image bytes or model answers are logged.
- The 20-minute wait is a constant, not a setting: a stale value in `settings`
  cannot make the bot card a photo the player is still filling in.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q app tests
git diff --check
```

## Notes

The vision call runs inside the polling loop, so it is capped at 60 seconds and
happens at most once per silent receipt; a slow provider delays other turns by
that much and never blocks the sweep from finishing.  The live read of the
Fereypour receipt (2026-11-26) is the reference for the prompt's format.

Two traps found while wiring the reader, both silent:

- Bale serves a file from `/file/bot<token>/<path>`, **not** from the method base
  `/bot<token>/file/<path>`.  The wrong prefix produced no exception — the
  download 404'd and the reader returned `None`, which looks exactly like an
  unreadable receipt.
- The configured model spends tokens on its own reasoning before answering:
  `max_tokens=60` returned `content=''` with `finish_reason='length'`.  The
  reader asks for 400 and treats a `length` finish as a failure, so a truncated
  answer can never be parsed as an amount.

## Validation Result

- Full suite: `.venv/bin/python -m unittest discover -s tests -t .` — **634 tests, OK** (11 new in `tests/test_spec_062.py`).
- `.venv/bin/python -m compileall -q app tests` clean; `git diff --check` clean.
- Live read of the Fereypour receipt through `ReceiptReader(Config.from_env())` returned `'۱۱,۵۰۰,۰۰۰ ریال'`, which `Bot.parse_vision_amount` turns into 1,150,000 تومان.
- Deployed with `backup_db.py` + `systemctl restart sans-bot`; poller back up.
- Not exercised live: the 20-minute silence itself (no player left a photo unanswered after the deploy).  The sweep, the image read, the debt fallback, the manual-entry branch and the duplicate guard are covered by tests only.
