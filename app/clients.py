import json
import base64
import logging
import urllib.error
import urllib.request

from .content import SYSTEM_PROMPT
from .domain import Intent

LOG = logging.getLogger('sans.ai')


class APIError(RuntimeError):
    def __init__(self, message, retry_after=5, code=None):
        super().__init__(message)
        self.retry_after = retry_after
        # HTTP/provider status when known; ``None`` means "unknown, keep retrying".
        self.code = code if isinstance(code, int) and not isinstance(code, bool) else None


def post_json(url, payload, headers=None, timeout=45):
    req = urllib.request.Request(url, json.dumps(payload).encode(),
                                 {'Content-Type': 'application/json', **(headers or {})}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        retry = 5
        try:
            body = json.loads(exc.read(8192))
            retry = min(3600, max(1, int(body.get('parameters', {}).get('retry_after', 5))))
        except (ValueError, TypeError, AttributeError):
            pass
        # Never log URLs, headers, receipt text or provider bodies: they can contain secrets.
        raise APIError(f'HTTP {exc.code}', retry, code=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise APIError('Network error or invalid JSON response') from None


class BaleClient:
    def __init__(self, token):
        self.base = f'https://tapi.bale.ai/bot{token}'

    def call(self, method, payload):
        result = post_json(f'{self.base}/{method}', payload)
        if not isinstance(result, dict) or not result.get('ok'):
            code = result.get('error_code', 'unknown') if isinstance(result, dict) else 'unknown'
            raise APIError(f'Bale API error {code}', code=code)
        return result.get('result')


# SPEC-062: the amount printed on a receipt photo.  Only the primary model is
# asked (a fallback may not accept images at all), and every failure returns
# ``None`` so the caller can build the card from the debt instead.
VISION_PROMPT = ('این تصویر یک رسید پرداخت است. فقط مبلغی که در رسید نوشته شده را در یک خط '
                 'به شکل «<عدد> ریال» یا «<عدد> تومان» بنویس. اگر مبلغ خوانا نیست فقط NONE بنویس.')
VISION_MAX_BYTES = 8 * 1024 * 1024


class ReceiptReader:
    """Return the model's one-line reading of a receipt photo, or ``None``."""

    def __init__(self, config):
        self.base = f'https://tapi.bale.ai/bot{config.token}'
        # Bale downloads a file from /file/bot<token>/<path>, not from the API
        # base the methods live under.
        self.file_base = f'https://tapi.bale.ai/file/bot{config.token}'
        self.url = config.ai_url + '/chat/completions'
        self.key = config.ai_key
        self.model = getattr(config, 'vision_model', '') or config.ai_model

    def read(self, media):
        try:
            file_id = media.get('file_id') if isinstance(media, dict) else None
            if not isinstance(file_id, str) or not file_id:
                return None
            info = post_json(f'{self.base}/getFile', {'file_id': file_id})
            path = (info.get('result') or {}).get('file_path')
            if not isinstance(path, str) or not path:
                return None
            with urllib.request.urlopen(f'{self.file_base}/{path}', timeout=60) as response:
                data = response.read(VISION_MAX_BYTES)
            if not data:
                return None
            image = base64.b64encode(data).decode()
            result = post_json(self.url, {
                # The configured model spends part of the budget on its own
                # reasoning before it answers, so 60 tokens returned an empty
                # string with ``finish_reason='length'``; 400 is the smallest
                # budget observed to finish this one-line answer.
                'model': self.model, 'temperature': 0, 'max_tokens': 400,
                'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': VISION_PROMPT},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + image}}]}]},
                {'Authorization': 'Bearer ' + self.key}, timeout=90)
            choice = result['choices'][0]
            if choice.get('finish_reason') == 'length':
                return None
            content = choice['message'].get('content')
            return content if isinstance(content, str) else None
        except (APIError, KeyError, IndexError, TypeError, AttributeError, OSError, ValueError):
            # Never log the image, the answer or the token.
            return None


# Kept as a module-level alias for callers that imported the old name.
PROMPT = SYSTEM_PROMPT

# SPEC-018: how many stored turns the legacy JSON route replays.
HISTORY_TAIL = 8


class AIClient:
    use_langgraph = True

    def __init__(self, config):
        self.url = config.ai_url + '/chat/completions'
        self.key = config.ai_key
        self.model = config.ai_model
        self.fallback_models = tuple(getattr(config, 'ai_fallback_models', ()) or ())

    @property
    def models(self):
        """Primary model first, then configured fallbacks, without duplicates."""
        ordered = (self.model,) + tuple(self.fallback_models)
        return tuple(dict.fromkeys(model for model in ordered if model))

    def parse(self, message, history, context):
        # The model only needs a short tail for linguistic continuity.  The
        # structured context is the source of truth for identity and entities.
        # SPEC-018: a deeper tail than the original four turns, still capped so a
        # long chat cannot inflate the prompt.
        compact_history = [
            {'role': item.get('role'), 'content': str(item.get('content', ''))[:1000]}
            for item in (history or [])[-HISTORY_TAIL:]
            if isinstance(item, dict) and item.get('role') in ('user', 'assistant')
        ]
        messages = [
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': json.dumps({'context': context, 'history': compact_history,
                                                  'message': message}, ensure_ascii=False)},
        ]
        models = self.models
        last_error = None
        for index, model in enumerate(models):
            try:
                result = post_json(self.url, {
                    'model': model,
                    'messages': messages,
                    'temperature': 0,
                    'max_tokens': 2000,
                }, {'Authorization': 'Bearer ' + self.key})
                return self._intent(result)
            except APIError as exc:
                last_error = exc
                if index + 1 < len(models):
                    LOG.warning('AI model %s failed (%s); trying fallback %s',
                                model, exc, models[index + 1])
        raise last_error

    @staticmethod
    def _intent(result):
        try:
            content = result['choices'][0]['message']['content'].strip()
            if content.startswith('```') and content.endswith('```'):
                content = content.split('\n', 1)[1].rsplit('```', 1)[0]
            obj = json.loads(content)
            return Intent.from_dict(obj).to_dict()
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise APIError('AI returned an invalid command') from None