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


# Bound status requests across incidents, concurrent handlers and restarts.
STATUS_INTERVAL = 3600
RECHECK_LIMITED = 12 * 3600
RESPONSE_TIMEOUT = 90


def restrict(store, account_id, now):
    data = state(store, account_id)
    if 'restricted_at' in data:
        return
    data['restricted_at'] = now
    store.set(_key(account_id), data)


def status_due(data, now):
    if 'restricted_at' not in data or now < data.get('until', 0):
        return False
    if data.get('status') in {'conflict', 'unknown', 'checking'}:
        return False
    if data.get('status') == 'limited' and now < data['status_at'] + RECHECK_LIMITED:
        return False
    return 'asked_at' not in data or now >= data['asked_at'] + STATUS_INTERVAL


def begin_check(store, account_id, now):
    data = state(store, account_id)
    if not status_due(data, now):
        return None
    data.update(asked_at=now, status='checking', status_at=now)
    store.set(_key(account_id), data)
    return data


def check_failed(store, account_id, attempt, now):
    data = state(store, account_id)
    if data.get('status') != 'checking' or data.get('asked_at') != attempt:
        return False
    data.update(status='unknown', status_at=now)
    store.set(_key(account_id), data)
    return True


def clock_label(stamp):
    return datetime.fromtimestamp(stamp, ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M:%S МСК')


def direct_enabled(store):
    return bool(store.get(f"private_price:{store.get('telegram_account_id')}", False))


def disable_direct(store, account_id):
    data = state(store, account_id)
    data['direct_denied'] = True
    store.set(_key(account_id), data)


def blocked(store, now, message_time=None, *, direct=False):
    data = state(store)
    if direct:
        # A buyer-initiated price request in its own dialog only. A refusal
        # on this route closes it too. Never reinterpret a group post as a DM.
        if not direct_enabled(store) or data.get('direct_denied'):
            return 'restricted'
    elif 'restricted_at' in data:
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
        failed = clock_label(data['restricted_at'])
        reason = f'Telegram отклонил отправку в {failed} (PeerFlood). '
        status = data.get('status')
        if status == 'conflict':
            return (f"@SpamBot не видит общего ограничения ({clock_label(data['status_at'])}). "
                    + reason + 'Новые обращения из групп остаются на паузе. Прайс и отложки работают.')
        if status == 'limited':
            due = max(data['status_at'] + RECHECK_LIMITED, data.get('until', 0))
            return (f'@SpamBot подтвердил ограничение. Следующая проверка с {clock_label(due)}. '
                    'После снятия ограничения бот возобновит обработку новых запросов.')
        if status == 'checking':
            return reason + 'Жду ответ от @SpamBot. Повторно нажимать «Включить» не нужно.'
        if status == 'unknown':
            return reason + 'Нет однозначного подтверждения от @SpamBot. Проверь диалог на аккаунте ответов.'
        due = max(data.get('until', 0), data.get('asked_at', 0) + STATUS_INTERVAL)
        when = f' с {clock_label(due)}' if due > now else ''
        return (reason + f'Бот сам запросит статус у @SpamBot{when}. '
                'После снятия ограничения старые запросы повторно не отправляются.')
    if now < data.get('until', 0):
        stamp = datetime.fromtimestamp(data['until'], ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M:%S МСК')
        reason = 'Временный сбой связи' if data['kind'] == 'network_wait' else 'Лимит Telegram'
        return f'{reason}. Отправка новых ответов возобновится автоматически с {stamp}.'
    return 'включены'


def clear_restriction(store, account_id, now):
    data = state(store, account_id)
    if 'restricted_at' in data:
        for field in ('restricted_at', 'status', 'status_at', 'limited_at', 'direct_denied'):
            data.pop(field, None)
        data['cleared_at'] = math.ceil(now)
        store.set(_key(account_id), data)


# Exact positive replies only. A changed translation, an appeal acknowledgement
# or a message mentioning a date is not evidence that a restriction has ended.
_CLEAR = {
    'good news, no limits are currently applied to your account.',
    "good news, no limits are currently applied to your account. you're free as a bird!",
    'ваш аккаунт свободен от каких-либо ограничений.',
    'ваш аккаунт свободен от каких-либо ограничений!',
    'ваш аккаунт свободен от каких-либо ограничений',
    'ваш аккаунт свободен от каких-либо ограничений. вы свободны как птица!',
    'добрые новости, ваш аккаунт свободен от каких-либо ограничений. вы свободны, как птица!',
    'хорошие новости, ваш аккаунт свободен от каких-либо ограничений. вы свободны, как птица!',
    'хорошие новости! на ваш аккаунт сейчас не наложено никаких ограничений.',
    'хорошие новости! на ваш аккаунт сейчас не наложено никаких ограничений. вы свободны как птица!',
    'хорошие новости, на ваш аккаунт сейчас не наложено никаких ограничений!',
    'хорошие новости, на ваш аккаунт сейчас не наложено никаких ограничений! вы свободны как птица!',
}


def official_status_bot(sender):
    return bool(sender.bot and sender.verified and (sender.username or '').lower() == 'spambot')


_LIMITED = (
    'your account is now limited', 'your account is currently limited',
    'your account will remain limited', 'your account has been limited',
    'ваш аккаунт ограничен', 'на ваш аккаунт наложены ограничения',
    'ограничения будут автоматически сняты', 'модераторы подтвердили',
)


def observe_status(store, event, sender, now):
    """Distinguish a general account report from an actual delivery result."""
    account_id = store.get('telegram_account_id')
    if not account_id or not store.get('active', False):
        return None
    data = state(store, account_id)
    since = data.get('restricted_at')
    if since is None or not event.is_private or event.out or not official_status_bot(sender):
        return None
    if (sender.id != event.sender_id or sender.id != event.chat_id
            or event.message.fwd_from or event.message.via_bot_id or event.message.edit_date):
        return None
    stamp = event.date.timestamp()
    if (stamp <= since or not -5 <= now - stamp <= 120
            or event.id <= data.get('status_message_id', 0)
            or stamp < int(data.get('status_at', since))):
        return None
    text = ' '.join((event.raw_text or '').casefold().replace('’', "'").split())
    previous = data.get('status')
    if text in _CLEAR:
        last_clear = data.get('cleared_at')
        # A second PEER_FLOOD shortly after an all-clear is stronger evidence
        # than another identical generic response. Do not start a send loop.
        conflict = (last_clear is not None and 0 <= since - last_clear <= STATUS_INTERVAL)
        if conflict and 'limited_at' not in data:
            result = 'conflict'
        else:
            clear_restriction(store, account_id, now)
            return 'clear'
    elif any(term in text for term in _LIMITED):
        result = 'limited'
        data['limited_at'] = now
    else:
        # A greeting, a menu or an appeal acknowledgement isn't a status.
        return None
    data.update(status=result, status_at=now, status_message_id=event.id)
    store.set(_key(account_id), data)
    return result if result != previous else None


def recover_legacy_pause(store, account_id, request, now):
    """One-use operator request for the old, undifferentiated active=False flag.

    Never override a current guard, a newer action, or a pause on a subsequent
    restart. The request expires even if it is left in the host environment.
    """
    mode, _, issued = request.partition(':')
    if mode not in {'wait', 'status'} or not issued.isascii() or not issued.isdigit() or len(issued) > 12:
        return ''
    stamp = int(issued)
    if not 0 <= now - stamp <= 600 or stamp <= store.get('legacy_recovery_consumed', 0):
        return ''
    store.set('legacy_recovery_consumed', stamp)
    if (not account_id or account_id != store.get('telegram_account_id') or not store.chats()
            or store.get('active', False) or state(store) or store.get('owner_pause_at', 0) >= stamp
            or store.get('monitor_enabled_at', 0) >= stamp):
        return 'skipped'
    latest = store.recent()
    if latest:
        last = latest[0]
        if last['created'] >= stamp:
            return 'skipped'
        detail = last['detail'].split(';')[-1]
        # An older build kept the wait length but no precise failure time.
        # If still recent, wait the full interval again rather than cutting it short.
        seconds = detail.removeprefix('flood_wait_').removesuffix('s')
        if (detail == f'flood_wait_{seconds}s' and seconds.isdigit() and len(seconds) <= 9
                and now - last['created'] < int(seconds) + 60):
            defer(store, account_id, now, int(seconds), 'telegram_wait')
    restrict(store, account_id, now)
    store.set('monitor_enabled_at', math.ceil(now))
    store.set('active', True)
    return blocked(store, now) or 'enabled'
