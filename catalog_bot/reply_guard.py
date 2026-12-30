"""Outbound quote restrictions. Only /run and /pause control the owner's switch."""
from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo


def _key(account_id):
    return f'reply_guard:{account_id or 0}'


def state(store, account_id=None):
    if account_id is None:
        account_id = store.get('telegram_account_id', 0)
    return store.get(_key(account_id), {})


def defer(store, account_id, now, seconds, kind):
    """Persist the deadline before releasing the send lock, including across restarts."""
    data = state(store, account_id)
    until = math.ceil(now + max(1, seconds))
    if until > data.get('until', 0):
        data.update(until=until, kind=kind)
        store.set(_key(account_id), data)


def restrict(store, account_id, now):
    data = state(store, account_id)
    data['restricted_at'] = now
    store.set(_key(account_id), data)


def blocked(store, now, message_time=None):
    data = state(store)
    if 'restricted_at' in data:
        return 'restricted'
    until = data.get('until', 0)
    if now < until or (message_time is not None and message_time < until):
        return data.get('kind', 'telegram_wait')
    if message_time is not None and message_time < data.get('cleared_at', 0):
        return 'before_enable'
    return ''


def describe(store, now):
    data = state(store)
    if 'restricted_at' in data:
        return ('Telegram ограничил отправку. Открой @SpamBot с аккаунта ответов и проверь статус. '
                'После снятия ограничения свежий ответ об отсутствии ограничений снимет блокировку отправки. '
                'Если текст не распознан, после проверки используй /run checked.')
    if now < data.get('until', 0):
        stamp = datetime.fromtimestamp(data['until'], ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M:%S МСК')
        reason = 'Временный сбой связи' if data['kind'] == 'network_wait' else 'Лимит Telegram'
        return f'{reason}. Отправка новых ответов возобновится автоматически с {stamp}.'
    return 'включены'


def clear_restriction(store, account_id, now):
    data = state(store, account_id)
    if 'restricted_at' in data:
        data.pop('restricted_at')
        data['cleared_at'] = math.ceil(now)
        store.set(_key(account_id), data)


# Exact positive replies only. A changed translation, an appeal acknowledgement
# or a message mentioning a date is not evidence that a restriction has ended.
_CLEAR = {
    'good news, no limits are currently applied to your account.',
    "good news, no limits are currently applied to your account. you're free as a bird!",
    'ваш аккаунт свободен от каких-либо ограничений.',
    'хорошие новости, на ваш аккаунт сейчас не наложено никаких ограничений!',
    'хорошие новости, на ваш аккаунт сейчас не наложено никаких ограничений! вы свободны как птица!',
}


def observe_clearance(store, event, sender, now):
    """Only observe a new direct reply from the verified bot. Never send or click."""
    account_id = store.get('telegram_account_id')
    if not account_id or not store.get('active', False):
        return False
    since = state(store, account_id).get('restricted_at')
    if since is None or not event.is_private or event.out or not sender.bot or not sender.verified:
        return False
    if (sender.id != event.sender_id or sender.id != event.chat_id
            or (sender.username or '').lower() != 'spambot'
            or event.message.fwd_from or event.message.via_bot_id or event.message.edit_date):
        return False
    stamp = event.date.timestamp()
    if stamp <= since or not -5 <= now - stamp <= 120:
        return False
    text = ' '.join((event.raw_text or '').casefold().replace('’', "'").split())
    if text not in _CLEAR:
        return False
    clear_restriction(store, account_id, now)
    return True
