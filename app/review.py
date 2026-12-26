"""Self-review of the bot's own trace: evidence plus a minimal fix plan.

SPEC-048 (reporting only): this module never changes behaviour.  It reads the
stored trace (``agent_logs``, ``chat_messages``, ``settings``, the outbox, the
backup folder, the disk) through a **read-only** SQLite connection, groups the
rows into turns, and turns the known failure patterns into findings that carry
evidence and a small plan.

Two consumers share it:

* ``run.py --doctor``  prints the health lines and exits non-zero on a failure;
* ``run.py --review N`` and the daily tick write ``data/reports/review-*.md``
  (private, git-ignored) and send only numbers to the admin group.

No model is involved: the rules below are plain Python and SQL, so the result is
cheap, repeatable, and never invents an explanation.
"""

import json
import re
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo('Asia/Tehran')

# Failure lines that mean "the turn produced no real answer".
FAILURE_MARKERS = ('سرویس هوش مصنوعی فعلاً', 'انجام شد.')
# Fixed lines the bot may legitimately repeat for different inputs: counting
# them as "the same answer again" would only add noise to the report.
CANNED = ('این درخواست نامرتبط است', 'این دستور را نمی‌شناسم',
          'سرویس هوش مصنوعی فعلاً')
# A data question that reached the model without a single database read.
DATA_WORDS = ('بدهی', 'بدهکار', 'بستانکار', 'مانده', 'حساب', 'قدر', 'چقدر',
              'سانس', 'حاضر', 'غیاب', 'رسید', 'کارت', 'گردش')
# SPEC-066: the agent snapshot injects these settings into every prompt
# (``app/agent.py``, ``snapshot['settings']``), so figures from them need no
# tool call to be grounded.
PROMPT_SETTING_KEYS = ('card', 'payment_note', 'default_location',
                       'default_person_fee', 'default_venue_cost')
# Money-sized numbers only: a bare 2 or 3 digit token is a count, a date or a time.
MONEY = re.compile(r'\d{4,}')
# A number only counts as an amount when it is written with a currency word next
# to it; a bare 10-digit token is a user id, not money.  SPEC-066: a bank SMS
# writes «۶،۰۰۰،۰۰۰- ریال» (Arabic comma, dash before the unit).
MONEY_CONTEXT = re.compile(r'(\d[\d,٬،]{2,})\s*[-–—]?\s*(?:تومان|تومن|ریال|ت)')
TRUNCATED_RESULT = 795
DIGITS = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
REPORT_RETENTION_DAYS = 30

# SPEC-055: the health block is read by a human, so every check carries a Persian
# label and the state is spelled out instead of being an English token.
CHECK_LABELS = {
    'DB': 'دیتابیس',
    'QUEUE': 'صف ارسال',
    'CARDS': 'کارت‌های منتظر',
    'TICK': 'ضربان ربات',
    'LLM': 'مدل هوش مصنوعی',
    'BACKUP': 'بکاپ',
    'DISK': 'فضای دیسک',
    'GROUP': 'گروه مدیریتی',
}
STATUS_WORDS = {'OK': 'سالم', 'WARN': 'هشدار', 'FAIL': 'خطا'}
HEALTH_LEGEND = ('راهنما — سالم: بی‌اشکال | هشدار: جای نگاه دارد ولی ربات کار می‌کند | '
                 'خطا: چیزی خراب است و همان‌جا نوشته چه باید کرد.')


