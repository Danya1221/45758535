"""Full offline Telegram path: group query, private quote, buyer follow-up."""
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from telethon import events, types, errors

from catalog_bot.app import Application, Config
from catalog_bot import reply_guard
from catalog_bot.catalog import Product
from catalog_bot.storage import Store
from tests import test_app as bot_helpers
from tests import test_monitor_flow as monitor_helpers


class PrivateConversationFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(123, 'test', '', 55, Path(self.temp.name))
        self.path = Path(self.temp.name) / 'catalog.sqlite3'
        self.store = Store(self.path)
        self.store.set('telegram_account_id', 77)
        self.store.set('active', True)
        self.products = [Product('Galaxy S25 12/256 Navy SM-S931B/DS', Decimal('49000'), None)]
        self.store.replace_products(self.products)
        self.store.toggle_chat(-123, 'Закупки')
        self.transport = bot_helpers.LocalSession()
        self.bot = Bot('123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', session=self.transport)
        self.client = monitor_helpers.DispatchClient()
        self.next_message_id = 900

        async def sent(*args, **kwargs):
            result = SimpleNamespace(id=self.next_message_id)
            self.next_message_id += 1
            return result

        self.client.send_message = AsyncMock(side_effect=sent)
        self.bind_app()

    def bind_app(self):
        self.app = Application(self.config, self.store, self.client, self.bot)
        self.app.auth.ready = True
        self.app.account_available.set()
        self.client.add_event_handler(self.app.monitor, events.NewMessage())
        self.client.add_event_handler(self.app.private_reply, events.NewMessage(incoming=True))

    async def asyncTearDown(self):
        task = self.app.group_directory.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await self.bot.session.close()
        self.store.close()
        self.temp.cleanup()

    def update(self, text, *, group=False, number=200, sender=88, username='buyer_test', reply_to=None,
               quote_text=None, reply_peer=None):
        message = types.Message(id=number,
                                peer_id=types.PeerChat(123) if group else types.PeerUser(sender),
                                from_id=types.PeerUser(sender),
                                date=datetime.fromtimestamp(int(time.time()), timezone.utc),
                                message=text, out=False,
                                reply_to=types.MessageReplyHeader(reply_to_msg_id=reply_to, quote_text=quote_text,
                                                                   quote=quote_text is not None,
                                                                   reply_to_peer_id=reply_peer) if reply_to else None)
        update = types.UpdateNewMessage(message=message, pts=20, pts_count=1)
        update._entities = {sender: types.User(id=sender, first_name='Илья', access_hash=800, username=username)}
        return update

    def clearance(self, **kw):
        update = self.update(kw.pop("text", "Good news, no limits are currently applied to your account. "
                                          "You’re free as a bird!"), sender=100, **kw)
        update._entities[100] = types.User(id=100, bot=True, verified=True, username='SpamBot', access_hash=900)
        return update

    async def test_only_direct_verified_clear_signal_resumes_after_restriction(self):
        reply_guard.restrict(self.store, 77, time.time() - 65)
        wrong = self.clearance(number=400)
        wrong._entities[100].username = 'AnotherBot'
        unverified = self.clearance(number=401)
        unverified._entities[100].verified = False
        forwarded = self.clearance(number=402)
        forwarded.message.fwd_from = types.MessageFwdHeader(date=datetime.now(timezone.utc))
        old = self.clearance(number=403)
        old.message.date = datetime.fromtimestamp(time.time() - 30, timezone.utc)
        for event in (wrong, unverified, forwarded, old, self.clearance(number=404, group=True),
                      self.clearance(number=405, text='Your appeal was received.'),
                      self.clearance(number=406, text='Your account is limited.')):
            await self.client._dispatch_update(event)
            self.assertEqual(reply_guard.blocked(self.store, time.time()), 'restricted')
        await self.client._dispatch_update(self.clearance(number=407))
        self.assertEqual(reply_guard.blocked(self.store, time.time()), '')
        self.assertIn('@SpamBot', self.notices()[-1].text)
        self.client.send_message.assert_not_awaited()

    async def test_restriction_blocks_new_quotes_but_owner_still_receives_reservations(self):
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=28))
        reply_guard.restrict(self.store, 77, time.time() - 10)
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=29, sender=89))
        await self.client._dispatch_update(self.update('отложите', number=201, reply_to=900))
        self.assertIn('Попросил отложить', self.notices()[-1].text)
        self.client.send_message.assert_awaited_once()
        self.store.set('active', False)
        await self.client._dispatch_update(self.clearance(number=407))
        self.assertFalse(self.store.get('active'))
        self.assertEqual(reply_guard.blocked(self.store, time.time()), 'restricted')

    async def test_unconfirmed_owner_notice_is_visible_and_reservation_is_not_duplicated(self):
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=28))
        self.app.conversations.notify = AsyncMock(return_value=False)
        await self.client._dispatch_update(self.update('отложите', number=201, reply_to=900))
        await self.client._dispatch_update(self.update('отложите', number=201, reply_to=900))
        self.assertIn('Проверь /holds', self.app.status())
        self.assertTrue(self.store.get('active'))
        self.app.conversations.notify.assert_awaited_once()
        self.assertEqual(self.store.hold_request_count(), 1)

    async def test_repeated_rejection_after_seven_seconds_needs_clearance_after_a_minute(self):
        now = int(time.time())
        reply_guard.restrict(self.store, 77, now-150)
        reply_guard.clear_restriction(self.store, 77, now-70)
        reply_guard.restrict(self.store, 77, now-63)
        peer = types.User(id=100, username='SpamBot', bot=True, verified=True)
        self.client.get_entity = AsyncMock(return_value=peer)
        with patch('catalog_bot.app.time.time', return_value=now-4):
            await self.client._dispatch_update(self.clearance(number=500))
            await self.app.check_reply_status()
        self.assertIn('PeerFlood', self.app.status())
        self.client.get_entity.assert_not_awaited()
        self.assertEqual(reply_guard.blocked(self.store, now), 'restricted')
        with patch('catalog_bot.app.time.time', return_value=now-3):
            await self.app.check_reply_status()
            await self.client._dispatch_update(self.update('s25 navy', group=True, number=44))
            self.client.send_message.assert_awaited_once_with(peer, '/start', parse_mode=None, link_preview=False)
        with patch('catalog_bot.app.time.time', return_value=now-2):
            await self.client._dispatch_update(self.clearance(
                text='Ваш аккаунт свободен от каких-либо ограничений.', number=501))
        self.assertFalse(reply_guard.blocked(self.store, now))
        self.assertEqual(reply_guard.blocked(self.store, now, now-3), 'before_enable')
        self.assertIsNone(self.store.delivery(-123, 44))
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=45, sender=89))
        self.assertEqual(self.store.delivery(-123, 45)['status'], 'sent')
        self.assertEqual(self.client.send_message.await_count, 2)
        self.assertFalse(reply_guard.state(self.store).get('rapid'))

    async def test_existing_conflict_gets_fresh_check_on_upgrade_after_wait(self):
        now = int(time.time())
        self.store.set('reply_guard:77', dict(status='conflict', status_at=now-80, restricted_at=now-600,
                                               asked_at=now-81, cleared_at=now-607, status_message_id=480))
        peer = types.User(id=100, username='SpamBot', bot=True, verified=True)
        self.client.get_entity = AsyncMock(return_value=peer)
        await self.app.check_reply_status()
        self.client.send_message.assert_awaited_once_with(peer, '/start', parse_mode=None, link_preview=False)
        await self.client._dispatch_update(self.clearance(number=479))
        self.assertEqual(reply_guard.blocked(self.store, now), 'restricted')
        await self.client._dispatch_update(self.clearance(number=481))
        self.assertFalse(reply_guard.blocked(self.store, time.time()))
        await self.app.check_reply_status()
        self.assertEqual(self.client.send_message.await_count, 1)

    async def test_confirmed_limit_rechecked_with_backoff_no_duplicate_notice_then_resumes(self):
        now = int(time.time())
        reply_guard.restrict(self.store, 77, now-140)
        reply_guard.begin_check(self.store, 77, now-80)
        with patch('catalog_bot.app.time.time', return_value=now-79):
            await self.client._dispatch_update(self.clearance(text='Ваш аккаунт ограничен до завтра', number=600))
        data = reply_guard.state(self.store)
        self.assertEqual(data['status'], 'limited')
        self.assertFalse(reply_guard.status_due(data, now-20))
        self.assertTrue(reply_guard.status_due(data, now-19))
        reply_guard.begin_check(self.store, 77, now-19)
        with patch('catalog_bot.app.time.time', return_value=now-18):
            await self.client._dispatch_update(self.clearance(text='Ваш аккаунт ограничен до завтра', number=601))
        data = reply_guard.state(self.store)
        self.assertEqual(len(self.notices()), 1)
        self.assertFalse(reply_guard.status_due(data, now+101))
        self.assertTrue(reply_guard.status_due(data, now+102))
        await self.client._dispatch_update(self.clearance(number=599))
        self.assertEqual(reply_guard.blocked(self.store, now), 'restricted')
        await self.client._dispatch_update(self.clearance(number=602))
        self.assertEqual(reply_guard.blocked(self.store, now), '')
        self.client.send_message.assert_not_awaited()

    async def test_sustained_immediate_rejections_back_off_and_honor_longer_wait(self):
        for start in (1000, 1067):
            reply_guard.restrict(self.store, 77, start)
            self.assertTrue(reply_guard.status_due(reply_guard.state(self.store), start + 60))
            reply_guard.clear_restriction(self.store, 77, start + 60)
        reply_guard.restrict(self.store, 77, 1134)
        self.assertEqual(reply_guard.status_deadline(reply_guard.state(self.store)), 1254)
        reply_guard.defer(self.store, 77, 1135, 600, 'telegram_wait')
        data = reply_guard.state(self.store)
        self.assertFalse(reply_guard.status_due(data, 1734))
        self.assertTrue(reply_guard.status_due(data, 1735))

    async def test_only_opted_in_direct_command_is_answered_and_group_hold_remains(self):
        reply_guard.restrict(self.store, 77, time.time() - 10)
        await self.client._dispatch_update(self.update('/price s25 navy', number=60))
        self.client.send_message.assert_not_awaited()
        self.store.set('private_price:77', True)
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=61))
        await self.client._dispatch_update(self.update('s25 navy', number=62))
        await self.client._dispatch_update(self.update('/price s25 navy', reply_to=400, number=63))
        forwarded = self.update('/price s25 navy', number=64)
        forwarded.message.fwd_from = types.MessageFwdHeader(date=datetime.now(timezone.utc))
        await self.client._dispatch_update(forwarded)
        self.client.send_message.assert_not_awaited()
        incoming = self.update('/price s25 navy', number=65)
        await self.client._dispatch_update(incoming)
        await self.client._dispatch_update(incoming)
        self.client.send_message.assert_awaited_once()
        args = self.client.send_message.await_args
        self.assertEqual(args.args[0].user_id, 88)
        self.assertEqual(args.kwargs['reply_to'], 65)
        self.assertIn('49 000 ₽', args.args[1])
        self.assertEqual(reply_guard.blocked(self.store, time.time()), 'restricted')
        self.assertEqual(self.store.latest_quote(77, 88)['sent_message_ids'], [900])

    async def test_direct_command_flood_rejection_stops_subsequent_inbox_sends(self):
        self.store.set('private_price:77', True)
        self.client.send_message.side_effect = errors.PeerFloodError(None)
        await self.client._dispatch_update(self.update('/price s25 navy', number=66))
        await self.client._dispatch_update(self.update('/price s25 navy', sender=89, number=67))
        self.client.send_message.assert_awaited_once()
        self.assertTrue(reply_guard.state(self.store)['direct_denied'])
        self.assertEqual(self.store.delivery(88, 66)['detail'], 'PeerFloodError')

    async def test_private_commands_respect_timed_limit_exclusion_and_pause(self):
        self.store.set('private_price:77', True)
        self.store.set('active', False)
        await self.client._dispatch_update(self.update('/price s25 navy', number=101))
        self.store.set('active', True)
        self.store.exclude_user(88, 'buyer', 'Buyer')
        await self.client._dispatch_update(self.update('/price s25 navy', number=102))
        reply_guard.defer(self.store, 77, time.time(), 100, 'telegram_wait')
        await self.client._dispatch_update(self.update('/price s25 navy', number=103, sender=89))
        self.client.send_message.assert_not_awaited()

    def notices(self):
        return [call for call in self.transport.calls if call.__api_method__ == 'sendMessage']

    async def test_group_quote_then_discount_and_hold_use_private_user_and_tagged_owner_notice(self):
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=28))
        quote = self.store.latest_quote(77, 88)
        self.assertIsNotNone(quote)
        self.assertEqual(quote['products'], self.products)
        self.assertEqual(quote['sent_message_ids'], [900])
        self.assertIn('@buyer_test', self.notices()[0].text)
        self.assertNotIn('Получатель: 88', self.notices()[0].text)
        count = self.client.send_message.await_count
        await self.client._dispatch_update(self.update('-200', number=201, reply_to=900))
        self.assertEqual(self.client.send_message.await_count, count)
        await self.client._dispatch_update(self.update('отложите', number=202, reply_to=900))
        self.assertEqual(self.client.send_message.await_count, count)
        self.assertIn('@buyer_test', self.notices()[-1].text)
        self.assertIn('Galaxy S25 12/256 Navy', self.notices()[-1].text)
        self.assertIn('49 000 ₽', self.notices()[-1].text)
        self.assertEqual(self.notices()[-1].parse_mode, 'HTML')
        self.assertEqual(self.store.products(), self.products)
        self.assertEqual(self.store.holds(77, 88, quote['quote_id'])[0]['status'], 'sent')

    async def test_ambiguous_hold_notifies_owner_then_explicit_selection_is_silent(self):
        black = Product('Galaxy S25 12/512 Black SM-S931B/DS', Decimal('50000'), None)
        self.store.replace_products(self.products + [black])
        await self.client._dispatch_update(self.update('s25', group=True, number=28))
        count = self.client.send_message.await_count
        await self.client._dispatch_update(self.update('отложите', number=201, reply_to=900))
        self.assertEqual(self.client.send_message.await_count, count)
        self.assertIn('отложите', self.notices()[-1].text.lower())
        self.assertIn('уточнить', self.notices()[-1].text.lower())
        await self.client._dispatch_update(self.update('черный 512', number=202, reply_to=900))
        self.assertEqual(self.client.send_message.await_count, count)
        self.assertIn('12/512 Black', self.notices()[-1].text)
        self.assertNotIn('12/256 Navy', self.notices()[-1].text)

    async def test_no_quote_untracked_reply_other_buyer_and_forward_are_not_answered(self):
        await self.client._dispatch_update(self.update('отложите'))
        self.client.send_message.assert_not_awaited()
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=28))
        self.client.send_message.reset_mock()
        await self.client._dispatch_update(self.update('отложите', number=201, sender=89))
        await self.client._dispatch_update(self.update('отложите', number=202, reply_to=999))
        forwarded = self.update('отложите', number=203)
        forwarded.message.fwd_from = types.MessageFwdHeader(date=datetime.now(timezone.utc))
        await self.client._dispatch_update(forwarded)
        self.client.send_message.assert_not_awaited()

    async def test_restart_preserves_quote_and_duplicate_hold_does_not_notify_again(self):
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=28, username=None))
        self.client.remove_event_handler(self.app.monitor)
        self.client.remove_event_handler(self.app.private_reply)
        self.store.close()
        self.store = Store(self.path)
        self.bind_app()
        hold = self.update('отложите', number=201, reply_to=900, username=None)
        before = self.client.send_message.await_count
        await self.client._dispatch_update(hold)
        self.assertEqual(self.client.send_message.await_count, before)
        self.assertIn('<a href="tg://user?id=88">Илья</a>', self.notices()[-1].text)
        count, notices = self.client.send_message.await_count, len(self.notices())
        await self.client._dispatch_update(hold)
        self.assertEqual(self.client.send_message.await_count, count)
        self.assertEqual(len(self.notices()), notices)

    async def test_screenshot_selected_text_quote_is_passed_from_telegram_to_hold_selection(self):
        black = Product('Galaxy S26 12/256 Black SM-S942B/DS', Decimal('57300'), None, country='🇿🇦')
        blue = Product('Galaxy S26 12/256 Sky Blue SM-S942B/DS', Decimal('58000'), None, country='🇿🇦')
        self.store.replace_products([black, blue])
        await self.client._dispatch_update(self.update('s26', group=True, number=28))
        count = self.client.send_message.await_count
        text = '• Galaxy S26 12/256 Black SM-S942B/DS\n🇿🇦 — 57 300 ₽'
        await self.client._dispatch_update(self.update('отложи', number=201, reply_to=900, quote_text=text))
        self.assertEqual(self.client.send_message.await_count, count)
        self.assertIn('12/256 Black', self.notices()[-1].text)
        self.assertNotIn('SM-S942B/DS', self.notices()[-1].text)
        self.assertIn('57 300 ₽', self.notices()[-1].text)
        self.assertNotIn('Sky Blue', self.notices()[-1].text)

    async def test_reply_with_a_partial_unique_quote_selects_that_offer(self):
        black = Product('Galaxy S25 12/512 Black SM-S931B/DS', Decimal('50000'), None)
        self.store.replace_products(self.products + [black])
        await self.client._dispatch_update(self.update('s25', group=True, number=28))
        count = self.client.send_message.await_count
        await self.client._dispatch_update(self.update('отложите', number=201, reply_to=900, quote_text='12/512 Black'))
        self.assertEqual(self.client.send_message.await_count, count)
        self.assertIn('12/512 Black', self.notices()[-1].text)

    async def test_quote_referencing_a_different_dialog_is_not_used(self):
        await self.client._dispatch_update(self.update('s25 navy', group=True, number=28))
        self.client.send_message.reset_mock()
        await self.client._dispatch_update(self.update('отложи', number=201, reply_to=900,
                                                      quote_text='Galaxy S25', reply_peer=types.PeerUser(99)))
        self.client.send_message.assert_not_awaited()
