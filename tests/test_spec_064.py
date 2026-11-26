"""SPEC-064: a receipt photo from a finished conversation is not pending.

A photo stored before SPEC-042 has no ``at`` and was kept forever; one from
2026-10-29 was still waiting four weeks later and hijacked an ordinary message
(«مسئول») with «مبلغ رسید را فقط به تومان بنویسید».  The sweep now drops such a
photo once its chat has been silent longer than the receipt TTL.
"""

import json
import time
import unittest

from app.bot import RECEIPT_TTL_SECONDS
from tests.test_sans import BaseCase


class StaleLegacyReceiptTests(BaseCase):
    def legacy(self, user=10):
        """Store a pending photo the way a pre-SPEC-042 row looks: no ``at``."""
        state = self.state(user)
        state['receipt'] = {'file_id': 'photo-old', 'file_key': 'photo-old',
                            'media_type': 'photo', 'chat_id': user, 'message_id': 99}
        with self.db.conn:
            self.db.save_conversation(user, user, state, [])

    def state(self, user=10):
        row = self.db.one('SELECT state FROM conversations WHERE chat_id=? AND user_id=?',
                          (user, user))
        return json.loads(row['state']) if row and row['state'] else {}

    def set_last_message(self, chat, age_seconds):
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(time.time() - age_seconds))
        with self.db.conn:
            self.db.execute("INSERT INTO chat_messages(chat_id,user_id,sender_name,role,text,created_at) "
                            "VALUES (?,?,?,?,?,?)", (chat, chat, 'تست', 'user', 'سلام', stamp))

    def test_silent_chat_drops_the_legacy_photo(self):
        self.seed()
        self.legacy()
        self.set_last_message(10, RECEIPT_TTL_SECONDS + 3600)
        self.assertEqual(self.bot.sweep_receipts(), 0)
        self.assertNotIn('receipt', self.state())
        # Nothing was carded and nobody was told.
        self.assertFalse(self.db.all('SELECT * FROM receipts'))

    def test_live_chat_keeps_the_legacy_photo(self):
        self.seed()
        self.legacy()
        self.set_last_message(10, 60)
        self.assertEqual(self.bot.sweep_receipts(), 0)
        self.assertEqual(self.state()['receipt']['file_id'], 'photo-old')

    def test_chat_without_history_keeps_the_receipt(self):
        self.seed()
        self.legacy()
        self.assertEqual(self.bot.sweep_receipts(), 0)
        self.assertIn('receipt', self.state())