def _connect(path):
    """Open the database read-only: the bot may be running and writing."""
    conn = sqlite3.connect(f'file:{Path(path)}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _age_since(stamp):
    """Return the age in seconds of a unix timestamp stored as text."""
    try:
        return max(0.0, time.time() - float(stamp))
    except (TypeError, ValueError):
        return None


def _numbers(value):
    """Return the money-sized integers found in ``value`` (Persian digits ok)."""
    text = (str(value or '').translate(DIGITS)
            .replace(',', '').replace('٬', '').replace('،', ''))
    return {int(match) for match in MONEY.findall(text)}


def _amounts(value):
    """Return the integers written *as an amount* (next to a currency word)."""
    text = str(value or '').translate(DIGITS)
    found = set()
    for match in MONEY_CONTEXT.finditer(text):
        digits = match.group(1).replace(',', '').replace('٬', '').replace('،', '')
        if digits.isdigit() and int(digits) >= 1000:
            found.add(int(digits))
    return found


def _turns(rows):
    """Group contiguous log rows into turns, one per ``INCOMING``.

    ``Bot.process`` handles one update at a time inside one transaction, so the
    rows of a turn are contiguous.  A row that belongs to another chat outside a
    turn (a sweep, a relay) is ignored instead of being attached to the wrong
    turn.
    """
    turns, current = [], None
    for row in rows:
        if row['event'] == 'INCOMING':
            if current:
                turns.append(current)
            current = {'id': row['id'], 'chat_id': row['chat_id'],
                       'user_id': row['user_id'], 'at': row['created_at'],
                       'input': row['summary'] or '', 'events': []}
            continue
        if current is None or row['chat_id'] != current['chat_id']:
            continue
        current['events'].append(row)
    if current:
        turns.append(current)
    return turns


def _enrich(turn):
    """Attach the facts every detector needs to one turn."""
    tools, results, answer, duration, tool_calls, card = [], [], '', 0, [], ''
    for row in turn['events']:
        if row['event'] == 'LLM_TOOL_CALL':
            tools.extend(part.strip() for part in (row['summary'] or '').split(',') if part.strip())
        elif row['event'] == 'TOOL_RESULT':
            try:
                details = json.loads(row['details'] or '{}')
            except ValueError:
                details = {}
            results.append(str(details.get('result') or row['summary'] or ''))
        elif row['event'] == 'AGENT_REPLY':
            answer = row['summary'] or ''
            duration = int(row['duration_ms'] or 0)
            try:
                details = json.loads(row['details'] or '{}')
            except ValueError:
                details = {}
            tool_calls = details.get('tool_calls') or []
            # SPEC-058: the card the code attached to this answer, if any.
            card = str(details.get('card') or '')
    turn.update({'tools': tools, 'results': ' '.join(results), 'answer': answer,
                 'duration': duration, 'tool_calls': tool_calls, 'card': card})
    return turn


def _turn_at(db_path, days):
    """Return the enriched turns of the last ``days`` days, oldest first."""
    cutoff = f'-{int(days)} days'
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM agent_logs WHERE created_at >= datetime('now', ?) ORDER BY id",
            (cutoff,)).fetchall()
    return [_enrich(turn) for turn in _turns(rows)]


def _size(path):
    """Return the size of one file in bytes, or ``0`` when it is absent."""
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _human_bytes(value):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return f'{value:.0f}{unit}' if unit == 'B' else f'{value:.1f}{unit}'
        value /= 1024


def _human_duration(seconds):
    """Return a short Persian duration: «۴۵ ثانیه», «۱۲ دقیقه», «۳ ساعت»."""
    seconds = max(0.0, float(seconds or 0))
    if seconds < 90:
        return f'{int(seconds)} ثانیه'
    if seconds < 90 * 60:
        return f'{int(seconds / 60)} دقیقه'
    if seconds < 48 * 3600:
        return f'{int(seconds / 3600)} ساعت'
    return f'{int(seconds / 86400)} روز'


