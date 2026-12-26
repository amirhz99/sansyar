"""SPEC-065: a markup edit for a missing message is dropped like any dead edit.

SPEC-056 dropped a rejected ``editMessageReplyMarkup`` only for HTTP 400/403.
Bale answers 404 when the message can no longer be edited, so one expired card
edit was retried 259 times and held up the queue behind it.
"""

import unittest

from app.clients import APIError
from app.main import flush_outbox
from tests.test_sans import BaseCase


class DeadMarkupEditTests(BaseCase):
    """AC-001..AC-002: a 404 edit is dropped and the queue keeps moving."""

    def test_a_404_markup_edit_is_dropped(self):
        class Gone:
            def call(self, method, payload):
                raise APIError('HTTP 404', code=404)

        with self.db.conn:
            self.db.queue('editMessageReplyMarkup',
                          {'chat_id': 1716443743, 'message_id': 3550,
                           'reply_markup': {'inline_keyboard': []}})
        flush_outbox(self.db, Gone(), pace=0)

        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM outbox')['n'], 0)

    def test_the_queue_does_not_stall_behind_it(self):
        sent = []

        class Mixed:
            def call(self, method, payload):
                if method == 'editMessageReplyMarkup':
                    raise APIError('HTTP 404', code=404)
                sent.append((method, payload))
                return {'message_id': 1}

        with self.db.conn:
            self.db.queue('editMessageReplyMarkup',
                          {'chat_id': 1716443743, 'message_id': 3550,
                           'reply_markup': {'inline_keyboard': []}})
            self.db.queue('sendMessage', {'chat_id': 10, 'text': 'سلام'})
        flush_outbox(self.db, Mixed(), pace=0)

        self.assertEqual([method for method, _ in sent], ['sendMessage'])
        self.assertEqual(sent[0][1]['text'], 'سلام')
        self.assertEqual(self.db.one('SELECT COUNT(*) n FROM outbox')['n'], 0)


if __name__ == '__main__':
    unittest.main()
