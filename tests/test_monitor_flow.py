"""Exercise real Telethon event dispatch and owner controls without a network."""
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from telethon import TelegramClient, errors, events, types
from telethon.sessions import MemorySession

from catalog_bot.app import Application, Config, respect_polling_limit
from catalog_bot import reply_guard
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import GetUpdates, SendMessage
from catalog_bot.catalog import Product, build_reply, parse_catalog
from catalog_bot.storage import Store
from tests import test_app as helpers


class DispatchClient(TelegramClient):
    def __init__(self):
        super().__init__(MemorySession(), 123, 'test', catch_up=False)
        self._mb_entity_cache.set_self_user(77, False, 700)
        self.send_message = AsyncMock()
        self.set_receive_updates = AsyncMock()
        self.get_messages = AsyncMock(return_value=[])
        self.get_entity = AsyncMock(side_effect=OSError('offline sender lookup'))
        self.get_input_entity = AsyncMock(side_effect=self.private_recipient)

    @staticmethod
    async def private_recipient(peer):
        if not isinstance(peer, types.PeerUser) or peer.user_id <= 0:
            raise ValueError('Expected an individual user')
        return types.InputPeerUser(peer.user_id, 800)

    def is_connected(self):
        return True


class MonitorFlowTests(unittest.IsolatedAsyncioTestCase):
    feed = helpers.ControllerTests.feed
    texts = helpers.ControllerTests.texts

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'catalog.sqlite3')
        self.transport = helpers.LocalSession()
        self.bot = Bot('123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', session=self.transport)
        self.client = DispatchClient()
        self.app = Application(Config(123, 'test', '', 55, Path(self.temp.name)), self.store, self.client, self.bot)
        self.app.auth.ready = True
        self.app.account_available.set()
        self.store.set('telegram_account_id', 77)
        self.store.replace_products(parse_catalog('Galaxy S25 12/256 Navy SM-S931B|49000|1\nGalaxy S25 Ultra 12/256 Black|66500|1'))
        self.store.toggle_chat(-123, 'Тест')
        self.store.set('active', True)
        self.client.add_event_handler(self.app.monitor, events.NewMessage())
        self.update_id = 1000

    async def asyncTearDown(self):
        task = self.app.group_directory.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await self.bot.session.close()
        self.store.close()
        self.temp.cleanup()

    def update(self, text='s25 navy', *, number=28, outgoing=False, channel=False, sender=True, age=0, from_peer=None):
        peer = types.PeerChannel(123) if channel else types.PeerChat(123)
        author = from_peer or types.PeerUser(77 if outgoing else 88)
        message = types.Message(id=number, peer_id=peer, from_id=author,
                                date=datetime.fromtimestamp(int(time.time()) - age, timezone.utc),
                                message=text, out=outgoing)
        cls = types.UpdateNewChannelMessage if channel else types.UpdateNewMessage
        update = cls(message=message, pts=20, pts_count=1)
        update._entities = ({author.user_id: types.User(id=author.user_id, first_name='Buyer', access_hash=800, bot=False)}
                            if sender and isinstance(author, types.PeerUser) else {})
        return update

    async def test_basic_group_incoming_navy_sends_private_quote_to_author(self):
        await self.client._dispatch_update(self.update())
        self.client.send_message.assert_awaited_once()
        args = self.client.send_message.await_args
        self.assertEqual(args.args[0], types.InputPeerUser(88, 800))
        self.client.get_input_entity.assert_awaited_once_with(types.PeerUser(88))
        self.assertNotIn('reply_to', args.kwargs)
        self.assertIn('Galaxy S25 12/256 Navy', args.args[1])
        self.assertIn('49 000 ₽', args.args[1])
        self.assertNotIn('Ultra', args.args[1])
        self.assertEqual(self.store.message_check(-123, 28)['result'], 'sent')

    async def test_megagroup_also_sends_to_user_and_keeps_source_in_history(self):
        self.store.toggle_chat(-1000000000123, 'Мегагруппа')
        await self.client._dispatch_update(self.update(channel=True))
        self.assertEqual(self.client.send_message.await_args.args[0], types.InputPeerUser(88, 800))
        self.assertNotIn('reply_to', self.client.send_message.await_args.kwargs)
        self.assertEqual(self.store.message_check(-1000000000123, 28)['result'], 'sent')
        self.assertEqual(self.store.delivery(-1000000000123, 28)['sender_id'], 88)

    async def test_own_and_missing_black_do_not_block_next_incoming_navy(self):
        await self.client._dispatch_update(self.update('S25 256 black', number=1, outgoing=True))
        await self.client._dispatch_update(self.update('S25 256 black', number=2))
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.store.message_check(-123, 1)['result'], 'own_message')
        self.assertEqual(self.store.message_check(-123, 2)['result'], 'no_match')
        await self.client._dispatch_update(self.update(number=3))
        self.client.send_message.assert_awaited_once()

    async def test_sender_lookup_failure_skips_one_message_without_pausing_groups(self):
        await self.client._dispatch_update(self.update(sender=False))
        self.assertEqual(self.store.message_check(-123, 28)['result'], 'sender_unavailable')
        self.assertTrue(self.store.get('active'))
        self.client.send_message.assert_not_awaited()
        await self.client._dispatch_update(self.update(number=29))
        self.client.send_message.assert_awaited_once()

    async def test_activation_accepts_new_message_in_same_telegram_second(self):
        self.store.set('active', False)
        stamp = int(time.time())
        with patch('catalog_bot.app.time.time', return_value=stamp + .9):
            await self.feed('/run')
        self.client.set_receive_updates.assert_awaited_once_with(True)
        update = self.update()
        update.message.date = datetime.fromtimestamp(stamp, timezone.utc)
        await self.client._dispatch_update(update)
        self.client.send_message.assert_awaited_once()

    async def test_activation_failure_cannot_report_enabled(self):
        self.store.set('active', False)
        self.client.set_receive_updates.side_effect = errors.RPCError(None, 'private error body', 400)
        await self.feed('/run')
        self.assertFalse(self.store.get('active'))
        self.assertIn('Не удалось включить получение', self.texts()[-1])
        self.assertNotIn('private error body', self.texts()[-1])

    async def test_before_enable_and_stale_messages_never_send(self):
        self.store.set('monitor_enabled_at', int(time.time()) - 10)
        await self.client._dispatch_update(self.update(age=11))
        self.assertEqual(self.store.message_check(-123, 28)['result'], 'before_enable')
        self.store.set('monitor_enabled_at', 0)
        await self.client._dispatch_update(self.update(number=29, age=121))
        self.assertEqual(self.store.message_check(-123, 29)['result'], 'old')
        self.client.send_message.assert_not_awaited()

    async def test_why_command_is_read_only_and_owner_private_only(self):
        update = self.update()
        self.client.get_messages.return_value = [update.message]
        await self.feed('/why', user_id=66)
        await self.feed('/why', chat_type='group')
        self.client.get_messages.assert_not_awaited()
        await self.feed('/why')
        self.client.get_messages.assert_awaited_once()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.store.recent(), [])
        self.assertIn('s25 navy', self.texts()[-1])

    async def test_forged_why_callback_does_not_read_unselected_chat(self):
        message = Message(message_id=2, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='why', from_user=User(id=55, is_bot=False, first_name='Owner'),
                                 chat_instance='test', message=message, data='why_chat:-999')
        await self.app.dp.feed_update(self.bot, Update(update_id=2000, callback_query=callback))
        self.client.get_messages.assert_not_awaited()
        self.assertIn('не выбрана', self.texts()[-1])

    async def test_status_shows_only_currently_selected_groups(self):
        self.store.record_check(-123, 28, 'no_match')
        self.store.record_check(-999, 29, 'sent')
        self.assertIn('Тест', self.app.monitor_status())
        self.assertNotIn('-999', self.app.monitor_status())
        self.store.toggle_chat(-123, 'Тест')
        self.assertIn('пока не получены', self.app.monitor_status())

    async def test_closed_private_messages_never_fall_back_to_group_or_pause_others(self):
        self.client.send_message.side_effect = errors.UserPrivacyRestrictedError(None)
        await self.client._dispatch_update(self.update())
        self.assertEqual(self.client.send_message.await_count, 1)
        self.assertIsInstance(self.client.send_message.await_args.args[0], types.InputPeerUser)
        self.assertEqual(self.store.delivery(-123, 28)['status'], 'failed')
        self.assertTrue(self.store.get('active'))
        self.assertIn('Ответы другим пользователям продолжаются', self.texts()[-1])
        self.assertNotIn('приостановлены', self.texts()[-1])
        self.client.send_message.side_effect = None
        update = self.update(number=29, from_peer=types.PeerUser(99))
        await self.client._dispatch_update(update)
        self.assertEqual(self.client.send_message.await_count, 2)
        self.assertEqual(self.client.send_message.await_args.args[0].user_id, 99)

    async def test_wrong_recipient_type_cannot_send_into_group(self):
        self.client.get_input_entity.side_effect = None
        self.client.get_input_entity.return_value = types.InputPeerChat(123)
        await self.client._dispatch_update(self.update())
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.store.delivery(-123, 28)['detail'], 'recipient_not_user')
        self.assertTrue(self.store.get('active'))

    async def test_anonymous_channel_sender_cannot_be_private_recipient(self):
        update = self.update(from_peer=types.PeerChannel(12345))
        await self.client._dispatch_update(update)
        self.client.send_message.assert_not_awaited()
        self.client.get_input_entity.assert_not_awaited()
        self.assertEqual(self.store.message_check(-123, 28)['result'], 'missing_sender')

    async def test_private_flood_wait_pauses_without_any_group_fallback(self):
        self.client.send_message.side_effect = errors.FloodWaitError(None, capture=25)
        await self.client._dispatch_update(self.update())
        self.assertTrue(self.store.get('active'))
        until = reply_guard.state(self.store)['until']
        self.assertGreaterEqual(until, time.time() + 24)
        self.assertIn('МСК', self.app.status())
        self.assertEqual(self.store.delivery(-123, 28)['detail'], 'flood_wait_25s')
        await self.feed('/run')
        self.assertIn('Лимит Telegram', self.texts()[-1])
        await self.client._dispatch_update(self.update(number=29))
        self.assertEqual(self.store.message_check(-123, 29)['result'], 'telegram_wait')
        self.assertEqual(self.client.send_message.await_count, 1)
        self.assertIsInstance(self.client.send_message.await_args.args[0], types.InputPeerUser)

    async def test_peer_flood_pauses_without_retry_and_explains_spambot(self):
        self.client.send_message.side_effect = errors.PeerFloodError(None)
        event = self.update()
        await self.client._dispatch_update(event)
        self.assertTrue(self.store.get('active'))
        self.assertEqual(reply_guard.blocked(self.store, time.time() + 86400), 'restricted')
        self.assertEqual(self.store.delivery(-123, 28)['detail'], 'PeerFloodError')
        self.assertEqual(self.client.send_message.await_count, 1)
        notices = [call.text for call in self.transport.calls if call.__api_method__ == 'sendMessage']
        self.assertTrue(any('@SpamBot' in text and 'После снятия ограничения' in text for text in notices))
        await self.client._dispatch_update(event)
        self.assertEqual(self.client.send_message.await_count, 1)

    async def test_wait_survives_restart_then_allows_only_new_requests(self):
        self.client.get_input_entity.side_effect = errors.FloodPremiumWaitError(None, capture=29)
        await self.client._dispatch_update(self.update(number=10))
        until = reply_guard.state(self.store)['until']
        self.store.close()
        self.store = Store(Path(self.temp.name) / 'catalog.sqlite3')
        self.client.remove_event_handler(self.app.monitor)
        self.app = Application(self.app.config, self.store, self.client, self.bot)
        self.app.auth.ready = True
        self.app.account_available.set()
        self.client.add_event_handler(self.app.monitor, events.NewMessage())
        self.client.get_input_entity.side_effect = self.client.private_recipient
        self.assertEqual(reply_guard.state(self.store)['until'], until)
        await self.client._dispatch_update(self.update(number=11))
        self.client.send_message.assert_not_awaited()
        self.app.engine.clock = lambda: until
        with patch('catalog_bot.app.time.time', return_value=until):
            await self.client._dispatch_update(self.update(number=12, age=1))
            self.client.send_message.assert_not_awaited()
            await self.client._dispatch_update(self.update(number=13))
            self.client.send_message.assert_awaited_once()
            self.assertEqual(self.store.delivery(-123, 13)['status'], 'sent')

    async def test_pause_wins_over_expiry_and_shorter_wait_cannot_shortcut_limit(self):
        now = int(time.time())
        reply_guard.defer(self.store, 77, now, 45, 'telegram_wait')
        reply_guard.defer(self.store, 77, now, 3, 'network_wait')
        self.assertEqual(reply_guard.blocked(self.store, now + 42), 'telegram_wait')
        await self.feed('/pause')
        with patch('catalog_bot.app.time.time', return_value=now + 46):
            await self.client._dispatch_update(self.update(number=32))
        self.client.send_message.assert_not_awaited()
        self.assertFalse(self.store.get('active'))

    async def test_server_error_recovers_without_retrying_uncertain_delivery(self):
        self.client.send_message.side_effect = errors.RpcCallFailError(None)
        await self.client._dispatch_update(self.update(number=33))
        self.assertEqual(self.store.delivery(-123, 33)['status'], 'uncertain')
        self.assertIn('сбой связи', self.app.status())
        self.client.send_message.side_effect = None
        until = reply_guard.state(self.store)['until']
        self.app.engine.clock = lambda: until
        with patch('catalog_bot.app.time.time', return_value=until):
            await self.client._dispatch_update(self.update(number=33))
            await self.client._dispatch_update(self.update(number=34))
            self.assertEqual(self.client.send_message.await_count, 1)
            await self.client._dispatch_update(self.update(number=35, from_peer=types.PeerUser(99)))
        self.assertEqual(self.client.send_message.await_count, 2)
        self.assertEqual(self.store.delivery(-123, 35)['status'], 'sent')

    async def test_restriction_not_cleared_by_run_timer_or_other_user(self):
        reply_guard.restrict(self.store, 77, time.time() - 86400)
        await self.feed('/run')
        self.assertIn('@SpamBot', self.texts()[-1])
        await self.feed('/run checked', user_id=66)
        await self.client._dispatch_update(self.update(number=40))
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.store.message_check(-123, 40)['result'], 'restricted')
        await self.feed('/run checked')
        self.assertEqual(reply_guard.blocked(self.store, time.time()), '')

    async def test_pause_during_recipient_lookup_cancels_first_part(self):
        async def pause_lookup(peer):
            self.store.set('active', False)
            return await self.client.private_recipient(peer)
        self.client.get_input_entity.side_effect = pause_lookup
        await self.client._dispatch_update(self.update(number=33))
        self.client.send_message.assert_not_awaited()
        self.assertFalse(self.store.get('active'))

    async def test_control_polling_honors_retry_after_without_retrying_a_send(self):
        method = GetUpdates()
        limit = TelegramRetryAfter(method=method, message='rate limited', retry_after=5)
        request = AsyncMock(side_effect=[limit, [], limit])
        with patch('catalog_bot.app.asyncio.sleep', new_callable=AsyncMock) as sleep:
            self.assertEqual(await respect_polling_limit(request, self.bot, method), [])
            sleep.assert_awaited_once_with(5)
            with self.assertRaises(TelegramRetryAfter):
                await respect_polling_limit(request, self.bot, SendMessage(chat_id=55, text='test'))
        self.assertEqual(request.await_count, 3)

    async def test_one_time_recovery_waits_for_clearance_and_never_undoes_subsequent_pause(self):
        self.store.set('active', False)
        stamp = int(time.time()) - 30
        request = f'wait:{stamp}'
        self.assertEqual(reply_guard.recover_legacy_pause(self.store, 77, request, time.time()), 'restricted')
        await self.client._dispatch_update(self.update(number=44))
        self.client.send_message.assert_not_awaited()
        await self.feed('/pause')
        self.assertFalse(reply_guard.recover_legacy_pause(self.store, 77, request, time.time()))
        self.assertFalse(self.store.get('active'))

    async def test_status_recovery_checks_account_and_rejects_stale_requests(self):
        self.store.set('active', False)
        stamp = int(time.time())
        recover = reply_guard.recover_legacy_pause
        self.assertFalse(recover(self.store, 77, f'status:{stamp - 601}', stamp))
        self.assertEqual(recover(self.store, 78, f'status:{stamp - 90}', stamp), 'skipped')
        self.assertFalse(self.store.get('active'))
        self.assertEqual(recover(self.store, 77, f'status:{stamp - 30}', stamp), 'restricted')
        await self.client._dispatch_update(self.update(number=52))
        self.client.send_message.assert_not_awaited()
        await self.feed('/pause')
        self.assertEqual(recover(self.store, 77, f'status:{stamp - 1}', stamp), 'skipped')
        self.assertFalse(self.store.get('active'))

    async def test_legacy_recovery_cannot_clear_a_current_restriction(self):
        self.store.set('active', False)
        reply_guard.restrict(self.store, 77, 1000)
        self.assertEqual(reply_guard.recover_legacy_pause(self.store, 77, 'status:1001', 1050), 'skipped')
        self.assertEqual(reply_guard.blocked(self.store, 1050), 'restricted')
        self.assertFalse(self.store.get('active'))

    async def test_legacy_recovery_preserves_unexpired_wait(self):
        self.store.set('active', False)
        self.store.reserve(-123, 44, 88, 's25', 120, now=1000)
        self.store.finish(-123, 44, 'failed', 'flood_wait_3600s')
        self.assertEqual(reply_guard.recover_legacy_pause(self.store, 77, 'status:1001', 1050), 'restricted')
        reply_guard.clear_restriction(self.store, 77, 1051)
        self.assertEqual(reply_guard.blocked(self.store, 4649), 'telegram_wait')
        self.assertFalse(reply_guard.blocked(self.store, 4650))

    async def test_requested_check_is_once_only_and_never_activates_without_confirmation(self):
        self.store.set('active', False)
        now = int(time.time())
        user = types.User(id=77)
        peer = types.User(id=100, username='SpamBot', bot=True, verified=True)
        self.client.get_entity = AsyncMock(return_value=peer)
        with patch.dict('os.environ', {'REPLY_RECOVERY_ONCE': f'status:{now-5}'}):
            await self.app.account_ready(user)
            await self.app.account_ready(user)
        self.client.get_entity.assert_not_awaited()
        with patch('catalog_bot.app.time.time', return_value=now+61):
            await self.app.check_reply_status()
            await self.app.check_reply_status()
        self.client.get_entity.assert_awaited_once_with('@SpamBot')
        self.client.send_message.assert_awaited_once_with(peer, '/start', parse_mode=None, link_preview=False)
        self.assertEqual(reply_guard.blocked(self.store, now + 50000), 'restricted')

    async def test_no_status_request_to_unverified_identity_or_during_wait(self):
        now = time.time()
        reply_guard.restrict(self.store, 77, now - 80)
        self.client.get_entity = AsyncMock(return_value=types.User(id=100, username='SpamBot', bot=True))
        await self.app.request_status_once(77)
        self.client.get_entity.return_value.verified = True
        reply_guard.defer(self.store, 77, now, 45, 'telegram_wait')
        await self.app.request_status_once(77)
        self.client.get_entity.assert_awaited_once()
        self.client.send_message.assert_not_awaited()

    async def test_peer_flood_automatically_checks_once_and_survives_restart(self):
        peer = types.User(id=100, username='SpamBot', bot=True, verified=True)
        self.client.get_entity = AsyncMock(return_value=peer)
        self.client.send_message.side_effect = [errors.PeerFloodError(None), None]
        await self.client._dispatch_update(self.update(number=63))
        failed = reply_guard.state(self.store)['restricted_at']
        with patch('catalog_bot.app.time.time', return_value=failed + 59.99):
            await self.app.check_reply_status()
            await self.feed('/run checked')
            self.client.get_entity.assert_not_awaited()
            self.assertEqual(reply_guard.blocked(self.store, time.time()), 'restricted')
        with patch('catalog_bot.app.time.time', return_value=failed + 60):
            await asyncio.gather(self.app.check_reply_status(), self.app.check_reply_status())
        self.assertEqual(self.client.send_message.await_count, 2)
        self.client.send_message.assert_awaited_with(peer, '/start', parse_mode=None, link_preview=False)
        self.assertEqual(reply_guard.state(self.store)['status'], 'checking')
        self.store.close()
        self.store = Store(Path(self.temp.name) / 'catalog.sqlite3')
        self.app.store = self.store
        await self.app.check_reply_status()
        self.assertEqual(self.client.send_message.await_count, 2)
        self.assertEqual(self.store.delivery(-123, 63)['status'], 'failed')
        self.assertEqual(reply_guard.blocked(self.store, time.time()), 'restricted')

    async def test_pending_check_respects_pause_and_timed_wait(self):
        now = time.time()
        reply_guard.restrict(self.store, 77, now - 80)
        await self.feed('/pause')
        await self.app.check_reply_status()
        self.store.set('active', True)
        reply_guard.defer(self.store, 77, now, 45, 'telegram_wait')
        await self.app.check_reply_status()
        self.client.get_entity.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_unknown_status_or_timeout_cannot_replay_or_enable_sending(self):
        now = time.time()
        reply_guard.restrict(self.store, 77, now - 180)
        reply_guard.begin_check(self.store, 77, now - 100)
        await self.app.check_reply_status()
        data = reply_guard.state(self.store)
        self.assertEqual(data['status'], 'unknown')
        self.assertFalse(reply_guard.status_due(data, data['status_at'] + 59))
        self.assertTrue(reply_guard.status_due(data, data['status_at'] + 60))
        await self.app.check_reply_status()
        self.client.get_entity.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(reply_guard.blocked(self.store, time.time()), 'restricted')

    async def test_repeated_run_buttons_only_acknowledge_without_chat_spam(self):
        reply_guard.restrict(self.store, 77, time.time() - 3)
        message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        for i in range(3):
            cb = CallbackQuery(id=str(i), from_user=User(id=55, is_bot=False, first_name='Owner'),
                               chat_instance='group', message=message, data='run')
            await self.app.dp.feed_update(self.bot, Update(update_id=800+i, callback_query=cb))
        self.assertEqual([x.__api_method__ for x in self.transport.calls], ['answerCallbackQuery'] * 3)
        self.assertTrue(all(x.show_alert and len(x.text) <= 200 for x in self.transport.calls))
        await self.feed('/run')
        await self.feed('/run')
        self.assertEqual(len([x for x in self.transport.calls if x.__api_method__ == 'sendMessage']), 1)
        self.client.send_message.assert_not_awaited()

    async def test_only_owner_can_opt_into_direct_price_requests(self):
        await self.feed('/inbox on', user_id=66)
        self.assertFalse(reply_guard.direct_enabled(self.store))
        await self.feed('/inbox on')
        self.assertTrue(reply_guard.direct_enabled(self.store))
        self.assertIn('/inbox off', self.texts()[-1])
        await self.feed('/inbox off')
        self.assertFalse(reply_guard.direct_enabled(self.store))

    def many_offers(self):
        products = [Product('Galaxy S25 Ultra 12/512 Black SM-S938B/DS', Decimal(69800 + index), None,
                            sku=f'OFFER{index}', country='🇨🇱') for index in range(120)]
        self.store.replace_products(products)
        return products

    async def test_all_matches_are_delivered_in_private_parts_once_without_losing_rows(self):
        products = self.many_offers()
        event = self.update('S25 Ultra', number=40)
        with patch('catalog_bot.app.asyncio.sleep', new_callable=AsyncMock):
            await self.client._dispatch_update(event)
        calls = self.client.send_message.await_args_list
        self.assertGreater(len(calls), 1)
        self.assertEqual(''.join(call.args[1] for call in calls), build_reply(products, self.store.get('intro')))
        self.assertTrue(all(len(call.args[1].encode('utf-16-le')) // 2 <= 4000 for call in calls))
        self.assertTrue(all(call.args[0] == types.InputPeerUser(88, 800) and 'reply_to' not in call.kwargs for call in calls))
        self.assertEqual(self.store.delivery(-123, 40)['status'], 'sent')
        self.assertEqual(self.store.sent_since(0), 1)
        count = self.client.send_message.await_count
        await self.client._dispatch_update(event)
        self.assertEqual(self.client.send_message.await_count, count)

    async def test_interrupted_second_part_records_partial_send_and_never_replays_first_part(self):
        self.many_offers()
        self.client.send_message.side_effect = [None, OSError('private network detail')]
        with patch('catalog_bot.app.asyncio.sleep', new_callable=AsyncMock):
            await self.client._dispatch_update(self.update('S25 Ultra', number=41))
        delivery = self.store.delivery(-123, 41)
        self.assertEqual(delivery['status'], 'uncertain')
        self.assertTrue(delivery['detail'].startswith('partial_1_of_'))
        self.assertIn('OSError', delivery['detail'])
        self.assertNotIn('private network detail', delivery['detail'])
        self.assertTrue(self.store.get('active'))
        self.assertEqual(reply_guard.blocked(self.store, time.time()), 'network_wait')
        self.assertEqual(self.store.sent_since(0), 1)
        self.assertEqual(self.client.send_message.await_count, 2)
        await self.client._dispatch_update(self.update('S25 Ultra', number=41))
        self.assertEqual(self.client.send_message.await_count, 2)

    async def test_test_command_previews_every_match_across_messages(self):
        products = self.many_offers()
        await self.feed('/test S25 Ultra')
        pieces = self.texts()
        self.assertGreater(len(pieces), 1)
        self.assertIn('Совпадений: 120', ''.join(pieces))
        self.assertTrue(''.join(pieces).endswith(build_reply(products, self.store.get('intro'))))
        self.assertNotIn('Ещё вариантов', ''.join(pieces))
        self.client.send_message.assert_not_awaited()