def health(db_path, configured_group=None):
    """Return the health lines ``(name, status, detail)`` for one installation.

    SPEC-055: every line is written for a human reader — a Persian label, a plain
    sentence about what was measured, and the action to take when it is not
    ``OK``.  The ``status`` values stay ``OK``/``WARN``/``FAIL`` so callers keep
    their contract.

    The queue line used to compare ``MIN(next_attempt)`` with the clock, but
    ``next_attempt`` is ``0`` for a message that was just queued and never
    attempted.  A brand-new row therefore looked 56 years overdue, and the daily
    report said ``FAIL`` with «oldest overdue 1793873755s» although nothing was
    wrong.  A row that was never tried is now simply «waiting».
    """
    path = Path(db_path)
    checks = []

    def add(name, status, detail, advice=''):
        checks.append({'name': name, 'status': status, 'detail': detail,
                       'label': CHECK_LABELS.get(name, name), 'advice': advice})

    if not path.exists():
        add('DB', 'FAIL', 'فایل دیتابیس پیدا نشد',
            'مسیر DATABASE_PATH را بررسی کنید و از بکاپ آخر بازگردانید')
        return checks
    conn = _connect(path)
    try:
        verdict = conn.execute('PRAGMA quick_check').fetchone()[0]
        add('DB', 'OK' if verdict == 'ok' else 'FAIL',
            (f'پرونده سالم است | WAL {_human_bytes(_size(str(path) + "-wal"))}'
             if verdict == 'ok' else f'آزمای سلامت پرونده شکست خورد: {verdict}'),
            'بکاپ آخر را نگه دارید و فایل دیتابیس را بررسی کنید')

        row = conn.execute('SELECT COUNT(*) n, MAX(attempts) top, '
                           'MIN(CASE WHEN next_attempt > 0 THEN next_attempt END) soonest '
                           'FROM outbox').fetchone()
        backlog, top = int(row['n'] or 0), int(row['top'] or 0)
        wait = 0.0
        if row['soonest'] is not None:
            wait = max(0.0, float(row['soonest']) - time.time())
        status = ('FAIL' if backlog > 50 or top >= 5
                  else 'WARN' if backlog > 20 or top else 'OK')
        if not backlog:
            detail = 'صف خالی است؛ هیچ پیامی منتظر ارسال نیست'
        elif top:
            detail = (f'{backlog} پیام در صف؛ یکی از آن‌ها {top} بار ناموفق بوده'
                      + (f' و تلاش بعدی {_human_duration(wait)} دیگر است' if wait else ''))
        else:
            detail = f'{backlog} پیام تازه در صف؛ در دور بعدی ربات ارسال می‌شود'
        add('QUEUE', status, detail,
            'اتصال به بله و توکن ربات را بررسی کنید؛ پیام‌ها از صف پاک نمی‌شوند و بعد فرستاده می‌شوند')

        row = conn.execute("SELECT COUNT(*) n, MIN(created_at) oldest FROM pending "
                           "WHERE status='pending'").fetchone()
        open_cards = int(row['n'] or 0)
        age_h = 0.0
        if row['oldest']:
            try:
                created = datetime.fromisoformat(row['oldest']).replace(tzinfo=timezone.utc)
                age_h = max(0.0, (datetime.now(timezone.utc) - created).total_seconds() / 3600)
            except ValueError:
                age_h = 0.0
        add('CARDS', 'WARN' if age_h > 24 else 'OK',
            ('هیچ کارتی منتظر تأیید نیست' if not open_cards else
             f'{open_cards} کارت منتظر تأیید | قدیمی‌ترین {_human_duration(age_h * 3600)}'),
            'کارت‌های قدیمی را با /expire ببندید یا تأیید/رد کنید')

        tick = conn.execute("SELECT value FROM settings WHERE key='last_tick'").fetchone()
        age = _age_since(tick['value']) if tick else None
        if age is None:
            add('TICK', 'WARN', 'ربات هنوز هیچ ضربانی ثبت نکرده است',
                'اگر ربات تازه راه افتاده، چند دقیقه بعد دوباره بررسی کنید')
        else:
            status = 'FAIL' if age > 900 else 'WARN' if age > 300 else 'OK'
            add('TICK', status, f'آخرین دور {_human_duration(age)} پیش',
                'ربات اجرا نیست یا گیر کرده؛ سرویس را ری‌استارت کنید')

        cutoff = "datetime('now','-1 day')"
        counts = {row['event']: row['n'] for row in conn.execute(
            f"SELECT event, COUNT(*) n FROM agent_logs WHERE created_at >= {cutoff} "
            "AND event IN ('LLM_EMPTY','LLM_RETRY','LLM_FALLBACK') GROUP BY event")}
        durations = [int(r['duration_ms']) for r in conn.execute(
            f"SELECT duration_ms FROM agent_logs WHERE created_at >= {cutoff} "
            "AND event='AGENT_REPLY' AND duration_ms > 0 ORDER BY duration_ms")]
        failed = sum(counts.values())
        p50 = durations[len(durations) // 2] if durations else 0
        p90 = durations[min(len(durations) - 1, int(len(durations) * 0.9))] if durations else 0
        add('LLM', 'WARN' if failed >= 5 else 'OK',
            f'۲۴ ساعت: {counts.get("LLM_RETRY", 0)} تلاش دوباره، '
            f'{counts.get("LLM_EMPTY", 0)} پاسخ خالی، '
            f'{counts.get("LLM_FALLBACK", 0)} مدل جایگزین | '
            f'پاسخ‌ها: میانه {_human_duration(p50 / 1000)}، کندترین‌ها {_human_duration(p90 / 1000)}',
            'سرویس مدل ناپایدار است؛ اگر ادامه داشت کلید و آدرس مدل را بررسی کنید')
        if configured_group:
            # SPEC-051: a wrong ADMIN_GROUP_ID makes the bot silent in the group
            # while everything else looks healthy.  Compare the configured id with
            # the chats that actually reached the bot.
            rows = conn.execute(
                "SELECT DISTINCT chat_id FROM agent_logs WHERE event='INCOMING' "
                "AND created_at >= datetime('now','-7 days')").fetchall()
            seen = [int(row['chat_id']) for row in rows]
            if int(configured_group) in seen:
                add('GROUP', 'OK', f'گروه مدیریتی {configured_group} پیام می‌فرستد')
            else:
                add('GROUP', 'WARN',
                    f'در ۷ روز گذشته هیچ پیامی از گروه {configured_group} نرسیده '
                    f'(تعداد گروه‌های دیده‌شده: {len(seen)})',
                    'مقدار ADMIN_GROUP_ID در .env و عضویت ربات در گروه را بررسی کنید')
    finally:
        conn.close()

    backups = sorted((path.parent / 'backups').glob('*.sqlite3'),
                     key=lambda item: item.stat().st_mtime)
    if not backups:
        add('BACKUP', 'WARN', 'هیچ فایل بکاپی پیدا نشد',
            'backup_db.py را اجرا کنید تا بکاپ روزانه ساخته شود')
    else:
        newest = backups[-1]
        hours = (time.time() - newest.stat().st_mtime) / 3600
        add('BACKUP', 'FAIL' if hours > 7 * 24 else 'WARN' if hours > 36 else 'OK',
            f'آخرین بکاپ {newest.name} | {_human_duration(hours * 3600)} پیش',
            'بکاپ روزانه اجرا نشده؛ سرویس بکاپ را بررسی کنید')

    try:
        usage = shutil.disk_usage(str(path.parent))
        free = usage.free / usage.total * 100
    except OSError:
        add('DISK', 'WARN', 'فضای دیسک قابل خواندن نبود')
    else:
        add('DISK', 'FAIL' if free < 5 else 'WARN' if free < 10 else 'OK',
            f'{free:.0f}٪ فضا آزاد است',
            'لاگ‌ها و بکاپ‌های قدیمی را پاک کنید یا فضای سرور را بیشتر کنید')
    return checks


def summarise(checks):
    """Return the worst status of the health lines: ``OK``, ``WARN`` or ``FAIL``."""
    for level in ('FAIL', 'WARN'):
        if any(check['status'] == level for check in checks):
            return level
    return 'OK'


def verdict_text(checks):
    """Return one plain Persian sentence about the overall state (SPEC-055)."""
    worst = summarise(checks)
    failing = [check for check in checks if check['status'] == 'FAIL']
    warning = [check for check in checks if check['status'] == 'WARN']
    if worst == 'OK':
        return 'همه‌چیز سالم است؛ کاری لازم نیست'
    if worst == 'FAIL':
        names = '، '.join(check['label'] for check in failing)
        return f'{len(failing)} مورد خراب است ({names}) و باید رسیدگی شود'
    names = '، '.join(check['label'] for check in warning)
    return f'{len(warning)} مورد نیاز به نگاه دارد ({names})؛ کار فوری نیست'


def render_health(checks):
    """Return the readable health block for ``--doctor`` and the report (SPEC-055).

    The block keeps the shape the operator already knows — one line per check and
    a verdict line at the end — but every word is Persian, and a line that is not
    ``OK`` carries the action to take.  So «خطا» is never shown without saying
    what it means and what to do about it.
    """
    width = max((len(check.get('label') or check['name']) for check in checks), default=8)
    lines = []
    for check in checks:
        label = check.get('label') or check['name']
        word = STATUS_WORDS.get(check['status'], check['status'])
        lines.append(f'{label:<{width}}  {word:<5} {check["detail"]}')
        if check.get('advice') and check['status'] != 'OK':
            lines.append(f'{"":<{width}}  ↳ {check["advice"]}')
    lines.append(f'{"نتیجه":<{width}}  {STATUS_WORDS[summarise(checks)]:<5} {verdict_text(checks)}')
    return '\n'.join(lines)
    return [_enrich(turn) for turn in _turns(rows)]
def _sample(turn, evidence=''):
    return {'at': turn['at'], 'chat': turn['chat_id'], 'input': turn['input'][:160],
            'answer': (turn['answer'] or '')[:160], 'evidence': evidence}


def _duplicates(turns):
    """The same non-empty answer sent again for a different question."""
    clusters, last = [], {}
    for turn in turns:
        text = (turn['answer'] or '').strip()
        previous = last.get(turn['chat_id'])
        if text and any(marker in text for marker in CANNED):
            last[turn['chat_id']] = turn          # a canned refusal is not a repeat
            continue
        if (text and previous and (previous['answer'] or '').strip() == text
                and previous['input'] != turn['input']):
            if clusters and clusters[-1]['last'] == previous['id']:
                clusters[-1]['turns'].append(turn)
                clusters[-1]['last'] = turn['id']
            else:
                clusters.append({'chat_id': turn['chat_id'], 'last': turn['id'],
                                 'turns': [previous, turn]})
        last[turn['chat_id']] = turn
    if not clusters:
        return []
    samples = [_sample(item, 'پاسخ یکسان با نوبت قبل')
               for cluster in clusters for item in cluster['turns'][:2]][:4]
    return [{'key': 'duplicate_answer',
             'title': 'پاسخ تکراری برای سؤال متفاوت',
             'priority': 'بالا',
             'count': sum(len(cluster['turns']) for cluster in clusters),
             'samples': samples,
             'impact': f'{len(clusters)} خوشه؛ کاربر فکر می‌کند ربات گیر کرده و '
                       'پاسخ سؤالش را نمی‌گیرد.',
             'plan': 'در `SansAgent.run` فقط پیام‌های همین نوبت پاسخ شمرده شوند و پاسخ '
                     'خالی به‌جای متن قبلی، شکست اعلام شود (SPEC-044). تست: دو نوبت با '
                     'پاسخ خالی و یک تاریخچهٔ قبلی.'}]


def _amount_combinations(trusted):
    """Return pairwise sums and absolute differences of trusted amounts (SPEC-068).

    The model may add or subtract two balances the tools returned (for example
    «جمع بدهی خودت و مجتبی روی هم …»).  Those results are grounded even though
    the combined figure appears in no single tool result.  Only self+self and
    self+other pairs of already-trusted numbers are accepted, so the answer
    cannot introduce a new base amount.
    """
    values = sorted(value for value in trusted if value)
    found = set()
    for index, left in enumerate(values):
        for right in values[index:]:
            found.add(left + right)
            found.add(abs(left - right))
    return found


def _unverified_numbers(turns):
    """A money amount in the answer that no tool result returned.

    Only amounts written with a currency word are compared, and a turn whose
    tool results were truncated in the log is skipped: there the comparison
    cannot be trusted.  Every hit is a candidate for a human look, not a verdict.
    """
    hits = []
    for turn in turns:
        if not turn['results'] or not turn['answer']:
            continue
        if len(turn['results']) >= TRUNCATED_RESULT:
            continue                      # the stored tool result is cut
        if '×' in turn['answer'] or '=' in turn['answer']:
            continue                      # the answer shows its own arithmetic
        # SPEC-058: the attached card is written by `Service.preview` from the
        # database, so its amounts are evidence — the model cannot author it.
        trusted_text = turn['results'] + ' ' + (turn.get('card') or '')
        trusted = _amounts(trusted_text) | _amounts(turn['input'])
        unknown = _amounts(turn['answer']) - trusted
        if unknown:
            # SPEC-068: a sum or difference of trusted amounts is arithmetic on
            # evidence, not an invented number.
            unknown -= _amount_combinations(trusted)
        if unknown:
            evidence = f"پاسخ: {sorted(unknown)} | ابزار: {sorted(_amounts(turn['results']))[:4]}"
            if turn.get('card'):
                evidence += f" | کارت: {sorted(_amounts(turn['card']))[:4]}"
            hits.append(_sample(turn, evidence))
    return [{'key': 'unverified_number',
             'title': 'مبلغی در پاسخ که در نتیجهٔ ابزار نبود (نیازمند بررسی)',
             'priority': 'بالا',
             'count': len(hits),
             'samples': hits[:4],
             'impact': 'ممکن است کاربر مبلغ غلط ببیند؛ خطرناک‌ترین نوع خطا در این ربات.',
             'plan': 'هر مورد را با `chat_messages` همان چت مقایسه کنید؛ اگر عدد ساختگی '
                     'بود، در پایان نوبت عددهای پاسخ با `TOOL_RESULT` و متن کارت سنجیده '
                     'شود و در صورت نبود، جملهٔ محتاطانه جایگزین شود. تست: پاسخ با مبلغی '
                     'که ابزار و کارت برنگردانده‌اند.'}]


def _prompt_facts(db_path):
    """Return the settings snapshot values the model always receives."""
    marks = ','.join('?' for _ in PROMPT_SETTING_KEYS)
    with _connect(db_path) as conn:
        rows = conn.execute(
            f'SELECT value FROM settings WHERE key IN ({marks})',
            PROMPT_SETTING_KEYS).fetchall()
    return ' '.join(str(row['value'] or '') for row in rows)


def _missing_read(turns, trusted=''):
    """A data question answered without a single database read."""
    hits = []
    for turn in turns:
        body = (turn['input'] or '').strip()
        if not body or body.startswith('/') or body.startswith('[') or len(body) > 200:
            continue
        if not any(word in body for word in DATA_WORDS):
            continue
        if turn['tools'] or turn['tool_calls'] or not turn['answer']:
            continue
        if any(marker in turn['answer'] for marker in FAILURE_MARKERS):
            continue
        # SPEC-066: the card number and payment note come with every prompt, so
        # an answer that only restates those figures is grounded, not a guess.
        numbers = _numbers(turn['answer'])
        if numbers and not (numbers - _numbers(trusted)):
            continue
        hits.append(_sample(turn, 'هیچ ابزاری اجرا نشد'))
    return [{'key': 'missing_read',
             'title': 'سؤال داده‌ای که بدون خواندن دیتابیس جواب گرفت',
             'priority': 'متوسط',
             'count': len(hits),
             'samples': hits[:3],
             'impact': 'پاسخ بر پایهٔ حدس است، نه دفترکل.',
             'plan': 'نوبتی که برای این کلیدواژه‌ها هیچ ابزاری اجرا نکرده به‌عنوان یافتهٔ '
                     '«بررسی دستی» ثبت شود و قاعدهٔ مربوط در پرامپت صریح‌تر شود. تست: '
                     'سؤال «بدهی من چقدره» با مدلی که ابزار صدا نمی‌زند.'}]


def _unanswered(turns, assistant=None):
    """A plain message that produced no reply at all.

    A deterministic answer (a welcome, a receipt notice, a card) is written to
    ``chat_messages`` by ``Bot.message`` but has no ``AGENT_REPLY`` row, so a
    turn is only reported when no assistant message exists in that chat around
    the same moment.
    """
    assistant = assistant or {}
    hits = []
    for turn in turns:
        body = (turn['input'] or '').strip()
        if not body or body.startswith('/') or body.startswith('[') or turn['answer']:
            continue
        if body in ('سلام', 'درود', 'سلام!', 'خسته نباشید'):
            continue          # the first-contact welcome answers these
        moment = _epoch(turn['at'])
        if moment and any(abs(item - moment) <= 120
                          for item in assistant.get(turn['chat_id'], ())):
            continue
        hits.append(_sample(turn, 'بدون AGENT_REPLY'))
    return [{'key': 'unanswered',
             'title': 'پیام بدون پاسخ',
             'priority': 'متوسط',
             'count': len(hits),
             'samples': hits[:4],
             'impact': 'کاربر فقط «دریافت شد» می‌بیند و منتظر می‌ماند.',
             'plan': 'در `Bot.process` هر استثنای غیرمنتظره یک رویداد ثبت کند و پاسخ خطا '
                     'در outbox گذاشته شود. تست: استثنا در وسط نوبت.'}]


def _tool_errors(turns):
    hits = []
    for turn in turns:
        for row in turn['events']:
            if row['event'] == 'TOOL_RESULT' and 'خطا در اجرای ابزار' in (row['summary'] or ''):
                hits.append(_sample(turn, (row['summary'] or '')[:120]))
                break
    return [{'key': 'tool_error',
             'title': 'خطای اجرای ابزار',
             'priority': 'بالا',
             'count': len(hits),
             'samples': hits[:3],
             'impact': 'عملیات نیمه‌کاره یا پاسخ نادرست دربارهٔ تغییر انجام‌شده.',
             'plan': 'پیام خطای ابزار در `run_tools_sequentially` کوتاه و صریح بماند و '
                     'آرگومان‌ها در گزارش ثبت شوند تا ورودی نامعتبر اصلاح شود.'}]


def _slow(turns, limit=60):
    hits = [_sample(turn, f"{turn['duration'] // 1000}s") for turn in turns
            if turn['duration'] > limit * 1000]
    return [{'key': 'slow_turn',
             'title': f'نوبت کندتر از {limit} ثانیه',
             'priority': 'متوسط',
             'count': len(hits),
             'samples': hits[:3],
             'impact': 'پولر تک‌رشته‌ای معطل می‌شود و بقیهٔ کاربران پاسخ نمی‌گیرند.',
             'plan': 'سقف زمانی برای کل نوبت یا کوتاه‌کردن زنجیرهٔ مدل‌ها؛ تست: مدلی که '
                     'تایم‌اوت می‌دهد.'}]


def _degraded(turns):
    hits = [_sample(turn, turn['answer'][:80]) for turn in turns
            if any(marker in (turn['answer'] or '') for marker in FAILURE_MARKERS)]
    return [{'key': 'degraded',
             'title': 'پاسخ جایگزین/تأییدیِ بدون نتیجهٔ واقعی',
             'priority': 'پایین',
             'count': len(hits),
             'samples': hits[:3],
             'impact': 'کاربر می‌فهمد کاری انجام نشد، ولی علت را نمی‌داند.',
             'plan': 'همین نوبت‌ها با رویدادهای `LLM_*` کنار هم خوانده شوند تا علت اصلی '
                     '(مدل، تایم‌اوت، ورودی نامعتبر) در گزارش روشن باشد.'}]


def _llm_failures(db_path, days):
    cutoff = f'-{int(days)} days'
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT event, summary FROM agent_logs WHERE created_at >= datetime('now', ?) "
            "AND event IN ('LLM_EMPTY','LLM_RETRY','LLM_FALLBACK') ORDER BY id DESC",
            (cutoff,)).fetchall()
    if not rows:
        return []
    return [{'key': 'llm_failure',
             'title': 'شکست مدل / رفتن به مدل جایگزین',
             'priority': 'متوسط',
             'count': len(rows),
             'samples': [{'at': '', 'chat': 0, 'input': '', 'answer': '',
                          'evidence': (row['summary'] or '')[:120]} for row in rows[:3]],
             'impact': 'هر مورد یک درخواست اضافه و چند ثانیه تأخیر برای کاربر است.',
             'plan': 'اگر تکرار زیاد شد، مدل اصلی در `.env` عوض شود و همان مدلِ پرخطا از '
                     'زنجیره حذف شود؛ زنجیره در SPEC-006/047 کنترل می‌شود.'}]


