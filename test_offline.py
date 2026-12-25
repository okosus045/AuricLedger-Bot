"""Network-free unit checks of the distribution; no Telegram credentials or API calls."""
import asyncio
import importlib.util
import os
import pathlib
import sqlite3
import sys
import types
import unittest
from unittest.mock import patch


class _Filter:
    def __getattr__(self, _name):
        return self

    def __eq__(self, _other):
        return self

    def in_(self, _values):
        return self


class _Dispatcher:
    def __getattr__(self, _name):
        def register(*_args, **_kwargs):
            return lambda fn: fn
        return register


class _ForbiddenBot:
    def __init__(self, *_args, **_kwargs):
        raise AssertionError('Network bot construction forbidden in offline tests')


class _TelegramType:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _load_offline():
    aiogram = types.ModuleType('aiogram')
    aiogram.Bot, aiogram.Dispatcher, aiogram.F = _ForbiddenBot, _Dispatcher, _Filter()
    telegram_types = types.ModuleType('aiogram.types')
    for key in ('CallbackQuery', 'InlineKeyboardButton', 'InlineKeyboardMarkup', 'Message', 'ChatPermissions'):
        setattr(telegram_types, key, _TelegramType)
    source = pathlib.Path(__file__).with_name('auricledger.py')
    spec = importlib.util.spec_from_file_location('auricledger_offline', source)
    module = importlib.util.module_from_spec(spec)
    config = {'AURICLEDGER_DB_PATH': ':memory:'}
    for key in ('AURICLEDGER_BOT_TOKEN', 'AURICLEDGER_OWNER_IDS', 'AURICLEDGER_GROUP_IDS',
                'AURICLEDGER_ENABLE_POINT_GAMES', 'AURICLEDGER_ENABLE_GROUP_BROADCASTS',
                'AURICLEDGER_ENABLE_ANON_MESSAGES'):
        config[key] = ''
    with patch.dict(sys.modules, {'aiogram': aiogram, 'aiogram.types': telegram_types}), patch.dict(os.environ, config):
        spec.loader.exec_module(module)
    return module


class _Message:
    def __init__(self):
        self.replies = []

    async def reply(self, text, **_kwargs):
        self.replies.append(text)


class EconomyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = _load_offline()

    @classmethod
    def tearDownClass(cls):
        cls.bot.db.close()

    def setUp(self):
        self.bot.db.close()
        self.bot.db = sqlite3.connect(':memory:')
        self.bot.db.row_factory = sqlite3.Row
        self.bot.OWNER_IDS = set()
        self.bot.DEFAULT_GROUPS = []
        self.bot.init_db()

    def test_empty_defaults(self):
        self.assertEqual(self.bot.group_ids(), [])
        self.assertEqual(self.bot.db.execute('SELECT COUNT(*) FROM users').fetchone()[0], 0)
        for name in ('casino_enabled', 'mass_call_enabled', 'broadcast_enabled'):
            self.assertEqual(self.bot.S(name), '0')

    def test_no_default_privileged_users(self):
        self.assertFalse(self.bot.is_owner(101))
        self.assertEqual(self.bot.rank_of(101), 0)
        self.assertFalse(self.bot.has_perm(101, 'give'))

    def test_explicit_config(self):
        with patch.dict(os.environ, {'TEST_OWNER_IDS':'101, 202,101', 'TEST_GROUP_IDS':'-15,-16'}):
            self.assertEqual(self.bot.parse_id_env('TEST_OWNER_IDS'), {101,202})
            self.assertEqual(self.bot.parse_id_env('TEST_GROUP_IDS', negative=True), {-15,-16})
        for invalid in ('0','-1','a','1,',str(2**63)):
            with self.subTest(invalid=invalid), patch.dict(os.environ, {'TEST_OWNER_IDS':invalid}):
                with self.assertRaises(ValueError):
                    self.bot.parse_id_env('TEST_OWNER_IDS')

    def test_explicit_owner_init(self):
        self.bot.OWNER_IDS.add(101)
        self.bot.init_db()
        self.assertTrue(self.bot.is_owner(101))
        self.assertTrue(self.bot.has_perm(101, 'give'))
        self.assertFalse(self.bot.has_perm(202, 'give'))
        self.assertEqual(self.bot.rank_of(101), 1)

    def test_missing_token_rejected(self):
        for value in ('','not-a-token'):
            with self.subTest(value=value), patch.dict(os.environ, {'AURICLEDGER_BOT_TOKEN':value}):
                with self.assertRaises(RuntimeError):
                    self.bot.load_token()

    def test_main_fails_if_no_owner(self):
        with self.assertRaisesRegex(RuntimeError,'OWNER_IDS'):
            asyncio.run(self.bot.main())

    def test_amount_parser(self):
        valid = {'1':1,'2.5k':2500,'3m':3000000,'1e10':10**10,'9'*80:int('9'*80)}
        for src, expected in valid.items():
            self.assertEqual(self.bot.parse_amount(src),expected)
        for src in ('0','-1','1.2','abc','inf','nan','1e999999999','1e-999999999','1e120','9'*129):
            self.assertIsNone(self.bot.parse_amount(src),msg=src)

    def test_transfer_atomic(self):
        self.bot.add_balance(101,150)
        self.assertTrue(self.bot.transfer_balance(101,202,50))
        self.assertEqual(int(self.bot.get_user(101)['balance']),100)
        self.assertEqual(int(self.bot.get_user(202)['balance']),50)
        self.assertEqual(self.bot.db.execute('SELECT COUNT(*) FROM log WHERE action="transfer"').fetchone()[0],1)
        self.assertFalse(self.bot.transfer_balance(101,202,101))
        self.assertFalse(self.bot.transfer_balance(101,101,1))
        self.assertFalse(self.bot.transfer_balance(101,202,0))
        self.assertEqual(int(self.bot.get_user(101)['balance']),100)
        self.assertEqual(int(self.bot.get_user(202)['balance']),50)

    def test_transfer_rolls_back_if_credit_fails(self):
        self.bot.add_balance(101,100)
        self.bot.add_balance(202,10)
        original=self.bot._change_balance
        def fail_for_recipient(uid, amount):
            if uid==202:
                raise RuntimeError('simulated SQLite credit failure')
            return original(uid,amount)
        with patch.object(self.bot,'_change_balance',side_effect=fail_for_recipient):
            with self.assertRaises(RuntimeError):
                self.bot.transfer_balance(101,202,30)
        self.assertEqual(int(self.bot.get_user(101)['balance']),100)
        self.assertEqual(int(self.bot.get_user(202)['balance']),10)
        self.assertEqual(self.bot.db.execute('SELECT COUNT(*) FROM log').fetchone()[0],0)

    def test_large_balance_is_exact(self):
        amount=10**70 + 12345
        self.bot.add_balance(101,amount)
        self.assertTrue(self.bot.transfer_balance(101,202,amount-1))
        self.assertEqual(int(self.bot.get_user(101)['balance']),1)
        self.assertEqual(int(self.bot.get_user(202)['balance']),amount-1)
        self.bot.set_S('reward_amount',amount)
        self.assertEqual(self.bot.Si('reward_amount'),amount)

    def test_optional_modules_are_off(self):
        flags=(self.bot.POINT_GAMES_FLAG,self.bot.BROADCAST_FLAG,self.bot.ANON_FLAG)
        with patch.dict(os.environ,{k:'' for k in flags}):
            for k in flags: self.assertFalse(self.bot.optional_feature(k))
            for command in (self.bot.cmd_casino,self.bot.cmd_mass_call,self.bot.cmd_broadcast,self.bot.cmd_anon):
                msg=_Message()
                asyncio.run(command(msg,[]))
                self.assertEqual(len(msg.replies),1)
                self.assertIn('отключены',msg.replies[0])
            self.bot.OWNER_IDS.add(101)
            self.assertFalse(self.bot.panel_allowed(101,'casino'))
        self.assertEqual(self.bot.db.execute('SELECT COUNT(*) FROM log').fetchone()[0],0)

    def test_command_parse(self):
        self.assertEqual(self.bot.parse_command('?баланс'),('баланс',[]))
        self.assertEqual(self.bot.parse_command('?перевести 10k'),('перевести',['10k']))
        self.assertIsNone(self.bot.parse_command('hello'))
        self.assertEqual(self.bot.parse_duration(['3','дня','tail']),(259200,['tail']))

if __name__ == '__main__':
    unittest.main()
