import json
import logging
import os
import re
import sqlite3
import time
import uuid

from .agent import SansAgent, support_contact
from .ai_context import AIContextBuilder
from .clients import APIError
from .content import ADMIN_HELP, DEFAULTS, HELP, SYSTEM_PROMPT
from .db import dumps
from .domain import ConversationState, DeclaredDirection, EntityRef, Intent, ResponseLevel
from .keyboards import CONTACT_BUTTON as _CONTACT_BUTTON
from .keyboards import contact_keyboard as _contact_keyboard
from .keyboards import hide_keyboard as _hide_keyboard
from .presentation import SessionView
from .service import (ADMIN_ACTIONS, DETAIL_WORDS, Service, UserError, integer, normalize,
                      normalize_phone, text)
from . import review

# A greeting is answered by the model, but it is never allowed to trigger an
# action.  This line is only the fail-closed fallback and the reply for a
# greeting that the model tried to turn into an operation.
GREETING_REPLY = 'سلام! در خدمتم؛ بفرمایید چه کاری برایتان انجام دهم؟'

LOG = logging.getLogger('sans')

# SPEC-048: a reply to the bot's own message that reads as a complaint is
# recorded as feedback for the daily self-review.  Only the bot's own answers
# are eligible, so an ordinary conversation can never be mistaken for a report.
COMPLAINT_MARKERS = ('غلط', 'اشتباه', 'نادرست', 'درست نیست', 'درست نبود', 'جواب نداد')
FEEDBACK_CONFIRMATION = 'ثبت شد ✅ این مورد در گزارش بعدی ربات می‌آید.'

# SPEC-028: the acknowledgement message is a progress feed.  It is edited step by
# step while a turn runs and is then left alone forever: the answer always goes
# out as a new message.  The four texts below are a fixed catalogue, so no tool
# name, player name, amount, or receipt content can reach it.
PROGRESS_START = '⏳ در حال بررسی درخواست…'
PROGRESS_READING = '🔎 در حال خواندن اطلاعات…'
PROGRESS_WRITING = '✍️ در حال ثبت تغییرات…'
PROGRESS_ANSWERING = '💬 در حال آماده‌سازی پاسخ…'
PROGRESS_STEPS = frozenset({PROGRESS_START, PROGRESS_READING,
                            PROGRESS_WRITING, PROGRESS_ANSWERING})
# Two edits closer than this would burst the provider on a very fast turn.
PROGRESS_MIN_INTERVAL = 0.0

# SPEC-042: a receipt photo waits for its amount inside ``conversations.state``.
# Without a limit that photo stayed pending for 13 hours in production and every
# later message from the same account was read as "the amount of that receipt".
RECEIPT_TTL_SECONDS = 24 * 60 * 60
RECEIPT_EXPIRED_NOTICE = ('رسید قبلی منقضی شد چون مبلغش فرستاده نشد. '
                          'اگر هنوز پرداخت کرده‌اید عکس رسید را دوباره بفرستید.')
# SPEC-061: an amount is money only once its unit is known.  A player's bank app
# shows Rial, so every prompt that asks for an amount must show both units.
AMOUNT_FORMAT_NOTICE = ('مبلغ رسید را با واحدش بنویسید؛ مثلاً 1050000 تومان یا 10500000 ریال. '
                        'برای لغو /cancel.')
RECEIPT_ASK_AMOUNT = ('رسید دریافت شد. مبلغ دقیق را با واحدش بفرستید؛ '
                      'مثلاً /amount 150000 یا /amount 1500000 ریال. برای لغو /cancel.')
# SPEC-061: a *bare* figure this many times the outstanding balance is a unit
# question, not a payment.  An explicit «تومان»/«ریال» is always taken as declared.
AMBIGUOUS_AMOUNT_FACTOR = 7
# SPEC-063: the closed set of labels a player may put in front of the amount.
# The label must be followed by the digits themselves, so a sentence that merely
# mentions a number («مبلغ را 1050000 کردم») is still not a payment.
AMOUNT_LABEL = re.compile(r'^(?:مبلغ(?:\s+رسید)?|رسید|واریزی|واریز|پرداخت)\s*[:=]?\s*')
# SPEC-062: how long a receipt photo may wait for its amount before the bot
# cards it itself.  A constant, not a setting: a stale value must never make the
# bot card a photo the player is still filling in.
RECEIPT_SILENCE_SECONDS = 20 * 60


def progress_enabled():
    """SPEC-027/028: ``PROGRESS_UPDATES=0`` disables the progress feed."""
    raw = os.getenv('PROGRESS_UPDATES', '').strip().lower()
    return raw not in {'0', 'false', 'no', 'off'}


def _valid_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _valid_int(value):
    """SPEC-040: any real integer, including the negative id of a group.

    ``_valid_id`` is deliberately positive-only because it guards user ids; a
    Bale group id is normally negative, so chat discovery needs its own check.
    """
    return isinstance(value, int) and not isinstance(value, bool)


class TurnProgress:
    """SPEC-028: a de-duplicated, rate-limited editor for one progress message.

    The feed is intentionally fail-open.  Every failure is swallowed: progress is
    a UX aid and must never abort, retry, or slow down a turn.
    """

    def __init__(self, client, chat_id, message_id, min_interval=PROGRESS_MIN_INTERVAL):
        self.client = client
        self.chat_id = chat_id
        self.message_id = message_id
        self.min_interval = max(0.0, float(min_interval))
        self.shown = None
        self.closed = False
        self.last_at = None
        self.warned = False

    def _warn_once(self, action, exc):
        """Report the first failure of one feed at WARNING (SPEC-046).

        These failures used to be swallowed at DEBUG, so a broken feed was
        invisible in the journal: the user saw a frozen «در حال بررسی» line and
        the log showed nothing at all.  One line per turn is enough.
        """
        if self.warned:
            return
        self.warned = True
        LOG.warning('Progress %s failed for chat %s (%s); this turn keeps its answer',
                    action, self.chat_id, exc)

    def step(self, text):
        """Show ``text`` on the progress message; return ``True`` if it was sent."""
        if self.closed or text not in PROGRESS_STEPS or text == self.shown:
            return False
        now = time.monotonic()
        if self.last_at is not None and now - self.last_at < self.min_interval:
            return False
        # Mark first so a retried model path cannot send the same line twice.
        self.shown = text
        self.last_at = now
        try:
            self.client.call('editMessageText', {'chat_id': self.chat_id,
                                                 'message_id': self.message_id,
                                                 'text': text})
            return True
        except APIError as exc:
            self._warn_once('edit', exc)
        except Exception as exc:  # a progress line must never break a turn.
            self._warn_once('edit', exc)
        return False

    def close(self):
        """SPEC-028: stop the feed and remove its message.

        The answer is already on its way as a new message, so a leftover
        «در حال …» line would contradict it.  A feed that never displayed a step
        has nothing to remove and sends no request.
        """
        if self.closed:
            return False
        self.closed = True
        if self.shown is None:
            return False
        # SPEC-046: Bale answered HTTP 500 once for a removal that the next
        # attempt accepted, so one immediate retry is worth it.  It stays
        # bounded: no sleep, no loop, no exception.  A message older than 48
        # hours cannot be deleted at all; that is fine too.
        error = None
        for _ in (1, 2):
            try:
                self.client.call('deleteMessage', {'chat_id': self.chat_id,
                                                   'message_id': self.message_id})
                return True
            except Exception as exc:  # a progress line must never break a turn.
                error = exc
        self._warn_once('removal', error)
        return False

    def __call__(self, text):
        return self.step(text)


# SPEC-016: a contact card can only be obtained through a reply-keyboard button.
# SPEC-019: the markup itself lives in ``app/keyboards.py`` so the service layer
# can attach it without importing ``Bot``.  This name stays importable here.
CONTACT_BUTTON = _CONTACT_BUTTON

# SPEC-017: readable names for the values a new session may inherit.
DEFAULT_LABELS = {'location': 'محل', 'venue_cost': 'هزینهٔ زمین', 'person_fee': 'سهم هر نفر'}

# SPEC-011: a proposal stays trustworthy for one day.  Staleness is decided by
# the proposal's own facts (see ``Service.guard``), never by the global revision
# counter, so approving one card cannot expire its siblings.
PROPOSAL_TTL = 86400

# SPEC-015: an admin may close cards younger than the TTL, but the accepted age
# stays inside one year so a typo cannot look like an unbounded request.
MAX_EXPIRY_HOURS = 8760

# SPEC-014: a private reply to a proactive notice is handed back to the admins.
RELAY_CONFIRMATION = 'پیام شما برای ادمین‌ها ارسال شد ✅'

# SPEC-034: a command that does not exist is answered with one line, never with
# the whole guide.  The guide looked like a success, so a typo went unnoticed.
UNKNOWN_COMMAND = ('این دستور را نمی‌شناسم.\n'
                   'برای دیدن کارهای ممکن /help را بفرست، یا همان درخواست را '
                   'به فارسی معمولی بنویس.')

# SPEC-021: the first private message is answered by the bot itself, never by the
# model, so a stranger always sees the same short instruction and never an
# internal term such as «اتصال حساب» or a provider error.
WELCOME_NEW = ('سلام 👋 خوش آمدی.\n'
               'دو چیز برای شروع لازم است:\n'
               '• نام و نام خانوادگی کاملت را بنویس (مثل «سعید کاظمی»)\n'
               '• شمارهٔ موبایلت را با دکمهٔ زیر بفرست\n'
               'هر کدام را اول فرستادی، بعدی را خودم می‌پرسم.')
WELCOME_NAME_ONLY = ('سلام 👋 خوش آمدی. شماره‌ات را دارم ✅\n'
                     'فقط نام و نام خانوادگی کاملت را بنویس.')
WELCOME_PHONE_ONLY = ('سلام {name} 👋 خوش آمدی.\n'
                      'فقط شمارهٔ موبایلت را با دکمهٔ زیر بفرست.')
WELCOME_COMPLETE = ('سلام {name} 👋 خوش آمدی. هر کاری داشتی بگو:\n'
                    'بدهی، سانس، شمارهٔ کارت یا راهنما.')


def buttons(yes, no):
    return [[{'text': 'تأیید', 'callback_data': yes}, {'text': 'رد', 'callback_data': no}]]


# SPEC-056: a card that has been answered says so in its own last line, so a
# decided card can never be mistaken for an open one.
CARD_APPROVED = '✅ تأیید شد'
CARD_REJECTED = '❌ رد شد'
CARD_CREATED = '✅ بازیکن ساخته شد'
# SPEC-059: a second card for a pair that is already linked.
CARD_ALREADY_LINKED = '✅ از قبل وصل بودند'
# The provider refuses a text longer than this; a card that would grow past it
# only loses its keyboard.
CARD_TEXT_LIMIT = 4096