def _feedback(db_path, days):
    cutoff = f'-{int(days)} days'
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT created_at, details, summary FROM agent_logs WHERE event='FEEDBACK' "
            "AND created_at >= datetime('now', ?) ORDER BY id DESC", (cutoff,)).fetchall()
    samples = []
    for row in rows[:5]:
        try:
            details = json.loads(row['details'] or '{}')
        except ValueError:
            details = {}
        samples.append({'at': row['created_at'], 'chat': 0, 'input': (row['summary'] or '')[:160],
                        'answer': str(details.get('answer') or '')[:160],
                        'evidence': 'شکایت ادمین' if details.get('admin') else 'شکایت کاربر'})
    if not rows:
        return []
    return [{'key': 'feedback',
             'title': 'شکایت روی پاسخ ربات (ریپلای ادمین/کاربر)',
             'priority': 'بالا',
             'count': len(rows),
             'samples': samples,
             'impact': 'یک پاسخ از نظر کاربر غلط بوده و همان‌جا ثبت شده است.',
             'plan': 'هر مورد جدا بررسی شود؛ اگر تکرار داشت، یک تست از همان نوبت نوشته شود '
                     'تا دیگر برنگردد.'}]


def _epoch(stamp):
    """Return a unix timestamp for an SQLite ``CURRENT_TIMESTAMP`` value."""
    try:
        return datetime.fromisoformat(str(stamp)).replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _assistant_times(db_path, days):
    """Return ``{chat_id: [unix stamp, ...]}`` for the bot's own answers."""
    cutoff = f'-{int(days)} days'
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT chat_id, created_at FROM chat_messages WHERE role='assistant' "
            "AND created_at >= datetime('now', ?)", (cutoff,)).fetchall()
    stamps = {}
    for row in rows:
        moment = _epoch(row['created_at'])
        if moment:
            stamps.setdefault(row['chat_id'], []).append(moment)
    return stamps


