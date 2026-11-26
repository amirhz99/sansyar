"""SPEC-062: a receipt photo that never gets an amount becomes an admin card.

On 2026-11-26 a player sent a transfer screenshot and no amount; the photo sat
in the conversation state, invisible to the admins, until it was carded by hand.
These tests pin the automatic path: read the image when possible, otherwise
build the card from the debt, and always say which of the two it was.
"""

import json
import time
import unittest

from app.bot import Bot, RECEIPT_SILENCE_SECONDS
from tests.test_sans import BaseCase


class FakeVision:
    """Stand-in for ``clients.ReceiptReader``: one canned answer per read."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def read(self, media):
        self.calls.append(media.get('file_id'))
        return self.answer


class SilentReceiptTests(BaseCase):
    def owe(self, amount=150000):
        self.apply('attendance', session=1, player=1, guests=0)
        self.apply('finalize', session=1)
        self.assertEqual(self.service.balance(1), amount)

    def state(self, user=10):
        row = self.db.one('SELECT state FROM conversations WHERE chat_id=? AND user_id=?',
                          (user, user))
        return json.loads(row['state']) if row and row['state'] else {}

    def silence(self, user=10, minutes=None):
        """Age the pending receipt so the sweep considers it silent."""
        stale = self.state(user)
        stale['receipt']['at'] = int(time.time()) - (minutes or 21) * 60
        with self.db.conn:
            self.db.execute('UPDATE conversations SET state=? WHERE chat_id=? AND user_id=?',
                            (json.dumps(stale), user, user))

    def carded(self):
        return self.db.all('SELECT * FROM receipts')

    def group_text(self):
        return self.replies(-100)

    def test_readable_image_cards_the_amount(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('1500000 ریال')
        self.receipt('photo-1')
        self.silence()
        self.assertEqual(self.bot.sweep_receipts(), 1)
        row = self.carded()[0]
        self.assertEqual(row['amount'], 150000)
        self.assertEqual(row['player_id'], 1)
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(self.bot.vision.calls, ['photo-1'])
        self.assertIn('از تصویر', self.group_text())
        self.assertNotIn('receipt', self.state())
        photo = [json.loads(r['payload']) for r in
                 self.db.all("SELECT payload FROM outbox WHERE method='sendPhoto'")]
        self.assertEqual(len(photo), 1)
        self.assertEqual(photo[0]['chat_id'], -100)

    def test_rial_reading_is_converted(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('۱۱٬۵۰۰٬۰۰۰ ریال')
        self.receipt('photo-1')
        self.silence()
        self.bot.sweep_receipts()
        self.assertEqual(self.carded()[0]['amount'], 1150000)

    def test_unreadable_image_falls_back_to_the_balance(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision(None)
        self.receipt('photo-1')
        self.silence()
        self.assertEqual(self.bot.sweep_receipts(), 1)
        self.assertEqual(self.carded()[0]['amount'], 150000)
        text = self.group_text()
        self.assertIn('از روی بدهی', text)
        self.assertIn('مبلغ رسید را نفرستاد', text)

    def test_nonsense_reading_falls_back_to_the_balance(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('NONE')
        self.receipt('photo-1')
        self.silence()
        self.bot.sweep_receipts()
        self.assertEqual(self.carded()[0]['amount'], 150000)

    def test_fresh_receipt_is_untouched(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('1500000 ریال')
        self.receipt('photo-1')
        self.assertEqual(self.bot.sweep_receipts(), 0)
        self.assertFalse(self.carded())
        self.assertEqual(self.bot.vision.calls, [])
        self.assertIn('receipt', self.state())

    def test_second_sweep_is_idempotent(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('1500000 ریال')
        self.receipt('photo-1')
        self.silence()
        self.bot.sweep_receipts()
        self.assertEqual(self.bot.sweep_receipts(), 0)
        self.assertEqual(len(self.carded()), 1)

    def test_no_balance_and_no_reading_asks_for_manual_entry(self):
        self.seed()                      # no attendance: balance is zero
        self.bot.vision = FakeVision(None)
        self.receipt('photo-1')
        self.silence()
        self.assertEqual(self.bot.sweep_receipts(), 1)
        self.assertFalse(self.carded())
        self.assertIn('دستی', self.group_text())
        self.assertNotIn('receipt', self.state())

    def test_late_amount_is_not_duplicated(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('1500000 ریال')
        self.receipt('photo-1')
        media = self.state()['receipt']      # the pending photo, before the amount
        self.send('150000')                  # the player typed the amount in time
        self.assertEqual(len(self.carded()), 1)
        # A state that still carries the same photo (a lost clear) must not
        # produce a second receipt for the same file.
        media['at'] = int(time.time()) - 21 * 60
        with self.db.conn:
            self.db.execute('UPDATE conversations SET state=? WHERE chat_id=10 AND user_id=10',
                            (json.dumps({'receipt': media}),))
        self.assertEqual(self.bot.sweep_receipts(), 0)
        self.assertEqual(len(self.carded()), 1)
        self.assertEqual(self.bot.vision.calls, [])
        self.assertNotIn('receipt', self.state())

    def test_player_is_told_the_source(self):
        self.seed()
        self.owe()
        self.bot.vision = FakeVision('1500000 ریال')
        self.receipt('photo-1')
        self.silence()
        self.bot.sweep_receipts()
        told = self.replies(10)
        self.assertIn('150,000 تومان', told)
        self.assertIn('از تصویر', told)


class VisionAmountTests(unittest.TestCase):
    """The reader's one line is parsed with the SPEC-061 unit rules."""

    def test_reading_forms(self):
        self.assertEqual(Bot.parse_vision_amount('11500000 ریال'), 1150000)
        self.assertEqual(Bot.parse_vision_amount('۱۱٬۵۰۰٬۰۰۰ ریال'), 1150000)
        self.assertEqual(Bot.parse_vision_amount('مبلغ: 1150000 تومان'), 1150000)
        self.assertEqual(Bot.parse_vision_amount('1500000 تومن'), 1500000)

    def test_reading_is_refused_when_absent_or_fractional(self):
        for answer in (None, '', 'NONE', 'نمیتوانم بخوانم', '11500005 ریال'):
            self.assertIsNone(Bot.parse_vision_amount(answer), answer)
