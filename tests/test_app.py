import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from catalog_bot.app import Application, Config
from catalog_bot.storage import Store


class LocalSession(BaseSession):
    """Telegram transport stub: no network calls, real aiogram routing."""
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if method.__api_method__ in {'sendMessage', 'sendPhoto', 'editMessageText'}:
            return Message(message_id=getattr(method, 'message_id', None) or len(self.calls), date=datetime.now(timezone.utc),
                           chat=Chat(id=method.chat_id, type='private'), text=getattr(method, 'text', None)).as_(bot)
        return True

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b''


class LocalClient:
    def is_connected(self):
        return True

    async def set_receive_updates(self, enabled):
        self.receive_updates = enabled

    async def iter_dialogs(self, **kwargs):
        yield SimpleNamespace(id=-100123, title='Закупки', is_group=True)
        yield SimpleNamespace(id=1, title='Личка', is_group=False)


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'bot.sqlite3')
        self.transport = LocalSession()
        self.bot = Bot('123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi', session=self.transport)
        self.app = Application(Config(123, 'test', '', 55, Path(self.temp.name)), self.store, LocalClient(), self.bot)
        self.app.auth.ready = True
        self.app.account_available.set()
        self.update_id = 0

    async def asyncTearDown(self):
        task = self.app.group_directory.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await self.bot.session.close()
        self.store.close()
        self.temp.cleanup()

    async def feed(self, text, user_id=55, chat_type='private'):
        self.update_id += 1
        message = Message(message_id=self.update_id, date=datetime.now(timezone.utc),
                          chat=Chat(id=user_id, type=chat_type), from_user=User(id=user_id, is_bot=False, first_name='Test'), text=text)
        await self.app.dp.feed_update(self.bot, Update(update_id=self.update_id, message=message))

    def texts(self):
        return [m.text for m in self.transport.calls if m.__api_method__ in {'sendMessage', 'editMessageText'}]

    async def test_only_owner_private_messages_control_bot(self):
        await self.feed('/start', user_id=66)
        await self.feed('/start', chat_type='group')
        self.assertEqual(self.transport.calls, [])
        await self.feed('/start')
        self.assertIn('Бот находит запросы', self.texts()[-1])
        self.assertIn('/help', self.texts()[-1])
        self.assertNotIn('/login', self.texts()[-1])
        await self.feed('/help')
        self.assertIn('/loginqr', self.texts()[-1])
        self.assertIn('/chats', self.texts()[-1])

    async def test_import_test_and_run_flow(self):
        await self.feed('/catalog')
        await self.feed('iPhone 17 256GB Black SIM|85000|2')
        self.assertEqual(len(self.store.products()), 1)
        await self.feed('/test нужен iPhone 17')
        self.assertIn('85 000 ₽', self.texts()[-1])
        await self.feed('/run')
        self.assertFalse(self.store.get('active'))
        self.store.toggle_chat(-100123, 'Закупки')
        await self.feed('/run')
        self.assertTrue(self.store.get('active'))
        await self.feed('/pause')
        self.assertFalse(self.store.get('active'))

    async def test_sources_panel_switches_price_without_disabling_own_goods(self):
        await self.feed('/sources')
        self.assertIn('Прайсы поставщиков: включены', self.texts()[-1])
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='sources', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data='sources:price')
        await self.app.dp.feed_update(self.bot, Update(update_id=101, callback_query=callback))
        self.assertFalse(self.store.source_enabled('price'))
        self.assertTrue(self.store.source_enabled('own'))
        self.assertIn('Прайсы поставщиков: выключены', self.texts()[-1])

    async def test_invalid_import_keeps_old_catalog_and_waits_for_correction(self):
        await self.feed('/catalog')
        await self.feed('iPhone 17|85000|2')
        await self.feed('/catalog')
        await self.feed('iPhone 18|nan|1')
        self.assertEqual(self.store.products()[0].name, 'iPhone 17')
        await self.feed('iPhone 18|90000|1')
        self.assertEqual(self.store.products()[0].name, 'iPhone 18')

    async def test_chat_picker_filters_private_dialogs_and_toggles(self):
        await self.feed('/chats')
        if self.app.group_directory.task:
            await self.app.group_directory.task
        self.assertIn('Группы: 1', self.texts()[-1])
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='123', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data='toggle:0:-100123')
        await self.app.dp.feed_update(self.bot, Update(update_id=100, callback_query=callback))
        self.assertEqual(self.store.chats(), {-100123: 'Закупки'})

    async def test_supplier_price_chunks_and_price_changes(self):
        await self.feed('/uploadprice')
        await self.feed('**• iPhone 17 256GB Black🇨🇳**\n🇨🇳 От 1 шт - 85 000')
        self.assertEqual(self.store.products(), [])
        await self.feed('Всего найдено 1 товаров')
        self.assertEqual(str(self.store.products()[0].price), '85000')
        self.assertIsNone(self.store.products()[0].stock)
        await self.feed('/uploadprice')
        await self.feed('**• iPhone 17 256GB Black🇨🇳**\n🇨🇳 От 1 шт - 86 000\nВсего найдено 1 товаров')
        await self.feed('/changes')
        self.assertIn('85000 → 86000', self.texts()[-1])
        await self.feed('/test Куплю iPhone 17 256 Black')
        self.assertIn('iPhone 17 256GB Black', self.texts()[-1])
        self.assertNotIn('По актуальному прайсу:', self.texts()[-1])
        self.assertIn('86 000 ₽', self.texts()[-1])

    async def test_one_line_price_can_be_finished_and_added_without_erasing_supplier(self):
        from catalog_bot.prices import parse_price_feed
        self.store.apply_price_snapshot(parse_price_feed('• Sony WH-1000XM6 Black🇪🇺\n🇪🇺 От 1 шт - 25 000\nВсего найдено 1 товаров'), 'bot:123')
        await self.feed('/uploadprice')
        await self.feed('Apple iPhone 18 Pro Max eSIM 512Gb Burgundi 🇺🇸 138 000\n'
                        'Apple iPhone 18 Pro eSIM 256Gb Burgundy 🇺🇸 105 500')
        self.assertIn('Принято частей: 1', self.texts()[-1])
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='price-done', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data='price_done')
        await self.app.dp.feed_update(self.bot, Update(update_id=101, callback_query=callback))
        self.assertEqual(len(self.store._manual_price_products()), 2)
        self.assertEqual(len(self.store._supplier_products()), 1)
        self.assertTrue(any('Прайс' in text or 'прайс' in text for text in self.texts()))

    async def test_own_catalog_accepts_the_same_one_line_format(self):
        await self.feed('/catalog')
        await self.feed('Apple iPhone 18 Pro eSIM 256Gb Burgundy 🇺🇸 105 500')
        self.assertEqual(str(self.store._base_products()[0].price), '105500')
        self.assertEqual(self.store._base_products()[0].country, '🇺🇸')

    async def test_own_catalog_accepts_full_screenshot_with_unnumbered_duo(self):
        await self.feed('/catalog')
        # Synthetic prices exercise the screenshot's format without publishing the owner's price list.
        await self.feed('iPhone 17 Pro eSIM+SIM 512Gb (Cosmic Orange) 🇭🇰 111 111\n'
                        'iPhone 17 Pro Max eSIM+SIM 1Tb (Cosmic Orange) 🇦🇺 111 112\n'
                        'iPhone 17 Pro Max eSIM+SIM 1Tb (Deep Blue) 🇦🇺 111 113\n'
                        'iPhone 18 pro 512 Burgundy eSIM 🇺🇸 111 114\n'
                        'iPhone Duo 256Gb Night Sky 111 115\n'
                        'iPhone Duo 256Gb White 111 116')
        self.assertEqual(len(self.store._base_products()), 6)
        self.assertIn('Свои товары в ответах', self.texts()[-1])
        await self.feed('/test айфон дуо 256 белый')
        self.assertIn('iPhone Duo 256Gb White', self.texts()[-1])
        self.assertIn('111 116 ₽', self.texts()[-1])
        self.assertNotIn('iPhone Duo 256Gb Night Sky', self.texts()[-1])

    async def test_status_identifies_reply_recovery(self):
        await self.feed('/status')
        self.assertIn('Версия: 2026-12-30-reply-recovery', self.texts()[-1])

    async def test_failed_upload_does_not_keep_poisoned_draft(self):
        await self.feed('/uploadprice')
        await self.feed('iPhone 18 без цены')
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        async def finish(identifier):
            callback = CallbackQuery(id=identifier, from_user=User(id=55, is_bot=False, first_name='Test'),
                                     chat_instance='instance', message=message, data='price_done')
            await self.app.dp.feed_update(self.bot, Update(update_id=101 if identifier == 'a' else 102, callback_query=callback))
        await finish('a')
        self.assertIn('Черновик очищен', self.texts()[-1])
        await self.feed('Apple iPhone 18 Pro Max eSIM 512Gb Burgundi 🇺🇸 138 000 9шт')
        await finish('b')
        product = self.store._manual_price_products()[0]
        self.assertEqual((str(product.price), product.stock), ('138000', 9))

    async def test_my_stock_lists_own_and_manual_with_counts_not_automatic_feed(self):
        from catalog_bot.catalog import parse_catalog
        from catalog_bot.prices import parse_price_feed
        self.store.replace_products(parse_catalog('iPhone 17 Black|85000|2'))
        self.store.apply_price_snapshot(parse_price_feed('iPhone 18 Burgundy 🇺🇸 138 000 9шт'), 'manual:price')
        self.store.apply_price_snapshot(parse_price_feed('• Sony WH-1000XM6 Black🇪🇺\n🇪🇺 От 1 шт - 25 000\nВсего найдено 1 товаров'), 'bot:123')
        await self.feed('/mystock')
        output = self.texts()[-1]
        self.assertIn('iPhone 17 Black', output)
        self.assertIn('2 шт.', output)
        self.assertIn('iPhone 18 Burgundy', output)
        self.assertIn('9 шт.', output)
        self.assertNotIn('Sony WH-1000XM6', output)

    async def test_delete_item_requires_confirmation_and_only_removes_selection(self):
        from catalog_bot.catalog import parse_catalog
        self.store.replace_products(parse_catalog('iPhone 17 Black|85000|2\niPhone 17 Silver|86000|3'))
        await self.feed('/mystock')
        view = [m for m in self.transport.calls if m.__api_method__ == 'sendMessage'][-1]
        select = view.reply_markup.inline_keyboard[0][0].callback_data
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='select', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data=select)
        await self.app.dp.feed_update(self.bot, Update(update_id=101, callback_query=callback))
        self.assertEqual(len(self.store._base_products()), 2)
        confirm = [m for m in self.transport.calls if m.__api_method__ == 'editMessageText'][-1]
        self.assertIn('iPhone 17 Black', confirm.text)
        action = confirm.reply_markup.inline_keyboard[0][0].callback_data
        callback = CallbackQuery(id='confirm', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data=action)
        await self.app.dp.feed_update(self.bot, Update(update_id=102, callback_query=callback))
        self.assertEqual([p.name for p in self.store._base_products()], ['iPhone 17 Silver'])

    async def test_foreign_user_cannot_confirm_product_deletion(self):
        from catalog_bot.catalog import parse_catalog
        self.store.replace_products(parse_catalog('iPhone 17 Black|85000|2'))
        source, item_id, generation, _ = self.store.personal_items()[0]
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='foreign', from_user=User(id=66, is_bot=False, first_name='Other'),
                                 chat_instance='instance', message=message,
                                 data=f'mconfirm:{source}:{item_id}:{generation}:0')
        await self.app.dp.feed_update(self.bot, Update(update_id=103, callback_query=callback))
        self.assertEqual(len(self.store._base_products()), 1)

    async def test_my_stock_paginates_and_keeps_delete_buttons(self):
        from catalog_bot.catalog import parse_catalog
        self.store.replace_products(parse_catalog('\n'.join(f'iPhone 17 Black item{i}|85000|2' for i in range(10))))
        await self.feed('/mystock')
        view = [m for m in self.transport.calls if m.__api_method__ == 'sendMessage'][-1]
        self.assertTrue(any(button.callback_data == 'mystock:1'
                            for row in view.reply_markup.inline_keyboard for button in row))
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='next', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data='mystock:1')
        await self.app.dp.feed_update(self.bot, Update(update_id=104, callback_query=callback))
        edit = [m for m in self.transport.calls if m.__api_method__ == 'editMessageText'][-1]
        self.assertIn('страница 2/2', edit.text)
        self.assertIn('item8', edit.text)
        self.assertTrue(any(button.callback_data.startswith('mdel:')
                            for row in edit.reply_markup.inline_keyboard for button in row))

    async def test_incomplete_price_leaves_previous_version(self):
        await self.feed('/catalog')
        await self.feed('iPhone 17|85000|2')
        await self.feed('/uploadprice')
        await self.feed('• iPhone 18\nОт 1 шт - 90 000\nВсего найдено 425 товаров')
        self.assertEqual(self.store.products()[0].name, 'iPhone 17')
        self.assertIn('Прайс не изменён', self.texts()[-1])

    async def test_test_command_explains_strict_matching_without_sending(self):
        await self.feed('/catalog')
        await self.feed('Note 15 8/256 Blue (NO NFC)|18000|1')
        await self.feed('/test Куплю Note 15 NFC')
        self.assertIn('Совпадений: 0', self.texts()[-1])
        self.assertIn('Отсеяно: NFC — 1', self.texts()[-1])
        self.assertIn('Ответа не будет', self.texts()[-1])
        self.assertFalse(self.store.get('active', False))
        await self.feed('/catalog')
        await self.feed('iPhone 17 256 Black SIM|85000|1')
        await self.feed('/test Куплю iPhone 17 256 Black SIM')
        self.assertIn('модель: iPhone 17', self.texts()[-1])
        self.assertIn('память: 256 ГБ', self.texts()[-1])
        self.assertIn('85 000 ₽', self.texts()[-1])

    async def test_markup_changes_quote_and_budget_but_preserves_source_export(self):
        await self.feed('/catalog')
        await self.feed('Samsung Galaxy S26 Ultra 12/512 Black SM-S948B/DS|91500|1')
        await self.feed('/markup phones percent 2')
        await self.feed('/test Куплю сасунг с26 ультра 512 черный до 93 000')
        self.assertIn('Совпадений: 0', self.texts()[-1])
        await self.feed('/test Куплю сасунг с26 ультра 512 черный до 93 330')
        self.assertIn('93 330 ₽', self.texts()[-1])
        self.assertIn('Категории для наценки: Телефоны', self.texts()[-1])
        self.assertEqual(self.store.products()[0].price, Decimal('91500'))
        await self.feed('/stock')
        document = self.transport.calls[-1].document
        exported = document.data.decode('utf-8-sig')
        self.assertIn('|91500|', exported)
        self.assertNotIn('93330', exported)

    async def test_markup_category_off_clear_and_reset(self):
        await self.feed('/catalog')
        await self.feed('iPhone 17 256 Black|85000|1\nXiaomi Pad 7 8/256 Gray|28900|1')
        await self.feed('/markup default fixed 1000')
        await self.feed('/markup phones percent 2')
        await self.feed('/test iPhone 17 256 Black')
        self.assertIn('86 700 ₽', self.texts()[-1])
        await self.feed('/test Xiaomi Pad 7 8/256 Gray')
        self.assertIn('29 900 ₽', self.texts()[-1])
        await self.feed('/markup phones off')
        await self.feed('/test iPhone 17')
        self.assertIn('85 000 ₽', self.texts()[-1])
        await self.feed('/markup phones clear')
        await self.feed('/test iPhone 17')
        self.assertIn('86 000 ₽', self.texts()[-1])
        await self.feed('/markup reset')
        await self.feed('/test iPhone 17')
        self.assertIn('85 000 ₽', self.texts()[-1])

    async def test_invalid_markup_and_unauthorized_commands_do_not_change_rules(self):
        await self.feed('/markup phones fixed 1500')
        before = self.store.markup_policy().to_data()
        version = self.store.get('pricing_version')
        for text in ('/markup phones fixed -10', '/markup phones percent NaN',
                     '/markup unknown fixed 50', '/markup phones fixed 10 extra'):
            await self.feed(text)
            self.assertIn('Наценка не изменена', self.texts()[-1])
        await self.feed('/markup reset', user_id=66)
        await self.feed('/markup reset', chat_type='group')
        self.assertEqual(self.store.markup_policy().to_data(), before)
        self.assertEqual(self.store.get('pricing_version'), version)

    async def test_markup_leaves_import_mode_and_menu_button_shows_help(self):
        await self.feed('/catalog')
        message = Message(message_id=9, date=datetime.now(timezone.utc), chat=Chat(id=55, type='private'))
        callback = CallbackQuery(id='markup-test', from_user=User(id=55, is_bot=False, first_name='Test'),
                                 chat_instance='instance', message=message, data='markup')
        await self.app.dp.feed_update(self.bot, Update(update_id=100, callback_query=callback))
        self.assertIn('/markup phones percent 2', self.texts()[-1])
        self.assertLess(len(self.texts()[-1]), 4000)
        await self.feed('iPhone 17|85000|1')
        self.assertEqual(self.store.products(), [])


if __name__ == '__main__':
    unittest.main()