def detect(db_path, days=7, turns=None):
    """Return every finding of the last ``days`` days, worst priority first."""
    if turns is None:
        turns = _turn_at(db_path, days)
    findings = []
    for detector in (_duplicates(turns), _unverified_numbers(turns),
                     _missing_read(turns, _prompt_facts(db_path)),
                     _unanswered(turns, _assistant_times(db_path, days)),
                     _tool_errors(turns), _slow(turns), _degraded(turns),
                     _llm_failures(db_path, days), _feedback(db_path, days)):
        findings.extend(detector)
    order = {'بالا': 0, 'متوسط': 1, 'پایین': 2}
    findings.sort(key=lambda item: (order.get(item['priority'], 3), -item['count']))
    return [finding for finding in findings if finding['count']]
def digest_text(checks, findings, days=1):
    """Return the short message for the admin group: numbers only, no user text.

    SPEC-055: the digest used to say «وضعیت کلی: FAIL» and then a wall of English
    tokens such as «outbox 1 rows | oldest overdue 1793873755s».  It now leads with
    a sentence a human can act on, lists only the lines that are not سالم, and
    still carries no user text.
    """
    worst = summarise(checks)
    total = sum(item['count'] for item in findings)
    lines = [f'📊 گزارش {days} روز گذشتهٔ ربات', f'وضعیت کلی: {STATUS_WORDS[worst]} — {verdict_text(checks)}']
    for check in checks:
        if check['status'] == 'OK':
            continue
        line = f"• {check['label']}: {check['detail']}"
        if check.get('advice'):
            line += f"\n   ↳ {check['advice']}"
        lines.append(line)
    if worst == 'OK':
        lines.append('همهٔ بخش‌ها سالم‌اند.')
    top = '، '.join(f"{item['title']} ({item['count']})" for item in findings[:4])
    lines.append(f'کارهای امروز: {total} مورد' + (f' — {top}' if top else ' — چیزی پیدا نشد ✅'))
    lines.append(HEALTH_LEGEND)
    lines.append('شرح کامل با شاهدها روی سرور در data/reports/ است.')
    return '\n'.join(lines)


