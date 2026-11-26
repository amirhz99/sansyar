"""SPEC-063: an amount that carries a label is still an amount.

On 2026-11-07 a player answered a pending receipt with
``مبلغ رسید: ۵۲۵۰۰۰۰ تومان`` and the bot refused it three times, because the last
line was not a bare number.  These tests pin the label rule and keep the
"a number inside prose is not a payment" rule intact.
"""

import json
import unittest

from app.bot import Bot
from tests.test_sans import BaseCase


class LabelledAmountTests(unittest.TestCase):
    """AC-001..AC-003: one known label in front of the number is allowed."""

    def test_labelled_toman_is_an_amount(self):
        self.assertEqual(Bot.parse_amount('مبلغ رسید: ۵۲۵۰۰۰۰ تومان'), 5250000)
        self.assertEqual(Bot.parse_amount('مبلغ: 5250000'), 5250000)
        self.assertEqual(Bot.parse_amount('مبلغ 5250000 تومان'), 5250000)
        self.assertEqual(Bot.parse_amount('واریز 5250000'), 5250000)
        self.assertEqual(Bot.parse_amount('واریزی: 5250000'), 5250000)
        self.assertEqual(Bot.parse_amount('پرداخت = 5250000'), 5250000)
        self.assertEqual(Bot.parse_amount('رسید: 5250000'), 5250000)

    def test_labelled_rial_is_converted(self):
        self.assertEqual(Bot.parse_amount('مبلغ رسید: 52500000 ریال'), 5250000)
        self.assertEqual(Bot.parse_amount_detail('مبلغ رسید: 52500000 ریال'),
                         (5250000, 52500000, 'rial'))

    def test_sentence_with_a_number_is_refused(self):
        for body in ('مبلغ را 1050000 کردم', 'نتیجه بررسی چی شد؟',
                     'آقا حساب ما چقدر شد؟', 'فکر کنم ۱۰۵۰۰۰۰',
                     'رسیدم را فرستادم', 'بابت سید امین و سید مجتبی'):
            self.assertIsNone(Bot.parse_amount(body), body)

    def test_last_line_rule_survives_the_label(self):
        # A labelled amount is still only read from the last line.
        self.assertEqual(Bot.parse_amount('بدهی حبیب\nمبلغ: 650000'), 650000)
        self.assertIsNone(Bot.parse_amount('مبلغ: 650000\nپرداخت شد'))


class LabelledReceiptTests(BaseCase):
    """AC-004: the exact message that was refused in production now records."""

    def test_labelled_amount_records_the_receipt(self):
        self.seed()
        self.apply('attendance', session=1, player=1, guests=0)
        self.apply('finalize', session=1)
        self.receipt('photo-1')
        self.send('مبلغ رسید: ۱۵۰۰۰۰ تومان')
        row = self.db.one('SELECT * FROM receipts')
        self.assertEqual(row['amount'], 150000)
        self.assertEqual(row['file_id'], 'photo-1')
        state = self.db.one('SELECT state FROM conversations WHERE chat_id=10 AND user_id=10')
        self.assertNotIn('receipt', json.loads(state['state'] or '{}'))
