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


# Telegram gives no deadline with PEER_FLOOD. Wait before consulting the
# verified account report. A timer alone must never re-enable sending.
STATUS_INTERVAL = 60
RESPONSE_TIMEOUT = 90


def _delay(exponent):
    return min(3600, STATUS_INTERVAL * 2 ** min(6, max(0, exponent)))


def restrict(store, account_id, now):
    data = state(store, account_id)
    if 'restricted_at' in data:
        return
    # Back off if several fresh requests in a row are refused immediately
    # after clearance. A confirmed delivery ends such a sequence.
    rapid = 0
    if 'cleared_at' in data and 0 <= now - data['cleared_at'] <= STATUS_INTERVAL:
        rapid = min(7, data.get('rapid', 0) + 1)
    data.update(restricted_at=now, rapid=rapid)
    store.set(_key(account_id), data)


def delivery_confirmed(store, account_id):
    data = state(store, account_id)
    if data.get('rapid') and 'restricted_at' not in data:
        data.pop('rapid')
        store.set(_key(account_id), data)


def earliest_clear(data):
    return data['restricted_at'] + _delay(data.get('rapid', 0) - 1)


def status_deadline(data):
    # Older databases can contain a stuck 'conflict' or 'unknown'. They
    # also need a fresh report, without a restart resetting the timer.
    return max(earliest_clear(data), data.get('until', 0),
               data.get('asked_at', 0) + STATUS_INTERVAL, data.get('retry_at', 0))


def status_due(data, now):
    return ('restricted_at' in data and data.get('status') != 'checking'
            and now >= status_deadline(data))


def begin_check(store, account_id, now):
    data = state(store, account_id)
    if not status_due(data, now):
        return None
    data['previous_status'] = data.get('status')
    data.update(asked_at=now, status='checking', status_at=now)
    store.set(_key(account_id), data)
    return data


def _pending(store, account_id, data, result, now):
    previous = data.pop('previous_status', data.get('status'))
    if result != previous or data.get('status') == 'checking':
        count = data.get('rechecks', 0) if result == previous else 0
        data.update(retry_at=now + _delay(count), rechecks=min(6, count + 1))
    data.update(status=result, status_at=now)
    store.set(_key(account_id), data)
    return result != previous


def check_failed(store, account_id, attempt, now):
    data = state(store, account_id)
    if data.get('status') != 'checking' or data.get('asked_at') != attempt:
        return False
    return _pending(store, account_id, data, 'unknown', now)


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
        if status == 'checking':
            return reason + 'Жду ответ от @SpamBot. Повторно нажимать «Включить» не нужно.'
        due = status_deadline(data)
        when = f' с {clock_label(math.ceil(due))}' if due > now else ' сейчас'
        if status == 'limited':
            return (f'@SpamBot подтвердил ограничение. Проверю снова{when}. '
                    'После снятия ограничения ответы возобновятся автоматически.')
        if status == 'unknown':
            return reason + f'Нет подтверждения от @SpamBot. Проверю снова{when}.'
        return (reason + f'Проверю статус у @SpamBot{when}. '
                'После снятия ограничения отвечу на новые запросы.')
    if now < data.get('until', 0):
        stamp = datetime.fromtimestamp(data['until'], ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M:%S МСК')
        reason = 'Временный сбой связи' if data['kind'] == 'network_wait' else 'Лимит Telegram'
        return f'{reason}. Отправка новых ответов возобновится автоматически с {stamp}.'
    return 'включены'


def clear_restriction(store, account_id, now, *, message_id=None):
    data = state(store, account_id)
    if 'restricted_at' in data:
        for field in ('restricted_at', 'status', 'status_at', 'limited_at', 'direct_denied',
                      'retry_at', 'rechecks', 'previous_status'):
            data.pop(field, None)
        if message_id is not None:
            data['status_message_id'] = message_id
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
    if text in _CLEAR:
        # A report within the cooldown may predate the restriction. Always
        # wait for a fresh report after the deadline, including on recurrence.
        if now < earliest_clear(data) or stamp < int(earliest_clear(data)):
            return None
        clear_restriction(store, account_id, now, message_id=event.id)
        return 'clear'
    if any(term in text for term in _LIMITED):
        data['status_message_id'] = event.id
        if _pending(store, account_id, data, 'limited', now):
            return 'limited'
    # A greeting, a menu or an appeal acknowledgement isn't a status.
    return None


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
