"""SPEC-068: the report trusts a sum or difference of tool-returned amounts.

Two debt results (2,700,000 and 2,750,000) were added up in the answer
(5,450,000) and the detector reported the sum as an unverified amount.
"""

import unittest

from app import review
from tests.test_review import event
from tests.test_sans import BaseCase


class AmountCombinationTests(BaseCase):
    """AC-001..AC-003: derived sums are grounded, invented amounts still are not."""

    def findings(self, days=1):
        return {item['key']: item for item in review.detect(self.db.path, days)}

    def two_debts(self, first='2,700,000', second='2,750,000'):
        event(self.db, 'INCOMING', 'جمع بدهی من و مجتبی چقدره؟')
        event(self.db, 'TOOL_RESULT', f'query_database: بدهی: {first} تومان',
              {'result': f'بدهی: {first} تومان'})
        event(self.db, 'TOOL_RESULT', f'query_database: بدهی: {second} تومان',
              {'result': f'بدهی: {second} تومان'})

    def test_a_sum_of_two_tool_amounts_is_not_reported(self):
        self.two_debts()
        event(self.db, 'AGENT_REPLY', 'جمع بدهی خودت و مجتبی روی هم ۵,۴۵۰,۰۰۰ تومانه.',
              {'tool_calls': [1]})
        self.assertNotIn('unverified_number', self.findings())

    def test_a_difference_of_two_tool_amounts_is_not_reported(self):
        self.two_debts('900,000', '750,000')
        event(self.db, 'AGENT_REPLY', 'فرقش ۱۵۰٬۰۰۰ تومانه.', {'tool_calls': [1]})
        self.assertNotIn('unverified_number', self.findings())

    def test_an_underived_amount_is_still_reported(self):
        self.two_debts()
        event(self.db, 'AGENT_REPLY', 'جمعش ۹٬۹۹۹٬۰۰۰ تومان شد.', {'tool_calls': [1]})
        found = self.findings().get('unverified_number')
        self.assertIsNotNone(found)
        self.assertIn('9999000', found['samples'][0]['evidence'])


if __name__ == '__main__':
    unittest.main()