def report_text(checks, findings, days=1, now=None):
    """Return the Markdown report: health, findings with evidence, and plans."""
    moment = (now or datetime.now(TEHRAN)).strftime('%Y-%m-%d %H:%M')
    total = sum(item['count'] for item in findings)
    lines = [f'# گزارش رصد ربات — {days} روز منتهی به {moment}', '',
             '## وضعیت به زبان ساده', '',
             f'- **{STATUS_WORDS[summarise(checks)]}** — {verdict_text(checks)}.',
             f'- {HEALTH_LEGEND}']
    for check in checks:
        if check['status'] == 'OK':
            continue
        lines.append(f"- **{check['label']}** ({STATUS_WORDS[check['status']]}): "
                     f"{check['detail']}"
                     + (f" — چه کار کنم: {check['advice']}" if check.get('advice') else ''))
    lines += ['', '## وضعیت سلامت (جدول کامل)', '```', render_health(checks), '```', '',
              f'## یافته‌ها — {total} مورد در {len(findings)} الگو', '']
    if not findings:
        lines += ['موردی پیدا نشد. ✅', '']
    for index, finding in enumerate(findings, 1):
        lines += [f"### {index}) {finding['title']} — {finding['count']} مورد — اولویت {finding['priority']}",
                  '', f"**اثر:** {finding['impact']}", '', '**شاهد:**']
        for sample in finding['samples']:
            bits = [f"{sample['at']} | چت {sample['chat']}" if sample['chat'] else sample['at']]
            if sample['input']:
                bits.append(f"ورودی: «{sample['input']}»")
            if sample['answer']:
                bits.append(f"پاسخ: «{sample['answer']}»")
            if sample['evidence']:
                bits.append(f"شاهد: {sample['evidence']}")
            lines.append('- ' + ' | '.join(bit for bit in bits if bit))
        lines += ['', f"**پلن مینیمال:** {finding['plan']}", '']
    lines += ['## نحوهٔ استفاده', '',
              '1. یک مورد از بالا را بردارید.',
              '2. از همان شاهد یک تست رگرسیون بنویسید.',
              '3. کوچک‌ترین اصلاح را انجام دهید و تست‌ها را اجرا کنید.',
              '4. در گزارش بعدی، همان الگو دیگر نباید تکرار شود.',
              '', '> این فایل شامل متن پیام کاربران است؛ زیر `data/` می‌ماند و کامیت نمی‌شود.',
              '']
    return '\n'.join(lines)


def write_report(directory, text, now=None):
    """Write one dated report and prune files older than the retention window."""
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(TEHRAN)).strftime('%Y-%m-%d')
    path = folder / f'review-{stamp}.md'
    path.write_text(text, encoding='utf-8')
    cutoff = time.time() - REPORT_RETENTION_DAYS * 86400
    for old in folder.glob('review-*.md'):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    return path


def build(db_path, days=1, now=None):
    """Write the report for ``days`` and return ``(path, digest, worst_status)``."""
    checks = health(db_path)
    findings = detect(db_path, days)
    moment = now or datetime.now(TEHRAN)
    text = report_text(checks, findings, days, moment)
    path = write_report(Path(db_path).parent / 'reports', text, moment)
    return path, digest_text(checks, findings, days), summarise(checks)