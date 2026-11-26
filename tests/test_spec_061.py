"""SPEC-061: a Rial amount is a unit, not a mistake.

On 2026-11-26 a player declared ``52500000`` (Rial) for a 5,450,000 Toman debt.
The parser read it as Toman, the model called it an extra zero, and no receipt
was ever recorded.  These tests pin the two halves of the fix: the parser knows
the Rial unit, and a bare 10x figure becomes a question instead of a refusal.
"""

import json
import unittest

from app.bot import Bot
from tests.test_sans import BaseCase


class RialAmountTests(unittest.TestCase):
    """AC-001..AC-003: the unit decides the value, and Rial is a unit."""

    def test_rial_declaration_is_converted(self):
        self.assertEqual(Bot.parse_amount('52500000 ریال'), 5250000)
        self.assertEqual(Bot.parse_amount('۵۲٬۵۰۰٬۰۰۰ ریال'), 5250000)
        self.assertEqual(Bot.parse_amount(' 1500000 ريال '), 150000)
        self.assertEqual(Bot.parse_amount_detail('52500000 ریال'), (5250000, 52500000, 'rial'))

    def test_rial_fraction_is_refused(self):
        # 1,050,005 ریال is 105,000.5 Toman: refuse rather than round money.
        self.assertIsNone(Bot.parse_amount('1050005 ریال'))
        self.assertIsNone(Bot.parse_amount_detail('1050005 ریال'))

    def test_bare_and_toman_amounts_are_unchanged(self):
        self.assertEqual(Bot.parse_amount('5250000'), 5250000)
        self.assertEqual(Bot.parse_amount('5250000 تومان'), 5250000)
        self.assertEqual(Bot.parse_amount('5250000 تومن'), 5250000)
        self.assertEqual(Bot.parse_amount_detail('5250000'), (5250000, None, None))
        self.assertEqual(Bot.parse_amount_detail('5250000 تومان'), (5250000, None, 'toman'))
        self.assertIsNone(Bot.parse_amount('مبلغ را 5250000 کردم'))


class RialReceiptFlowTests(BaseCase):
    """AC-004..AC-009: the receipt is stored in Toman and the admin sees both."""

    def state(self, user=10):
        row = self.db.one('SELECT state FROM conversations WHERE chat_id=? AND user_id=?',
                          (user, user))
        return json.loads(row['state']) if row and row['state'] else {}

    def owe(self, amount=150000):
        """Leave the linked player owing exactly ``amount`` Toman."""
        self.apply('attendance', session=1, player=1, guests=0)
        self.apply('finalize', session=1)
        self.assertEqual(self.service.balance(1), amount)

    def test_rial_receipt_is_stored_in_toman(self):
        self.seed()
        self.owe()
        self.receipt('photo-1')
        self.send('1500000 ریال')
        row = self.db.one('SELECT * FROM receipts')
        self.assertEqual(row['amount'], 150000)
        self.assertEqual(row['file_id'], 'photo-1')
        self.assertNotIn('receipt', self.state())

    def test_admin_card_shows_both_figures(self):
        self.seed()
        self.owe()
        self.receipt('photo-1')
        self.send('1500000 ریال')
        photo = [json.loads(r['payload']) for r in self.db.all("SELECT payload FROM outbox WHERE method='sendPhoto'")]
        self.assertEqual(len(photo), 1)
        self.assertIn('150,000 تومان', photo[0]['caption'])
        self.assertIn('1,500,000 ریال', photo[0]['caption'])
        self.assertIn('1,500,000 ریال', self.replies(-100))

    def test_bare_tenfold_figure_asks_for_the_unit(self):
        self.seed()
        self.owe()
        self.receipt('photo-1')
        self.send('1500000')
        # Nothing is recorded and the photo is still waiting for an amount.
        self.assertFalse(self.db.all('SELECT * FROM receipts'))
        self.assertEqual(self.state()['receipt']['file_id'], 'photo-1')
        reply = self.last_reply(10)
        self.assertIn('ریال', reply)
        self.assertIn('150,000 تومان', reply)
        # The old answer blamed the player's zero; that sentence is gone.
        self.assertNotIn('صفر اضافه', reply)

    def test_explicit_toman_passes_the_guard(self):
        self.seed()
        self.owe()
        self.receipt('photo-1')
        self.send('1500000 تومان')
        row = self.db.one('SELECT * FROM receipts')
        self.assertEqual(row['amount'], 1500000)

    def test_amount_command_accepts_rial(self):
        self.seed()
        self.owe()
        self.receipt('photo-1')
        self.send('/amount 1500000 ریال')
        row = self.db.one('SELECT * FROM receipts')
        self.assertEqual(row['amount'], 150000)

    def test_no_outstanding_balance_is_not_blocked(self):
        # A settled player paying ahead has nothing to compare the figure with.
        self.seed()
        self.assertEqual(self.service.balance(1), 0)
        self.receipt('photo-1')
        self.send('1500000')
        row = self.db.one('SELECT * FROM receipts')
        self.assertEqual(row['amount'], 1500000)
