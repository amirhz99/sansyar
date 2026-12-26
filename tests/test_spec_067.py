"""SPEC-067: a debt detail view needs the user's own request, and the card rides.

The model used to pass ``detail='full'`` on ordinary debt questions, producing
the long ledger walk plus per-session list; and it sometimes wrote the debt
sentence without the card number the tool had returned.
"""

import unittest

from tests.test_sans import BaseCase

CARD = '5041721076234674 (بانک رسالت - علی صدری)'
CARD_FA = '۵۰۴۱۷۲۱۰۷۶۲۳۴۶۷۴ (بانک رسالت - علی صدری)'


class DebtDetailGateTests(BaseCase):
    """AC-001..AC-004: summary unless the user asked, card always in the answer."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.apply('adjustment', player=1, amount=350000, note='بدهی قبلی')
        with self.db.conn:
            self.db.set_setting('card', CARD)
            self.db.set_setting('payment_note', 'رسید را همین‌جا بفرستید.')

    def tools(self, message=''):
        from app.agent import SansAgent
        effects = {}
        agent = SansAgent(self.bot)
        built = agent._make_tools(10, 10, False, {'first_name': 'علی'}, effects,
                                  current_message=message)
        return {tool.name: tool for tool in built}, effects

    def test_an_unrequested_detail_flag_still_answers_summary(self):
        tools, _ = self.tools('بدهی من چقدره')
        out = tools['query_database'].invoke({'target': 'debt', 'detail': 'full'})

        self.assertIn('بدهی: 350,000 تومان', out)
        self.assertIn(f'کارت: {CARD}', out)
        self.assertNotIn('گردش حساب', out)

    def test_a_detail_request_in_the_message_unlocks_the_full_view(self):
        tools, _ = self.tools('ریز بدهیمو بده')
        out = tools['query_database'].invoke({'target': 'debt', 'detail': 'full'})

        self.assertIn('گردش حساب', out)
        self.assertIn('بدهی قبلی', out)

    def test_a_debt_answer_without_the_card_gets_it_appended(self):
        tools, effects = self.tools('بدهی من چقدره')
        tools['query_database'].invoke({'target': 'debt'})
        agent = self.bot.agent

        reply = 'بدهی‌ات الآن ۴۰۰٬۰۰۰ تومانه (سانس ۲۷ آذر هم نهایی شده).'
        final = agent._finalize_reply(reply, effects)
        self.assertEqual(final, f'{reply}\nکارت: {CARD}')

        already = f'بدهی‌ات ۴۰۰٬۰۰۰ تومانه.\nکارت: {CARD_FA}'
        self.assertEqual(agent._finalize_reply(already, effects), already)

    def test_a_settled_account_gets_no_card_block(self):
        self.apply('adjustment', player=1, amount=-350000, note='تسویه')
        tools, effects = self.tools('بدهی من چقدره')
        out = tools['query_database'].invoke({'target': 'debt'})

        self.assertNotIn('کارت:', out)
        self.assertNotIn('debt_card', effects)
        self.assertEqual(self.bot.agent._finalize_reply('حسابت صاف است.', effects),
                         'حسابت صاف است.')


if __name__ == '__main__':
    unittest.main()