class Bot:
    def __init__(self, db, config, ai, vision=None):
        self.db, self.config, self.ai = db, config, ai
        self.service = Service(db)
        self.vision = vision                  # SPEC-062: reads a receipt image
        self.link_was_duplicate = False      # SPEC-059
        self.context_builder = AIContextBuilder(db, self.service)
        self.session_view = SessionView(self.service)
        self.system_prompt = SYSTEM_PROMPT
        self.content_defaults = DEFAULTS
        self.agent = SansAgent(self)

    def is_admin(self, chat_id, user_id):
        """Return whether this sender may act as an admin in this chat.

        The configured admin group is the permission boundary for its members.
        SPEC-020: an allowlisted user id also keeps admin powers in a private
        chat, so the owner of the bot is not treated as a stranger in his own
        private conversation.

        SPEC-038: ``admin_access`` decides *who counts as an admin*, and the
        default ``group_members`` means "everyone in the admin group".  That is
        the documented contract (``ADMIN_USER_IDS`` is optional), so it is kept
        as-is.  An installation that wants a stricter rule sets
        ``admin_access=allowlist``; the gate then trusts the id, not the chat,
        everywhere.  The point of the sweep that found this was to state the
        contract precisely rather than to change it silently.
        """
        if (isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0
                or isinstance(chat_id, bool) or not isinstance(chat_id, int)):
            return False
        if chat_id == self.config.admin_group:
            return True
        return (chat_id == user_id and self.config.admin_access == 'allowlist'
                and user_id in self.config.admins)

    def allowed_chat(self, chat):
        """Return whether an update can be handled in this chat.

        The configured admin group is the only group boundary.  Private chats
        remain available for ordinary user flows; every other group is ignored
        before message, callback, or acknowledgement handling begins.
        """
        if not isinstance(chat, dict):
            return False
        chat_id = chat.get('id')
        if not isinstance(chat_id, int) or isinstance(chat_id, bool):
            return False
        chat_type = chat.get('type')
        if chat_id == self.config.admin_group:
            # Callback fixtures and some API payloads omit the chat type; the
            # configured group id still identifies the only enabled group.
            return chat_type in (None, 'group', 'supergroup')
        return chat_type == 'private' and chat_id > 0

    def allowed_update(self, update):
        if not isinstance(update, dict):
            return False
        callback = update.get('callback_query')
        if isinstance(callback, dict):
            message = callback.get('message')
        else:
            message = update.get('message')
        return isinstance(message, dict) and self.allowed_chat(message.get('chat'))

    def record_refused_chat(self, update):
        """SPEC-040: log the id of a chat the outer gate just refused.

        This is observation, not permission.  ``allowed_chat`` has already said
        no, and nothing here can make it say yes: the only effect is one
        ``REFUSED_CHAT`` row in the diagnostic log, written solely when the
        operator set ``discover_chat`` to the exact value ``1``.  Message text
        is deliberately not stored; only the numeric id, the chat type and the
        title reach the log.
        """
        if self.db.setting('discover_chat', '') != '1':
            return
        callback = update.get('callback_query')
        message = callback.get('message') if isinstance(callback, dict) else update.get('message')
        if not isinstance(message, dict):
            return
        chat = message.get('chat')
        if not isinstance(chat, dict):
            return
        chat_id = chat.get('id')
        if not _valid_int(chat_id):
            return
        kind = str(chat.get('type') or '?')
        title = str(chat.get('title') or '')[:60]
        self.db.log_agent_event(chat_id, 0, '', 'REFUSED_CHAT',
                                summary=f'{chat_id} {kind} {title}'.strip())

    @staticmethod
    def name_variants(value):
        """Return the accepted spellings of a name (SPEC-051).

        People type «مسئول», «مسیول» and «مسول» for the same word.  Normalising
        only ZWNJ and digits leaves the hamza in place, so the bot ignored the
        other two spellings while the room used them.  These variants are
        derived from the configured name, so no name is hard-coded here.
        """
        base = normalize(value).strip()
        if not base:
            return ()
        variants = {base,
                    base.replace('ئ', 'ی').replace('ء', ''),
                    base.replace('ئ', '').replace('ء', ''),
                    base.replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا'),
                    base.replace('ي', 'ی').replace('ك', 'ک')}
        return tuple(sorted(variant for variant in variants if variant))

    def addressed(self, msg, body):
        """Return whether a group message is directed at this bot.

        The bot identity comes from the values saved by ``getMe``.  Replying to
        another user's message is deliberately not sufficient, and a reply
        must match either this bot's id or its configured username.
        """
        if body.startswith('/'):
            return True
        normalized_body = normalize(body)
        names = list(self.name_variants(self.config.bot_name))
        bot_username = normalize(self.db.setting('bot_username')).lstrip('@').strip()
        name_match = any(re.search(rf'(?<!\w){re.escape(name)}(?!\w)', normalized_body)
                         for name in names)
        username_match = bool(bot_username and re.search(rf'(?<!\w)@{re.escape(bot_username)}(?!\w)', normalized_body))
        if name_match or username_match:
            return True

        reply_to = msg.get('reply_to_message')
        if not isinstance(reply_to, dict):
            return False
        sender = reply_to.get('from')
        if not isinstance(sender, dict):
            return False
        try:
            bot_id = int(self.db.setting('bot_id', '0'))
        except (TypeError, ValueError):
            bot_id = 0
        if bot_id > 0 and sender.get('id') == bot_id:
            return True
        reply_username = normalize(sender.get('username', '')).lstrip('@').strip()
        return bool(bot_username and reply_username == bot_username)

    @staticmethod
    def short_greeting(body, bot_name='', bot_username=''):
        """Recognize only a bare greeting, never a greeting plus a request."""
        greeting = normalize(body)
        if not greeting:
            return False
        phrases = ('سلام', 'درود', 'صبح بخیر', 'شب بخیر', 'وقت بخیر', 'خسته نباشید')
        names = [normalize(value).strip().lstrip('@') for value in (bot_name, bot_username)
                 if value and normalize(value).strip()]
        accepted = set(phrases)
        for phrase in phrases:
            for name in names:
                accepted.update((f'{phrase} {name}', f'{name} {phrase}',
                                 f'{phrase} @{name}', f'@{name} {phrase}'))
        return greeting in accepted

    def acknowledgement_chat(self, update):
        """Return the chat that should receive an immediate processing notice."""
        if not isinstance(update, dict) or update.get('callback_query'):
            return None
        msg = update.get('message')
        if not isinstance(msg, dict):
            return None
        chat = msg.get('chat', {})
        sender = msg.get('from', {})
        chat_id = chat.get('id')
        user_id = sender.get('id')
        if (not isinstance(chat_id, int) or not isinstance(user_id, int)
                or sender.get('is_bot') or not self.allowed_chat(chat)):
            return None
        private = chat.get('type') == 'private'
        if (msg.get('text') or msg.get('caption') or msg.get('contact')
                or msg.get('photo') or msg.get('document')):
            body = (msg.get('text') or msg.get('caption') or '').strip()
        else:
            body = ''
        if body.split('@')[0] == '/id':
            return chat_id
        # SPEC-021: `/start` is answered immediately by the welcome, so an extra
        # "processing" notice would only add noise.
        if body.split('@')[0] == '/start':
            return None
        # SPEC-045: a bare greeting is *not* exempt any more.  It is routed to the
        # model like any other free message, so it waits for the same answer every
        # other turn waits for.  It was silent here on the assumption that a
        # greeting is answered with one short line; on the agent path the model
        # composes it, and in production that took 7–13 seconds — a bot that looks
        # dead.  `/start` and the deterministic commands above stay quiet.
        # SPEC-033: a slash command is answered deterministically, so there is no
        # wait to explain.  `command()` decides, so the command list stays in one
        # place.  Media messages are exempt: an upload is slow enough to justify
        # the notice, and a receipt photo is not a command anyway.
        if (body.startswith('/') and not msg.get('photo') and not msg.get('document')
                and self.local_answer(body, self.is_admin(chat_id, user_id))):
            return None
        if private:
            return chat_id
        if not self.addressed(msg, body):
            return None
        return chat_id if (not body.startswith('/') or self.is_admin(chat_id, user_id)) else None

    def local_answer(self, body, admin):
        """Return whether ``message()`` answers ``body`` without the model (SPEC-033).

        ``command()`` is the single source of truth for the command list, so this
        asks it instead of repeating the names.  ``identify`` still gets the
        processing notice: it may rename, match and write to the ledger, and
        SPEC-033 makes it wait for a number.  Everything else is a plain read
        whose answer is ready immediately.
        """
        if not isinstance(body, str) or not body.startswith('/'):
            return False
        try:
            command = self.command(body, admin)
        except UserError:
            # A malformed command still gets its error, so no notice is needed.
            return True
        action = command.get('action') if isinstance(command, dict) else None
        return action not in (None, 'identify')

    @staticmethod
    def complaint_note(body):
        """Return the note when ``body`` reads as "this answer was wrong" (SPEC-048).

        Only a short complaint counts: a long message that happens to contain
        «غلط» is an ordinary request, and it must reach the model untouched.
        """
        text = (body or '').strip()
        if not text:
            return None
        if text.split('@')[0] == '/wrong':
            return text[len('/wrong'):].strip() or '❌'
        plain = normalize(text).strip(' .!؟?:؛')
        if plain in ('❌', '✖', '✗', 'x', '×', 'غلط'):
            return text
        if len(plain) <= 60 and any(marker in plain for marker in COMPLAINT_MARKERS):
            return text
        return None

    def feedback(self, msg, body, chat_id, user_id, admin, sender_name):
        """Record a complaint that replies to the bot's own answer (SPEC-048).

        A reply carries the text of the message being answered, so the report
        keeps the exact answer the person is complaining about without a new
        table or a message-id mapping.  Returns the confirmation to send, or
        ``None`` when the message is not feedback.
        """
        reply_to = msg.get('reply_to_message')
        if not isinstance(reply_to, dict):
            return None
        origin = reply_to.get('from') if isinstance(reply_to.get('from'), dict) else {}
        bot_id = int(self.db.setting('bot_id', '0') or 0)
        if not origin.get('is_bot') or (bot_id and origin.get('id') != bot_id):
            return None
        note = self.complaint_note(body)
        if note is None:
            return None
        self.db.log_agent_event(
            chat_id, user_id, sender_name, 'FEEDBACK',
            summary=note[:300],
            details={'answer': (reply_to.get('text') or '')[:800],
                     'answer_message_id': reply_to.get('message_id'),
                     'admin': bool(admin)},
        )
        return FEEDBACK_CONFIRMATION

    def proactive_answer(self, msg, chat_id, user_id):
        """Return the outreach row when ``msg`` answers a proactive notice.

        Only a reply to a message this bot delivered as outreach qualifies, and
        only plain text: a photo or a contact is still handled by the receipt
        and identity flows (SPEC-014).
        """
        if self.is_admin(chat_id, user_id) or user_id in self.config.admins:
            return None
        if msg.get('contact') or msg.get('photo') or msg.get('document'):
            return None
        body = (msg.get('text') or '').strip()
        reply_to = msg.get('reply_to_message')
        if not body or not isinstance(reply_to, dict):
            return None
        message_id = reply_to.get('message_id')
        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            return None
        return self.db.one('SELECT * FROM outreach WHERE chat_id=? AND message_id=?',
                           (chat_id, message_id))

    def progress(self, client, acknowledgement):
        """SPEC-028: return a ``TurnProgress`` for this turn, or ``None``.

        The feed edits the acknowledgement message directly through the client,
        never through the transactional outbox: progress is a UX aid, so it must
        neither wait for the ``BEGIN IMMEDIATE`` transaction to commit nor be
        rolled back with it.  Every failure is swallowed by design.
        """
        if client is None or not progress_enabled():
            return None
        edit = acknowledgement if isinstance(acknowledgement, dict) else {}
        chat_id = edit.get('chat_id')
        message_id = edit.get('message_id')
        if not (_valid_id(chat_id) and _valid_id(message_id)):
            return None
        return TurnProgress(client, chat_id, message_id)

    def process(self, update, acknowledgement=None, client=None):
        uid = update.get('update_id')
        if not isinstance(uid, int):
            return
        # SPEC-018: a coalesced turn represents several real updates; mark every
        # one of them processed so a restart cannot replay a fragment.
        coalesced = [ident for ident in (update.get('_coalesced') or [])
                     if isinstance(ident, int) and not isinstance(ident, bool)]
        offset = max([uid, *coalesced]) + 1
        # All domain changes, update offset, and outbound messages commit atomically.
        with self.db.conn:
            # An explicit outer transaction is essential: RELEASE of a root SAVEPOINT
            # would otherwise commit financial changes before the update acknowledgement.
            self.db.execute('BEGIN IMMEDIATE')
            if self.db.one('SELECT 1 FROM processed_updates WHERE update_id=?', (uid,)):
                return
            if not self.allowed_update(update):
                # SPEC-040: an operator cannot ask an unconfigured group for its
                # own id, because the refusal happens before any handler runs.
                # With ``discover_chat`` enabled the bot records that id in the
                # diagnostic log only; the refusal itself is unchanged, so the
                # gate stays fail-closed.
                self.record_refused_chat(update)
                # Advance the polling offset without invoking any bot path for
                # an unauthorized group.  This is infrastructure bookkeeping,
                # not message, conversation, or domain persistence.
                self.db.execute('INSERT INTO processed_updates(update_id) VALUES (?)', (uid,))
                self.db.set_setting('offset', offset)
                return
            callback = update.get('callback_query')
            if callback:
                self.callback(callback, client=client)
            elif update.get('message'):
                self.message(update['message'], acknowledgement, client=client)
            self.db.execute('INSERT INTO processed_updates(update_id) VALUES (?)', (uid,))
            for ident in coalesced:
                self.db.execute('INSERT OR IGNORE INTO processed_updates(update_id) VALUES (?)',
                                (ident,))
            self.db.set_setting('offset', offset)

    def new_pending(self, kind, payload, user_id, chat_id):
        ident = uuid.uuid4().hex[:16]
        # SPEC-011: store the facts this proposal depends on so a later approval
        # can tell "my facts changed" apart from "somebody else changed anything".
        guard = [self.service.guard(command) for command in payload] if kind == 'commands' else []
        self.db.execute('INSERT INTO pending(id,kind,payload,requester,chat_id,revision,guard,created_at) '
                        'VALUES (?,?,?,?,?,?,?,?)',
                        (ident, kind, dumps(payload), user_id, chat_id, self.db.revision,
                         dumps(guard), int(time.time())))
        return ident

    @staticmethod
    def contact_keyboard():
        """Return the reply keyboard that asks for the sender's own contact.

        Only ``keyboard`` is sent: ``resize_keyboard`` and ``one_time_keyboard``
        are not documented for the Bale API (SPEC-016).
        """
        return _contact_keyboard()

    @staticmethod
    def hide_keyboard():
        """Return the markup that dismisses the share-contact reply keyboard."""
        return _hide_keyboard()

    def player_without_phone(self, user_id):
        """Return the linked player when a phone number is still missing."""
        player = self.service.linked(user_id)
        return player if player and not player['phone'] else None

    def phone_missing(self, user_id):
        """Return whether this user still has no number on file (SPEC-032).

        A brand-new identity request carries the number it already knows, so the
        only source of truth is the pending card.  Reading it here keeps the
        reply and the admin card consistent: both say a number is missing.
        """
        pending = self.pending_identity(user_id)
        if not pending:
            return False
        row = self.db.one('SELECT payload FROM pending WHERE id=?', (pending['id'],))
        if not row:
            return False
        try:
            payload = json.loads(row['payload'])
        except ValueError:
            return False
        return not payload.get('phone_number')

    def welcomed(self, user_id):
        """Return whether this account already received the first-contact text."""
        return bool(self.db.setting(f'welcomed:{user_id}'))

    def help_reply(self, user_id, admin, private):
        """Return ``(text, keyboard, debt_line)`` for the ``help`` action (SPEC-032).

        One audience, one guide: the admin guide replaces the player guide
        instead of being appended to it, because an admin in the management
        group has no use for "send a receipt from your private chat".  The
        balance is returned separately so the guide itself stays constant,
        short, and free of a database round-trip.
        """
        if admin:
            return ADMIN_HELP, None, None
        player = self.service.linked(user_id) if private else None
        keyboard = None
        debt = None
        if player:
            balance = self.service.balance(player['id'])
            if balance > 0:
                debt = f'بدهی فعلی: {balance:,} تومان'
            elif balance < 0:
                debt = f'بستانکار: {abs(balance):,} تومان'
            else:
                debt = 'تسویه شده‌ای ✅'
            if not player['phone']:
                # SPEC-016: the one button that can share a number.
                keyboard = self.contact_keyboard()
        return HELP, keyboard, debt

    def pending_identity(self, user_id):
        """Return the open identity request of this user, if any (SPEC-021)."""
        return self.db.one("SELECT id FROM pending WHERE requester=? "
                           "AND kind IN ('identity','claim') AND status='pending'", (user_id,))

    def welcome(self, user_id):
        """Return ``(text, keyboard)`` for the first private contact (SPEC-021).

        The text depends only on what the database already knows, so it is
        deterministic and needs no model call.  It never mentions players,
        matching, or linking: the user is only asked for a name and a number.
        """
        linked = self.service.linked(user_id)
        contact = self.db.one('SELECT phone FROM contacts WHERE user_id=?', (user_id,))
        known_phone = bool(linked and linked['phone']) or bool(contact and contact['phone'])
        if linked and known_phone:
            return WELCOME_COMPLETE.format(name=linked['name']), None
        if linked:
            return WELCOME_PHONE_ONLY.format(name=linked['name']), self.contact_keyboard()
        if known_phone:
            return WELCOME_NAME_ONLY, None
        return WELCOME_NEW, self.contact_keyboard()

    def first_contact(self, msg, user_id, admin, private, body, state):
        """Return ``(reply, keyboard, terminal)`` for a first private contact.

        ``None`` means the message is handled exactly as before.  ``terminal``
        tells the caller that the welcome is the whole answer, so ``/start``, a
        bare greeting, and an empty body never reach the model.
        """
        if not private or admin:
            return None
        if msg.get('contact') or msg.get('photo') or msg.get('document'):
            return None
        if state.get('receipt'):
            return None
        if self.welcomed(user_id) or self.pending_identity(user_id):
            return None
        command = body.split('@')[0] if body.startswith('/') else ''
        if command and command != '/start':
            return None
        reply, keyboard = self.welcome(user_id)
        terminal = bool(command) or not body or self.short_greeting(
            body, self.config.bot_name, self.db.setting('bot_username'))
        return reply, keyboard, terminal

    def propose_settings(self, changes, user_id, chat_id):
        """Create one approval proposal for one or more settings changes.

        ``changes`` maps setting keys to their new values.  Nothing is written
        until an admin presses «تأیید»; the model can only prepare the
        proposal.
        """
        if not isinstance(changes, dict) or not changes:
            raise UserError('مقدار تنظیم مشخص نشد؛ کلید و مقدار را صریحاً بنویسید.')
        commands = [self.service.prepare('settings', {'key': key, 'value': value})
                    for key, value in changes.items()]
        ident = self.new_pending('commands', commands, user_id, chat_id)
        preview = '\n\n'.join(self.service.preview(c) for c in commands)
        return (preview + f'\n\nکد: {ident}',
                buttons('yes:' + ident, 'no:' + ident))

    # SPEC-030: a multi-player card used to be eight raw ``Service.preview``
    # blocks stacked on top of each other.  The card is the only thing the admin
    # clicks on, so it has to be readable on its own: one table for the batch.
    MONEY_ACTIONS = frozenset({'adjustment', 'settle'})
    TABLE_NOTE_LIMIT = 60

    def batch_table(self, commands):
        """Return one compact table for a batch of money commands, else ``None``.

        Only a homogeneous batch of ``adjustment``/``settle`` commands is
        tabulated.  Anything else (mixed actions, broadcasts, a single command)
        returns ``None`` so the caller keeps the classic preview and long-standing
        card text stays byte-for-byte identical for one-player cards.
        """
        if not isinstance(commands, list) or len(commands) < 2:
            return None
        if any(c['action'] not in self.MONEY_ACTIONS for c in commands):
            return None
        rows, total = [], 0
        for command in commands:
            player = self.service.player(command['args']['player'])
            if command['action'] == 'settle':
                # The approval writes ``-balance`` (SPEC-011 locks that balance
                # in the proposal guard), so the row shows the applied amount.
                amount = -(self.service.guard(command).get('balance') or 0)
                note = 'تسویه کامل'
            else:
                amount = command['args']['amount']
                note = command['args'].get('note') or ''
            note = ' '.join(str(note).split())
            if len(note) > self.TABLE_NOTE_LIMIT:
                note = note[:self.TABLE_NOTE_LIMIT - 1].rstrip() + '…'
            rows.append((player, amount, note))
            total += amount
        lines = [f'ثبت پرداخت برای {len(rows)} نفر', '| بازیکن | مبلغ | توضیح |', '|---|---|---|']
        for player, amount, note in rows:
            lines.append(f"| {player['name']} | {amount:+,} | {note or '—'} |")
        lines.append(f'| **جمع** | **{total:+,}** | |')
        return '\n'.join(lines)

    def propose_commands(self, commands, user_id, chat_id):
        """Create one approval card for one or more already prepared commands.

        Both the ordinary route and the multi-player settle route go through
        here, so a batch request produces exactly one card and one click
        (SPEC-011).
        """
        if not isinstance(commands, list) or not 1 <= len(commands) <= 30:
            raise UserError('هر کارت بین ۱ تا ۳۰ دستور می‌پذیرد.')
        # Duplicate targets in a batch are almost always a parsing mistake.
        # SPEC-053: a link pair's target is the *pair*, so two links that share
        # one player («الف↔ب» and «الف↔ج») are different requests, not a repeat.
        targets = [(c['action'], c['args'].get('session'), c['args'].get('player'),
                    c['args'].get('partner'), normalize(c['args'].get('name', '')))
                   for c in commands]
        if len(set(targets)) != len(targets):
            raise UserError('درخواست مورد تکراری دارد؛ لطفاً اصلاح کنید.')
        ident = self.new_pending('commands', commands, user_id, chat_id)
        preview = self.batch_table(commands)
        if preview is None:
            preview = '\n\n'.join(self.service.preview(c) for c in commands)
        # SPEC-057: the buttons ask the question; the card only carries its code,
        # which is how a card is referenced later.
        tail = f'\n\nکد: {ident}'
        # SPEC-017: a default is never applied silently; name it and ask.
        used = sorted({key for command in commands
                       for key in (command['args'].get('defaults_used') or [])})
        if used:
            tail += ('\nمقادیر «' + '، '.join(DEFAULT_LABELS.get(key, key) for key in used) +
                     '» از پیش‌فرض‌های تنظیم‌شده آمدند. اگر درست نیستند این کارت را رد کنید و '
                     'مقدار دقیق را بنویسید؛ /defaults پیش‌فرض‌های فعلی را نشان می‌دهد.')
        return preview + tail, buttons('yes:' + ident, 'no:' + ident)

    @staticmethod
    def card_ref(markup):
        """Return ``proposal:<id>`` when a reply carries an approval card.

        Only the chunk that owns the «تأیید/رد» keyboard is tagged, so the
        delivered message id can be recorded against the proposal (SPEC-013).
        """
        if not isinstance(markup, list) or not markup:
            return None
        try:
            data = markup[0][0]['callback_data']
        except (IndexError, KeyError, TypeError):
            return None
        if not isinstance(data, str):
            return None
        kind, _, ident = data.partition(':')
        return 'proposal:' + ident if kind in ('yes', 'no') and ident else None

    def propose(self, command, user_id, chat_id):
        if command['action'] == 'settings':
            args = command.get('args', {})
            return self.propose_settings({args.get('key'): args.get('value')}, user_id, chat_id)
        if command['action'] == 'batch':
            raw = command.get('args', {}).get('commands')
            if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
                raise UserError('هر بار بین ۱ تا ۲۰ دستور حضور یا ثبت بازیکن بفرستید.')
            commands = []
            for item in raw:
                if not isinstance(item, dict) or item.get('action') not in ('attendance', 'new_player'):
                    raise UserError('درخواست دسته‌ای فقط برای حضورها یا ثبت بازیکن‌ها مجاز است.')
                commands.append(self.service.prepare(item['action'], item.get('args', {})))
        else:
            commands = [self.service.prepare(command['action'], command.get('args', {}))]
        return self.propose_commands(commands, user_id, chat_id)

    def deliver_undelivered_cards(self, chat_id, markup, since):
        """Send any approval card the answer failed to carry (SPEC-053).

        A card row is written *before* the reply that carries its buttons, so a
        code path that forgets the markup leaves an approvable proposal nobody
        can click.  Live proof: «سید امین طاهری را با سید مجتبی طاهری لینک کن»
        answered «تأیید را بزنید» while `player_link` #24 ↔ #20 had no button and
        no delivered message at all.

        Only the admin group is swept.  `pending.chat_id` is the *requester's*
        chat, not where the card went (a player's declaration is filed in his own
        chat and delivered to the admin group), so sweeping any other chat would
        leak an admin card into a private conversation.  A card that was already
        delivered is skipped by its recorded ``message_id``; the card the answer
        itself carried is skipped too.  Returns the ids that had to be sent here.
        """
        if chat_id != self.config.admin_group:
            return []
        carried = self.card_ref(markup) or ''
        rows = self.db.all(
            "SELECT * FROM pending WHERE kind='commands' AND status='pending' "
            "AND chat_id=? AND message_id IS NULL AND created_at>=? ORDER BY created_at",
            (chat_id, int(since)))
        sent = []
        for row in rows:
            if carried == 'proposal:' + row['id']:
                continue
            buttons_markup = buttons('yes:' + row['id'], 'no:' + row['id'])
            self.db.say(chat_id, self.pending_summary(row), buttons_markup,
                        self.card_ref(buttons_markup))
            sent.append(row['id'])
        return sent

    def retire_card(self, chat_id, message_id, status, original_text=None):
        """Take the buttons off a decided card and stamp its outcome (SPEC-056).

        A decided card looked exactly like an open one, so the admin kept
        pressing cards that had already been approved or rejected.  The clicked
        message is the one handle on the card: the callback payload carries its
        chat, its id and its text, so the card can be stamped without storing
        the text or adding a column.  When the text is unknown the keyboard is
        still removed, which is what the expiry sweep already does.

        Presentation only: nothing here touches a player, a session, the ledger
        or a pending row, and no failure can undo a decision that is committed.
        """
        if not (_valid_int(chat_id) and _valid_id(message_id)):
            return False
        text = original_text.strip() if isinstance(original_text, str) else ''
        if text and status:
            if text.endswith(status):
                # Already stamped: the keyboard is gone with it.
                return True
            stamped = f'{text}\n\n{status}'
            if len(stamped) <= CARD_TEXT_LIMIT:
                self.db.queue('editMessageText', {
                    'chat_id': chat_id, 'message_id': message_id, 'text': stamped,
                    'reply_markup': {'inline_keyboard': []}})
                return True
        self.db.queue('editMessageReplyMarkup', {
            'chat_id': chat_id, 'message_id': message_id,
            'reply_markup': {'inline_keyboard': []}})
        return True

    @staticmethod
    def card_source(callback):
        """Return the clicked card's chat, id and text (SPEC-056).

        The provider is untrusted input: a missing message, a malformed chat or
        a non-string text degrades to "no text", never to an exception.
        """
        message = callback.get('message') if isinstance(callback, dict) else None
        if not isinstance(message, dict):
            return {}
        chat = message.get('chat')
        text = message.get('text')
        return {'chat_id': chat.get('id') if isinstance(chat, dict) else None,
                'message_id': message.get('message_id'),
                'text': text if isinstance(text, str) else None}

    def card_target(self, row):
        """Return ``(chat_id, message_id)`` of a delivered proposal card (SPEC-056)."""
        message_id = row['message_id']
        if not _valid_id(message_id):
            return None, None
        # SPEC-053: every proposal card is delivered to the management group, so
        # a request filed in a player's private chat must not redirect the edit.
        chat_id = row['chat_id']
        if chat_id != self.config.admin_group:
            chat_id = self.config.admin_group
        return chat_id, message_id

    def close_card(self, row, approve, source=None, status=None):
        """Stamp and close the proposal card a decision answered (SPEC-056)."""
        status = status or (CARD_APPROVED if approve else CARD_REJECTED)
        source = source if isinstance(source, dict) else {}
        chat_id, message_id = source.get('chat_id'), source.get('message_id')
        text = source.get('text')
        if not (_valid_int(chat_id) and _valid_id(message_id)):
            chat_id, message_id = self.card_target(row)
            text = None
        return self.retire_card(chat_id, message_id, status, text)

    def context(self, chat_id, user_id, admin, reply_to=None):
        state, _ = self.db.conversation(chat_id, user_id)
        return self.context_builder.build(
            chat_id, user_id, admin, ConversationState.from_dict(state), reply_to
        )

    @staticmethod
    def response_level(args):
        """Accept detail only when the router explicitly requested it."""
        if not isinstance(args, dict):
            return ResponseLevel.SUMMARY
        raw = args.get('response_level', args.get('detail', args.get('details')))
        if raw is True:
            return ResponseLevel.DETAILS
        try:
            return ResponseLevel(raw)
        except (TypeError, ValueError):
            return ResponseLevel.SUMMARY

    def message(self, msg, acknowledgement=None, client=None):
        # SPEC-028: the progress feed is created lazily, only on the model paths,
        # and stays ``None`` for every deterministic route.
        progress = None
        followup = None
        chat = msg.get('chat', {})
        chat_id = chat.get('id')
        user_id = msg.get('from', {}).get('id')
        if not isinstance(chat_id, int) or not isinstance(user_id, int) or msg.get('from', {}).get('is_bot'):
            return
        private = chat.get('type') == 'private'
        admin = self.is_admin(chat_id, user_id)
        body = (msg.get('text') or msg.get('caption') or '').strip()
        sender = msg.get('from') if isinstance(msg.get('from'), dict) else {}
        profile_name = ' '.join(filter(None, [sender.get('first_name', ''), sender.get('last_name', '')]))
        sender_name = profile_name or sender.get('username', '') or str(user_id)
        if body and body.split('@')[0] != '/id':
            self.db.log_message(chat_id, user_id, sender_name, body, 'user')
        if private:
            # SPEC-014/021: remember the private address and the latest profile
            # name.  The numeric fallback stays a logging detail; the address
            # book only ever receives a real name, so it cannot overwrite one.
            self.service.touch_contact(user_id, chat_id, profile_name, sender.get('username', ''))
        reply_to = msg.get('reply_to_message') if isinstance(msg.get('reply_to_message'), dict) else None
        reply_body = ((reply_to or {}).get('text') or (reply_to or {}).get('caption') or '').strip()
        processing_body = body
        if reply_body:
            processing_body += '\n\n[متن پیام مورد پاسخ؛ فقط برای زمینه]\n' + reply_body[:2000]
        if body.split('@')[0] == '/id':
            self.db.say(chat_id, f'شناسهٔ گفتگو: {chat_id}\nشناسهٔ شما: {user_id}')
            return
        # SPEC-014: an answer to a proactive notice goes back to the admins
        # instead of being routed to the model as a brand new question.
        relayed = self.proactive_answer(msg, chat_id, user_id) if private else None
        if relayed:
            state, history = self.db.conversation(chat_id, user_id)
            self.db.log_agent_event(
                chat_id, user_id, sender_name, 'RELAYED_TO_ADMIN',
                summary=body[:200],
                details={'outreach': relayed['id'], 'player': relayed['player_id'],
                         'user_id': user_id},
            )
            self.db.say(self.config.admin_group,
                        f'پاسخ {sender_name} (شناسهٔ بله {user_id}) به پیام شما:\n{body[:3000]}')
            self.db.say(chat_id, RELAY_CONFIRMATION)
            history += [{'role': 'user', 'content': body[:4000]},
                        {'role': 'assistant', 'content': RELAY_CONFIRMATION}]
            self.db.save_conversation(chat_id, user_id, state, history)
            self.db.log_message(chat_id, 0, self.config.bot_name, RELAY_CONFIRMATION, 'assistant')
            return
        # SPEC-048: a complaint that replies to one of the bot's own answers is a
        # report, not a request.  It is recorded and confirmed here, so it never
        # costs a model call and can never be answered by the model.
        complaint = self.feedback(msg, body, chat_id, user_id, admin, sender_name)
        if complaint:
            self.db.say(chat_id, complaint)
            self.db.log_message(chat_id, 0, self.config.bot_name, complaint, 'assistant')
            return
        # In the admin group, don't interpret every ordinary conversation as a command.
        if not private and not self.addressed(msg, body):
            if body:
                self.db.log_agent_event(
                    chat_id,
                    user_id,
                    sender_name,
                    'SKIPPED_NOT_ADDRESSED',
                    summary=body[:200],
                    details={'reason': 'Group message without bot mention or reply to bot'},
                )
            return
        # Public mentions/replies may be answered, but slash commands in a group
        # remain restricted to the admin permission boundary.
        if not private and body.startswith('/') and not admin:
            self.db.log_agent_event(
                chat_id,
                user_id,
                sender_name,
                'SKIPPED_NOT_ADMIN',
                summary=body[:200],
                details={'reason': 'Slash command in non-admin group or by non-admin user'},
            )
            return
        self.db.log_agent_event(
            chat_id,
            user_id,
            sender_name,
            'INCOMING',
            summary=body[:300] or '[media/contact]',
            details={'private': private, 'admin': admin, 'has_reply': bool(reply_to)},
        )
        state, history = self.db.conversation(chat_id, user_id)
        # SPEC-021: the very first private message is answered by the bot itself.
        # The text is deterministic, needs no model call, and is sent once per
        # account.  `/start`, a bare greeting, and an empty body stop here; any
        # other first question continues to the model after the welcome.
        welcome = self.first_contact(msg, user_id, admin, private, body, state)
        if welcome:
            welcome_text, welcome_keyboard, terminal = welcome
            self.db.say(chat_id, welcome_text, keyboard=welcome_keyboard)
            self.db.set_setting(f'welcomed:{user_id}', int(time.time()))
            self.db.log_message(chat_id, 0, self.config.bot_name, welcome_text, 'assistant')
            if terminal:
                history += [{'role': 'user', 'content': processing_body[:4000]},
                            {'role': 'assistant', 'content': welcome_text[:2500]}]
                self.db.save_conversation(chat_id, user_id, state, history)
                return
        # A bare greeting is routed to the model like any other free message so
        # the conversation stays natural, but it may only ask a clarifying
        # question; see the dispatch guard below.
        bare_greeting = (not msg.get('contact') and not msg.get('photo') and not msg.get('document')
                         and not state.get('receipt')
                         and self.short_greeting(body, self.config.bot_name, self.db.setting('bot_username')))
        reply, markup = '', None
        keyboard = None
        # SPEC-053: cards created during this turn are checked at the end, so an
        # answer that says «تأیید را بزنید» always has a button to press.
        turn_started = int(time.time())
        try:
            if len(processing_body) > 6000:
                raise UserError('پیام طولانی است؛ لطفاً در چند پیام کوتاه‌تر بفرستید.')
            if private and msg.get('contact'):
                reply, keyboard = self.receive_contact(msg['contact'], user_id, chat_id, state)
            elif private and (msg.get('photo') or msg.get('document')):
                # SPEC-042: a photo that never got an amount must not block the
                # player forever; drop the stale one and take the new photo.
                self.expired_receipt(state)
                if not self.service.linked(user_id):
                    raise UserError('قبل از ارسال رسید، با /identify نام کامل خودتان را معرفی کنید و منتظر تأیید ادمین بمانید.')
                if state.get('receipt'):
                    raise UserError('یک رسید منتظر مبلغ است. ابتدا /amount مبلغ را بفرستید یا /cancel کنید.')
                media_type = 'photo' if msg.get('photo') else 'document'
                media = msg['photo'][-1] if media_type == 'photo' else msg['document']
                state['receipt'] = {'file_id': media['file_id'], 'file_key': media.get('file_unique_id') or media['file_id'],
                                    'media_type': media_type, 'chat_id': chat_id,
                                    'message_id': msg['message_id'], 'at': int(time.time())}
                reply = RECEIPT_ASK_AMOUNT
                # A bare explicit caption is convenient; never infer an amount from the image.
                if self.parse_amount_detail(body) is not None:
                    # SPEC-061: pass the body, not the parsed int, so the unit
                    # word (and the Rial figure on the admin card) survives.
                    reply = self.submit_amount(body, state, user_id)
            elif admin and (msg.get('photo') or msg.get('document')):
                media_type = 'photo' if msg.get('photo') else 'document'
                media = msg['photo'][-1] if media_type == 'photo' else msg['document']
                command = self.ai.parse(processing_body, history, self.context(chat_id, user_id, admin, reply_to))
                if command.get('action') != 'admin_receipt':
                    raise UserError('برای رسید ادمین، نام بازیکن و مبلغ دقیق تومان را در متن یا کپشن بنویسید.')
                args = command.get('args', {})
                amount = args.get('amount')
                player = self.service.player(args.get('player'))
                receipt_id = self.service.submit_admin_receipt(
                    player['id'], amount,
                    {'file_id': media['file_id'], 'file_key': media.get('file_unique_id') or media['file_id'],
                     'media_type': media_type, 'chat_id': chat_id, 'message_id': msg['message_id']},
                    user_id)
                reply = f'رسید #{receipt_id} برای {player["name"]} ثبت شد؛ پس از بررسی با /approve {receipt_id} تأیید کنید.'
            else:
                command = self.command(body, admin)
                if command is None and state.get('receipt') and self.expired_receipt(state):
                    # SPEC-042: the photo is gone, so this message is ordinary
                    # text again.  Say so instead of silently ignoring the TTL.
                    self.db.say(chat_id, RECEIPT_EXPIRED_NOTICE)
                if command is None:
                    if state.get('receipt'):
                        # SPEC-042: a step the bot itself opened must not be
                        # handed to the model.  Before this guard an unreadable
                        # amount fell through to the agent, which answered with
                        # a ``declare_debt`` card and told the player, in words,
                        # that the receipt had been recorded.  Fail closed and
                        # ask again instead.
                        if self.parse_amount_detail(body) is None:
                            raise UserError(AMOUNT_FORMAT_NOTICE)
                        # SPEC-061: hand ``submit_amount`` the raw body so a
                        # «ریال» declaration is converted instead of refused.
                        command = {'action': 'payment_amount', 'args': {'amount': body}}
                    elif getattr(self.ai, 'use_langgraph', False):
                        # SPEC-028: the acknowledgement message becomes a live
                        # progress feed while the agent works.
                        progress = self.progress(client, acknowledgement)
                        try:
                            reply, markup, effects = self.agent.run(
                                processing_body,
                                history,
                                chat_id,
                                user_id,
                                admin,
                                sender=sender,
                                llm_override=getattr(self.ai, 'llm_override', None),
                                current_message=body,
                                progress=progress,
                            )
                            if effects.get('last_session_id'):
                                s = self.service.session(effects['last_session_id'])
                                state['last_entity'] = EntityRef('session', s['id'], s['title']).to_dict()
                            elif effects.get('last_player_id'):
                                p = self.service.player(effects['last_player_id'])
                                state['last_entity'] = EntityRef('player', p['id'], p['name']).to_dict()
                            # SPEC-033: `identify` can hold a name in the
                            # conversation state until the number arrives.  A
                            # tool writes that row directly, so the copy loaded
                            # before the turn would drop it when this turn is
                            # saved; carry it over explicitly.
                            held = self.db.conversation(chat_id, user_id)[0].get('identity_name')
                            if held and not state.get('identity_name'):
                                state['identity_name'] = held
                            command = {'action': '_agent_handled', 'args': {}}
                        except Exception as exc:
                            raise APIError(f'LangGraph execution error: {exc}') from None
                    else:
                        progress = self.progress(client, acknowledgement)
                        try:
                            command = Intent.from_dict(self.ai.parse(
                                processing_body, history, self.context(chat_id, user_id, admin, reply_to)
                            )).to_dict()
                        except ValueError:
                            if bare_greeting:
                                raise UserError(GREETING_REPLY) from None
                            raise UserError('هوش مصنوعی فقط می‌تواند یک درخواست معتبر از ربات استخراج کند؛ دوباره واضح‌تر بنویسید.') from None
                        # SPEC-014: `broadcast` is deliberately absent from the
                        # domain Action enum, so the legacy JSON route can never
                        # create one; only the agent tool and an explicit admin
                        # click can.
                        # SPEC-025: `request_link` and `settle_partner` are the
                        # only link actions a player may ask for, and both still
                        # end in an admin card.
                        allowed = ADMIN_ACTIONS | {'batch', 'card', 'config', 'debt', 'help', 'session_info', 'clarify',
                                                   'identify', 'payment_amount', 'declare_debt', 'admin_receipt',
                                                   'list_players', 'list_sessions', 'report',
                                                   'request_link', 'settle_partner'}
                        if command['action'] not in allowed:
                            raise UserError('تأیید یا اتصال مستقیم از طریق هوش مصنوعی مجاز نیست؛ از دکمه‌ها یا فرمان‌های راهنما استفاده کنید.')
                action, args = command['action'], command.get('args', {})
                if action == '_agent_handled':
                    pass
                elif bare_greeting:
                    # A greeting is never a request: keep it side-effect free even
                    # when the model tried to derive an operation from it.
                    question = command.get('question')
                    if action != 'clarify' or not isinstance(question, str) or not question.strip():
                        raise UserError(GREETING_REPLY)
                    reply = text(question, 'سؤال', limit=1500)
                elif action == 'cancel':
                    state.clear()
                    history.clear()
                    self.db.execute("UPDATE pending SET status='cancelled' WHERE requester=? AND chat_id=? AND status='pending'",
                                    (user_id, chat_id))
                    reply = 'مرحلهٔ فعلی و پیشنهادهای تأییدنشدهٔ شما لغو شدند؛ رسید ثبت‌شده یا حساب مالی تغییر نکرد.'
                elif action == 'help':
                    # SPEC-032: one guide per audience, never both.  The
                    # balance is held in `followup` and queued after the
                    # guide at the bottom of this method, so the person
                    # reads what the bot can do before what they owe.
                    reply, keyboard, followup = self.help_reply(user_id, admin, private)
                elif action == 'support':
                    # SPEC-031: the handle comes from configuration only; when no
                    # human hand-off is configured this must not invent one.
                    handle = support_contact(self)
                    if handle:
                        reply = ('اگر مشکلت حل نشد یا چیزی درست پیش نرفت، برای پیگیری مستقیم به '
                                 f'{handle} پیام بده.')
                    else:
                        reply = 'در حال حاضر پشتیبان جداگانه‌ای تنظیم نشده؛ برای پیگیری با ادمین‌های گروه مدیریتی در تماس باش.'
                elif action == 'config':
                    if not admin:
                        raise UserError('نمایش تنظیمات فقط برای ادمین‌های مجاز در گروه مدیریتی است.')
                    reply = self.service.configuration()
                elif action == 'defaults':
                    # SPEC-017: read-only, and admin-only like /config.
                    if not admin:
                        raise UserError('نمایش پیش‌فرض‌ها فقط برای ادمین‌های مجاز در گروه مدیریتی است.')
                    reply = self.service.defaults_preview()
                elif action == 'clarify':
                    reply = text(command.get('question'), 'سؤال', limit=1500)
                elif action == 'card':
                    reply = self.service.card()
                    # SPEC-029: the caller about to pay should see the linked
                    # balances next to the account number, using the very block
                    # /debt already shows (SPEC-025).  Only when a card is set:
                    # next to "no card yet" the block would only confuse, and an
                    # unlinked caller gets the plain card text anyway.
                    if self.db.setting('card'):
                        linked = self.service.linked(user_id)
                        if linked:
                            reply += self.service.shared_links(linked['id'])
                    if not self.db.setting('card'):
                        self.ask_admin('card', 'لطفاً شماره کارت و نام صاحب حساب را اعلام کنید؛ مثلاً «مسئول، شماره کارت ...».')
                elif action == 'debt':
                    # SPEC-049: `/debt` answers briefly (balance + card + note); the
                    # ledger walk is one more word away: `/debt ریز` or `detail=full`.
                    ref = str(args.get('player') or '').strip()
                    tokens = ref.split()
                    detail = normalize(str(args.get('detail') or '')).strip() in DETAIL_WORDS
                    if tokens and normalize(tokens[-1]) in DETAIL_WORDS:
                        detail = True
                        ref = ' '.join(tokens[:-1]).strip()
                    p = self.service.player(ref) if admin and ref else self.service.linked(user_id)
                    if not p:
                        raise UserError('ابتدا با /identify نام کامل خود را معرفی کنید و منتظر تأیید اتصال حساب بمانید.')
                    reply = self.service.debt(
                        p['id'], ResponseLevel.DETAILS if detail else ResponseLevel.SUMMARY)
                    # SPEC-025: a linked player sees his partners' balances and
                    # may propose to settle them; nothing moves without a click.
                    reply += self.service.shared_links(p['id'])
                    if private and not p['phone']:
                        # SPEC-016: offer the one button that can share a number.
                        reply += ('\n\nبرای اینکه ادمین‌ها در صورت نیاز تماس بگیرند، '
                                  'شمارهٔ خودتان را با دکمهٔ زیر بفرستید.')
                        keyboard = self.contact_keyboard()
                elif action == 'phone':
                    reply, keyboard = self.phone_reply(user_id, private)
                elif action == 'session_info':
                    try:
                        conversation = ConversationState.from_dict(state)
                        ref = args.get('session')
                        if ref in (None, '') and conversation.last_entity and conversation.last_entity.type == 'session':
                            ref = conversation.last_entity.id
                        session = self.service.session(ref)
                        level = self.response_level(args)
                        reply = self.session_view.render(session, level, admin)
                        state['last_entity'] = EntityRef('session', session['id'], session['title']).to_dict()
                        state['response_level'] = level.value
                    except UserError:
                        # SPEC-036: only a miss on «the current session» means
                        # the admin should announce a new one.  A mistyped
                        # reference must not post that question to the group.
                        if ref in (None, '', 'current', 'جاری'):
                            self.ask_admin('session', 'زمان، عنوان سانس بعدی و سهم ثابت هر نفر چقدر است؟ لطفاً با خطاب «مسئول» پاسخ دهید.')
                        raise
                elif action == 'identify' and private:
                    # SPEC-033: identify() may answer with a request for the
                    # number instead of a card, so it also returns the state.
                    reply, keyboard = self.identify_request(
                        args.get('name'), user_id, chat_id, msg.get('from'), state=state,
                        phone_number=state.pop('identity_phone', None))
                    if self.player_without_phone(user_id):
                        # SPEC-016: an already linked player may still be missing
                        # a number, so offer the button instead of only a message.
                        keyboard = self.contact_keyboard()
                    elif self.phone_missing(user_id):
                        # SPEC-032: a brand-new request without a number gets the
                        # same button, so the reply and the card agree.
                        keyboard = self.contact_keyboard()
                elif action == 'payment_amount' and private:
                    reply = self.submit_amount(args.get('amount'), state, user_id)
                elif action == 'declare_debt' and private:
                    # SPEC-043: the legacy JSON route never carried a direction,
                    # and the only meaning it ever had was "I owe this".  An
                    # explicit direction in the payload still wins; it is never
                    # guessed from the sign of the amount.
                    args = {**args, 'direction': args.get('direction') or 'owed'}
                    reply, markup = self.request_self_debt(args, user_id, chat_id)
                elif action == 'request_link' and private:
                    reply, markup = self.request_link(args.get('partner'), user_id, chat_id,
                                                      msg.get('from'))
                elif action == 'settle_partner' and private:
                    reply, markup = self.settle_partner(args.get('partner'), user_id, chat_id)
                elif not admin:
                    raise UserError('این عملیات فقط برای ادمین‌های مجاز در گروه مدیریتی است.')
                elif action == 'duplicates':
                    reply = self.service.duplicates_report()
                elif action == 'list_links':
                    rows = self.db.all('SELECT * FROM player_links ORDER BY low_id, high_id')
                    reply = '\n'.join(
                        f"#{r['low_id']} {self.service.player(r['low_id'])['name']}"
                        f" ↔ #{r['high_id']} {self.service.player(r['high_id'])['name']}"
                        for r in rows) or 'هیچ پیوندی ثبت نشده.'
                elif action == 'suggest_links':
                    # SPEC-025: advisory only; nothing is linked here.
                    pairs = self.service.link_candidates()
                    reply = self.service.format_link_candidates(pairs)
                    if pairs:
                        commands = [self.service.prepare('player_link',
                                                         {'player': item['left']['id'],
                                                          'partner': item['right']['id']})
                                    for item in pairs[:10]]
                        return self.propose_commands(commands, user_id, chat_id)
                elif action == 'player_rename':
                    reply = self.rename_player(args.get('player'), args.get('name'), user_id)
                elif action in ADMIN_ACTIONS or action == 'batch':
                    if action == 'settings':
                        self.service.require_explicit_setting(body, args)
                    reply, markup = self.propose(command, user_id, chat_id)
                elif action == 'list_players':
                    # SPEC-016: the admin sees the shared phone number; a player
                    # never reaches this branch.
                    reply = '\n'.join(
                        f"#{p['id']} {p['name']}" + (f" | {p['phone']}" if p['phone'] else '')
                        for p in self.db.all('SELECT * FROM players')) or 'بازیکنی ثبت نشده.'
                    if admin and self.service.duplicate_players():
                        reply += '\n\n⚠️ نام‌های مشکوک به تکرار پیدا شد؛ /duplicates را ببینید.'
                elif action == 'list_sessions':
                    reply = '\n'.join(f"#{s['id']} {s['title']} — {self.service.session_time_display(s)} — "
                                      + ('برگزار نشد' if s['voided'] else 'نهایی' if s['finalized'] else 'باز')
                                      for s in self.db.all('SELECT * FROM sessions ORDER BY id DESC')) or 'سانسی ثبت نشده.'
                elif action == 'report':
                    reply = self.service.report()
                elif action == 'expire':
                    # SPEC-015: the admin asked in plain language or with
                    # /expire; close the cards instead of answering that the
                    # tool is missing. The slash-command path already required
                    # admin, and this guard also covers the agent tool.
                    if not admin:
                        raise UserError('بستن کارت‌ها فقط برای ادمین‌های مجاز در گروه مدیریتی است.')
                    hours = self.expiry_hours(args.get('older_than_hours'))
                    reply = self.expiry_report(hours, self.expire_proposals(hours, user_id))
                elif action == 'pending':
                    # SPEC-038: the card list names players, amounts and phone
                    # numbers, so it must sit behind the same gate as the cards
                    # themselves.  `/pending` was admin-only; the routed action
                    # was not, which let any player list what is waiting.
                    if not admin:
                        raise UserError('فقط برای ادمین است.')
                    closed = self.expire_stale_proposals()
                    rows = self.db.all("SELECT * FROM pending WHERE status='pending' ORDER BY created_at DESC LIMIT 30")
                    reply = '\n\n'.join(self.pending_summary(r) for r in rows) or 'درخواست منتظری نیست.'
                    if closed:
                        reply += f'\n\n{closed} کارت قدیمی‌تر از ۲۴ ساعت بسته شد.'
                    if rows:
                        reply += '\n\nبرای بستن کارت‌ها /expire [ساعت] را بفرستید؛ /expire 0 همه را می‌بندد.'
                elif action in ('confirm', 'deny'):
                    reply = self.confirm(args.get('id'), action == 'confirm', user_id)
                elif action in ('approve', 'reject'):
                    reply = self.review(integer(args.get('id'), 'شناسهٔ رسید', 1), action == 'approve', user_id)
                elif action == 'link':
                    reply, markup = self.resolve_claim(args['id'], args['player'], user_id)
                elif action == 'bind':
                    reply, markup = self.bind_profile(args, msg, user_id, chat_id)
                else:
                    raise UserError('درخواست شناخته نشد؛ /help را ببینید یا واضح‌تر بنویسید.')
        except (UserError, APIError, sqlite3.IntegrityError) as exc:
            if isinstance(exc, APIError):
                # A greeting has a short, friendly fallback instead of a technical notice.
                reply = GREETING_REPLY if bare_greeting else 'سرویس هوش مصنوعی فعلاً پاسخ معتبر نداد. دوباره تلاش کنید یا از فرمان‌های /help استفاده کنید؛ تغییری اعمال نشد.'
            elif isinstance(exc, sqlite3.IntegrityError):
                # Transactional mutations are protected by a savepoint in confirm().
                reply = 'اطلاعات تکراری یا ناسازگار است؛ ثبت انجام نشد.'
            else:
                reply = str(exc)
        history += [{'role': 'user', 'content': processing_body[:4000]}, {'role': 'assistant', 'content': reply[:2500]}]
        self.db.save_conversation(chat_id, user_id, state, history)
        self.db.log_message(chat_id, 0, self.config.bot_name, reply, 'assistant')
        # SPEC-028: the acknowledgement message is a progress feed; the answer is
        # always a fresh message.  The feed is closed only *after* the answer is
        # queued, so a failed removal can never cost the person their reply.
        self.db.say(chat_id, reply, markup, self.card_ref(markup), keyboard=keyboard)
        # SPEC-053: whatever card this turn created and did not attach to the
        # answer is delivered now, with its buttons.
        self.deliver_undelivered_cards(chat_id, markup, turn_started)
        if followup:
            self.db.say(chat_id, followup)
        if progress is not None:
            progress.close()

    @staticmethod
    def parse_amount_detail(body):
        """Return ``(toman, rial, unit)`` for a body that is one amount, else ``None``.

        SPEC-042: a turn can legitimately carry several lines, and before
        SPEC-042 a redelivered update produced the same line ten times.  Only a
        body whose *last* non-empty line is a single numeric token is an amount;
        any surrounding chatter still returns ``None`` so a sentence that merely
        mentions a number is never read as a payment.

        SPEC-061: «ریال» is a unit, not a mistake.  ``52500000 ریال`` is
        5,250,000 Toman; a Rial figure that is not a whole number of Toman is
        refused rather than rounded.  ``unit`` is ``'rial'``, ``'toman'`` (which
        includes the colloquial «تومن»), or ``None`` when the body carried no
        unit word — only then may a caller treat a huge figure as ambiguous.
        """
        lines = [line for line in str(body or '').splitlines() if line.strip()]
        if not lines:
            return None
        value = normalize(lines[-1]).replace(',', '').replace('٬', '')
        # SPEC-063: one known label in front of the number is still an amount
        # («مبلغ رسید: ۵۲۵۰۰۰۰ تومان»), while a sentence that mentions a number
        # («مبلغ را 1050000 کردم») is still refused: the label must be followed
        # by the digits themselves, not by other words.
        value = AMOUNT_LABEL.sub('', value)
        match = re.fullmatch(r'(\d+)\s*(تومان|تومن|ریال)?', value)
        if not match:
            return None
        amount = integer(match.group(1), 'مبلغ پرداخت', 1)
        unit = match.group(2)
        if unit == 'ریال':
            if amount % 10:
                return None
            return amount // 10, amount, 'rial'
        return amount, None, ('toman' if unit else None)

    @staticmethod
    def parse_amount(body):
        """Return the amount in ``body`` as a positive integer of Toman, else ``None``."""
        detail = Bot.parse_amount_detail(body)
        return detail[0] if detail else None

    def command(self, body, admin):
        if not body.startswith('/'):
            return None
        parts = body.split(maxsplit=1)
        name = parts[0].split('@')[0][1:]
        # SPEC-034: command names are matched without regard to case, so a
        # phone that capitalises the first letter cannot turn /Help into an
        # "unknown command" refusal.
        name = name.lower()
        rest = parts[1].strip() if len(parts) > 1 else ''
        simple = {'start': 'help', 'help': 'help', 'card': 'card', 'cancel': 'cancel', 'config': 'config', 'report': 'report',
                  'players': 'list_players', 'sessions': 'list_sessions', 'pending': 'pending', 'phone': 'phone',
                  'defaults': 'defaults', 'support': 'support'}
        if name in simple:
            return {'action': simple[name], 'args': {}}
        if name in ('debt', 'session', 'identify', 'amount', 'confirm', 'deny', 'approve', 'reject'):
            usage = {'debt': '/debt [بازیکن]', 'session': '/session [شماره]',
                     'identify': '/identify نام و نام خانوادگی',
                     'amount': '/amount مبلغ (تومان یا ریال)',
                     'confirm': '/confirm کد پیشنهاد', 'deny': '/deny کد پیشنهاد',
                     'approve': '/approve شمارهٔ رسید', 'reject': '/reject شمارهٔ رسید'}
            if name in ('identify', 'amount', 'confirm', 'deny', 'approve', 'reject') and not rest:
                # SPEC-034: say what is missing instead of sending an empty
                # argument and letting the handler produce a vaguer error.
                raise UserError(f'این دستور یک مقدار لازم دارد: {usage[name]}')
            key = {'debt': 'player', 'session': 'session', 'identify': 'name', 'amount': 'amount'}.get(name, 'id')
            return {'action': {'session': 'session_info', 'amount': 'payment_amount'}.get(name, name),
                    'args': {key: rest} if rest else {}}
        if name == 'setcard' and admin:
            if not rest:
                raise UserError('/setcard شماره کارت و نام صاحب حساب')
            return {'action': 'settings', 'args': {'key': 'card', 'value': rest}}
        if name == 'setdefault' and admin:
            # SPEC-017: like /setcard, this only builds an approval card.
            pieces = rest.split(maxsplit=1)
            if len(pieces) != 2 or not pieces[1].strip():
                raise UserError('/setdefault location|venue_cost|person_fee مقدار — '
                                'مثلاً /setdefault person_fee 200000')
            key, value = pieces
            return {'action': 'settings', 'args': {'key': 'default_' + key.strip(), 'value': value.strip()}}
        if name == 'expire' and admin:
            # SPEC-015: closing cards is bookkeeping, so it needs no approval
            # card, but it stays inside the admin-group boundary like /setcard.
            return {'action': 'expire', 'args': {'older_than_hours': rest} if rest else {}}
        if name == 'link' and admin:
            pieces = rest.split(maxsplit=1)
            if len(pieces) != 2:
                raise UserError('/link کد_درخواست شناسه_بازیکن')
            return {'action': 'link', 'args': {'id': pieces[0], 'player': pieces[1]}}
        if name == 'bind' and admin:
            if not rest:
                raise UserError('/bind شناسه یا نام بازیکن [@username | شناسهٔ بله | شماره] — '
                                'یا ریپلای به پروفایل کاربر')
            pieces = rest.rsplit(maxsplit=1)
            if len(pieces) == 2 and pieces[1].startswith('@'):
                player, username = pieces
                if not player.strip():
                    raise UserError('/bind شناسه یا نام بازیکن [@username] و ریپلای به پروفایل')
                return {'action': 'bind', 'args': {'player': player, 'username': username}}
            if len(pieces) == 2 and self.account_ref(pieces[1]):
                # SPEC-060: a Bale id or phone the bot already knows names the
                # account directly; no replied profile message is required.
                return {'action': 'bind', 'args': {'player': pieces[0], 'user': pieces[1].strip()}}
            return {'action': 'bind', 'args': {'player': rest}}
        if name in ('merge', 'rename', 'delplayer', 'newplayer', 'duplicates') and admin:
            if name == 'duplicates':
                return {'action': 'duplicates', 'args': {}}
            pieces = rest.split(maxsplit=1)
            if name == 'merge':
                if len(pieces) != 2:
                    raise UserError('/merge رکورد_تکراری رکورد_اصلی — مثلاً /merge 12 18 '
                                    '(برای نام‌های چندکلمه‌ای از شناسه استفاده کنید)')
                return {'action': 'player_merge', 'args': {'source': pieces[0], 'target': pieces[1]}}
            if name == 'rename':
                if len(pieces) != 2:
                    raise UserError('/rename شناسه_یا_نام_فعلی نام کامل جدید — مثلاً /rename 15 رضا محمدی')
                return {'action': 'player_rename', 'args': {'player': pieces[0], 'name': pieces[1]}}
            if name == 'delplayer':
                if len(pieces) != 1:
                    raise UserError('/delplayer شناسه_یا_نام_بازیکن')
                return {'action': 'player_delete', 'args': {'player': pieces[0]}}
            if not rest:
                raise UserError('/newplayer نام کامل بازیکن')
            return {'action': 'new_player', 'args': {'name': rest}}
        if name == 'do' and admin:
            try:
                obj = json.loads(rest)
                if not isinstance(obj, dict) or not isinstance(obj.get('action'), str) or not isinstance(obj.get('args', {}), dict):
                    raise ValueError()
                return obj
            except ValueError:
                raise UserError('پس از /do یک JSON معتبر شامل action و args بفرستید.') from None
        if name == 'void' and admin:
            # SPEC-035: closing a session that never took place.  The argument
            # is optional: with no argument the open session is meant, and the
            # card names it so the admin can see which one is about to close.
            pieces = rest.split(maxsplit=1)
            session = pieces[0] if pieces and pieces[0].strip() else None
            reason = pieces[1].strip() if len(pieces) > 1 else ''
            if session is None:
                self.service.session('current')   # raises when nothing is open
            return {'action': 'void_session',
                    'args': {'session': session or 'current', 'reason': reason}}
        if name in ('link2', 'unlink2', 'suggestlinks') and admin:
            # SPEC-025: still only builds an approval card, like every mutation.
            if name == 'suggestlinks':
                return {'action': 'suggest_links', 'args': {}}
            pieces = rest.replace('،', ' ').split()
            if len(pieces) != 2:
                raise UserError(f'/{name} شناسه_یا_نام۱ شناسه_یا_نام۲ — مثلاً /{name} 12 18 '
                                '(برای نام‌های چندکلمه‌ای از شناسه استفاده کنید)')
            action = 'player_link' if name == 'link2' else 'player_unlink'
            return {'action': action, 'args': {'player': pieces[0], 'partner': pieces[1]}}
        if name == 'links' and admin:
            return {'action': 'list_links', 'args': {}}
        if name == 'requestlink' or (name == 'settlepartner' and rest):
            # SPEC-025: a player asks in a private chat; the admin decides.
            if not rest.strip():
                raise UserError('نام یا شناسهٔ طرف مقابل را بنویسید؛ مثلاً /requestlink 15')
            action = 'request_link' if name == 'requestlink' else 'settle_partner'
            return {'action': action, 'args': {'partner': rest.strip()}}
        # SPEC-034: an unknown command must say so.  Answering with the whole
        # guide looked successful, so a typo (or an admin command used by a
        # player, which lands here) read as if the bot had done what was asked.
        raise UserError(UNKNOWN_COMMAND)

    def rename_player(self, player_ref, new_name, actor):
        """Rename directly: it is reversible and keeps the id and history."""
        player = self.service.player(player_ref)
        result = self.service.rename_player(player['id'], new_name, actor)
        # SPEC-060: the rename is usually the step that makes an open claim
        # match — the admin recognises a returning player who signed up under a
        # short name.  Attaching here turns that claim into an approvable card
        # at that moment instead of leaving a buttonless request on file.
        attached = self.attach_claims(self.service.player(result['id']), actor)
        reply = (f"نام #{result['id']} از «{result['old']}» به «{result['new']}» تغییر کرد؛ "
                 'شناسه و کل تاریخچه حفظ شد.')
        if attached:
            reply += ('\nکارت شناسایی درخواست باز همین حالا با دکمهٔ تأیید برای اتصال حساب '
                      'فرستاده شد؛ برای وصل کردن همان دکمه را بزنید.')
        return reply

    def identify(self, name, user_id, chat_id, sender=None, phone_number=None):
        if self.service.linked(user_id):
            return 'حساب شما قبلاً شناسایی شده است؛ بدهی‌ات را با پرسیدن «چقدر بدهکارم؟» می‌بینی.'
        name = text(name, 'نام کامل')
        existing = self.db.one("SELECT id FROM pending WHERE requester=? AND kind IN ('identity','claim') AND status='pending'", (user_id,))
        if existing:
            return 'درخواست شناسایی شما منتظر ادمین است. تا وقتی تأیید نشده، پیشنهاد قبلی را می‌شود پس گرفت.'
        number = self.known_phone(user_id, phone_number)
        if not number:
            # SPEC-033: one card, sent once.  The Bale contact button sends a
            # user_id, never a number, so the number can never arrive with the
            # name.  Holding the name here keeps the card complete: the admin
            # sees the request once, with both facts, instead of twice with the
            # first copy missing the number.
            state = {'identity_name': name}
            return ('نامت را گرفتم ✅\n'
                    'یک چیز مانده: شمارهٔ موبایلت را با دکمهٔ زیر بفرست؛ بلافاصله '
                    'برای بررسی به ادمین می‌فرستم.', self.contact_keyboard(), state)
        try:
            player = self.service.player(name)
        except UserError:
            player = None
        payload = {'name': name, 'user_id': user_id, 'player': player['id'] if player else None,
                   **self.identity_profile(sender, number)}
        ident = self.new_pending('identity' if player else 'claim', payload, user_id, chat_id)
        similar = [] if player else self.service.similar_players(name)[:3]
        note = self.identity_note(ident, payload, player, similar)
        if player:
            markup = buttons('yes:' + ident, 'no:' + ident)
        else:
            # SPEC-052: the card is actionable even before the player exists.
            # One click creates the player with the declared name and sends the
            # approve card back, so nobody has to remember this request code.
            note += ('\nاین نام در فهرست بازیکنان نیست. اگر این فرد بازیکن تازه‌ای است، این دکمه '
                     'او را می‌سازد و همین کارت با دکمهٔ تأیید برمی‌گردد: «ساخت بازیکن و اتصال». '
                     'اگر بازیکن از قبل ساخته شده، همین حالا کارت تازه با دکمهٔ تأیید آمده است.\n'
                     f'شناسهٔ درخواست: {ident} — نام مورد نظر: {name}')
            markup = [[{'text': 'ساخت بازیکن و اتصال', 'callback_data': 'mk:' + ident},
                       {'text': 'رد', 'callback_data': 'no:' + ident}]]
        self.db.say(self.config.admin_group, note, markup)
        return 'معرفی شما برای بررسی به ادمین‌ها ارسال شد؛ بعد از تأیید، بدهی حساب خودتان قابل مشاهده است.'

    def identify_request(self, name, user_id, chat_id, sender=None, state=None,
                         phone_number=None):
        """Run ``identify()`` and apply the ``(reply, keyboard, state)`` union.

        ``identify()`` may ask for a number instead of building the card
        (SPEC-033).  Callers keep the plain string or tuple they already handle,
        so this unwraps the result and merges any follow-up state.
        """
        result = self.identify(name, user_id, chat_id, sender, phone_number)
        if not isinstance(result, tuple):
            return result, None
        reply, keyboard, follow_up = result
        if isinstance(state, dict) and isinstance(follow_up, dict):
            state.update(follow_up)
        return reply, keyboard

    def known_phone(self, user_id, phone_number=None):
        """Return one canonical number for an identity card (SPEC-021).

        An explicit value wins; otherwise the number this user already shared
        with the contact button is used.  An invalid value is dropped instead of
        blocking the identity request, because the card is still useful without
        a number.
        """
        candidate = phone_number
        if not isinstance(candidate, str) or not candidate.strip():
            contact = self.db.one('SELECT phone FROM contacts WHERE user_id=?', (user_id,))
            candidate = contact['phone'] if contact else ''
        if not isinstance(candidate, str) or not candidate.strip():
            return None
        try:
            return normalize_phone(candidate)
        except UserError:
            return None

    @staticmethod
    def identity_profile(sender, phone_number=None):
        sender = sender if isinstance(sender, dict) else {}
        first_name = sender.get('first_name') if isinstance(sender.get('first_name'), str) else ''
        last_name = sender.get('last_name') if isinstance(sender.get('last_name'), str) else ''
        display_name = ' '.join(part.strip() for part in (first_name, last_name) if part.strip())
        username = sender.get('username') if isinstance(sender.get('username'), str) else ''
        username = username.strip().lstrip('@') or None
        profile = {'display_name': display_name[:200] or None, 'username': username[:100] if username else None}
        if phone_number:
            profile['phone_number'] = phone_number
        return profile

    @staticmethod
    def _contact_phone(contact, user_id):
        if not isinstance(contact, dict) or contact.get('user_id') != user_id:
            raise UserError('فقط contact متعلق به خودتان پذیرفته می‌شود؛ شمارهٔ شخص دیگری قابل ثبت نیست.')
        phone = contact.get('phone_number')
        if not isinstance(phone, str) or not phone.strip():
            raise UserError('contact شمارهٔ قابل استفاده‌ای ندارد.')
        return phone.strip()[:100]

    def receive_contact(self, contact, user_id, chat_id, state):
        """Store a phone number the sender shared from their own contact card.

        Returns ``(reply, keyboard)``.  The keyboard dismisses the share button
        once a linked player's number is stored (SPEC-016).
        """
        phone = normalize_phone(self._contact_phone(contact, user_id))
        # SPEC-014: keep the verified phone in the address book as well.
        self.service.touch_contact(user_id, chat_id, phone=phone)
        linked = self.service.linked(user_id)
        if linked:
            result = self.service.set_player_phone(linked['id'], phone, user_id)
            if result['changed']:
                # SPEC-019: the admin group must learn about a number without
                # anybody having to run /players.
                self.db.say(self.config.admin_group,
                            f"شمارهٔ تماس ثبت شد\nبازیکن: #{result['id']} {result['name']}\n"
                            f"شماره: {result['phone']}\nشناسهٔ بله: {user_id}")
            return (f'شمارهٔ {result["phone"]} برای «{result["name"]}» ثبت شد ✅\n'
                    'اگر شماره عوض شد، دوباره /phone را بفرستید.', self.hide_keyboard())
        pending = self.db.one("SELECT * FROM pending WHERE requester=? AND chat_id=? "
                              "AND kind IN ('identity','claim') AND status='pending' "
                              "ORDER BY created_at DESC LIMIT 1", (user_id, chat_id))
        if not pending:
            saved = state.pop('identity_name', None) if isinstance(state, dict) else None
            if saved:
                # SPEC-033: the name arrived first, so the card is built now,
                # once, complete.  Everything below mirrors the `identify`
                # branch of `message()` so the button behaves the same.
                reply, keyboard = self.identify_request(saved, user_id, chat_id,
                                                        phone_number=phone)
                return reply, keyboard or self.hide_keyboard()
            state['identity_phone'] = phone
            # SPEC-021: the number is saved, so the only missing piece is the
            # name; the share keyboard is dismissed to keep the chat clean.
            self.db.set_setting(f'welcomed:{user_id}', int(time.time()))
            return ('شماره‌ات ثبت شد ✅ حالا نام و نام خانوادگی کاملت را بنویس '
                    'تا برای بررسی برای ادمین بفرستم.', self.hide_keyboard())
        payload = json.loads(pending['payload'])
        already = payload.get('phone_number')
        payload['phone_number'] = phone
        self.db.execute('UPDATE pending SET payload=? WHERE id=?', (dumps(payload), pending['id']))
        if already == phone and pending['kind'] == 'claim':
            # SPEC-033: the person pressed the button again.  The card is
            # already on file with this number, so re-sending it would show the
            # admins the same request twice.  This mirrors the linked-player
            # path, where an unchanged number is silent too.  An `identity`
            # card keeps its button, so it is re-sent to stay clickable.
            return (f'شمارهٔ {phone} از قبل روی درخواست شناسایی شما ثبت است ✅\n'
                    'منتظر تأیید ادمین بمانید.'), self.hide_keyboard()
        player = self.db.one('SELECT id,name FROM players WHERE id=?', (payload.get('player'),)) if payload.get('player') else None
        markup = buttons('yes:' + pending['id'], 'no:' + pending['id']) if pending['kind'] == 'identity' else None
        self.db.say(self.config.admin_group, self.identity_note(pending['id'], payload, player) +
                    ('' if player else f'\nتطبیق قطعی پیدا نشد. با /players بررسی کنید؛ در صورت نیاز بازیکن بسازید و سپس:\n/link {pending["id"]} شناسه_بازیکن'),
                    markup)
        return 'شمارهٔ شما به درخواست شناسایی اضافه و برای ادمین‌ها ارسال شد.', None

    def phone_reply(self, user_id, private):
        """Answer ``/phone`` without ever exposing another player's number."""
        if not private:
            raise UserError('ثبت شمارهٔ تماس فقط در گفت‌وگوی خصوصی انجام می‌شود.')
        player = self.service.linked(user_id)
        if not player:
            raise UserError('ابتدا با /identify نام کامل خودتان را معرفی کنید؛ '
                            'شماره فقط برای بازیکن متصل ثبت می‌شود.')
        if player['phone']:
            return (f'شمارهٔ ثبت‌شدهٔ شما برای «{player["name"]}»: {player["phone"]}\n'
                    'برای تغییر، دکمهٔ زیر را بزنید و شمارهٔ جدید را بفرستید.',
                    self.contact_keyboard())
        return ('شماره‌ای برای شما ثبت نشده است. با دکمهٔ زیر شمارهٔ خودتان را بفرستید.',
                self.contact_keyboard())

    def identity_note(self, ident, payload, player=None, similar=None):
        username = '@' + payload['username'] if payload.get('username') else 'ارسال نشده'
        phone = payload.get('phone_number') or 'ارسال نشده'
        display_name = payload.get('display_name') or 'ارسال نشده'
        note = (f'درخواست شناسایی {ident}\n'
                f'نام اعلامی: «{payload["name"]}»\n'
                f'نام نمایشی: {display_name}\n'
                f'username: {username}\n'
                f'شماره تماس: {phone}\n'
                f'شناسهٔ داخلی بله: {payload["user_id"]}')
        if player:
            note += (f"\nتطبیق پیشنهادی: #{player['id']} {player['name']}"
                     '\nلطفاً هویت را مستقلاً بررسی کنید؛ نام، username و شماره به‌تنهایی اثبات هویت نیستند.')
        # SPEC-021: a shortened or misspelled name should not force the admin to
        # open /players.  These are suggestions only; nothing is linked here.
        if similar:
            note += ('\nنام‌های مشابه (برای اتصال: /link ' + ident + ' شناسه):\n'
                     + '\n'.join(f"#{row['id']} {row['name']} — {row['reason']}" for row in similar))
        return note

    def pending_summary(self, row):
        if row['kind'] == 'binding':
            payload = json.loads(row['payload'])
            return (f"درخواست اتصال {row['id']}\nبازیکن: #{payload['player']} {payload['player_name']}\n"
                    f"شناسهٔ داخلی بله: {payload['user_id']}\n"
                    f"username: @{payload['username']}\nآیا این حساب به این بازیکن متصل شود؟")
        if row['kind'] == 'commands':
            try:
                commands = json.loads(row['payload'])
                preview = self.batch_table(commands)
                if preview is None:
                    preview = '\n\n'.join(self.service.preview(c) for c in commands)
            except (TypeError, ValueError, UserError, KeyError):
                return f"{row['id']} | {row['kind']} | {row['payload']}"
            return f"درخواست {row['id']} — منتظر تأیید ادمین\n{preview}"
        if row['kind'] not in ('identity', 'claim'):
            return f"{row['id']} | {row['kind']} | {row['payload']}"
        payload = json.loads(row['payload'])
        player = self.db.one('SELECT id,name FROM players WHERE id=?', (payload.get('player'),)) if payload.get('player') else None
        return self.identity_note(row['id'], payload, player)

    def resolve_claim(self, ident, player_ref, actor):
        ident = text(ident, 'کد درخواست', limit=32)
        player_ref = text(player_ref, 'شناسه یا نام بازیکن')
        row = self.db.one("SELECT * FROM pending WHERE id=? AND status='pending' AND kind='claim'", (ident,))
        if not row:
            raise UserError('درخواست هویت منتظر پیدا نشد.')
        player = self.service.player('#' + player_ref.lstrip('#') if player_ref.lstrip('#').isdigit() else player_ref)
        payload = json.loads(row['payload'])
        payload['player'] = player['id']
        self.db.execute("UPDATE pending SET kind='identity',payload=? WHERE id=?", (dumps(payload), ident))
        return (self.identity_note(ident, payload, player) + '\nآیا این حساب به این بازیکن متصل شود؟',
                buttons('yes:' + ident, 'no:' + ident))

    def attach_claims(self, player, actor=None):
        """Turn every pending claim naming this player into an approvable card.

        SPEC-052: a claim is filed when an identity request names nobody on
        file, and it carries no buttons because there is nothing to approve
        yet.  Creating the player the request named — the exact step the card
        asks for — left the claim untouched, so the card stayed buttonless and
        the account stayed unlinked until somebody remembered the request code
        and typed ``/link``.  Attaching here means the approve button appears
        as soon as the player exists, from whichever path created it.

        Only an exactly equal normalized name is attached; a merely similar
        name stays a human decision, exactly as ``/link`` leaves it.

        Returns the ids of the cards that were rewritten and re-sent.
        """
        if not player or not player['normalized_name']:
            return []
        attached = []
        rows = self.db.all("SELECT id,payload FROM pending WHERE kind='claim' "
                           "AND status='pending' ORDER BY created_at")
        for row in rows:
            try:
                payload = json.loads(row['payload'])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if normalize(payload.get('name') or '') != player['normalized_name']:
                continue
            payload['player'] = player['id']
            self.db.execute("UPDATE pending SET kind='identity',payload=? "
                            "WHERE id=? AND status='pending'", (dumps(payload), row['id']))
            markup = buttons('yes:' + row['id'], 'no:' + row['id'])
            self.db.say(self.config.admin_group,
                        self.identity_note(row['id'], payload, player) +
                        '\nآیا این حساب به این بازیکن متصل شود؟',
                        markup, self.card_ref(markup))
            attached.append(row['id'])
        if attached and actor is not None:
            self.db.audit(actor, 'claim_attached', {'player': player['id'], 'cards': attached})
        return attached

    def claim_create(self, ident, actor):
        """Create the player a claim names and hand the admin the card (SPEC-052).

        The claim card carries this as a button, so the admin never has to
        remember a request code: one click creates the player with the declared
        name, rewrites the claim into an ``identity`` card, and sends that card
        back with the approve button.  A name that already exists is reused
        instead of duplicated, and a name ``ensure_player`` refuses (too close
        to an existing player) fails closed with its own explanation.
        """
        ident = text(ident, 'کد درخواست', limit=32)
        row = self.db.one("SELECT * FROM pending WHERE id=? AND status='pending' AND kind='claim'", (ident,))
        if not row:
            raise UserError('درخواست هویت منتظر پیدا نشد؛ شاید قبلاً بررسی شده است.')
        try:
            payload = json.loads(row['payload'])
        except (TypeError, ValueError):
            raise UserError('اطلاعات این درخواست خوانا نیست؛ از متقاضی بخواهید دوباره /identify بفرستد.') from None
        if not isinstance(payload, dict) or not payload.get('name'):
            raise UserError('نام اعلام‌شده در این درخواست خالی است؛ از متقاضی بخواهید دوباره /identify بفرستد.')
        player = self.service.ensure_player(payload['name'], actor=actor)
        if not self.attach_claims(player, actor):
            # The claim was resolved between the click and this line.
            raise UserError('این درخواست همین حالا بررسی شد؛ کارت آن را ببینید.')
        return (f"بازیکن #{player['id']} {player['name']} ساخته و به درخواست {ident} وصل شد.\n"
                'کارت شناسایی با دکمهٔ تأیید فرستاده شد؛ برای اتصال حساب همان دکمه را بزنید.')

    @staticmethod
    def _profile_user(profile):
        if not isinstance(profile, dict):
            return None
        user_id = profile.get('id')
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return None
        if profile.get('is_bot') is True:
            return None
        username = profile.get('username')
        if username is not None and (not isinstance(username, str) or not username.strip()):
            return None
        return user_id, (username.strip().lstrip('@').casefold() if isinstance(username, str) else '')

    @classmethod
    def extract_profile_user(cls, message):
        """Return a trusted structured profile, never resolving message text."""
        if not isinstance(message, dict):
            return None
        contact = message.get('contact')
        if isinstance(contact, dict) and 'id' not in contact:
            contact = dict(contact)
            contact['id'] = contact.get('user_id')
        # A contact/forward identifies its target, while ``from`` identifies
        # the person who sent the wrapper message. Prefer the target fields to
        # avoid binding the admin who forwarded a contact.
        candidates = [contact, message.get('forward_from')]
        for key in ('forward_origin', 'forwarded_from'):
            origin = message.get(key)
            if isinstance(origin, dict):
                candidates.append(origin.get('sender_user'))
                candidates.append(origin.get('from'))
        candidates.append(message.get('from'))
        for candidate in candidates:
            profile = cls._profile_user(candidate)
            if profile:
                return profile
        return None

    def bind_profile(self, args, message, actor, chat_id):
        if not self.is_admin(chat_id, actor):
            raise UserError('اتصال حساب فقط برای ادمین‌های گروه مدیریتی مجاز است.')
        reply = message.get('reply_to_message') if isinstance(message, dict) else None
        profile = self.extract_profile_user(reply)
        if not profile:
            if args.get('user') is not None:
                # SPEC-060: the account is named directly, so no replied profile
                # message is needed — but only an account the bot has seen.
                return self.bind_known(args.get('player'), args.get('user'), actor, chat_id)
            raise UserError('برای /bind باید به پیام پروفایل کاربر ریپلای کنید؛ شناسهٔ عددی معتبر و غیررباتی لازم است. '
                            'یا شناسهٔ بله / شمارهٔ حسابی که قبلاً با ربات کار کرده را بعد از نام بازیکن بنویسید.')
        user_id, profile_username = profile
        requested_username = args.get('username')
        if requested_username is not None:
            if not isinstance(requested_username, str) or not requested_username.strip():
                raise UserError('username معتبر نیست.')
            requested_username = requested_username.strip().lstrip('@').casefold()
            if not profile_username or requested_username != profile_username:
                raise UserError('username اعلام‌شده با username پروفایل یکسان نیست.')
        player = self.service.player(args.get('player'))
        return self._binding_card(player, user_id, profile_username or 'ارسال نشده', actor, chat_id)

    def bind_known(self, player_ref, user_ref, actor, chat_id):
        """Build the binding card for a Bale account the bot already knows.

        SPEC-060: the admin could see both ends — the player row and the contact
        the bot stored when that account opened it — and still had no way to
        join them once the identity request was rejected: ``/bind`` demanded a
        replied profile message, and nothing else could name an account.

        Only a stored contact can be named, by Bale id or by phone.  An id that
        never talked to the bot is refused, so a typo cannot bind a stranger,
        and the link itself still waits for the admin's click on the card.
        """
        player = self.service.player(player_ref)
        contact = self.known_contact(user_ref)
        return self._binding_card(player, contact['user_id'],
                                  contact['username'] or 'ارسال نشده', actor, chat_id)

    @staticmethod
    def account_ref(piece):
        """Return a typed account reference, or ``None`` (SPEC-060).

        A Bale id and a phone number are both digits, so the shape alone decides
        whether the last word of ``/bind`` is an account or part of a two-word
        player name.  Anything that is not digits stays a name, which keeps
        ``/bind <نام دو کلمه‌ای>`` behaving exactly as before.
        """
        if not isinstance(piece, str):
            return None
        piece = piece.strip()
        if not piece:
            return None
        digits = piece[1:] if piece.startswith('+') else piece
        return piece if digits.isdigit() else None

    def known_contact(self, user_ref):
        """Return the stored contact an admin named, or fail closed (SPEC-060)."""
        row = None
        if isinstance(user_ref, bool):
            user_ref = None
        if isinstance(user_ref, int):
            row = self.db.one('SELECT * FROM contacts WHERE user_id=?', (user_ref,))
        elif isinstance(user_ref, str) and user_ref.strip():
            piece = user_ref.strip()
            digits = piece[1:] if piece.startswith('+') else piece
            if digits.isdigit():
                row = self.db.one('SELECT * FROM contacts WHERE user_id=?', (int(digits),))
            if row is None:
                try:
                    phone = normalize_phone(piece)
                except UserError:
                    phone = None
                if phone:
                    matches = self.db.all('SELECT * FROM contacts WHERE phone=?', (phone,))
                    if len(matches) > 1:
                        raise UserError('این شماره برای چند حساب بله ثبت شده؛ شناسهٔ بله را بفرستید.')
                    row = matches[0] if matches else None
        if not row:
            raise UserError('این حساب بله با ربات کار نکرده است؛ اتصال فقط برای حسابی ثبت می‌شود '
                            'که قبلاً با ربات تعاملی داشته. شناسهٔ بله یا شمارهٔ ثبت‌شدهٔ او را بررسی کنید.')
        return row

    def _binding_card(self, player, user_id, username, actor, chat_id):
        """Queue one binding card for an admin decision (SPEC-021, SPEC-060)."""
        if player['bale_id'] is not None or self.service.linked(user_id):
            raise UserError('این بازیکن یا حساب بله قبلاً متصل شده است؛ اتصال دوباره مجاز نیست.')
        for pending in self.db.all("SELECT payload FROM pending WHERE kind='binding' AND status='pending'"):
            try:
                pending_payload = json.loads(pending['payload'])
            except (TypeError, ValueError):
                continue
            if pending_payload.get('player') == player['id'] or pending_payload.get('user_id') == user_id:
                raise UserError('برای این بازیکن یا حساب بله، درخواست اتصال دیگری منتظر بررسی است.')
        ident = self.new_pending('binding', {
            'player': player['id'], 'player_name': player['name'], 'user_id': user_id,
            'username': username,
        }, actor, chat_id)
        note = (f'درخواست اتصال {ident}\nبازیکن: #{player["id"]} {player["name"]}\n'
                f'شناسهٔ داخلی بله: {user_id}\nusername: @{username}\n'
                'آیا این حساب به این بازیکن متصل شود؟')
        markup = buttons('yes:' + ident, 'no:' + ident)
        self.db.say(self.config.admin_group, note, markup,
                    # SPEC-053: remember where the card landed, so a delivered
                    # request is never re-sent.
                    self.card_ref(markup))
        return 'درخواست اتصال برای تأیید ادمین ثبت شد؛ هنوز حسابی متصل نشده.', markup

    def repair_last_entity(self, chat_id, user_id, commands):
        """Point follow-up memory at the surviving row after a merge/delete.

        ``AIContextBuilder`` already drops stale references, but keeping the
        stored state accurate means the next «بدهی‌اش؟» still refers to the
        person the admin was working on.
        """
        state, history = self.db.conversation(chat_id, user_id)
        try:
            ref = ConversationState.from_dict(state).last_entity
        except ValueError:
            ref = None
            stale = True
        else:
            stale = False
        if not ref or ref.type != 'player':
            if stale:
                state.pop('last_entity', None)
                self.db.save_conversation(chat_id, user_id, state, history)
            return
        try:
            ident = None if isinstance(ref.id, bool) else int(ref.id)
        except (TypeError, ValueError):
            ident = None
        if ident is None:
            state.pop('last_entity', None)
            self.db.save_conversation(chat_id, user_id, state, history)
            return
        changed = False
        for command in commands if isinstance(commands, list) else []:
            if not isinstance(command, dict):
                continue
            args = command.get('args') if isinstance(command.get('args'), dict) else {}
            action = command.get('action')
            if action == 'player_merge' and args.get('source') == ident:
                target = self.db.one('SELECT id,name FROM players WHERE id=?', (args.get('target'),))
                if target:
                    state['last_entity'] = EntityRef('player', target['id'], target['name']).to_dict()
                    changed = True
            elif action == 'player_delete' and args.get('player') == ident:
                state.pop('last_entity', None)
                changed = True
        if changed:
            self.db.save_conversation(chat_id, user_id, state, history)

    def expire_proposal(self, ident):
        """Mark one proposal expired without touching any business state."""
        self.db.execute("UPDATE pending SET status='expired' WHERE id=? AND status='pending'", (ident,))

    def expire_stale_proposals(self, now=None):
        """Close proposals older than ``PROPOSAL_TTL`` and report how many.

        Called by /pending and by the periodic sweep so both share one rule
        (SPEC-011 AC-007, SPEC-013).
        """
        return self.sweep_proposals(now)

    def proposal_staleness(self, now=None, cutoff=None):
        """Return the cards the sweep must close (SPEC-013, SPEC-015)."""
        if cutoff is None:
            cutoff = int(time.time() if now is None else now) - PROPOSAL_TTL
        rows = self.db.all("SELECT id, chat_id, message_id FROM pending "
                           "WHERE status='pending' AND kind='commands' AND created_at < ? "
                           "ORDER BY created_at", (cutoff,))
        return [dict(row) for row in rows]

    def sweep_proposals(self, now=None, cutoff=None):
        """Expire every stale card and remove the buttons of delivered ones.

        Bookkeeping only: no ledger, player, session, or receipt row is touched.
        The caller owns the transaction, so this can run inside ``process``.
        """
        stale = self.proposal_staleness(now, cutoff)
        for row in stale:
            self.expire_proposal(row['id'])
            message_id = row.get('message_id')
            if isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0:
                self.db.queue('editMessageReplyMarkup', {
                    'chat_id': row['chat_id'], 'message_id': message_id,
                    'reply_markup': {'inline_keyboard': []},
                })
        if stale:
            self.db.set_setting('last_sweep', int(time.time() if now is None else now))
        return len(stale)

    def expiry_hours(self, value=None):
        """Validate an admin supplied card age in hours (SPEC-015).

        ``None`` or an empty value means the 24 hour TTL, so ``/expire`` alone
        behaves exactly like the background sweep.  ``0`` is the explicit
        "every open card" form.
        """
        if value is None or (isinstance(value, str) and not value.strip()):
            return PROPOSAL_TTL // 3600
        if isinstance(value, bool):
            raise UserError('بازهٔ زمانی باید عدد صحیح ساعت باشد؛ مثلاً /expire 0')
        normalized = normalize(value).strip()
        if not re.fullmatch(r'\d+', normalized):
            raise UserError('بازهٔ زمانی باید عدد صحیح ساعت باشد؛ مثلاً /expire 12')
        hours = int(normalized)
        if hours > MAX_EXPIRY_HOURS:
            raise UserError(f'بازهٔ زمانی حداکثر {MAX_EXPIRY_HOURS:,} ساعت (یک سال) است.')
        return hours

    def expiry_cutoff(self, hours, now=None):
        """Turn an accepted age into an epoch cutoff (SPEC-015).

        ``0`` means "every open card", so the cutoff sits one second ahead: a
        card created in the same second as the request is not literally older
        than zero hours, yet the admin clearly asked for it to be closed.
        """
        now = int(time.time() if now is None else now)
        return now + 1 if hours == 0 else now - hours * 3600

    def expire_proposals(self, older_than_hours=None, actor=None):
        """Close open ``commands`` cards on an explicit admin request (SPEC-015).

        Bookkeeping only: no ledger, player, session, attendance, or receipt row
        is touched.  Identity, claim, and binding cards are a human decision and
        are deliberately left ``pending``.
        """
        hours = self.expiry_hours(older_than_hours)
        closed = self.sweep_proposals(cutoff=self.expiry_cutoff(hours))
        if actor is not None:
            self.db.audit(actor, 'expire_proposals', {'older_than_hours': hours, 'closed': closed})
        return closed

    def expiry_report(self, hours, closed):
        """Describe what a manual expiry changed and what stayed open (SPEC-015)."""
        cutoff = self.expiry_cutoff(hours)
        remaining = self.db.one(
            "SELECT COUNT(*) n FROM pending WHERE status='pending' AND kind='commands' "
            "AND created_at >= ?", (cutoff,))['n']
        identity = self.db.one(
            "SELECT COUNT(*) n FROM pending WHERE status='pending' "
            "AND kind IN ('identity','claim','binding')")['n']
        lines = [f'{closed} کارت پیشنهاد بسته شد؛ هیچ حساب، سانس یا رسیدی تغییر نکرد.' if closed
                 else 'کارت پیشنهادی برای بستن نبود؛ هیچ چیزی تغییر نکرد.']
        if remaining:
            lines.append(f'{remaining} کارت تازه‌تر از {hours} ساعت باز ماند؛ '
                         'برای بستن همه /expire 0 را بفرستید.')
        if identity:
            lines.append(f'{identity} درخواست هویت/اتصال دست نخورد و برای بررسی ادمین باقی ماند.')
        return '\n'.join(lines)

    def assert_proposal_current(self, row, payload):
        """Fail closed when a card is too old or its own facts changed.

        Two distinct reasons produce two distinct messages, so the admin knows
        whether to ask again or simply to approve a sibling card.
        """
        if time.time() - row['created_at'] > PROPOSAL_TTL:
            self.expire_proposal(row['id'])
            raise UserError('این کارت بیش از ۲۴ ساعت پیش ساخته شده و منقضی شده است؛ '
                            'درخواست را دوباره بفرستید تا کارت تازه ساخته شود.')
        try:
            stored = json.loads(row['guard'] or '[]')
        except (TypeError, ValueError):
            stored = []
        if not isinstance(stored, list):
            stored = []
        if not stored:
            # Rows written before SPEC-011 have no fingerprint; the TTL above is
            # the only rule they can be held to.
            return
        try:
            current = [self.service.guard(command) for command in payload]
        except (UserError, KeyError, TypeError):
            current = None
        if stored != current:
            self.expire_proposal(row['id'])
            raise UserError('از زمان ساخت این کارت، مانده یا اطلاعات مرتبط تغییر کرده است؛ '
                            'برای دیدن وضعیت تازه دوباره درخواست بدهید.')

    def duplicate_link(self, payload):
        """SPEC-059: return the pair of a link card that is already linked."""
        if not isinstance(payload, list) or len(payload) != 1:
            return None
        command = payload[0]
        if not isinstance(command, dict) or command.get('action') != 'player_link':
            return None
        args = command.get('args') if isinstance(command.get('args'), dict) else {}
        try:
            left = self.service.player(args.get('player'))
            right = self.service.player(args.get('partner'))
        except UserError:
            return None
        if not self.service.are_linked(left['id'], right['id']):
            return None
        return {'left': left['id'], 'left_name': left['name'],
                'right': right['id'], 'right_name': right['name']}

    # SPEC-059: both players hear about a link, not only the admin.
    LINK_NOTICE = ('حساب شما به «{partner}» وصل شد. از این به بعد ماندهٔ هم را می‌بینید و '
                   'هر کدام می‌توانید برای دیگری درخواست تسویه بدهید؛ هیچ پولی خودکار '
                   'جابه‌جا نمی‌شود. اگر این پیوند را نمی‌خواهید به ادمین بگویید.')

    def announce_link(self, command):
        """Send one short message to each player who now has a partner."""
        args = command.get('args') if isinstance(command.get('args'), dict) else {}
        try:
            left = self.service.player(args.get('player'))
            right = self.service.player(args.get('partner'))
        except UserError:
            return []
        told = []
        for me, partner in ((left, right), (right, left)):
            if not me['bale_id']:
                continue          # a player without a Bale account cannot be told
            self.db.say(me['bale_id'], self.LINK_NOTICE.format(partner=partner['name']))
            told.append(me['id'])
        return told

    def confirm(self, ident, approve, actor, source=None):
        ident = text(ident, 'کد درخواست', limit=32)
        row = self.db.one('SELECT * FROM pending WHERE id=?', (ident,))
        if not row or row['status'] != 'pending':
            raise UserError('این درخواست موجود نیست یا قبلاً بررسی/لغو شده است.')
        payload = json.loads(row['payload'])
        self.link_was_duplicate = False
        settings_change = (row['kind'] == 'commands' and isinstance(payload, list)
                           and any(isinstance(c, dict) and c.get('action') == 'settings' for c in payload))
        if approve and row['kind'] == 'commands':
            # SPEC-059: a second card for a pair that is already linked is not a
            # stale proposal — the state the admin wanted holds, so say so and
            # close the card instead of failing the fingerprint check.
            duplicate = self.duplicate_link(payload)
            if duplicate:
                self.link_was_duplicate = True
                self.db.execute('UPDATE pending SET status=? WHERE id=?', ('approved', ident))
                self.close_card(row, approve, source, CARD_ALREADY_LINKED)
                return (f"این دو حساب از قبل به هم وصل بودند "
                        f"(#{duplicate['left']} {duplicate['left_name']} ↔ "
                        f"#{duplicate['right']} {duplicate['right_name']})؛ کارت تکراری بسته شد.")
            self.assert_proposal_current(row, payload)
            self.db.execute('SAVEPOINT apply_commands')
            try:
                for index, command in enumerate(payload):
                    self.service.apply(command, actor, f'proposal:{ident}:{index}')
            except Exception:
                self.db.execute('ROLLBACK TO apply_commands')
                raise
            finally:
                self.db.execute('RELEASE apply_commands')
            self.repair_last_entity(row['chat_id'], row['requester'], payload)
        elif approve and row['kind'] in ('identity', 'binding'):
            self.service.bind(payload['player'], payload['user_id'], actor)
            if row['kind'] == 'identity':
                # SPEC-021: the number the user shared with the contact button
                # lives in the payload; without this the approval throws it away.
                self.attach_identity_phone(payload, actor)
        elif approve:
            raise UserError('ابتدا تطبیق بازیکن را با /link مشخص کنید.')
        self.db.execute('UPDATE pending SET status=? WHERE id=?', ('approved' if approve else 'rejected', ident))
        if approve and row['kind'] == 'commands':
            for command in payload:
                if isinstance(command, dict) and command.get('action') == 'player_link':
                    self.announce_link(command)
        # SPEC-056: the card that was answered stops looking open.
        self.close_card(row, approve, source)
        self.notify_requester(row, payload, approve)
        if row['kind'] == 'binding':
            self.db.say(row['chat_id'], 'اتصال حساب تأیید شد ✅')
        elif row['kind'] in ('identity', 'claim'):
            if approve:
                reply = 'هویت شما تأیید شد.\n' + self.service.debt(payload['player'])
                # SPEC-019: the freshly linked player can share a number right
                # here instead of having to discover /phone.
                keyboard = (self.contact_keyboard()
                            if self.player_without_phone(payload.get('user_id')) else None)
                self.db.say(row['chat_id'], reply, keyboard=keyboard)
            else:
                self.db.say(row['chat_id'], 'درخواست شناسایی تأیید نشد. لطفاً با /identify نام کامل دقیق را دوباره بفرستید.')
        if approve and row['kind'] == 'commands':
            for command in payload:
                # SPEC-035: a voided session has no attendance, so nobody has a
                # new balance to be told about.
                if command['action'] == 'finalize':
                    for player in self.db.all('''SELECT p.id,p.bale_id FROM attendance a JOIN players p ON p.id=a.player_id
                                                WHERE a.session_id=? AND p.bale_id IS NOT NULL''', (command['args']['session'],)):
                        self.db.say(player['bale_id'], 'حساب سانس ثبت شد.\n' + self.service.debt(player['id']))
            # SPEC-052: a just-approved new player may be the person an open
            # claim is waiting for, so the claim becomes a clickable card now.
            for command in payload:
                if command['action'] != 'new_player':
                    continue
                created = self.db.one('SELECT * FROM players WHERE normalized_name=?',
                                      (normalize(command['args']['name']),))
                if created:
                    self.attach_claims(created, actor)
            if not settings_change and not any(c.get('action') == 'broadcast' for c in payload):
                self.ask_missing()
        if settings_change:
            return 'تنظیمات اعمال شد ✅' if approve else 'تغییر تنظیمات رد شد؛ هیچ مقداری تغییر نکرد.'
        if approve and row['kind'] == 'commands' and any(
                c.get('action') in ('player_merge', 'player_delete') for c in payload):
            return 'انجام شد ✅ فهرست بازیکنان به‌روز شد؛ برای بررسی /players و /duplicates را بفرستید.'
        return 'ثبت شد ✅' if approve else 'درخواست رد شد؛ تغییری در حساب ایجاد نشد.'

    def notify_requester(self, row, payload, approve):
        """SPEC-043: tell the player what happened to their own declaration.

        Before this, a rejected request was announced only in the admin chat, so
        the player kept believing a payment had been recorded.  The balance is
        rendered by the service, never by the model, and a rejection states in
        words that nothing changed.
        """
        if row['kind'] != 'commands' or not isinstance(payload, list):
            return
        if row['chat_id'] == self.config.admin_group:
            return  # an admin declaring for themselves is already in this chat
        for command in payload:
            if not isinstance(command, dict) or command.get('action') != 'declare_debt':
                continue
            args = command.get('args', {})
            player_id = args.get('player')
            try:
                if approve:
                    body = ('اعلام شما تأیید شد.\n' + self.service.debt(player_id)
                            if args.get('direction') == 'paid' else
                            'بدهی اعلامی شما تأیید شد.\n' + self.service.debt(player_id))
                else:
                    body = ('اعلام شما توسط ادمین تأیید نشد؛ هیچ مبلغی به حساب اضافه یا از آن کم نشد.\n'
                            + self.service.debt(player_id))
            except UserError:
                return
            self.db.say(row['chat_id'], body)
            return

    def attach_identity_phone(self, payload, actor):
        """Store the number an approved identity card carries (SPEC-021).

        Never overwrites a number the player already has, and never raises: a
        bad number must not roll back the binding that already succeeded.
        """
        try:
            phone = normalize_phone(payload.get('phone_number'))
        except UserError:
            return None
        player_id = payload.get('player')
        if isinstance(player_id, bool) or not isinstance(player_id, int):
            return None
        player = self.db.one('SELECT * FROM players WHERE id=?', (player_id,))
        if not player or player['phone']:
            return None
        return self.service.set_player_phone(player['id'], phone, actor)

    def request_link(self, partner_ref, user_id, chat_id, sender=None):
        """File a link request for an admin decision (SPEC-025).

        The card is the only way a link comes into existence: it carries the two
        player ids, so the approving click can never be redirected to somebody
        else.
        """
        player = self.service.linked(user_id)
        if not player:
            raise UserError('برای درخواست پیوند ابتدا با /identify خودتان را معرفی کنید و منتظر تأیید ادمین بمانید.')
        partner = self.service.player(partner_ref)
        if partner['id'] == player['id']:
            raise UserError('یک حساب را نمی‌توان به خودش وصل کرد.')
        if self.service.are_linked(player['id'], partner['id']):
            raise UserError(f"حساب شما از قبل به «{partner['name']}» وصل است.")
        # SPEC-059: one pair, one pending card.  The check used to be scoped to
        # the requester, so both sides of the same pair could file at once.
        for row in self.db.all("SELECT payload FROM pending WHERE kind='commands' "
                               "AND status='pending'"):
            try:
                commands = json.loads(row['payload'])
            except (TypeError, ValueError):
                continue
            for command in commands if isinstance(commands, list) else []:
                if (command.get('action') == 'player_link'
                        and sorted([(command.get('args') or {}).get('player'),
                                    (command.get('args') or {}).get('partner')])
                        == sorted([player['id'], partner['id']])):
                    raise UserError('درخواست پیوند این دو حساب از قبل ثبت شده و منتظر بررسی ادمین است.')
        command = self.service.prepare('player_link', {'player': player['id'],
                                                       'partner': partner['id']})
        ident = self.new_pending('commands', [command], user_id, chat_id)
        note = (f'درخواست پیوند حساب‌ها {ident}\n'
                f"درخواست‌دهنده: #{player['id']} {player['name']}\n"
                f"طرف مقابل: #{partner['id']} {partner['name']}\n"
                'با تأیید، هر دو نفر گزارش ماندهٔ همدیگر را می‌بینند و می‌توانند برای هم تسویه پیشنهاد دهند؛ '
                'هیچ پولی خودکار جابه‌جا نمی‌شود.')
        self.db.say(self.config.admin_group, note, buttons('yes:' + ident, 'no:' + ident),
                    # SPEC-053: record the delivery so the card is not re-sent.
                    self.card_ref(buttons('yes:' + ident, 'no:' + ident)))
        return ('درخواست پیوند برای تأیید ادمین ارسال شد؛ تا آن زمان هیچ حسابی به هم وصل نیست.',
                None)

    def settle_partner(self, partner_ref, user_id, chat_id):
        """Propose a full settle for a linked partner (SPEC-025).

        Only a direct partner qualifies, and the money moves only after the
        admin approves this card.
        """
        player = self.service.linked(user_id)
        if not player:
            raise UserError('برای تسویهٔ حساب طرف مقابل ابتدا باید حساب شما تأیید شده باشد.')
        partner = self.service.player(partner_ref)
        if not self.service.are_linked(player['id'], partner['id']):
            raise UserError(f"«{partner['name']}» در حساب‌های پیوندی شما نیست؛ "
                            'اول از ادمین بخواهید حساب‌ها را به هم وصل کند.')
        command = self.service.prepare('settle', {'player': partner['id']})
        ident = self.new_pending('commands', [command], user_id, chat_id)
        note = (f'درخواست تسویه از طرف {player["name"]} برای حساب پیوندی {partner["name"]}\n'
                f'کد تأیید: {ident}')
        self.db.say(self.config.admin_group, note, buttons('yes:' + ident, 'no:' + ident),
                    # SPEC-053: record the delivery so the card is not re-sent.
                    self.card_ref(buttons('yes:' + ident, 'no:' + ident)))
        return (f'درخواست تسویهٔ «{partner["name"]}» برای تأیید ادمین ارسال شد؛ '
                'تا تأیید نشود هیچ تغییری در حساب ثبت نمی‌شود.', None)

    def request_self_debt(self, args, user_id, chat_id):
        player = self.service.linked(user_id)
        if not player:
            raise UserError('برای اعلام بدهی ابتدا با /identify نام کامل خودتان را معرفی و منتظر تأیید ادمین بمانید.')
        # SPEC-043: the sign is never guessed.  A declaration without a known
        # direction is refused here, before any card exists, because the same
        # amount means opposite things depending on it.
        raw_direction = args.get('direction')
        try:
            direction = DeclaredDirection.parse(raw_direction)
        except ValueError:
            raise UserError('مشخص نشد این مبلغ بدهی است یا پرداخت؛ '
                            'بگویید «بدهکارم» یا «پرداخت کردم» تا کارت درست ساخته شود.') from None
        pending = self.db.all("SELECT payload FROM pending WHERE requester=? AND chat_id=? "
                              "AND kind='commands' AND status='pending'", (user_id, chat_id))
        for row in pending:
            commands = json.loads(row['payload'])
            # Only the same direction is a duplicate: a player with an open
            # «بدهکارم» card may still file a separate «پرداخت کردم» one.
            if any(c.get('action') == 'declare_debt' and c.get('args', {}).get('player') == player['id']
                   and c.get('args', {}).get('direction') == direction.value
                   for c in commands):
                raise UserError('یک اعلام با همین نوع از شما هنوز منتظر تأیید است؛ '
                                'ابتدا همان درخواست را تأیید یا رد کنید.')
        command = self.service.prepare('declare_debt', {
            'player': player['id'], 'amount': args.get('amount'),
            'direction': direction.value,
            'note': ('پرداخت اعلام‌شده توسط خود فرد' if direction is DeclaredDirection.PAID
                     else 'بدهی اعلام‌شده توسط خود فرد')})
        ident = self.new_pending('commands', [command], user_id, chat_id)
        # SPEC-043: approval is an admin decision, so the card goes to the admin
        # group exactly like every other proposal; the player only sees their
        # own receipt of the request.
        heading = ('درخواست اعلام پرداخت' if direction is DeclaredDirection.PAID
                   else 'درخواست اعلام بدهی')
        self.db.say(self.config.admin_group,
                    f"{heading} از {player['name']}:\n\n" + self.service.preview(command),
                    buttons('yes:' + ident, 'no:' + ident),
                    # SPEC-053: record the delivered message, so the card is
                    # never re-sent and its buttons can be removed on expiry.
                    self.card_ref(buttons('yes:' + ident, 'no:' + ident)))
        return (self.service.preview(command) +
                f'\n\nبرای تأیید ادمین ارسال شد. کد: {ident}',
                None)

    def expired_receipt(self, state):
        """SPEC-042: drop a pending receipt photo that outlived its TTL.

        Returns ``True`` when a stale receipt was discarded so the caller can
        tell the player.  A receipt without ``at`` predates SPEC-042 and is kept:
        dropping it would throw away a photo somebody is in the middle of using.
        """
        media = state.get('receipt') if isinstance(state, dict) else None
        if not isinstance(media, dict):
            return False
        stamp = media.get('at')
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
            return False
        if time.time() - stamp < RECEIPT_TTL_SECONDS:
            return False
        state.pop('receipt', None)
        return True

    @staticmethod
    def parse_vision_amount(answer):
        """SPEC-062: read the one line the vision model returned.

        The model is asked for ``<number> <unit>``; anything else (``NONE``, a
        sentence without a figure, a fractional Rial amount) is ``None``, so the
        caller falls back to the debt instead of guessing a number.
        """
        if not isinstance(answer, str):
            return None
        value = normalize(answer).replace(',', '').replace('٬', '')
        match = re.search(r'(\d+)\s*(ریال|تومان|تومن)', value)
        if not match:
            return None
        amount = integer(match.group(1), 'مبلغ پرداخت', 1)
        if match.group(2) == 'ریال':
            return amount // 10 if amount % 10 == 0 else None
        return amount

    def receipt_amount_from_image(self, media):
        """SPEC-062: the amount printed on the photo, or ``None``.

        A broken reader must never break the sweep, so every failure — no
        reader, network, unreadable answer — degrades to ``None``.
        """
        if self.vision is None:
            return None
        try:
            answer = self.vision.read(media)
        except Exception:  # noqa: BLE001 — a background read may not raise
            LOG.warning('Receipt image read failed for %s', media.get('file_key', '?')[:16])
            return None
        return self.parse_vision_amount(answer)

    def receipt_is_stale(self, chat_id, now):
        """SPEC-064: a timestamp-less receipt is pending only while its chat lives.

        ``chat_messages.created_at`` is SQLite's UTC ``YYYY-MM-DD HH:MM:SS``, so a
        string compare against a ``gmtime`` cutoff is exact and timezone-proof.
        No history at all means nothing proves the photo stale, so it is kept.
        """
        row = self.db.one('SELECT MAX(created_at) AS last FROM chat_messages WHERE chat_id=?',
                          (chat_id,))
        last = row['last'] if row else None
        if not isinstance(last, str) or not last:
            return False
        cutoff = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - RECEIPT_TTL_SECONDS))
        return last < cutoff

    def sweep_receipts(self, now=None):
        """SPEC-062: a receipt photo that never got an amount becomes a card.

        SPEC-042 asks the player for the amount once.  When he goes silent the
        photo used to sit in the conversation state, invisible to the admins,
        until the TTL dropped it.  After ``RECEIPT_SILENCE_SECONDS`` the bot
        reads the amount off the image; if it cannot, it builds the card from
        the player's outstanding balance.  Either way the card says which of the
        two it is, and nothing moves until an admin clicks.
        """
        now = time.time() if now is None else now
        handled = 0
        rows = self.db.all("SELECT chat_id, user_id, state, history FROM conversations "
                           "WHERE state LIKE '%\"receipt\"%'")
        for row in rows:
            try:
                state = json.loads(row['state'] or '{}')
                history = json.loads(row['history'] or '[]')
            except ValueError:
                continue
            media = state.get('receipt') if isinstance(state, dict) else None
            if not isinstance(media, dict):
                continue
            stamp = media.get('at')
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
                # SPEC-064: a photo stored before SPEC-042 has no ``at`` and is
                # only pending while its conversation is alive.  One from
                # 2026-10-29 was still waiting four weeks later and answered an
                # ordinary message with «مبلغ رسید را بنویسید».
                if self.receipt_is_stale(row['chat_id'], now):
                    state.pop('receipt', None)
                    self.db.save_conversation(row['chat_id'], row['user_id'], state, history)
                continue
            if now - stamp < RECEIPT_SILENCE_SECONDS:
                continue
            if self.expired_receipt(state):
                state.pop('receipt', None)
                self.db.save_conversation(row['chat_id'], row['user_id'], state, history)
                continue
            handled += self.silent_receipt_card(row['user_id'], media)
            state.pop('receipt', None)
            self.db.save_conversation(row['chat_id'], row['user_id'], state, history)
        return handled

    def silent_receipt_card(self, user_id, media):
        """SPEC-062: card one silent receipt.  Returns 1 when a card was made."""
        player = self.service.linked(user_id)
        if not player:
            return 0
        key = media.get('file_key') or media.get('file_id')
        if key and self.db.one('SELECT id FROM receipts WHERE file_key=?', (key,)):
            # The amount arrived late, or this photo was already carded.
            return 0
        balance = max(self.service.balance(player['id']), 0)
        amount = self.receipt_amount_from_image(media)
        source = 'vision'
        if amount is None:
            amount, source = balance, 'debt'
        if media.get('file_id'):
            self.db.queue('sendPhoto', {'chat_id': self.config.admin_group,
                                        'photo': media['file_id'],
                                        'caption': f"رسید بدون مبلغ — {player['name']}"
                                                   + (f" | {amount:,} تومان" if amount else '')})
        if not amount:
            self.db.say(self.config.admin_group,
                        f"عکس رسید {player['name']} بدون مبلغ ماند و مانده‌اش صفر است؛ "
                        f"مبلغ را دستی وارد کنید.")
            return 1
        receipt_id = self.service.submit_admin_receipt(player['id'], amount, media, source)
        figures = f'{amount:,} تومان'
        line = (f'مبلغ از تصویر رسید خوانده شد: {figures}' if source == 'vision'
                else f'بازیکن مبلغ رسید را نفرستاد؛ کارت از روی بدهی ساخته شد: {figures}')
        remaining = max(balance - amount, 0)
        self.db.say(self.config.admin_group,
                    f"رسید #{receipt_id} از {player['name']}\n{line}\n"
                    f"مانده: {balance:,} تومان — با تأیید "
                    + ('صفر می‌شود.' if not remaining else f'{remaining:,} تومان می‌ماند.'),
                    buttons(f'pay:{receipt_id}', f'reject:{receipt_id}'))
        self.db.say(user_id, f'رسیدت با مبلغ {figures} برای تأیید ادمین رفت ('
                             + ('از تصویر رسید' if source == 'vision' else 'از روی بدهی') + ').')
        return 1

    def submit_amount(self, amount, state, user_id):
        player = self.service.linked(user_id)
        if not player:
            raise UserError('ابتدا معرفی و تأیید هویت لازم است.')
        media = state.get('receipt')
        if not media:
            raise UserError('اول عکس یا فایل رسید را بفرستید، سپس مبلغ دقیق را با واحد '
                            '(تومان یا ریال) اعلام کنید.')
        # SPEC-061: both entry points (a caption and ``/amount``) may hand over
        # the raw body, so the unit word is parsed here and never lost.
        if isinstance(amount, str):
            detail = self.parse_amount_detail(amount)
            if detail is None:
                raise UserError(AMOUNT_FORMAT_NOTICE)
        else:
            detail = (amount, None, None)
        amount, declared_rial, unit = detail
        if unit is None:
            self.check_ambiguous_amount(amount, player)
        receipt_id = self.service.submit_receipt(player['id'], amount, media, user_id)
        receipt = self.db.one('SELECT * FROM receipts WHERE id=?', (receipt_id,))
        figures = f"{receipt['amount']:,} تومان"
        if declared_rial:
            figures += f" ({declared_rial:,} ریال اعلامی)"
        self.db.queue('sendPhoto' if media['media_type'] == 'photo' else 'sendDocument',
                      {'chat_id': self.config.admin_group, media['media_type']: media['file_id'],
                       'caption': f"رسید #{receipt_id} | {player['name']} | {figures}"})
        pending = receipt['status'] == 'pending'
        self.db.say(self.config.admin_group,
                    f"رسید #{receipt_id} از {player['name']}\nمبلغ اعلامی: {figures}\n" +
                    ('لطفاً مبلغ، مقصد و تکراری نبودن انتقال را بررسی کنید.' if pending else 'طبق تنظیمات، خودکار ثبت شد؛ بررسی بانکی انجام نشده.'),
                    buttons(f'pay:{receipt_id}', f'reject:{receipt_id}') if pending else None)
        state.pop('receipt', None)
        return (f'رسید #{receipt_id} برای تأیید ادمین ارسال شد؛ هنوز از بدهی کم نشده.' if pending else
                f'رسید #{receipt_id} در حالت اعتماد ثبت شد.\n' + self.service.debt(player['id']))

    def check_ambiguous_amount(self, amount, player):
        """SPEC-061: a bare figure far above the debt is a unit question.

        A player who writes the number his bank app shows has written Rial, and
        before SPEC-061 that figure was either scolded as «یک صفر اضافه» or
        recorded as a 10× credit.  Nothing is written here: the player is told
        both readings and how to send each, and the pending photo stays usable.
        """
        ids = [player['id'], *self.service.partner_ids(player['id'])]
        outstanding = sum(max(self.service.balance(pid), 0) for pid in ids)
        if not outstanding or amount < AMBIGUOUS_AMOUNT_FACTOR * outstanding:
            return
        names = ' و '.join(self.service.player(pid)['name'] for pid in ids[:3])
        raise UserError(f'مبلغ {amount:,} با ماندهٔ {names} ({outstanding:,} تومان) جور نیست؛ '
                        f'واحد را مشخص کنید: {amount:,} ریال (یعنی {amount // 10:,} تومان) '
                        f'یا {amount:,} تومان.')

    def review(self, receipt_id, approve, actor, source=None):
        row = self.service.review_receipt(receipt_id, approve, actor)
        # SPEC-056: a receipt card is a card too; it stops looking open.
        source = source if isinstance(source, dict) else {}
        self.retire_card(source.get('chat_id'), source.get('message_id'),
                         CARD_APPROVED if approve else CARD_REJECTED, source.get('text'))
        self.db.say(row['chat_id'], f'رسید #{receipt_id} ' + ('تأیید شد.\n' + self.service.debt(row['player_id']) if approve
                    else 'تأیید نشد؛ مبلغ از بدهی کم نشد. برای توضیح یا اصلاح با ادمین تماس بگیرید.'))
        return f'رسید #{receipt_id} ' + ('تأیید شد ✅' if approve else 'رد شد.')

    def callback(self, callback, client=None):
        chat_id = callback.get('message', {}).get('chat', {}).get('id')
        user_id = callback.get('from', {}).get('id')
        if not self.is_admin(chat_id, user_id):
            self.db.queue('answerCallbackQuery', {'callback_query_id': callback['id'], 'text': 'فقط ادمین مجاز در گروه مدیریتی.'})
            return
        # SPEC-056: the pressed message is the card to close.
        source = self.card_source(callback)
        report = ''
        try:
            kind, ident = callback.get('data', '').split(':', 1)
            if kind in ('yes', 'no'):
                result = self.confirm(ident, kind == 'yes', user_id, source)
                # SPEC-050: read back what the approved proposal changed, so the
                # confirmation carries the resulting state and not only "done".
                if kind == 'yes' and not self.link_was_duplicate:
                    report = self.applied_report(ident)
            elif kind == 'mk':
                # SPEC-052: the claim card itself creates the player it names,
                # so a brand-new name is one click away from a linkable card.
                result = self.claim_create(ident, user_id)
                # SPEC-056: this card's button did its job; the new identity
                # card is a fresh one.
                self.retire_card(source.get('chat_id'), source.get('message_id'),
                                 CARD_CREATED, source.get('text'))
            elif kind in ('pay', 'reject'):
                result = self.review(integer(ident, 'شناسهٔ رسید', 1), kind == 'pay', user_id, source)
                if kind == 'pay':
                    report = self.receipt_report(ident)
            else:
                raise UserError('دکمه معتبر نیست.')
        except (ValueError, sqlite3.IntegrityError) as exc:
            result = str(exc) if isinstance(exc, UserError) else 'درخواست معتبر نیست یا تکراری است.'
        self.db.queue('answerCallbackQuery', {'callback_query_id': callback['id'], 'text': result[:180]})
        self.notify_applied(chat_id, result, report, client)

    def applied_report(self, ident):
        """Return the after-state report of an approved command proposal (SPEC-050)."""
        row = self.db.one('SELECT kind, payload FROM pending WHERE id=?', (ident,))
        if not row or row['kind'] != 'commands':
            return ''
        try:
            payload = json.loads(row['payload'])
        except ValueError:
            return ''
        if not isinstance(payload, list):
            return ''
        return self.service.applied_report(payload)

    def receipt_report(self, ident):
        """Return the after-state report of an approved receipt (SPEC-050)."""
        row = self.db.one('SELECT player_id, amount FROM receipts WHERE id=?', (ident,))
        if not row:
            return ''
        player = self.service.player(row['player_id'])
        balance = self.service.balance(player['id'])
        return ('📋 وضعیت بعد از تغییر:\n'
                f"• رسید #{int(ident):,} برای {player['name']} تأیید شد"
                f" ({row['amount']:,} تومان)\n"
                f"• #{player['id']} {player['name']}: مانده {balance:,} تومان")

    REPORTING_NOTICE = '⏳ در حال گزارش…'

    def notify_applied(self, chat_id, result, report, client):
        """Send the confirmation and extend it with the report (SPEC-050).

        The admin sees one message that grows: the confirmation first, then a
        «⏳ در حال گزارش…» line, then the final state read back from the
        database.  The edit is a presentation aid: if the provider refuses any
        call, the full text still reaches the admin through the outbox, so a
        missing report can never cost the confirmation.
        """
        full = result if not report else f'{result}\n\n{report}'
        if client is None or not report or len(full) > 3000:
            self.db.say(chat_id, full)
            return
        try:
            sent = client.call('sendMessage', {'chat_id': chat_id,
                                               'text': f'{result}\n\n{self.REPORTING_NOTICE}'})
        except APIError as exc:
            LOG.debug('Confirmation send failed for chat %s (%s)', chat_id, exc)
            self.db.say(chat_id, full)
            return
        message_id = sent.get('message_id') if isinstance(sent, dict) else None
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            self.db.say(chat_id, full)
            return
        try:
            client.call('editMessageText', {'chat_id': chat_id,
                                            'message_id': message_id,
                                            'text': full})
        except APIError as exc:
            # The confirmation is already on screen; add the report as a message.
            LOG.warning('Applied report edit failed for chat %s (%s)', chat_id, exc)
            self.db.say(chat_id, report)

    def ask_admin(self, key, question):
        now = time.time()
        if now - float(self.db.setting('asked:' + key, '0')) >= 6 * 3600:
            self.db.say(self.config.admin_group, question)
            self.db.set_setting('asked:' + key, now)

    def ask_missing(self):
        if not self.db.setting('card'):
            self.ask_admin('card', 'شماره کارت و نام صاحب حساب برای واریز چیست؟ لطفاً با خطاب «مسئول» اعلام کنید.')
        sessions = self.db.all('SELECT * FROM sessions WHERE finalized=0 ORDER BY id')
        if not sessions:
            self.ask_admin('session', 'سانس بعدی چه زمان و کجاست؟ سهم ثابت هر نفر و در صورت تمایل هزینهٔ زمین را اعلام کنید. با «مسئول» خطابم کنید.')
        for s in sessions:
            missing = []
            for key, label in (('session_at', 'تاریخ و ساعت دقیق تهران'), ('location', 'محل'), ('person_fee', 'سهم ثابت هر نفر')):
                if not s[key]:
                    missing.append(label)
            if s['venue_cost'] is None:
                missing.append('هزینهٔ زمین (اختیاری)')
            if not self.db.one('SELECT 1 FROM attendance WHERE session_id=?', (s['id'],)):
                missing.append('بعد از برگزاری، فهرست حاضران و مهمان‌ها')
            missing.append('پس از تکمیل حضورها، تأیید نهایی‌سازی حساب')
            self.ask_admin(f"session:{s['id']}", f"برای سانس #{s['id']} {s['title']} نیاز دارم به: " + '، '.join(missing))

    def remind(self):
        hours = self.config.reminder_hours
        if not hours or time.time() - float(self.db.setting('last_reminder', '0')) < hours * 3600:
            return
        with self.db.conn:
            self.ask_missing()
            count = self.db.one("SELECT COUNT(*) n FROM receipts WHERE status='pending'")['n']
            identities = self.db.one("SELECT COUNT(*) n FROM pending WHERE kind IN ('identity','claim') AND status='pending'")['n']
            if count or identities:
                self.db.say(self.config.admin_group, f'{count} رسید و {identities} درخواست هویت منتظر بررسی است. /report و /pending را ببینید.')
            self.db.set_setting('last_reminder', time.time())
        # SPEC-048: the same daily tick writes the self-review report and sends
        # its numeric digest, so no new timer or thread is needed.
        self.send_self_review()

    def send_self_review(self):
        """Write the daily self-review report and send its digest (SPEC-048).

        The report quotes user text, so it stays on the server under ``data/``
        (git-ignored); the admin group receives counts only.  A reporting
        failure must never break the reminder tick, so it never raises.
        """
        try:
            path, digest, status = review.build(self.db.path, 1)
        except Exception as exc:  # reporting is an aid, never a dependency
            LOG.warning('Self-review report failed (%s)', type(exc).__name__)
            return None
        LOG.info('Self-review report written: %s (%s)', path, status)
        with self.db.conn:
            self.db.say(self.config.admin_group, digest)
        return path