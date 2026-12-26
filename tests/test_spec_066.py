"""SPEC-066: the report stops flagging amounts and card answers it can verify.

A bank SMS writes «۶،۰۰۰،۰۰۰- ریال» (Arabic comma, dash before the unit), which
the amount parser ignored, so the bot's correct answer looked fabricated.  And
«شماره کارت بفرست» is answered from the settings snapshot injected into every
prompt, not from a database read, so it is not a "missing read".
"""

import unittest

from app import review
from tests.test_review import event
from tests.test_sans import BaseCase


class ReportFalseAlarmTests(BaseCase):
    """AC-001..AC-003: false alarms are gone, a guessed number is still caught."""

    def findings(self, days=1):
        return {item['key']: item for item in review.detect(self.db.path, days)}

    def test_a_rial_amount_in_the_transfer_sms_matches_the_answer(self):
        sms = ('انتقال پول\nکارت ب کارت با موفقیت انجام شد.\n'
               'مبلغ واریزی: ۶،۰۰۰،۰۰۰- ریال\nکارت مقصد: ۵۰۴۱۷۲XXXXXX۴۶۷۴')
        event(self.db, 'INCOMING', sms)
        event(self.db, 'TOOL_RESULT', 'propose_financial_change: پیشنهاد ارسال شد.',
              {'tool': 'propose_financial_change', 'result': 'پیشنهاد ارسال شد.'})
        event(self.db, 'AGENT_REPLY',
              'مبلغ ۶٬۰۰۰٬۰۰۰ ریال یعنی ۶۰۰ هزار تومان را برای تأیید ادمین فرستادم.',
              {'tool_calls': [1]})
        self.assertNotIn('unverified_number', self.findings())

    def test_a_card_number_from_the_prompt_is_not_a_missing_read(self):
        with self.db.conn:
            self.db.set_setting('card', '5041721076234674 (بانک رسالت - علی صدری)')
        event(self.db, 'INCOMING', 'شماره کارت بفرست')
        event(self.db, 'AGENT_REPLY',
              'شماره کارت: 5041721076234674 (بانک رسالت - علی صدری)\n'
              'پس از واریز، تصویر رسید را همین‌جا بفرست.',
              {'tool_calls': []})
        self.assertNotIn('missing_read', self.findings())

    def test_a_guessed_balance_is_still_a_missing_read(self):
        event(self.db, 'INCOMING', 'بدهی من چقدره؟')
        event(self.db, 'AGENT_REPLY', 'بدهی‌ات 450,000 تومان است.', {'tool_calls': []})
        self.assertIn('missing_read', self.findings())


if __name__ == '__main__':
    unittest.main()
