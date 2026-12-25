import asyncio
import html
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from decimal import Decimal, InvalidOperation, localcontext

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

from aiogram import Bot, Dispatcher, F
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, ChatPermissions)


# Distribution configuration is environment-only; no installation identifiers are embedded.
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("AURICLEDGER_DB_PATH", str(BASE_DIR / "auricledger.db")))

def parse_id_env(name: str, *, negative: bool = False) -> set[int]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return set()
    try:
        ids = {int(part.strip()) for part in raw.split(",")}
    except ValueError:
        raise ValueError(f"{name}: expected comma-separated integer IDs") from None
    if not ids or any(abs(value) >= 2**63 or (value >= 0 if negative else value <= 0) for value in ids):
        raise ValueError(f"{name}: invalid ID sign or range")
    return ids

OWNER_IDS = parse_id_env("AURICLEDGER_OWNER_IDS")
DEFAULT_GROUPS = sorted(parse_id_env("AURICLEDGER_GROUP_IDS", negative=True))
CUR = "AL (игровые баллы)"

def optional_feature(name: str) -> bool:
    return os.environ.get(name, "") == "1"

POINT_GAMES_FLAG = "AURICLEDGER_ENABLE_POINT_GAMES"
BROADCAST_FLAG = "AURICLEDGER_ENABLE_GROUP_BROADCASTS"
ANON_FLAG = "AURICLEDGER_ENABLE_ANON_MESSAGES"

DEFAULT_SETTINGS = {
    "prefix": "?",
    "reward_amount": "10",
    "reward_batch": "100",
    "daily_amount": "50",
    "daily_enabled": "1",
    "casino_enabled": "0",
    "casino_min": "1000",
    "casino_chance": "0.001",
    "casino_win_mult": "1000",
    "casino_lose_frac": "0.999",
    "market_limit": "3",
    "mass_call_enabled": "0",
    "broadcast_enabled": "0",
    "credit_default_rate": "50",
    "credit_default_days": "7",
    "credit_default_penalty": "2",
    "credit_default_ban_days": "0",
    "credit_default_mute_days": "0",
}

PERMS = {
    "give": "Начислять валюту (?начислить)",
    "fine": "Штрафовать (?штраф)",
    "burn": "Сжигать валюту (?сжечь)",
    "ban": "Банить баланс (?бан)",
    "market_del": "Удалять чужие товары",
    "promote": "Повышать/понижать (?повысить/?понизить)",
    "set_reward": "Менять награду за сообщения",
    "set_daily": "Менять ежедневку",
    "set_casino": "Менять настройки казино",
    "manage_groups": "Управлять группами",
    "disputes": "Обрабатывать жалобы по сделкам (возвраты)",
    "mass_call": "Общий сбор (?общий сбор)",
    "broadcast": "Массовое сообщение (?сообщение)",
    "credit": "Управлять кредитами (?кредит)",
    "tax": "Управлять налогами группы (?налог)",
    "phrases": "Настраивать фразы (?фраза)",
}
DEFAULT_PERMS = {
    2: {"give": 1, "fine": 1, "burn": 1, "ban": 1, "market_del": 1, "promote": 1,
        "set_reward": 0, "set_daily": 0, "set_casino": 0, "manage_groups": 0, "disputes": 1, "mass_call": 0, "broadcast": 0, "credit": 1, "tax": 1,
"phrases": 0},
    3: {"give": 0, "fine": 0, "burn": 0, "ban": 0, "market_del": 1, "promote": 0,
        "set_reward": 0, "set_daily": 0, "set_casino": 0, "manage_groups": 0, "disputes": 0, "mass_call": 0, "broadcast": 0, "credit": 0, "tax": 0,
"phrases": 0},
}


def load_token() -> str:
    token = os.environ.get("AURICLEDGER_BOT_TOKEN", "").strip()
    if not token or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise RuntimeError("Set AURICLEDGER_BOT_TOKEN to your own Telegram BotFather token.")
    return token


def _adapt_big_int(v):
    """SQLite хранит int только до 64 бит; всё, что больше, пишем строкой (баланс и так TEXT)."""
    return v if -2**63 <= v < 2**63 else str(v)


sqlite3.register_adapter(int, _adapt_big_int)

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute('PRAGMA encoding = "UTF-8"')
db.execute("PRAGMA journal_mode=WAL")


def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT,
        balance TEXT NOT NULL DEFAULT '0',
        rank INTEGER NOT NULL DEFAULT 0,
        ban_until INTEGER NOT NULL DEFAULT 0,
        last_daily INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS groups(
        id INTEGER PRIMARY KEY,
        title TEXT,
        earn INTEGER NOT NULL DEFAULT 1,
        enabled INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS anon_draft(
        sender_id INTEGER PRIMARY KEY,
        target_id INTEGER NOT NULL,
        text TEXT NOT NULL,
        created_ts INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS user_group(
        user_id INTEGER, group_id INTEGER,
        msg_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(user_id, group_id)
    );
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY, value TEXT
    );
    CREATE TABLE IF NOT EXISTS perms(
        rank INTEGER, perm TEXT, allowed INTEGER,
        PRIMARY KEY(rank, perm)
    );
    CREATE TABLE IF NOT EXISTS market(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        seller_id INTEGER, seller_username TEXT,
        title TEXT, price TEXT
    );
    CREATE TABLE IF NOT EXISTS deals(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_title TEXT, price TEXT,
        buyer_id INTEGER, seller_id INTEGER,
        status TEXT NOT NULL DEFAULT 'open',
        created_ts INTEGER, updated_ts INTEGER
    );
    CREATE TABLE IF NOT EXISTS deal_messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        deal_id INTEGER NOT NULL,
        sender_id INTEGER NOT NULL,
        sender_name TEXT,
        sender_username TEXT,
        message_id INTEGER NOT NULL,
        message_type TEXT,
        text_content TEXT,
        caption TEXT,
        created_ts INTEGER
    );
    CREATE TABLE IF NOT EXISTS log(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER, actor INTEGER, target INTEGER,
        action TEXT, amount TEXT, note TEXT
    );
    CREATE TABLE IF NOT EXISTS group_taxes(
        group_id INTEGER PRIMARY KEY,
        amount TEXT NOT NULL,
        next_run_ts INTEGER NOT NULL,
        interval_seconds INTEGER NOT NULL DEFAULT 86400
    );
    CREATE TABLE IF NOT EXISTS group_tax_users(
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        amount TEXT,
        exempt INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(group_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS tax_notifications(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        scheduled_ts INTEGER NOT NULL,
        amount TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        attempted_ts INTEGER NOT NULL DEFAULT 0,
        UNIQUE(group_id, user_id, scheduled_ts)
    );
    CREATE TABLE IF NOT EXISTS credit_requests(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        amount TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_ts INTEGER NOT NULL,
        decided_ts INTEGER NOT NULL DEFAULT 0,
        decided_by INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS auctions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        seller_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        start_price TEXT NOT NULL DEFAULT '0',
        best_bid TEXT NOT NULL DEFAULT '0',
        best_bidder INTEGER NOT NULL DEFAULT 0,
        ends_ts INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        created_ts INTEGER NOT NULL,
        chat_id INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS kruzhki(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        head_id INTEGER UNIQUE NOT NULL,
        treasury INTEGER NOT NULL DEFAULT 0,
        points INTEGER NOT NULL DEFAULT 0,
        created_ts INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS kruzhok_members(
        user_id INTEGER PRIMARY KEY,
        kruzhok_id INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS phrases(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trigger TEXT UNIQUE NOT NULL,
        reply TEXT NOT NULL,
        amount TEXT NOT NULL DEFAULT '0'
    );
    CREATE TABLE IF NOT EXISTS anon(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_id INTEGER NOT NULL,
        target_id INTEGER NOT NULL,
        text TEXT NOT NULL,
        created_ts INTEGER NOT NULL,
        opened_by_owner INTEGER NOT NULL DEFAULT 0,
        msg_chat INTEGER NOT NULL DEFAULT 0,
        msg_id INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS phrase_uses(
        phrase_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        ts INTEGER NOT NULL,
        PRIMARY KEY(phrase_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS credits(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        principal TEXT NOT NULL,
        rate REAL NOT NULL,
        due_amount TEXT NOT NULL,
        due_ts INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        late_multiplier INTEGER NOT NULL DEFAULT 2,
        ban_days INTEGER NOT NULL DEFAULT 0,
        mute_days INTEGER NOT NULL DEFAULT 0,
        created_ts INTEGER NOT NULL,
        approved_by INTEGER NOT NULL DEFAULT 0,
        paid_ts INTEGER NOT NULL DEFAULT 0,
        overdue_ts INTEGER NOT NULL DEFAULT 0
    );
    """)
    group_cols = {r[1] for r in db.execute("PRAGMA table_info(groups)").fetchall()}
    if "enabled" not in group_cols:
        db.execute("ALTER TABLE groups ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")

    cols = {r[1] for r in db.execute("PRAGMA table_info(deal_messages)").fetchall()}
    for col, typ in (("sender_username", "TEXT"), ("message_type", "TEXT"), ("text_content", "TEXT"), ("caption", "TEXT")):
        if col not in cols:
            db.execute(f"ALTER TABLE deal_messages ADD COLUMN {col} {typ}")
    tax_cols = {r[1] for r in db.execute("PRAGMA table_info(group_taxes)").fetchall()}
    if "interval_seconds" not in tax_cols:
        db.execute(
            "ALTER TABLE group_taxes ADD COLUMN interval_seconds INTEGER NOT NULL DEFAULT 86400"
        )

    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    for rank, d in DEFAULT_PERMS.items():
        for p, a in d.items():
            db.execute("INSERT OR IGNORE INTO perms(rank,perm,allowed) VALUES(?,?,?)",
                       (rank, p, a))
    if db.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 0:
        for g in DEFAULT_GROUPS:
            db.execute("INSERT OR IGNORE INTO groups(id,title) VALUES(?,?)", (g, str(g)))
    for oid in OWNER_IDS:
        db.execute("INSERT OR IGNORE INTO users(id,rank) VALUES(?,1)", (oid,))
        db.execute("UPDATE users SET rank=1 WHERE id=?", (oid,))
    db.commit()


def S(key: str) -> str:
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else DEFAULT_SETTINGS[key]


def set_S(key: str, value):
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))
    db.commit()


def Si(key): return int(Decimal(S(key)))
def Sf(key): return float(S(key))


def touch_user(u):
    """Создаёт/обновляет запись о пользователе."""
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (u.id,))
    db.execute("UPDATE users SET username=?, name=? WHERE id=?",
               (u.username, u.full_name, u.id))
    db.commit()


def get_user(uid: int):
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def add_balance(uid: int, amount: int):
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        _change_balance(uid, amount)
        db.commit()
    except Exception:
        db.rollback()
        raise


def _change_balance(uid: int, amount: int) -> int:
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    row = db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()
    new_value = int(row["balance"] or "0") + int(amount)
    db.execute("UPDATE users SET balance=? WHERE id=?", (str(new_value), uid))
    return new_value


def transfer_balance(sender_id: int, recipient_id: int, amount: int) -> bool:
    if amount <= 0 or sender_id == recipient_id:
        return False
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (sender_id,))
        balance = int(db.execute(
            "SELECT balance FROM users WHERE id=?", (sender_id,)
        ).fetchone()["balance"] or "0")
        if balance < amount:
            db.rollback()
            return False
        _change_balance(sender_id, -amount)
        _change_balance(recipient_id, amount)
        db.execute(
            "INSERT INTO log(ts,actor,target,action,amount,note) VALUES(?,?,?,?,?,?)",
            (int(time.time()), sender_id, recipient_id, "transfer", str(amount), "")
        )
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def move_balance(sender_id: int, recipient_id: int, amount: int,
                 actor_id: int, action: str) -> bool:
    if amount <= 0:
        return False
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        _change_balance(sender_id, -amount)
        _change_balance(recipient_id, amount)
        db.execute(
            "INSERT INTO log(ts,actor,target,action,amount,note) VALUES(?,?,?,?,?,?)",
            (int(time.time()), actor_id, sender_id, action, str(amount), "")
        )
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def adjust_balance_if_funded(uid: int, required: int, amount: int) -> bool:
    if required < 0:
        return False
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
        balance = int(db.execute(
            "SELECT balance FROM users WHERE id=?", (uid,)
        ).fetchone()["balance"] or "0")
        if balance < required:
            db.rollback()
            return False
        _change_balance(uid, amount)
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise


def add_log(actor, target, action, amount=0, note=""):


    db.execute("INSERT INTO log(ts,actor,target,action,amount,note) VALUES(?,?,?,?,?,?)",
               (int(time.time()), actor, target, action, str(amount), note))
    db.commit()



def group_ids():
    return [int(r["id"]) for r in db.execute("SELECT id FROM groups ORDER BY id").fetchall()]


def is_allowed_group(chat_id: int) -> bool:
    return db.execute("SELECT 1 FROM groups WHERE id=?", (int(chat_id),)).fetchone() is not None


def is_group_enabled(chat_id: int) -> bool:
    row = db.execute("SELECT enabled FROM groups WHERE id=?", (int(chat_id),)).fetchone()
    return bool(row and row["enabled"])



async def groups_of_user(bot: Bot, uid: int) -> list:
    found = []
    for gid in group_ids():
        if await check_group_membership(bot, gid, uid) is True:
            found.append(gid)
    return found



def group_title(group_id: int) -> str:
    row = db.execute("SELECT title FROM groups WHERE id=?", (int(group_id),)).fetchone()
    return (row["title"] if row and row["title"] else str(group_id))


_MEMBER_CACHE = {}
_MEMBER_TTL = 15
_MEMBER_CACHE_MAX = 20000
_MEMBER_SEMAPHORE = asyncio.Semaphore(8)


def _member_status_active(member) -> bool:
    status = getattr(member, "status", None)
    return status in ("member", "administrator", "creator") or (
        status == "restricted" and bool(getattr(member, "is_member", False))
    )


def invalidate_member_cache(group_id: int = None, user_id: int = None):
    if group_id is None and user_id is None:
        _MEMBER_CACHE.clear()
        return
    for key in list(_MEMBER_CACHE):
        gid, uid = key
        if (group_id is None or gid == int(group_id)) and (user_id is None or uid == int(user_id)):
            _MEMBER_CACHE.pop(key, None)


async def check_group_membership(bot: Bot, group_id: int, user_id: int,
                                 force: bool = False, remember: bool = True,
                                 commit: bool = True):
    """True/False — достоверный ответ Telegram; None — временная ошибка API."""
    gid, uid = int(group_id), int(user_id)
    now = time.monotonic()
    key = (gid, uid)
    cached = _MEMBER_CACHE.get(key)
    if not force and cached and now - cached[1] < _MEMBER_TTL:
        return cached[0]

    try:
        async with _MEMBER_SEMAPHORE:
            member = await bot.get_chat_member(gid, uid)
        active = _member_status_active(member)
    except Exception as exc:
        # Ошибка API не означает выход участника. Не портим базу и не кешируем неизвестность.
        print(f"Проверка членства временно недоступна: group={gid}, user={uid}, error={exc!r}")
        return None

    _MEMBER_CACHE[key] = (active, now)
    if len(_MEMBER_CACHE) > _MEMBER_CACHE_MAX:
        cutoff = now - _MEMBER_TTL
        for old_key, (_, stamp) in list(_MEMBER_CACHE.items()):
            if stamp < cutoff:
                _MEMBER_CACHE.pop(old_key, None)
        if len(_MEMBER_CACHE) > _MEMBER_CACHE_MAX:
            for old_key in list(_MEMBER_CACHE)[:len(_MEMBER_CACHE) - _MEMBER_CACHE_MAX]:
                _MEMBER_CACHE.pop(old_key, None)

    if remember:
        if active:
            db.execute("INSERT OR IGNORE INTO user_group(user_id,group_id) VALUES(?,?)", (uid, gid))
        else:
            db.execute("DELETE FROM user_group WHERE user_id=? AND group_id=?", (uid, gid))
            db.execute(
                "UPDATE tax_notifications SET status='cancelled' "
                "WHERE user_id=? AND group_id=? AND status IN ('pending','claimed')",
                (uid, gid)
            )
        if commit:
            db.commit()
    return active


async def user_in_allowed_groups(bot: Bot, uid: int) -> bool:
    """Проверяет все подключённые группы; API-сбой не удаляет старые записи."""
    for gid in group_ids():
        result = await check_group_membership(bot, gid, uid)
        if result is True:
            return True
    return False


async def active_users_set(bot: Bot, group_id: int = None, force: bool = False):
    """Актуальные участники среди известных боту пользователей; API-проверки ограничены семафором."""
    if group_id is None:
        rows = db.execute(
            "SELECT DISTINCT ug.user_id, ug.group_id FROM user_group ug "
            "JOIN groups g ON g.id=ug.group_id ORDER BY ug.group_id, ug.user_id"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT user_id, group_id FROM user_group WHERE group_id=? ORDER BY user_id",
            (int(group_id),)
        ).fetchall()

    async def verify(row):
        uid, gid = int(row["user_id"]), int(row["group_id"])
        return uid if await check_group_membership(
            bot, gid, uid, force=force, commit=False
        ) is True else None

    checked = await asyncio.gather(*(verify(row) for row in rows))
    db.commit()
    return {uid for uid in checked if uid is not None}


async def refresh_group_membership(bot: Bot, group_id: int):
    return await active_users_set(bot, int(group_id), force=True)



async def ensure_group_member(bot: Bot, group_id: int, user_id: int) -> bool:
    return await check_group_membership(
        bot, group_id, user_id, force=True
    ) is True



def rank_of(uid: int) -> int:
    if uid in OWNER_IDS:
        return 1
    return get_user(uid)["rank"]


def is_owner(uid: int) -> bool:
    return uid in OWNER_IDS


def has_perm(uid: int, perm: str) -> bool:
    r = rank_of(uid)
    if r == 1:
        return True
    if r not in (2, 3):
        return False
    row = db.execute("SELECT allowed FROM perms WHERE rank=? AND perm=?", (r, perm)).fetchone()
    return bool(row and row["allowed"])


def to_int(s):
    """Строку -> int или None (без исключений)."""
    try:
        return int(str(s).strip())
    except (ValueError, TypeError):
        return None


def fmt(n) -> str:
    try:
        value = int(n)
    except Exception:
        value = 0
    return f"{value:,}".replace(",", " ")


def mention(u) -> str:
    username = (u["username"] or "").strip().lstrip("@")
    display = username or (u["name"] or str(u["id"]))
    return html.escape(display)


def mention_tag(u) -> str:
    username = (u["username"] or "").strip().lstrip("@")
    if username:
        return "@" + html.escape(username)
    display = (u["name"] or str(u["id"]))
    return html.escape(display)


def parse_command(text: str):
    """Возвращает (команда, [аргументы]) или None. Команда — первое слово после префикса."""
    prefix = S("prefix")
    if not text or not text.startswith(prefix):
        return None
    body = text[len(prefix):].strip()
    if not body:
        return None
    parts = body.split()
    return parts[0].lower(), parts[1:]


async def resolve_target(msg: Message, args: list):
    """Цель команды: ответ на сообщение, @username или числовой id. -> (uid, остаток аргументов)."""
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        if u.is_bot:
            return None, args
        touch_user(u)
        return u.id, args
    for i, a in enumerate(args):
        if a.startswith("@"):
            row = db.execute("SELECT id FROM users WHERE lower(username)=?",
                             (a[1:].lower(),)).fetchone()
            if row:
                return row["id"], args[:i] + args[i + 1:]
            return None, args
        if a.isdigit() and len(a) >= 6:
            return int(a), args[:i] + args[i + 1:]
    return None, args


def parse_amount(s: str):
    """Произвольное целое число с суффиксами k/m. Поддерживает очень большие суммы."""
    if s is None:
        return None
    raw = str(s).strip().lower().replace(" ", "")
    if len(raw) > 128:
        return None
    mult = Decimal(1)
    if raw.endswith("k"):
        mult = Decimal(1000)
        raw = raw[:-1]
    elif raw.endswith("m"):
        mult = Decimal(1000000)
        raw = raw[:-1]
    try:
        number = Decimal(raw)
        if not number.is_finite() or abs(number.as_tuple().exponent) > 120:
            return None
        with localcontext() as ctx:
            ctx.prec = max(
                28,
                len(number.as_tuple().digits) + max(0, -number.as_tuple().exponent) + 16,
            )
            value = number * mult
        if value <= 0 or not value.is_finite() or value.adjusted() > 119 or value != value.to_integral_value():
            return None
        return int(value)
    except (InvalidOperation, ValueError, OverflowError):
        return None


TIME_UNITS = {
    "с": 1, "сек": 1, "секунда": 1, "секунды": 1, "секунд": 1, "секунду": 1, "s": 1, "sec": 1,
    "м": 60, "мин": 60, "минута": 60, "минуты": 60, "минут": 60, "минуту": 60, "m": 60, "min": 60,
    "ч": 3600, "час": 3600, "часа": 3600, "часов": 3600, "h": 3600, "hour": 3600,
    "д": 86400, "день": 86400, "дня": 86400, "дней": 86400, "d": 86400, "day": 86400,
    "нед": 604800, "неделя": 604800, "недели": 604800, "недель": 604800, "неделю": 604800,
}


def parse_duration(args):
    """Разбирает время из списка слов: '3 дня', '20 секунд', '5м', '2 часа', '1 неделя'.
    Возвращает (секунды, остаток_аргументов) или (None, args)."""
    if not args:
        return None, args
    first = args[0].lower()
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)([а-яa-z]+)", first)
    if m and m.group(2) in TIME_UNITS:
        value = float(m.group(1).replace(",", "."))
        return int(value * TIME_UNITS[m.group(2)]), args[1:]
    if re.fullmatch(r"\d+(?:[.,]\d+)?", first) and len(args) >= 2:
        unit = args[1].lower()
        if unit in TIME_UNITS:
            value = float(first.replace(",", "."))
            return int(value * TIME_UNITS[unit]), args[2:]
    return None, args


def fmt_duration(seconds: int) -> str:
    seconds = int(seconds)
    if seconds <= 0:
        return "0 секунд"
    parts = []
    for div, forms in ((604800, ("неделя", "недели", "недель")),
                       (86400, ("день", "дня", "дней")),
                       (3600, ("час", "часа", "часов")),
                       (60, ("минута", "минуты", "минут")),
                       (1, ("секунда", "секунды", "секунд"))):
        if seconds >= div:
            n, seconds = divmod(seconds, div)
            d = n % 10
            dd = n % 100
            if 11 <= dd <= 14 or d >= 5 or d == 0:
                word = forms[2]
            elif d == 1:
                word = forms[0]
            else:
                word = forms[1]
            parts.append(f"{n} {word}")
        if len(parts) == 2:
            break
    return " ".join(parts)


def parse_percent(s: str):
    if s is None:
        return None
    raw = str(s).strip().replace("%", "").replace(",", ".")
    try:
        v = float(raw)
        return v if v >= 0 and v != float("inf") and v != float("-inf") else None
    except Exception:
        return None


COMMANDS = {}


def command(*names):
    def deco(fn):
        for n in names:
            COMMANDS[n] = fn
        return fn
    return deco


def banned(uid: int) -> int:
    """Сколько секунд осталось до конца бана баланса (0 если нет)."""
    left = get_user(uid)["ban_until"] - int(time.time())
    return max(0, left)


def fully_banned(uid: int) -> bool:
    """True, если пользователь забанен и боту с ним работать нельзя вообще
    (до тех пор, пока админ не выполнит ?разбан)."""
    if is_owner(uid):
        return False
    return banned(uid) > 0


@command("баланс", "мой")
async def cmd_balance(msg: Message, args):
    uid, _ = await resolve_target(msg, args)
    if uid is None:
        uid = msg.from_user.id
    u = get_user(uid)
    if uid != msg.from_user.id and not await user_in_allowed_groups(msg.bot, uid):
        return await msg.reply("Баланс доступен только участникам подключённых групп.")
    if uid == msg.from_user.id:
        await msg.reply(f"Ваш баланс: {fmt(u['balance'])} {CUR}.")
    else:
        await msg.reply(f"Баланс пользователя {mention(u)}: {fmt(u['balance'])} {CUR}.", parse_mode="HTML")


@command("ежедневка")
async def cmd_daily(msg: Message, args):
    if S("daily_enabled") != "1":
        return await msg.reply("Ежедневка сейчас выключена.")
    uid = msg.from_user.id
    left = banned(uid)
    if left:
        return await msg.reply(f"Ваш баланс заблокирован ещё на {left // 3600} ч.")
    now = int(time.time())
    amt = Si("daily_amount")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        u = get_user(uid)
        wait = u["last_daily"] + 86400 - now
        if wait > 0:
            db.rollback()
            return await msg.reply(
                f"Ежедневка уже получена. Следующая через {wait // 3600} ч {(wait % 3600) // 60} мин."
            )
        _change_balance(uid, amt)
        db.execute("UPDATE users SET last_daily=? WHERE id=?", (now, uid))
        db.commit()
    except Exception:
        db.rollback()
        raise
    await msg.reply(f"Ежедневная награда: +{fmt(amt)} {CUR}.")


@command("начислить")
async def cmd_give(msg: Message, args):
    if not has_perm(msg.from_user.id, "give"):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, rest = await resolve_target(msg, args)
    amt = parse_amount(rest[0]) if rest else None
    if uid is None or amt is None:
        return await msg.reply("Формат: ответьте на сообщение участника и напишите ?начислить 10k.")
    amt = amt
    add_balance(uid, amt)
    add_log(msg.from_user.id, uid, "give", amt)
    await msg.reply(f"Участнику {mention(get_user(uid))} начислено {fmt(amt)} {CUR}", parse_mode="HTML")


@command("перевести")
async def cmd_transfer(msg: Message, args):
    me = msg.from_user.id
    if banned(me):
        return await msg.reply("Ваш баланс заблокирован.")
    uid, rest = await resolve_target(msg, args)
    amt = parse_amount(rest[0]) if rest else None
    if uid is None or amt is None:
        return await msg.reply("Формат: ответом на сообщение — ?перевести 10k.")
    if banned(uid):
        return await msg.reply("Баланс этого участника заблокирован, перевод невозможен.")
    if uid == me:
        return await msg.reply("Нельзя переводить самому себе.")
    if not transfer_balance(me, uid, amt):
        return await msg.reply("Недостаточно средств.")
    await msg.reply(f"Участнику {mention(get_user(uid))} переведено {fmt(amt)} {CUR}", parse_mode="HTML")


@command("казино")
async def cmd_casino(msg: Message, args):
    """Казино и управление его настройками.

    Игра:
      ?казино 1000
      ?казино ставка 1000

    Настройки для админов с правом set_casino:
      ?казино мин 500
      ?казино шанс 5%
      ?казино множитель 2
      ?казино настройки 500 5% 2
      ?казино настройки   (показать текущие значения)
    """
    if not optional_feature(POINT_GAMES_FLAG):
        return await msg.reply("Игры со ставками игровых баллов отключены.")
    me = msg.from_user.id
    sub = args[0].lower() if args else ""

    if sub in ("мин", "минимум", "минимальная"):
        if not has_perm(me, "set_casino"):
            return await msg.reply("У вас нет прав на изменение настроек казино.")
        if len(args) < 2:
            return await msg.reply(f"Текущая минимальная ставка: {fmt(Si('casino_min'))} {CUR}. Укажите новую сумму после команды.")
        value = parse_amount(args[1])
        if value is None or value < 1:
            return await msg.reply("Минимальная ставка должна быть больше нуля.")
        set_S("casino_min", value)
        return await msg.reply(f"Минимальная ставка казино установлена: {fmt(value)} {CUR}.")

    if sub in ("шанс", "шансвыигрыша"):
        if not has_perm(me, "set_casino"):
            return await msg.reply("У вас нет прав на изменение настроек казино.")
        if len(args) < 2:
            return await msg.reply(f"Текущий шанс выигрыша: {Sf('casino_chance'):g}%. Укажите новый процент после команды.")
        value = parse_percent(args[1])
        if value is None or value < 0 or value > 100:
            return await msg.reply("Шанс должен находиться в пределах от 0% до 100%.")
        set_S("casino_chance", value)
        return await msg.reply(f"Шанс выигрыша установлен: {value:g}%.")

    if sub in ("множитель", "множ", "мульт"):
        if not has_perm(me, "set_casino"):
            return await msg.reply("У вас нет прав на изменение настроек казино.")
        if len(args) < 2:
            return await msg.reply(f"Текущий множитель: ×{Si('casino_win_mult')}. Укажите новый множитель после команды.")
        value = parse_amount(args[1])
        if value is None or value < 1:
            return await msg.reply("Множитель должен быть больше нуля.")
        set_S("casino_win_mult", value)
        return await msg.reply(f"Множитель выигрыша установлен: ×{value}.")

    if sub == "настройки":
        if not has_perm(me, "set_casino"):
            return await msg.reply("У вас нет прав на изменение настроек казино.")
        if len(args) == 1:
            return await msg.reply(
                "Настройки казино\n"
                f"Минимальная ставка: {fmt(Si('casino_min'))} {CUR}\n"
                f"Шанс выигрыша: {Sf('casino_chance'):g}%\n"
                f"Множитель: ×{Si('casino_win_mult')}"
            )
        if len(args) < 4:
            return await msg.reply("Укажите минимальную ставку, шанс и множитель.")
        value_min = parse_amount(args[1])
        value_chance = parse_percent(args[2])
        value_mult = parse_amount(args[3])
        if value_min is None or value_min < 1:
            return await msg.reply("Минимальная ставка должна быть больше нуля.")
        if value_chance is None or not 0 <= value_chance <= 100:
            return await msg.reply("Шанс должен находиться в пределах от 0% до 100%.")
        if value_mult is None or value_mult < 1:
            return await msg.reply("Множитель должен быть больше нуля.")
        set_S("casino_min", value_min)
        set_S("casino_chance", value_chance)
        set_S("casino_win_mult", value_mult)
        return await msg.reply(
            "Настройки казино сохранены.\n"
            f"Минимальная ставка: {fmt(value_min)} {CUR}\n"
            f"Шанс выигрыша: {value_chance:g}%\n"
            f"Множитель: ×{value_mult}"
        )

    if sub == "ставка":
        args = args[1:]
    if not args:
        return await msg.reply("Формат: ?казино 1000 (ставка) или ?казино ставка 1000.")

    if S("casino_enabled") != "1":
        return await msg.reply("Казино сейчас закрыто.")
    if banned(me):
        return await msg.reply("Ваш баланс заблокирован.")
    bet = parse_amount(args[0]) if args else None
    mn = Si("casino_min")
    if bet is None or bet < mn:
        return await msg.reply(f"Минимальная ставка казино — {fmt(mn)} {CUR}.")
    if int(get_user(me)["balance"]) < bet:
        return await msg.reply("Недостаточно средств.")
    chance = Sf("casino_chance")
    if random.random() * 100 < chance:
        win = bet * Si("casino_win_mult")
        if not adjust_balance_if_funded(me, bet, win - bet):
            return await msg.reply("Недостаточно средств.")
        add_log(me, me, "casino_win", win)
        await msg.reply(f"Вы выиграли {fmt(win)} {CUR}.")
    else:
        factor = Decimal(S("casino_lose_frac"))
        with localcontext() as ctx:
            ctx.prec = max(28, len(str(bet)) + len(factor.as_tuple().digits) + 8)
            lost = int(Decimal(bet) * factor)
        if not adjust_balance_if_funded(me, bet, -lost):
            return await msg.reply("Недостаточно средств.")
        add_log(me, me, "casino_lose", lost)
        await msg.reply(f"Вы проиграли {fmt(lost)} {CUR}.")


@command("штраф")
async def cmd_fine(msg: Message, args):
    me = msg.from_user.id
    if not has_perm(me, "fine"):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, rest = await resolve_target(msg, args)
    amt = parse_amount(rest[0]) if rest else None
    if uid is None or amt is None:
        return await msg.reply("Формат: ответом на сообщение — ?штраф 10k.")
    if rank_of(uid) != 0 and rank_of(uid) <= rank_of(me) and not is_owner(me):
        return await msg.reply("Нельзя штрафовать равного или старшего по рангу.")
    if is_owner(uid) and not is_owner(me):
        return await msg.reply("Нельзя штрафовать владельца.")
    move_balance(uid, me, amt, me, "fine")
    await msg.reply(f"Участник {mention(get_user(uid))} оштрафован на {fmt(amt)} {CUR}", parse_mode="HTML")


@command("сжечь")
async def cmd_burn(msg: Message, args):
    """Сжигание личного баланса или процент всех пользователей, кроме владельцев."""
    me = msg.from_user.id
    if not has_perm(me, "burn"):
        return await msg.reply("У вас нет прав на эту команду.")

    if args and args[0].lower() in ("все", "всё", "all") and len(args) >= 2 and args[1].endswith("%"):
        if not is_owner(me):
            return await msg.reply("Массовое сжигание доступно только владельцу.")
        pct = parse_percent(args[1])
        if pct is None or pct <= 0 or pct > 100:
            return await msg.reply("Процент должен быть от 0.01 до 100.")
        rows = db.execute("SELECT id,balance FROM users WHERE id NOT IN (%s)" % ",".join("?" for _ in OWNER_IDS), tuple(OWNER_IDS)).fetchall()
        total = 0
        count = 0
        for row in rows:
            amount = int(row["balance"] or "0") * int(round(pct * 10000)) // 1000000
            if amount > 0:
                add_balance(row["id"], -amount)
                total += amount
                count += 1
        add_log(me, None, "burn_all_percent", total, f"{pct}% у {count} пользователей")
        return await msg.reply(f"Сожжено {fmt(total)} {CUR} у {count} пользователей. Владельцы не затронуты.")

    uid, rest = await resolve_target(msg, args)
    if uid is None and not (msg.reply_to_message or any(a.startswith("@") for a in args)):
        uid = me
        rest = args
    elif uid is None:
        return await msg.reply("Участник не найден. Укажите цель ответом на сообщение или через @username.")
    if not rest:
        return await msg.reply("Формат: ?сжечь 1000 или ?сжечь все 10%.")
    if uid != me and not is_owner(me):
        if is_owner(uid):
            return await msg.reply("Нельзя сжигать деньги у владельца.")
        if rank_of(uid) != 0 and rank_of(uid) <= rank_of(me):
            return await msg.reply("Нельзя сжигать деньги у равного или старшего по рангу.")
    amount = parse_amount(rest[0])
    if amount is None:
        return await msg.reply("Сумма должна быть положительным числом. Можно использовать k и m.")
    bal = int(get_user(uid)["balance"])
    amount = min(amount, max(0, bal))
    if amount <= 0:
        return await msg.reply("На балансе нет средств для сжигания.")
    add_balance(uid, -amount)
    add_log(me, uid, "burn", amount)
    target = "вашего баланса" if uid == me else f"баланса {mention(get_user(uid))}"
    await msg.reply(f"Сожжено {fmt(amount)} {CUR} с {target}.", parse_mode="HTML")


@command("бан", "забанить", "забан")
async def cmd_ban(msg: Message, args):
    """?бан [баланса] время — ответом или @юзер. Время: 3 дня, 20 секунд, 5м, 2 часа...
    Без "баланса" — реальный бан в группах ТГ (+ блокировка баланса). С "баланса" — только баланс."""
    me = msg.from_user.id
    if not has_perm(me, "ban"):
        return await msg.reply("У вас нет прав на эту команду.")
    scope_balance = bool(args) and args[0].lower() in ("баланса", "баланс")
    if scope_balance:
        args = args[1:]
    uid, rest = await resolve_target(msg, args)
    seconds, _ = parse_duration(rest)
    if uid is None or seconds is None or seconds <= 0:
        return await msg.reply("Формат: ответом на сообщение — ?бан 3 дня / ?бан 20 секунд / ?бан баланса 2 часа. ?разбан — снять.")
    if not is_owner(me) and (is_owner(uid) or (rank_of(uid) != 0 and rank_of(uid) <= rank_of(me))):
        return await msg.reply("Нельзя банить равного или старшего по рангу.")
    until = int(time.time()) + seconds
    db.execute("UPDATE users SET ban_until=? WHERE id=?", (until, uid))
    db.commit()
    add_log(me, uid, "ban", seconds, "баланс" if scope_balance else "баланс+тг")
    if scope_balance:
        return await msg.reply(f"Баланс {mention(get_user(uid))} заблокирован на {fmt_duration(seconds)}.", parse_mode="HTML")
    failed, last_err = 0, ""
    for gid in group_ids():
        try:
            await msg.bot.ban_chat_member(gid, uid, until_date=until)
        except Exception as e:
            failed += 1
            last_err = str(e)
            print(f"Не удалось забанить {uid} в {gid}: {e!r}")
    note = "" if not failed else f" (не удалось в {failed} группах — {html.escape(last_err)}. Проверьте, что бот админ с правом «Блокировать участников»)"
    await msg.reply(
        f"{mention(get_user(uid))} забанен: исключён из групп и заблокирован на балансе на {fmt_duration(seconds)}. "
        f"Бот не будет работать с этим пользователем, пока не выполнят ?разбан.{note}",
        parse_mode="HTML"
    )


@command("разбан", "разбанить", "unban")
async def cmd_unban(msg: Message, args):
    if not has_perm(msg.from_user.id, "ban"):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, _ = await resolve_target(msg, args)
    if uid is None:
        return await msg.reply("Ответьте на сообщение участника или укажите @юзер.")
    db.execute("UPDATE users SET ban_until=0 WHERE id=?", (uid,))
    db.commit()
    failed = 0
    for gid in group_ids():
        try:
            await msg.bot.unban_chat_member(gid, uid, only_if_banned=True)
        except Exception as e:
            failed += 1
            print(f"Не удалось разбанить {uid} в {gid}: {e!r}")
    note = "" if not failed else f" (не удалось снять бан в {failed} группах тг — проверьте права бота)"
    await msg.reply(f"Бан {mention(get_user(uid))} снят. Бот снова работает с этим пользователем.{note}", parse_mode="HTML")


@command("мут")
async def cmd_mute(msg: Message, args):
    me = msg.from_user.id
    if not has_perm(me, "ban"):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, rest = await resolve_target(msg, args)
    seconds, _ = parse_duration(rest)
    if uid is None or seconds is None or seconds <= 0:
        return await msg.reply("Формат: ответом на сообщение — ?мут 20 минут / ?мут 3 дня.")
    if not is_owner(me) and (is_owner(uid) or (rank_of(uid) != 0 and rank_of(uid) <= rank_of(me))):
        return await msg.reply("Нельзя мутить равного или старшего по рангу.")
    until = int(time.time()) + seconds
    failed, last_err = 0, ""
    for gid in group_ids():
        try:
            await msg.bot.restrict_chat_member(gid, uid, permissions=ChatPermissions(can_send_messages=False), until_date=until)
        except Exception as e:
            failed += 1
            last_err = str(e)
            print(f"Не удалось замутить {uid} в {gid}: {e!r}")
    add_log(me, uid, "mute", seconds)
    note = "" if not failed else f" (не удалось в {failed} группах — {html.escape(last_err)}. Проверьте, что бот админ с правом «Блокировать участников»)"
    await msg.reply(f"{mention(get_user(uid))} в муте на {fmt_duration(seconds)}.{note}", parse_mode="HTML")


@command("размут")
async def cmd_unmute(msg: Message, args):
    me = msg.from_user.id
    if not has_perm(me, "ban"):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, _ = await resolve_target(msg, args)
    if uid is None:
        return await msg.reply("Ответьте на сообщение участника или укажите @юзер.")
    perms = ChatPermissions(can_send_messages=True, can_send_media_messages=True,
                            can_send_other_messages=True, can_add_web_page_previews=True)
    for gid in group_ids():
        try:
            await msg.bot.restrict_chat_member(gid, uid, permissions=perms)
        except Exception as e:
            print(f"Не удалось размутить {uid} в {gid}: {e!r}")
    add_log(me, uid, "unmute", 0)
    await msg.reply(f"Мут с {mention(get_user(uid))} снят.", parse_mode="HTML")





@command("топ", "рейтинг", "лидеры")
async def cmd_top(msg: Message, args):
    """?топ — группа; ?топ всех — все группы; ?топ слив — самые большие слитые суммы в казино."""
    sub = args[0].lower() if args else ""

    if sub in ("слив", "слива", "казино"):
        me = msg.from_user.id
        rest = args[1:]
        act = rest[0].lower() if rest else ""
        private = msg.chat.type == "private"


        if act in ("убрать", "скрыть", "вернуть"):
            if not (is_owner(me) and private):
                return await msg.reply("Убирать людей из топа слива могут только владельцы в личке бота.")
            hide = act != "вернуть"
            src, dst = ("casino_lose", "casino_lose_hidden") if hide else ("casino_lose_hidden", "casino_lose")
            who = rest[1:]
            if who and who[0].lower() in ("все", "всех", "всё"):
                n = db.execute("UPDATE log SET action=? WHERE action=?", (dst, src)).rowcount
                db.commit()
                return await msg.reply(f"Готово: {'убраны из топа' if hide else 'возвращены в топ'} все ({n} записей).")
            target, _ = await resolve_target(msg, who)
            if target is None:
                return await msg.reply("Формат: ?топ слив убрать @юзер (или id) / ?топ слив убрать все / ?топ слив вернуть @юзер")
            n = db.execute("UPDATE log SET action=? WHERE action=? AND actor=?", (dst, src, target)).rowcount
            db.commit()
            return await msg.reply(f"Готово: {mention(get_user(target))} {'убран из топа слива' if hide else 'возвращён в топ слива'} ({n} записей).", parse_mode="HTML")

        members = (
            await active_users_set(msg.bot, force=True)
            if private else await active_users_set(msg.bot, msg.chat.id, force=True)
        )
        sums = {}
        for r in db.execute("SELECT actor, amount FROM log WHERE action='casino_lose'"):
            if r["actor"] not in members:
                continue
            try:
                sums[r["actor"]] = sums.get(r["actor"], 0) + int(r["amount"])
            except (TypeError, ValueError):
                pass
        rows = [{"id": k, "lost": v} for k, v in sorted(sums.items(), key=lambda kv: kv[1], reverse=True)[:10]]
        if not rows:
            return await msg.reply("Пока никто не слил в казино.")
        lines = []
        for i, r in enumerate(rows, 1):
            u = get_user(r["id"])
            lines.append(f"{i}. {mention(u)} — {fmt(r['lost'])} {CUR}")
        title = "Топ слива (все группы):" if private else "Топ слива (эта группа):"
        return await msg.reply(title + "\n" + "\n".join(lines), parse_mode="HTML")

    if sub in ("всех", "вся", "все"):
        scope_all = True
    elif msg.chat.type == "private":
        scope_all = True
    else:
        scope_all = False

    if scope_all:
        active_ids = set()
        for gid in group_ids():
            active_ids.update(await refresh_group_membership(msg.bot, gid))
        if not active_ids:
            return await msg.reply("Пока никого нет в топе.")
        placeholders = ",".join("?" for _ in active_ids)
        rows = db.execute(f"SELECT * FROM users WHERE id IN ({placeholders})", tuple(active_ids)).fetchall()
        title = "Рейтинг по балансу: все группы"
    else:
        active_ids = await refresh_group_membership(msg.bot, msg.chat.id)
        if not active_ids:
            return await msg.reply("Пока никого нет в топе.")
        placeholders = ",".join("?" for _ in active_ids)
        rows = db.execute(f"SELECT * FROM users WHERE id IN ({placeholders})", tuple(active_ids)).fetchall()
        title = "Рейтинг по балансу: эта группа"
    rows = sorted(rows, key=lambda r: int(r["balance"] or "0"), reverse=True)[:10]
    if not rows:
        return await msg.reply("Пока никого нет в топе.")

    def plain_name(r):
        username = (r["username"] or "").strip().lstrip("@")
        return username or (r["name"] or str(r["id"]))

    lines = [f"{i}. {plain_name(r)} — {fmt(r['balance'])} {CUR}" for i, r in enumerate(rows, 1)]
    await msg.reply(title + ":\n" + "\n".join(lines))


def group_tax_amount(group_id: int, user_id: int):
    row = db.execute(
        "SELECT amount, exempt FROM group_tax_users WHERE group_id=? AND user_id=?",
        (group_id, user_id)
    ).fetchone()
    if row and row["exempt"]:
        return None
    if row and row["amount"] is not None:
        return int(row["amount"])
    row = db.execute("SELECT amount FROM group_taxes WHERE group_id=?", (group_id,)).fetchone()
    return int(row["amount"]) if row else None





@command("налог")
async def cmd_tax(msg: Message, args):
    me = msg.from_user.id
    if not has_perm(me, "tax"):
        return await msg.reply("У вас нет прав на управление налогами.")
    private = msg.chat.type == "private"
    if private:
        if args and args[0].lower() in ("группы", "список"):
            groups = db.execute("SELECT id,title FROM groups ORDER BY title").fetchall()
            if not groups:
                return await msg.reply("Подключённых групп нет.")
            return await msg.reply(
                "Выберите группу и укажите её ID в команде:\n" +
                "\n".join(f"{r['id']} — {r['title'] or r['id']}" for r in groups) +
                "\n\nПример: ?налог <id> 200"
            )
        selected_id = to_int(args[0]) if args else None
        if selected_id not in group_ids():
            return await msg.reply(
                "В личке сначала выберите группу по ID. Список: ?налог группы\n"
                "Примеры: ?налог <id> информация; "
                "?налог <id> 200; "
                "?налог <id> убрать."
            )
        group_id = selected_id
        args = args[1:]
    else:
        if msg.chat.type not in ("group", "supergroup"):
            return await msg.reply("Управлять налогом можно только в личке или подключённой группе.")
        if not is_allowed_group(msg.chat.id):
            return await msg.reply("Эта группа не подключена к AuricLedger.")
        group_id = msg.chat.id

    sub = args[0].lower() if args else ""

    if sub in ("информация", "инфо"):
        current = db.execute(
            "SELECT amount,next_run_ts,interval_seconds FROM group_taxes WHERE group_id=?",
            (group_id,)
        ).fetchone()
        if not current:
            return await msg.reply("Налог для этой группы не установлен.")
        personal_count = db.execute(
            "SELECT COUNT(*) FROM group_tax_users WHERE group_id=? AND amount IS NOT NULL AND exempt=0",
            (group_id,)
        ).fetchone()[0]
        exempt_count = db.execute(
            "SELECT COUNT(*) FROM group_tax_users WHERE group_id=? AND exempt=1",
            (group_id,)
        ).fetchone()[0]
        left = max(0, int(current["next_run_ts"]) - int(time.time()))
        return await msg.reply(
            f"Налог группы: {fmt(current['amount'])} {CUR} каждые "
            f"{fmt_duration(current['interval_seconds'])}.\n"
            f"Индивидуальных ставок: {personal_count}.\n"
            f"Освобождено участников: {exempt_count}.\n"
            f"До следующего списания: {fmt_duration(left)}."
        )

    if sub in ("убрать", "снять", "отключить"):
        db.execute("DELETE FROM group_taxes WHERE group_id=?", (group_id,))
        db.commit()
        add_log(me, None, "tax_remove", 0, str(group_id))
        return await msg.reply("Налог этой группы отключён. Индивидуальные ставки и освобождения сохранены.")

    if sub == "время":
        duration, rest = parse_duration(args[1:])
        if duration is None or rest or duration < 60:
            return await msg.reply(
                "Формат: ?налог время 12h, ?налог время 30m или ?налог время 1d. "
                "Минимальный интервал — 1 минута."
            )
        current = db.execute(
            "SELECT amount FROM group_taxes WHERE group_id=?", (group_id,)
        ).fetchone()
        if not current:
            return await msg.reply("Сначала установите сумму налога для этой группы.")
        next_run = int(time.time()) + duration
        db.execute(
            "UPDATE group_taxes SET interval_seconds=?,next_run_ts=? WHERE group_id=?",
            (duration, next_run, group_id)
        )
        db.commit()
        add_log(me, None, "tax_interval_set", duration, str(group_id))
        return await msg.reply(
            f"Интервал налога для этой группы установлен: {fmt_duration(duration)}. "
            f"Следующее списание через {fmt_duration(duration)}."
        )

    if sub == "установить":
        target, rest = await resolve_target(msg, args[1:])
        amount = parse_amount(rest[0]) if rest else None
        if target is None or amount is None:
            return await msg.reply("Формат: ответьте на сообщение: ?налог установить 150, либо ?налог установить @username 150.")
        if not await ensure_group_member(msg.bot, group_id, target):
            return await msg.reply("Пользователь не найден среди участников этой группы.")
        db.execute(
            "INSERT INTO group_tax_users(group_id,user_id,amount,exempt) VALUES(?,?,?,0) "
            "ON CONFLICT(group_id,user_id) DO UPDATE SET amount=excluded.amount, exempt=0",
            (group_id, target, str(amount))
        )
        db.commit()
        add_log(me, target, "tax_personal_set", amount, str(group_id))
        return await msg.reply(
            f"Индивидуальный налог для {mention(get_user(target))}: {fmt(amount)} {CUR} каждые 24 часа.",
            parse_mode="HTML"
        )

    if sub == "освободить":
        target, _ = await resolve_target(msg, args[1:])
        if target is None:
            return await msg.reply("Формат: ответьте на сообщение: ?налог освободить, либо ?налог освободить @username.")
        if not await ensure_group_member(msg.bot, group_id, target):
            return await msg.reply("Пользователь не найден среди участников этой группы.")
        db.execute(
            "INSERT INTO group_tax_users(group_id,user_id,amount,exempt) VALUES(?,?,NULL,1) "
            "ON CONFLICT(group_id,user_id) DO UPDATE SET amount=NULL, exempt=1",
            (group_id, target)
        )
        db.commit()
        add_log(me, target, "tax_exempt", 0, str(group_id))
        return await msg.reply(f"{mention(get_user(target))} освобождён от налога в этой группе.", parse_mode="HTML")

    amount = parse_amount(args[0]) if args else None
    interval = 86400
    if len(args) > 1:
        interval, rest = parse_duration(args[1:])
        if interval is None or rest or interval < 60:
            amount = None
    if amount is None:
        current = db.execute(
            "SELECT amount,next_run_ts,interval_seconds FROM group_taxes WHERE group_id=?",
            (group_id,)
        ).fetchone()
        if current:
            left = max(0, int(current["next_run_ts"]) - int(time.time()))
            return await msg.reply(
                f"Налог группы: {fmt(current['amount'])} {CUR} каждые "
                f"{fmt_duration(current['interval_seconds'])}. "
                f"Следующее списание через {fmt_duration(left)}."
            )
        return await msg.reply(
            "Формат: ?налог 200 [интервал] — установить налог группы.\n"
            "?налог 200 12h — списывать каждые 12 часов.\n"
            "?налог время 30m — изменить интервал действующего налога.\n"
            "?налог убрать — отключить налог.\n"
            "?налог установить 150 — индивидуальная ставка ответом или через @.\n"
            "?налог освободить — освобождение ответом или через @."
            + ("\nВ личке перед действием укажите ID группы: ?налог <id> 200."
               if private else "")
        )
    now = int(time.time())
    db.execute(
        "INSERT INTO group_taxes(group_id,amount,next_run_ts,interval_seconds) VALUES(?,?,?,?) "
        "ON CONFLICT(group_id) DO UPDATE SET amount=excluded.amount,"
        "next_run_ts=excluded.next_run_ts,interval_seconds=excluded.interval_seconds",
        (group_id, str(amount), now + interval, interval)
    )
    db.commit()
    add_log(me, None, "tax_group_set", amount, str(group_id))
    return await msg.reply(
        f"Налог для этой группы установлен: {fmt(amount)} {CUR} "
        f"каждые {fmt_duration(interval)}. "
        "Он не затрагивает участников других групп."
    )


@command("балансы")
async def cmd_balances(msg: Message, args):
    if rank_of(msg.from_user.id) not in (1, 2, 3):
        return await msg.reply("Просматривать списки балансов могут только администраторы.")

    if msg.chat.type in ("group", "supergroup"):
        if not is_allowed_group(msg.chat.id):
            return await msg.reply("Эта группа не подключена к AuricLedger.")
        mode = args[0].lower() if args else "группа"
        if mode == "минус" and len(args) > 1 and args[1].lower() == "группа":
            mode = "минус группа"
        if mode not in ("группа", "минус", "минус группа"):
            return await msg.reply(
                "В группе используйте ?балансы, ?балансы группа или ?балансы минус."
            )
        valid_ids = await active_users_set(msg.bot, msg.chat.id, force=True)
        rows = []
        if valid_ids:
            placeholders = ",".join("?" for _ in valid_ids)
            rows = db.execute(
                f"SELECT * FROM users WHERE id IN ({placeholders})", tuple(valid_ids)
            ).fetchall()
        if mode in ("минус", "минус группа"):
            rows = [r for r in rows if int(r["balance"] or "0") < 0]
            title = "Участники с задолженностью в этой группе"
        else:
            title = "Балансы участников этой группы"
        rows = sorted(
            rows,
            key=lambda r: (int(r["balance"] or "0"), -int(r["id"])),
            reverse=mode == "группа",
        )
        if not rows:
            return await msg.reply(
                "В этой группе нет участников с отрицательным балансом."
                if mode in ("минус", "минус группа")
                else "В этой группе пока нет действующих участников."
            )
        body = [title, ""]
        body.extend(
            f"{i}. {mention(u)} — {fmt(u['balance'])} {CUR}"
            for i, u in enumerate(rows, 1)
        )
        return await _send_html_chunks(msg.bot, msg.chat.id, "\n".join(body))

    if msg.chat.type != "private":
        return await msg.reply("Команда доступна в личке или в подключённой группе.")

    mode = args[0].lower() if args else ""
    if mode not in ("", "минус"):
        return await msg.reply("Формат: ?балансы или ?балансы минус.")

    valid_ids = await active_users_set(msg.bot, force=True)
    rows = []
    if valid_ids:
        placeholders = ",".join("?" for _ in valid_ids)
        rows = db.execute(
            f"SELECT * FROM users WHERE id IN ({placeholders})", tuple(valid_ids)
        ).fetchall()
    if mode == "минус":
        rows = [r for r in rows if int(r["balance"] or "0") < 0]
        title = "Участники с отрицательным балансом"
    else:
        title = "Балансы участников подключённых групп"
    rows = sorted(rows, key=lambda r: (int(r["balance"] or "0"), -int(r["id"])), reverse=True)
    if not rows:
        return await msg.answer(
            "Участников с отрицательным балансом нет."
            if mode == "минус" else "Сейчас нет действующих участников подключённых групп."
        )
    body = [title, ""]
    body.extend(
        f"{i}. {mention(u)} — {fmt(u['balance'])} {CUR}"
        for i, u in enumerate(rows, 1)
    )
    await _send_html_chunks(msg.bot, msg.chat.id, "\n".join(body))




async def process_due_taxes(bot: Bot, now=None):
    now = int(time.time()) if now is None else int(now)
    due_groups = db.execute(
        "SELECT gt.group_id,gt.next_run_ts,gt.interval_seconds "
        "FROM group_taxes gt JOIN groups g ON g.id=gt.group_id "
        "WHERE gt.next_run_ts<=? ORDER BY gt.next_run_ts",
        (now,)
    ).fetchall()
    processed = []

    for tax in due_groups:
        group_id = int(tax["group_id"])
        scheduled_ts = int(tax["next_run_ts"])
        interval = max(60, int(tax["interval_seconds"] or 86400))

        # Выключенная/удалённая группа не начисляет налоги. Переносим срок, чтобы
        # после повторного включения не возникло массового списания пропущенных периодов.
        if not is_group_enabled(group_id):
            db.execute(
                "UPDATE group_taxes SET next_run_ts=? WHERE group_id=? AND next_run_ts=?",
                (now + interval, group_id, scheduled_ts)
            )
            db.commit()
            continue

        # Все сетевые запросы выполняются ДО транзакции. True — участник,
        # False — достоверно вышел, None — Telegram временно не ответил.
        member_rows = db.execute(
            "SELECT user_id FROM user_group WHERE group_id=? ORDER BY user_id",
            (group_id,)
        ).fetchall()
        async def verify_tax_member(row):
            uid = int(row["user_id"])
            status = await check_group_membership(
                bot, group_id, uid, force=True, remember=True, commit=False
            )
            return uid, status

        verification = await asyncio.gather(
            *(verify_tax_member(row) for row in member_rows)
        )
        eligible = [uid for uid, status in verification if status is True]
        has_unknown_members = any(status is None for _, status in verification)
        db.commit()

        # Если Telegram не подтвердил хотя бы одного человека, переносим весь цикл.
        # Это не позволяет списать налог частично и потерять налог у тех, кого API не проверил.
        if has_unknown_members:
            db.execute(
                "UPDATE group_taxes SET next_run_ts=? WHERE group_id=? AND next_run_ts=?",
                (now + 60, group_id, scheduled_ts)
            )
            db.commit()
            continue

        db.execute("BEGIN IMMEDIATE")
        try:
            current = db.execute(
                "SELECT next_run_ts,interval_seconds FROM group_taxes WHERE group_id=?",
                (group_id,)
            ).fetchone()
            group_state = db.execute(
                "SELECT enabled FROM groups WHERE id=?", (group_id,)
            ).fetchone()
            if (not current or not group_state or not group_state["enabled"]
                    or int(current["next_run_ts"]) != scheduled_ts
                    or scheduled_ts > now):
                db.rollback()
                continue

            charged = 0
            total = 0
            for uid in eligible:
                amount = group_tax_amount(group_id, uid)
                if amount is None or amount <= 0:
                    continue

                # Защита от удаления участника из кэша/таблицы во время обработки.
                if not db.execute(
                    "SELECT 1 FROM user_group WHERE user_id=? AND group_id=?",
                    (uid, group_id)
                ).fetchone():
                    continue

                _change_balance(uid, -amount)
                db.execute(
                    "INSERT INTO log(ts,actor,target,action,amount,note) VALUES(?,?,?,?,?,?)",
                    (now, 0, uid, "tax_charge", str(amount), str(group_id))
                )
                db.execute(
                    "INSERT OR IGNORE INTO tax_notifications(group_id,user_id,scheduled_ts,amount) "
                    "VALUES(?,?,?,?)",
                    (group_id, uid, scheduled_ts, str(amount))
                )
                charged += 1
                total += amount

            db.execute(
                "UPDATE group_taxes SET next_run_ts=? WHERE group_id=? AND next_run_ts=?",
                (now + max(60, int(current["interval_seconds"])), group_id, scheduled_ts)
            )
            db.commit()
            processed.append((group_id, charged, total))
        except Exception:
            db.rollback()
            raise

    return processed




async def send_pending_tax_notifications(bot: Bot):
    # Восстанавливаем уведомления, зависшие в состоянии claimed после аварийного рестарта.
    db.execute(
        "UPDATE tax_notifications SET status='pending' "
        "WHERE status='claimed' AND attempted_ts<?",
        (int(time.time()) - 300,)
    )
    db.commit()
    notifications = db.execute(
        "SELECT * FROM tax_notifications WHERE status='pending' ORDER BY id"
    ).fetchall()

    for notification in notifications:
        group_id = int(notification["group_id"])
        user_id = int(notification["user_id"])
        status = await check_group_membership(
            bot, group_id, user_id, force=True, remember=True
        )
        if status is False:
            db.execute("UPDATE tax_notifications SET status='cancelled' WHERE id=?", (notification["id"],))
            db.commit()
            continue
        if status is None:
            # Не помечаем как вышедшего и не теряем уведомление из-за временной ошибки API.
            break

        db.execute(
            "UPDATE tax_notifications SET status='claimed',attempted_ts=? "
            "WHERE id=? AND status='pending'",
            (int(time.time()), notification["id"])
        )
        db.commit()
        if db.execute(
            "SELECT status FROM tax_notifications WHERE id=?", (notification["id"],)
        ).fetchone()["status"] != "claimed":
            continue

        try:
            await bot.send_message(
                user_id,
                f"В группе {group_title(group_id)} списан налог: "
                f"{fmt(notification['amount'])} {CUR}."
            )
            final_status = "sent"
        except Exception as exc:
            print(f"Не удалось отправить уведомление о налоге user={user_id}: {exc!r}")
            final_status = "failed"

        db.execute(
            "UPDATE tax_notifications SET status=? WHERE id=? AND status='claimed'",
            (final_status, notification["id"])
        )
        db.commit()



async def tax_worker(bot: Bot):
    while True:
        try:
            for group_id, charged, total in await process_due_taxes(bot):
                print(f"Налог группы {group_id}: списано у {charged} участников, всего {total} {CUR}")
            await send_pending_tax_notifications(bot)
        except Exception as e:
            print("Ошибка автоматического списания налогов:", repr(e))
        await asyncio.sleep(30)


def market_rows():
    return db.execute("SELECT * FROM market ORDER BY id").fetchall()


def market_item_by_number(number: int):
    rows = market_rows()
    if number < 1 or number > len(rows):
        return None
    return rows[number - 1]


def create_market_deal(item_id: int, buyer_id: int):
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        item = db.execute("SELECT * FROM market WHERE id=?", (item_id,)).fetchone()
        if not item:
            db.rollback()
            return None, "missing"
        if item["seller_id"] == buyer_id:
            db.rollback()
            return None, "self"
        amount = int(item["price"])
        balance = int(db.execute(
            "SELECT balance FROM users WHERE id=?", (buyer_id,)
        ).fetchone()["balance"] or "0")
        if balance < amount:
            db.rollback()
            return None, "funds"
        if db.execute("DELETE FROM market WHERE id=?", (item_id,)).rowcount != 1:
            db.rollback()
            return None, "missing"
        _change_balance(buyer_id, -amount)
        now = int(time.time())
        deal_id = new_deal_id()
        db.execute(
            "INSERT INTO deals(id,item_title,price,buyer_id,seller_id,status,created_ts,updated_ts) "
            "VALUES(?,?,?,?,?,'open',?,?)",
            (deal_id, item["title"], item["price"], buyer_id, item["seller_id"], now, now)
        )
        db.execute(
            "INSERT INTO log(ts,actor,target,action,amount,note) VALUES(?,?,?,?,?,?)",
            (now, buyer_id, item["seller_id"], "deal_open", str(amount), item["title"])
        )
        db.commit()
        return deal_id, item
    except Exception:
        db.rollback()
        raise


@command("рынок")
async def cmd_market(msg: Message, args):
    sub = args[0].lower() if args else ""
    me = msg.from_user.id

    if sub == "купить":
        item_id = to_int(args[1]) if len(args) > 1 else None
        if item_id is None:
            return await msg.reply("Формат: ?рынок купить номер")
        it = market_item_by_number(item_id)
        if not it:
            return await msg.reply("Такого товара нет. Откройте ?рынок и используйте номер из текущего списка.")
        if it["seller_id"] == me:
            return await msg.reply("Нельзя купить свой товар.")
        if banned(me):
            return await msg.reply("Ваш баланс заблокирован.")
        deal_id, result = create_market_deal(it["id"], me)
        if result == "missing":
            return await msg.reply("Этот товар уже куплен или удалён.")
        if result == "self":
            return await msg.reply("Нельзя купить свой товар.")
        if result == "funds":
            return await msg.reply("Недостаточно средств.")
        it = result
        ok = await notify_deal_parties(msg.bot, deal_id)
        warn = "" if ok else "\n Не удалось написать одному из участников в личку — ему нужно сначала запустить бота (кнопка Start в ЛС)."
        return await msg.reply(
            f"Сделка #{deal_id} открыта! «{it['title']}» за {fmt(it['price'])} {CUR}.\n"
            f"Деньги списаны и будут переведены продавцу после вашего подтверждения в личке бота.{warn}")

    if sub in ("выставить", "продать"):
        price = parse_amount(args[1]) if len(args) > 1 else None
        title = " ".join(args[2:]).strip()
        if price is None or not title:
            return await msg.reply("Формат: ?рынок выставить цена название")
        cnt = db.execute("SELECT COUNT(*) FROM market WHERE seller_id=?", (me,)).fetchone()[0]
        if cnt >= Si("market_limit") and not is_owner(me):
            return await msg.reply(f"Лимит: не больше {Si('market_limit')} товаров на человека.")
        db.execute("INSERT INTO market(seller_id,seller_username,title,price) VALUES(?,?,?,?)",
                   (me, msg.from_user.username or str(me), title, price))
        db.commit()
        return await msg.reply(f"Товар «{title}» выставлен за {fmt(price)} {CUR}.")

    if sub in ("удалить", "снять"):
        item_id = to_int(args[1]) if len(args) > 1 else None
        if item_id is None:
            return await msg.reply("Формат: ?рынок удалить номер")
        it = market_item_by_number(item_id)
        if not it:
            return await msg.reply("Такого товара нет. Откройте ?рынок и используйте номер из текущего списка.")
        if it["seller_id"] != me and not has_perm(me, "market_del"):
            return await msg.reply("Чужие товары удалять нельзя.")
        db.execute("DELETE FROM market WHERE id=?", (it["id"],))
        db.commit()
        return await msg.reply("Товар удалён.")

    rows = market_rows()
    if not rows:
        return await msg.reply("На рынке пока пусто.\nВыставить: ?рынок выставить цена название")
    lines = [f"{i}. {html.escape(r['title'])} — {fmt(r['price'])} {CUR} — продавец {mention(get_user(r['seller_id']))}"
             for i, r in enumerate(rows, 1)]
    await msg.reply("Вот список того, что вы можете купить (номер всегда начинается с 1 и идёт по текущему списку):\n"
                    + "\n".join(lines), parse_mode="HTML")


def new_deal_id() -> int:
    """Генерирует случайный 6-значный номер сделки и проверяет его в SQLite."""
    for _ in range(100):
        deal_id = random.randint(100000, 999999)
        exists = db.execute("SELECT 1 FROM deals WHERE id=?", (deal_id,)).fetchone()
        if not exists:
            return deal_id
    return int(time.time() * 1000) % 900000 + 100000


def settle_deal(deal_id: int, expected_status: str, new_status: str,
                recipient_id: int, actor_id: int, action: str):
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        deal = db.execute(
            "SELECT * FROM deals WHERE id=? AND status=?",
            (deal_id, expected_status)
        ).fetchone()
        if not deal:
            db.rollback()
            return None
        amount = int(deal["price"])
        _change_balance(recipient_id, amount)
        changed = db.execute(
            "UPDATE deals SET status=?,updated_ts=? WHERE id=? AND status=?",
            (new_status, int(time.time()), deal_id, expected_status)
        ).rowcount
        if not changed:
            db.rollback()
            return None
        db.execute(
            "INSERT INTO log(ts,actor,target,action,amount,note) VALUES(?,?,?,?,?,?)",
            (int(time.time()), actor_id, recipient_id, action, str(amount), deal["item_title"])
        )
        db.commit()
        return deal
    except Exception:
        db.rollback()
        raise


def get_active_deal(uid: int):
    """Сделка, которая сейчас блокирует личный чат пользователя.

    open = обычный чат сделки; disputed = жалоба уже подана, поэтому
    участникам больше нельзя писать до решения администратора.
    """
    return db.execute(
        "SELECT * FROM deals WHERE status IN ('open','disputed') AND (buyer_id=? OR seller_id=?) "
        "ORDER BY updated_ts DESC LIMIT 1", (uid, uid)).fetchone()


def deal_admins():
    """Кто может обрабатывать жалобы: владельцы + ранги с правом disputes."""
    rows = db.execute("SELECT * FROM users WHERE rank IN (1,2,3)").fetchall()
    return [r for r in rows if r["rank"] == 1 or has_perm(r["id"], "disputes")]


def save_deal_message(deal_id: int, msg: Message):
    """Сохраняет сообщение сделки в SQLite: кто, когда, Telegram message_id
    и текст/подпись как резервную копию. Оригинал можно потом copy_message()."""
    if not msg or not msg.from_user:
        return
    content = msg.text or msg.caption or ""
    if msg.text:
        msg_type = "text"
    elif msg.photo:
        msg_type = "photo"
    elif msg.document:
        msg_type = "document"
    elif msg.video:
        msg_type = "video"
    elif msg.voice:
        msg_type = "voice"
    elif msg.audio:
        msg_type = "audio"
    elif msg.sticker:
        msg_type = "sticker"
    elif msg.video_note:
        msg_type = "video_note"
    else:
        msg_type = "other"

    db.execute(
        "INSERT INTO deal_messages("
        "deal_id,sender_id,sender_name,sender_username,message_id,message_type,text_content,caption,created_ts"
        ") VALUES(?,?,?,?,?,?,?,?,?)",
        (
            deal_id,
            msg.from_user.id,
            msg.from_user.full_name or str(msg.from_user.id),
            msg.from_user.username or "",
            msg.message_id,
            msg_type,
            content if msg.text else "",
            msg.caption or "",
            int(time.time()),
        ),
    )
    db.commit()


async def notify_deal_parties(bot: Bot, deal_id: int) -> bool:
    """Пишет покупателю и продавцу в личку про новую сделку. True, если оба получили сообщение."""
    deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if not deal:
        return False

    buyer, seller = get_user(deal["buyer_id"]), get_user(deal["seller_id"])
    buyer_kb = kb([
        [(" Подтвердить получение", f"deal:confirm:{deal_id}")],
        [("Пожаловаться на продавца", f"deal:report:{deal_id}")],
    ])
    seller_kb = kb([
        [("Отменить сделку", f"deal:cancel:{deal_id}")]
    ])

    buyer_ok = seller_ok = False

    try:
        await bot.send_message(
            deal["buyer_id"],
            f"Сделка #{deal_id} открыта.\n"
            f"Товар: {deal['item_title']}\nЦена: {fmt(deal['price'])} {CUR}\n"
            f"Продавец: {mention(seller)}\n\n"
            f"Напишите сюда — бот передаст сообщение продавцу и сохранит историю для рассмотрения споров. Не отправляйте личные данные. "
            f"После получения товара нажмите «Подтвердить получение».",
            reply_markup=buyer_kb,
            parse_mode="HTML"
        )
        buyer_ok = True
    except Exception as e:
        print(f"Не удалось отправить уведомление покупателю {deal['buyer_id']}: {e!r}")

    try:
        await bot.send_message(
            deal["seller_id"],
            f"Новая сделка #{deal_id}.\n"
            f"Товар: {deal['item_title']}\nЦена: {fmt(deal['price'])} {CUR}\n"
            f"Покупатель: {mention(buyer)}\n\n"
            f"Напишите сюда — бот передаст сообщение покупателю и сохранит историю для рассмотрения споров. Не отправляйте личные данные. "
            f"Игровые баллы зачислятся после подтверждения получения.",
            reply_markup=seller_kb,
            parse_mode="HTML"
        )
        seller_ok = True
    except Exception as e:
        print(f"Не удалось отправить уведомление продавцу {deal['seller_id']}: {e!r}")

    return buyer_ok and seller_ok


async def notify_dispute_admins(bot: Bot, deal_id: int):
    """Сообщает админам о жалобе и показывает сохранённую текстовую расшифровку чата."""
    deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if not deal:
        return

    buyer, seller = get_user(deal["buyer_id"]), get_user(deal["seller_id"])
    messages = db.execute(
        "SELECT * FROM deal_messages WHERE deal_id=? ORDER BY id ASC",
        (deal_id,),
    ).fetchall()

    admin_kb = kb([
        [(" Вернуть покупателю", f"dispute:refund:{deal_id}")],
        [("Оставить продавцу", f"dispute:dismiss:{deal_id}")],
    ])

    header = (
        f"ЖАЛОБА ПО СДЕЛКЕ #{deal_id}\n"
        f"Товар: {deal['item_title']}\n"
        f"Сумма: {fmt(deal['price'])} {CUR}\n"
        f"Покупатель: {mention(buyer)}\n"
        f"Продавец: {mention(seller)}\n\n"
        f"СОХРАНЁННЫЙ ЧАТ: {len(messages)} сообщений"
    )

    def line_for(m):
        username = (m["sender_username"] or "").strip() if "sender_username" in m.keys() else ""
        name = username or (m["sender_name"] or str(m["sender_id"]))
        if m["message_type"] == "text":
            body = m["text_content"] or ""
        elif m["caption"]:
            body = f"[{m['message_type']}] {m['caption']}"
        else:
            body = f"[{m['message_type']}]"
        return f"({name}) {body}"

    transcript = [line_for(m) for m in messages]

    chunks = []
    current = ""
    for line in transcript:
        if len(line) > 4000:
            line = line[:3990] + "…"
        if current and len(current) + 1 + len(line) > 4000:
            chunks.append(current)
            current = line
        else:
            current = line if not current else current + "\n" + line
    if current:
        chunks.append(current)
    if not chunks:
        chunks = ["(чат пуст)"]

    for a in deal_admins():
        try:
            await bot.send_message(a["id"], header, parse_mode="HTML")
            for chunk in chunks:
                await bot.send_message(a["id"], chunk)
            await bot.send_message(a["id"], "Выберите решение по жалобе:", reply_markup=admin_kb)
        except Exception as e:
            print(f"Не удалось отправить жалобу админу {a['id']}: {e!r}")


def dispute_rows():
    return db.execute(
        "SELECT * FROM deals WHERE status='disputed' ORDER BY updated_ts DESC"
    ).fetchall()


def panel_text_disputes():
    rows = dispute_rows()
    if not rows:
        return " Жалобы\n\nОткрытых жалоб сейчас нет."
    return f"Жалобы\n\nОткрытых жалоб: {len(rows)}\nВыберите сделку:"


def panel_kb_disputes():
    rows = []
    for deal in dispute_rows():
        buyer = mention(get_user(deal["buyer_id"]))
        seller = mention(get_user(deal["seller_id"]))
        rows.append([(f"#{deal['id']} · {deal['item_title']}", f"j:view:{deal['id']}")])
    rows.append(back_row())
    return kb(rows)


async def show_dispute(cb: CallbackQuery, deal_id: int):
    if not (rank_of(cb.from_user.id) == 1 or has_perm(cb.from_user.id, "disputes")):
        return await cb.answer("Нет доступа", show_alert=True)
    deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if not deal or deal["status"] != "disputed":
        return await cb.answer("Жалоба уже обработана или не найдена.", show_alert=True)
    buyer, seller = get_user(deal["buyer_id"]), get_user(deal["seller_id"])
    messages = db.execute("SELECT * FROM deal_messages WHERE deal_id=? ORDER BY id ASC", (deal_id,)).fetchall()
    text = (f"ЖАЛОБА ПО СДЕЛКЕ #{deal_id}\n"
            f"Товар: {deal['item_title']}\n"
            f"Сумма: {fmt(deal['price'])} {CUR}\n"
            f"Покупатель: {mention(buyer)}\n"
            f"Продавец: {mention(seller)}\n\n"
            f"СОХРАНЁННЫЙ ЧАТ: {len(messages)} сообщений\n\n")
    lines=[]
    for m in messages:
        username = (m["sender_username"] or "").strip() if "sender_username" in m.keys() else ""
        who = username or (m["sender_name"] or str(m["sender_id"]))
        body = m["text_content"] or m["caption"] or f"[{m['message_type']}]"
        lines.append(f"({html.escape(who)}) {html.escape(body)}")
    text += "\n".join(lines) if lines else "(чат пуст)"
    if len(text) > 4000:
        text = text[:3990] + "\n…\n[чат длиннее лимита — полная история хранится в SQLite]"
    await cb.message.edit_text(text, reply_markup=kb([
        [(" Вернуть покупателю", f"dispute:refund:{deal_id}")],
        [("Оставить продавцу", f"dispute:dismiss:{deal_id}")],
        [("« Назад к жалобам", "m:disputes")],
    ]), parse_mode="HTML")
    await cb.answer()


async def handle_deal_callback(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    _, action, deal_id = d.split(":")
    deal_id = int(deal_id)
    deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if not deal:
        return await cb.answer("Сделка не найдена.", show_alert=True)
    if deal["status"] != "open":
        return await cb.answer("Сделка уже закрыта.", show_alert=True)

    if action == "confirm":
        if uid != deal["buyer_id"]:
            return await cb.answer("Подтвердить может только покупатель.", show_alert=True)
        settled = settle_deal(
            deal_id, "open", "confirmed", deal["seller_id"], uid, "deal_confirm"
        )
        if not settled:
            return await cb.answer("Сделка уже обработана.", show_alert=True)
        await cb.message.edit_text(
            f"Сделка #{deal_id} подтверждена \nТовар: {deal['item_title']}\n"
            f"{fmt(deal['price'])} {CUR} переведены продавцу.")
        try:
            await cb.bot.send_message(
                deal["seller_id"],
                f"Покупатель подтвердил получение товара по сделке #{deal_id} «{deal['item_title']}».\n"
                f"Вам зачислено {fmt(deal['price'])} {CUR}.")
        except Exception:
            pass
        return await cb.answer("Готово.")

    if action == "report":
        if uid != deal["buyer_id"]:
            return await cb.answer("Пожаловаться может только покупатель.", show_alert=True)
        db.execute("UPDATE deals SET status='disputed', updated_ts=? WHERE id=?", (int(time.time()), deal_id))
        db.commit()
        add_log(uid, deal["seller_id"], "deal_report", deal["price"], deal["item_title"])
        await cb.message.edit_text(f"Жалоба по сделке #{deal_id} передана администрации. Ожидайте решения.")
        await notify_dispute_admins(cb.bot, deal_id)
        return await cb.answer("Жалоба отправлена.")

    if action == "cancel":
        if uid != deal["seller_id"]:
            return await cb.answer("Отменить может только продавец.", show_alert=True)
        settled = settle_deal(
            deal_id, "open", "cancelled", deal["buyer_id"], uid, "deal_cancel"
        )
        if not settled:
            return await cb.answer("Сделка уже обработана.", show_alert=True)
        await cb.message.edit_text(f"Сделка #{deal_id} отменена, деньги возвращены покупателю.")
        try:
            await cb.bot.send_message(
                deal["buyer_id"],
                f"Продавец отменил сделку #{deal_id} «{deal['item_title']}». "
                f"Возвращено {fmt(deal['price'])} {CUR}.")
        except Exception:
            pass
        return await cb.answer("Сделка отменена.")
    await cb.answer()


async def handle_dispute_callback(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    if not (rank_of(uid) == 1 or has_perm(uid, "disputes")):
        return await cb.answer("Нет доступа", show_alert=True)
    _, action, deal_id = d.split(":")
    deal_id = int(deal_id)
    deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if not deal:
        return await cb.answer("Сделка не найдена.", show_alert=True)
    if deal["status"] != "disputed":
        return await cb.answer("Жалоба уже обработана.", show_alert=True)

    resolver = mention(get_user(uid))
    if action == "refund":
        settled = settle_deal(
            deal_id, "disputed", "refunded", deal["buyer_id"], uid, "deal_refund"
        )
        if not settled:
            return await cb.answer("Жалоба уже обработана.", show_alert=True)
        await cb.message.edit_text(f"Сделка #{deal_id}: возврат покупателю выполнен ({resolver}).", parse_mode="HTML")
        note = f"Жалоба по сделке #{deal_id} рассмотрена: деньги возвращены покупателю."
    elif action == "dismiss":
        settled = settle_deal(
            deal_id, "disputed", "confirmed", deal["seller_id"], uid, "deal_dismiss"
        )
        if not settled:
            return await cb.answer("Жалоба уже обработана.", show_alert=True)
        await cb.message.edit_text(f"Сделка #{deal_id}: жалоба отклонена, деньги переведены продавцу ({resolver}).", parse_mode="HTML")
        note = f"Жалоба по сделке #{deal_id} рассмотрена: деньги переведены продавцу."
    else:
        return await cb.answer()
    for target in (deal["buyer_id"], deal["seller_id"]):
        try:
            await cb.bot.send_message(target, note)
        except Exception:
            pass
    await cb.answer("Готово")


@command("сделка")
async def cmd_deal(msg: Message, args):
    me = msg.from_user.id
    if not args:
        return await msg.reply("Формат: ?сделка номер — инфо\n?сделка номер вернуть / ?сделка номер оставить — решение по жалобе")
    deal_id = to_int(args[0])
    if deal_id is None:
        return await msg.reply("Формат: ?сделка номер [вернуть/оставить]")
    deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if not deal:
        return await msg.reply("Сделка не найдена.")
    buyer, seller = get_user(deal["buyer_id"]), get_user(deal["seller_id"])
    if len(args) == 1:
        return await msg.reply(
            f"Сделка #{deal_id}\nТовар: {deal['item_title']}\nЦена: {fmt(deal['price'])} {CUR}\n"
            f"Покупатель: {mention(buyer)}\nПродавец: {mention(seller)}\nСтатус: {deal['status']}", parse_mode="HTML")
    action = args[1].lower()
    if action not in ("вернуть", "оставить"):
        return await msg.reply("Формат: ?сделка номер [вернуть/оставить]")
    if deal["status"] != "disputed":
        return await msg.reply("По этой сделке нет открытой жалобы.")
    if not (rank_of(me) == 1 or has_perm(me, "disputes")):
        return await msg.reply("У вас нет прав обрабатывать жалобы.")
    if action == "вернуть":
        settled = settle_deal(
            deal_id, "disputed", "refunded", deal["buyer_id"], me, "deal_refund"
        )
        if not settled:
            return await msg.reply("Жалоба уже обработана.")
        await msg.reply(f"Сделка #{deal_id}: деньги возвращены покупателю.")
    else:
        settled = settle_deal(
            deal_id, "disputed", "confirmed", deal["seller_id"], me, "deal_dismiss"
        )
        if not settled:
            return await msg.reply("Жалоба уже обработана.")
        await msg.reply(f"Сделка #{deal_id}: деньги переведены продавцу.")


def raw_command_text(msg: Message, skip_words: int) -> str:
    """Текст после префикса и skip_words первых слов, с сохранением переносов строк."""
    text = (msg.text or msg.caption or "").strip()
    prefix = S("prefix")
    if text.startswith(prefix):
        text = text[len(prefix):].lstrip()
    for _ in range(skip_words):
        parts = text.split(None, 1)
        text = parts[1] if len(parts) > 1 else ""
    return text.strip()

def _broadcast_groups():
    return db.execute("SELECT id, title FROM groups ORDER BY id").fetchall()


def _group_user_ids(gid: int):
    return [r["user_id"] for r in db.execute(
        "SELECT user_id FROM user_group WHERE group_id=? ORDER BY user_id", (gid,)
    ).fetchall()]


async def _collect_group_users(bot: Bot, gid: int):
    """Возвращает известных участников + администраторов группы.
    Администраторов Telegram можно получить даже если они никогда не запускали бота.
    Обычных участников Bot API не позволяет получить полным списком.
    """
    ids = set(_group_user_ids(gid))
    try:
        admins = await bot.get_chat_administrators(gid)
        for member in admins:
            u = member.user
            if u.is_bot:
                continue
            touch_user(u)
            ids.add(u.id)
            db.execute("INSERT OR IGNORE INTO user_group(user_id,group_id) VALUES(?,?)", (u.id, gid))
        db.commit()
    except Exception as e:
        print(f"Не удалось получить администраторов группы {gid}: {e!r}")
    return sorted(ids)


async def _send_html_chunks(bot: Bot, chat_id: int, text: str):
    limit = 3800
    parts = []
    current = ""
    for line in text.split("\n"):
        if len(line) > limit:
            line = line[:limit - 1] + "…"
        if current and len(current) + 1 + len(line) > limit:
            parts.append(current)
            current = line
        else:
            current = line if not current else current + "\n" + line
    if current:
        parts.append(current)
    for part in parts:
        await bot.send_message(chat_id, part, parse_mode="HTML")


@command("общий_сбор")
async def cmd_mass_call(msg: Message, args):
    if not optional_feature(BROADCAST_FLAG):
        return await msg.reply("Массовые уведомления отключены оператором.")
    uid = msg.from_user.id
    if args and args[0].lower() in ("вкл", "выкл") and len(args) == 1:
        if not is_owner(uid):
            return await msg.reply("Только владельцы могут менять разрешение на общий сбор.")
        enabled = "1" if args[0].lower() == "вкл" else "0"
        set_S("mass_call_enabled", enabled)
        return await msg.reply("Общий сбор включён." if enabled == "1" else "Общий сбор выключен.")
    if S("mass_call_enabled") != "1":
        return await msg.reply("Общий сбор сейчас запрещён владельцами.")
    if not is_owner(uid) and not has_perm(uid, "mass_call"):
        return await msg.reply("У вас нет прав на общий сбор.")
    private = msg.chat.type == "private"
    if private:

        if not is_owner(uid):
            return await msg.reply("В личке общий сбор доступен только владельцам. Админы пишут его в своей группе.")
        if not args:
            return await msg.reply("Формат в личке: ?общий сбор всех текст / ?общий сбор id_группы текст")
        first = args[0].lower()
        if first in ("всех", "всем", "все"):
            groups = list(_broadcast_groups())
            if not groups:
                return await msg.reply("Нет подключённых групп.")
            body = raw_command_text(msg, skip_words=3)
        else:
            gid_arg = to_int(args[0])
            if gid_arg is None or gid_arg not in group_ids():
                return await msg.reply("Укажите «всех» или id подключённой группы (список: ?группа список).")
            groups = [{"id": gid_arg}]
            body = raw_command_text(msg, skip_words=3)
    else:
        if msg.chat.type not in ("group", "supergroup"):
            return await msg.reply("Команду ?общий сбор нужно использовать в группе.")
        if not is_allowed_group(msg.chat.id):
            return await msg.reply("Эта группа не подключена к AuricLedger.")
        groups = [{"id": msg.chat.id}]
        body = raw_command_text(msg, skip_words=2)
    header = html.escape(body) if body else "Общий сбор"

    ok = 0
    for g in groups:
        gid = g["id"]
        try:
            ids = await _collect_group_users(msg.bot, gid)
            tags = [mention_tag(get_user(target_id)) for target_id in ids]
            text = header + ("\n\n" + " ".join(tags) if tags else "")
            await _send_html_chunks(msg.bot, gid, text)
            ok += 1
        except Exception as e:
            print(f"Ошибка общего сбора в группе {gid}:", repr(e))

    if ok == 0:
        return await msg.reply("Не удалось отправить общий сбор.")
    if private:
        await msg.reply(f"Общий сбор отправлен: {ok} из {len(groups)} групп.")
    return


@command("сообщение")
async def cmd_broadcast(msg: Message, args):
    if not optional_feature(BROADCAST_FLAG):
        return await msg.reply("Массовые уведомления отключены оператором.")
    uid = msg.from_user.id
    if args and args[0].lower() in ("вкл", "выкл") and len(args) == 1:
        if not is_owner(uid):
            return await msg.reply("Только владельцы могут менять разрешение на массовые сообщения.")
        enabled = "1" if args[0].lower() == "вкл" else "0"
        set_S("broadcast_enabled", enabled)
        return await msg.reply("Массовые сообщения включены." if enabled == "1" else "Массовые сообщения выключены.")
    if S("broadcast_enabled") != "1":
        return await msg.reply("Массовые сообщения сейчас запрещены владельцами.")
    if not is_owner(uid) and not has_perm(uid, "broadcast"):
        return await msg.reply("У вас нет прав на массовое сообщение.")
    if not args:
        return await msg.reply("Формат: ?сообщение id_группы текст\nВладельцы в личке: ?сообщение всем текст")
    private = msg.chat.type == "private"
    first = args[0].lower()
    gid_arg = to_int(args[0])
    if first in ("всем", "всех", "все"):
        if not is_owner(uid):
            return await msg.reply("Сообщение во все группы могут отправлять только владельцы.")
        if not private:
            return await msg.reply("«Всем» можно писать только в личке бота.")
        targets = [g["id"] for g in _broadcast_groups()]
        body = raw_command_text(msg, skip_words=2)
    elif gid_arg is not None and gid_arg < 0:
        if gid_arg not in group_ids():
            return await msg.reply("Группа с таким id не подключена. Список: ?группа список")
        targets = [gid_arg]
        body = raw_command_text(msg, skip_words=2)
    elif not private:
        if not is_allowed_group(msg.chat.id):
            return await msg.reply("Эта группа не подключена к AuricLedger.")
        targets = [msg.chat.id]
        body = raw_command_text(msg, skip_words=1)
    else:
        return await msg.reply("В личке укажите группу: ?сообщение id_группы текст")
    if not body:
        return await msg.reply("Напишите текст сообщения после id группы.")
    if not targets:
        return await msg.reply("Нет подключённых групп.")
    ok = 0
    for gid in targets:
        try:
            await msg.bot.send_message(gid, body, disable_web_page_preview=True)
            ok += 1
        except Exception as e:
            print(f"Ошибка массового сообщения в группе {gid}: {e!r}")
    if ok == 0:
        return await msg.reply("Не удалось отправить сообщение.")
    if private or targets != [msg.chat.id]:
        await msg.reply(f"Отправлено: {ok} из {len(targets)} групп.")


def active_credit(uid: int):
    return db.execute("SELECT * FROM credits WHERE user_id=? AND status IN ('active','overdue') ORDER BY id DESC LIMIT 1", (uid,)).fetchone()


def credit_rating(uid: int) -> int:
    """Кредитный рейтинг в процентах, всегда от 0% до 100%."""
    repaid = db.execute(
        "SELECT COUNT(*) FROM credits WHERE user_id=? AND status='repaid'",
        (uid,)
    ).fetchone()[0]
    overdue = db.execute(
        "SELECT COUNT(*) FROM credits WHERE user_id=? AND status IN ('overdue','repaid') AND overdue_ts>0",
        (uid,)
    ).fetchone()[0]

    rating = 100 - min(100, overdue * 20) + min(0, 0)
    if repaid > 0 and overdue == 0:
        rating = 100
    return max(0, min(100, rating))


def credit_parse_terms(args):
    """Разбирает: сумма процент срок [бан баланса N дней] [мут N дней]."""
    if len(args) < 3:
        return None
    principal = parse_amount(args[0])
    rate = parse_percent(args[1])
    days = parse_amount(args[2])
    if principal is None or rate is None or days is None or days <= 0:
        return None
    i = 3
    if i < len(args) and args[i].lower() in ("день", "дня", "дней"):
        i += 1
    ban_days = 0
    mute_days = 0
    while i < len(args):
        key = args[i].lower()
        if key == "бан" and i + 3 < len(args) and args[i + 1].lower() == "баланса":
            ban_days = parse_amount(args[i + 2]) if args[i + 3].lower() in ("день", "дня", "дней") else None
            if ban_days is None:
                return None
            i += 4
        elif key == "мут" and i + 2 < len(args):
            mute_days = parse_amount(args[i + 1]) if args[i + 2].lower() in ("день", "дня", "дней") else None
            if mute_days is None:
                return None
            i += 3
        else:
            return None
    return principal, rate, int(days), int(ban_days), int(mute_days)


def credit_parse_settings(args):
    """Разбирает настройки: процент срок [бан баланса N дней] [мут N дней]."""
    if len(args) < 2:
        return None
    rate = parse_percent(args[0])
    days = parse_amount(args[1])
    if rate is None or days is None or days <= 0:
        return None
    i = 2
    if i < len(args) and args[i].lower() in ("день", "дня", "дней"):
        i += 1
    ban_days = 0
    mute_days = 0
    while i < len(args):
        key = args[i].lower()
        if key == "бан" and i + 3 < len(args) and args[i + 1].lower() == "баланса":
            value = parse_amount(args[i + 2])
            if value is None or args[i + 3].lower() not in ("день", "дня", "дней"):
                return None
            ban_days = int(value)
            i += 4
        elif key == "мут" and i + 2 < len(args):
            value = parse_amount(args[i + 1])
            if value is None or args[i + 2].lower() not in ("день", "дня", "дней"):
                return None
            mute_days = int(value)
            i += 3
        else:
            return None
    return rate, int(days), ban_days, mute_days


def credit_due_amount(principal: int, rate: float) -> int:
    rate_value = Decimal(str(rate))
    with localcontext() as ctx:
        ctx.prec = max(28, len(str(principal)) + len(rate_value.as_tuple().digits) + 8)
        value = Decimal(principal) * (Decimal(1) + rate_value / Decimal(100))
    return int(value.to_integral_value())


async def apply_credit_overdue(bot: Bot, credit):
    if credit["status"] != "active" or credit["due_ts"] > int(time.time()):
        return
    now = int(time.time())
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        current = db.execute(
            "SELECT * FROM credits WHERE id=? AND status='active' AND due_ts<=?",
            (credit["id"], now)
        ).fetchone()
        if not current:
            db.rollback()
            return
        old_due = int(current["due_amount"])
        multiplier = max(2, int(current["late_multiplier"] or 2))
        new_due = old_due * multiplier
        lender_id = int(current["approved_by"] or 0)
        _change_balance(current["user_id"], -new_due)
        if lender_id:
            _change_balance(lender_id, new_due)
        db.execute(
            "UPDATE credits SET status='repaid',due_amount=?,overdue_ts=?,paid_ts=? "
            "WHERE id=? AND status='active'",
            (str(new_due), now, now, current["id"])
        )
        if current["ban_days"]:
            db.execute("UPDATE users SET ban_until=MAX(ban_until, ?) WHERE id=?",
                       (now + current["ban_days"] * 86400, current["user_id"]))
        db.commit()
        credit = current
    except Exception:
        db.rollback()
        raise

    if credit["mute_days"]:
        until = now + credit["mute_days"] * 86400
        for gid in group_ids():
            try:
                await bot.restrict_chat_member(gid, credit["user_id"],
                    permissions=ChatPermissions(can_send_messages=False), until_date=until)
            except Exception as e:
                print(f"Не удалось ограничить пользователя {credit['user_id']} в группе {gid}: {e!r}")
    try:
        await bot.send_message(credit["user_id"],
            f"Кредит #{credit['id']} просрочен. Списано {fmt(new_due)} {CUR}. "
            f"Баланс может быть отрицательным. Кредит закрыт принудительно.")
    except Exception:
        pass


async def credit_worker(bot: Bot):
    while True:
        try:
            rows = db.execute("SELECT * FROM credits WHERE status='active' AND due_ts<=?", (int(time.time()),)).fetchall()
            for credit in rows:
                await apply_credit_overdue(bot, credit)
        except Exception as e:
            print("Ошибка проверки кредитов:", repr(e))
        await asyncio.sleep(30)


async def notify_credit_request(bot: Bot, request_id: int):
    row = db.execute("SELECT * FROM credit_requests WHERE id=?", (request_id,)).fetchone()
    if not row:
        return
    user = get_user(row["user_id"])
    text = (
        f"Заявка на кредит #{request_id}\n\n"
        f"Пользователь: {mention(user)}\n"
        f"Запрошено: {fmt(row['amount'])} {CUR}\n"
        f"Кредитный рейтинг: {credit_rating(row['user_id'])}%\n\n"
        "Выберите действие."
    )
    markup = kb([[('Принять заявку', f'credit:approve:{request_id}'), ('Отклонить заявку', f'credit:reject:{request_id}')]])
    admins = [r for r in db.execute("SELECT * FROM users WHERE rank IN (1,2,3)").fetchall() if is_owner(r["id"]) or has_perm(r["id"], "credit")]
    for admin in admins:
        try:
            await bot.send_message(admin["id"], text, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            print(f"Не удалось отправить заявку на кредит админу {admin['id']}: {e!r}")


@command("попросить")
async def cmd_credit_request(msg: Message, args):
    if not args or args[0].lower() != "кредит" or len(args) < 2:
        return await msg.reply("Формат: ?попросить кредит 100k")
    amount = parse_amount(args[1])
    if amount is None:
        return await msg.reply("Укажите корректную сумму кредита. Например: 100k или 2m.")
    if active_credit(msg.from_user.id):
        return await msg.reply("У вас уже есть непогашенный кредит.")
    db.execute("INSERT INTO credit_requests(user_id,amount,created_ts) VALUES(?,?,?)", (msg.from_user.id, amount, int(time.time())))
    request_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.commit()
    await msg.reply(f"Заявка #{request_id} на {fmt(amount)} {CUR} отправлена администрации.")
    await notify_credit_request(msg.bot, request_id)


@command("погасить", "оплатить")
async def cmd_credit_pay_alias(msg: Message, args):
    await cmd_credit(msg, ["погасить"] + args)


@command("кредиты")
async def cmd_credit_list_alias(msg: Message, args):
    me = msg.from_user.id
    target, _ = await resolve_target(msg, args)
    if target is None:
        target = me
    if target != me and not has_perm(me, "credit"):
        return await msg.reply("Просматривать кредиты другого пользователя могут только администраторы с правом управления кредитами.")
    user = get_user(target)
    credit = active_credit(target)
    prefix = "Ваш кредит" if target == me else f"Кредит пользователя {mention(user)}"
    if not credit:
        return await msg.reply(f"{prefix}: непогашенных кредитов нет.", parse_mode="HTML")
    left = credit["due_ts"] - int(time.time())
    left_text = f"{max(0, left) // 86400} дн." if left > 0 else "просрочен"
    await msg.reply(
        f"{prefix} #{credit['id']}\n"
        f"Сумма: {fmt(credit['principal'])} {CUR}\n"
        f"К возврату: {fmt(credit['due_amount'])} {CUR}\n"
        f"Статус: {credit['status']}\n"
        f"Срок: {left_text}",
        parse_mode="HTML"
    )


@command("кредит")
async def cmd_credit(msg: Message, args):
    me = msg.from_user.id
    sub = args[0].lower() if args else ""

    if sub in ("рейтинг", "история"):
        target, _ = await resolve_target(msg, args[1:])
        if target is None:
            target = me
        if target != me and not has_perm(me, "credit"):
            return await msg.reply("Просматривать кредитные данные другого пользователя могут только администраторы с правом управления кредитами.")
        user = get_user(target)
        if sub == "рейтинг":
            prefix = "Ваш кредитный рейтинг" if target == me else f"Кредитный рейтинг пользователя {mention(user)}"
            return await msg.reply(f"{prefix}: {credit_rating(target)}%.", parse_mode="HTML")

        rows = db.execute("SELECT * FROM credits WHERE user_id=? ORDER BY id DESC LIMIT 10", (target,)).fetchall()
        title = "Кредитная история" if target == me else f"Кредитная история пользователя {mention(user)}"
        if not rows:
            return await msg.reply(title + ": записей нет.", parse_mode="HTML")
        lines = [title + ":"]
        for c in rows:
            lines.append(
                f"#{c['id']} — {fmt(c['principal'])} {CUR}; "
                f"ставка {c['rate']:g}%; статус: {c['status']}; "
                f"к возврату: {fmt(c['due_amount'])} {CUR}."
            )
        return await msg.reply("\n".join(lines), parse_mode="HTML")

    if sub == "погасить":
        target, _ = await resolve_target(msg, args[1:])
        if target is None:
            target = me
        if target != me and not has_perm(me, "credit"):
            return await msg.reply("Погасить чужой кредит могут только администраторы с правом управления кредитами.")
        credit = active_credit(target)
        if not credit:
            who = "у вас" if target == me else "у этого пользователя"
            return await msg.reply(f"{who} нет непогашенного кредита.")
        due = int(credit["due_amount"])
        now = int(time.time())
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        try:
            current = db.execute(
                "SELECT * FROM credits WHERE id=? AND status IN ('active','overdue')",
                (credit["id"],)
            ).fetchone()
            if not current:
                db.rollback()
                return await msg.reply("Этот кредит уже погашен.")
            due = int(current["due_amount"])
            balance = int(get_user(target)["balance"])
            if balance < due:
                db.rollback()
                return await msg.reply(
                    f"Для погашения требуется {fmt(due)} {CUR}. Баланс должника: {fmt(balance)} {CUR}."
                )
            lender_id = int(current["approved_by"] or 0)
            _change_balance(target, -due)
            if lender_id:
                _change_balance(lender_id, due)
            db.execute(
                "UPDATE credits SET status='repaid',paid_ts=? "
                "WHERE id=? AND status IN ('active','overdue')",
                (now, credit["id"])
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        borrower = get_user(target)
        lender_text = f" Деньги перечислены кредитору {mention(get_user(lender_id))}." if lender_id else ""
        return await msg.reply(
            f"Кредит #{credit['id']} пользователя {mention(borrower)} погашен. "
            f"Списано {fmt(due)} {CUR}.{lender_text}", parse_mode="HTML")

    if sub == "настройки":
        if not has_perm(me, "credit"):
            return await msg.reply("У вас нет прав на настройку кредитов.")
        terms = credit_parse_settings(args[1:])
        if not terms:
            return await msg.reply("Формат: ?кредит настройки 50% 7 дней бан баланса 14 дней мут 2 дня")
        rate, days, ban_days, mute_days = terms
        set_S("credit_default_rate", rate)
        set_S("credit_default_days", days)
        set_S("credit_default_ban_days", ban_days)
        set_S("credit_default_mute_days", mute_days)
        return await msg.reply(
            f"Настройки кредитов сохранены. Ставка: {rate:g}%; срок: {days} дней; "
            f"бан баланса при просрочке: {ban_days} дней; мут: {mute_days} дней."
        )

    if sub == "выдать":
        if not has_perm(me, "credit"):
            return await msg.reply("У вас нет прав на выдачу кредитов.")
        target, rest = await resolve_target(msg, args[1:])
        if target is None:
            return await msg.reply("Для выдачи кредита ответьте на сообщение пользователя.")
        terms = credit_parse_terms(rest)
        if not terms:
            return await msg.reply("Формат: ответьте на сообщение и используйте ?кредит выдать 1000 50% 7 дней бан баланса 14 дней")
        principal, rate, days, ban_days, mute_days = terms
        if active_credit(target):
            return await msg.reply("У пользователя уже есть непогашенный кредит.")
        due = credit_due_amount(principal, rate)
        now = int(time.time())
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        try:
            if active_credit(target):
                db.rollback()
                return await msg.reply("У пользователя уже есть непогашенный кредит.")
            db.execute(
                "INSERT INTO credits(user_id,principal,rate,due_amount,due_ts,status,late_multiplier,ban_days,mute_days,created_ts,approved_by) "
                "VALUES(?,?,?,?,?,'active',2,?,?,?,?)",
                (target, str(principal), rate, str(due), now + days * 86400,
                 ban_days, mute_days, now, me)
            )
            credit_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute(
                "UPDATE credit_requests SET status='approved',decided_ts=?,decided_by=? "
                "WHERE user_id=? AND status='pending'",
                (now, me, target)
            )
            _change_balance(target, principal)
            db.commit()
        except Exception:
            db.rollback()
            raise
        user = get_user(target)
        await msg.reply(
            f"Кредит #{credit_id} выдан пользователю {mention(user)}.\n"
            f"Сумма: {fmt(principal)} {CUR}.\n"
            f"К возврату: {fmt(due)} {CUR}.\n"
            f"Срок: {days} дней.\n"
            f"При просрочке долг может увеличится в 2 раза.",
            parse_mode="HTML"
        )
        try:
            await msg.bot.send_message(
                target,
                f"Вам выдан кредит #{credit_id}.\n"
                f"Сумма: {fmt(principal)} {CUR}.\n"
                f"К возврату: {fmt(due)} {CUR}.\n"
                f"Срок: {days} дней."
            )
        except Exception:
            pass
        return

    return await msg.reply(
        "Доступные действия: рейтинг, история, погасить, настройки, выдать.\n"
        "Рейтинг и историю можно запросить ответом на сообщение пользователя."
    )


@command("админы")
async def cmd_admins(msg: Message, args):
    rows = db.execute("SELECT * FROM users WHERE rank IN (1,2,3) ORDER BY rank").fetchall()
    if not rows:
        return await msg.reply("Админов нет.")
    lines = [f"Ранг {r['rank']}: {mention(r)}" for r in rows]
    await msg.reply("Админы:\n" + "\n".join(lines), parse_mode="HTML")


def rank_name(r: int) -> str:
    return f"ранг {r}" if r else "обычный участник"


async def _resolve_rank_target(msg: Message, args: list):
    """Цель для команд управления рангами: ответ на сообщение, @username, числовой id
    или голый tg id. Возвращает (uid, остаток_аргументов)."""
    return await resolve_target(msg, args)


def _extract_rank_number(args: list):
    """Ищет в аргументах явное число ранга 1/2/3. Возвращает (rank_or_None, остаток)."""
    for i, a in enumerate(args):
        if a in ("1", "2", "3"):
            return int(a), args[:i] + args[i + 1:]
    return None, args


@command("повысить", "повышение", "повысь", "поднять")
async def cmd_promote(msg: Message, args):
    me = msg.from_user.id
    if not is_owner(me):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, rest = await _resolve_rank_target(msg, args)
    if uid is None:
        return await msg.reply("Ответьте на сообщение участника, укажите @юзер или tg id.")
    if uid == me:
        return await msg.reply("Себя менять нельзя.")
    if is_owner(uid):
        return await msg.reply("Владельца менять нельзя.")

    cur = rank_of(uid)
    wanted, rest = _extract_rank_number(rest)

    if wanted is not None:


        if cur != 0 and cur <= wanted:
            return await msg.reply(
                f"{mention(get_user(uid))} уже на более высокой или равной должности (ранг {cur}).",
                parse_mode="HTML"
            )
        new = wanted
    else:

        if cur == 0:
            new = 3
        elif cur == 3:
            new = 2
        elif cur == 2:
            new = 1
        else:
            return await msg.reply(
                f"{mention(get_user(uid))} уже на максимальной должности (ранг 1).",
                parse_mode="HTML"
            )

    db.execute("UPDATE users SET rank=? WHERE id=?", (new, uid))
    db.commit()
    add_log(me, uid, "rank", new)
    await msg.reply(f"{mention(get_user(uid))} теперь: {rank_name(new)}.", parse_mode="HTML")


@command("понизить", "понижение", "понизь", "опустить")
async def cmd_demote(msg: Message, args):
    me = msg.from_user.id
    if not is_owner(me):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, rest = await _resolve_rank_target(msg, args)
    if uid is None:
        return await msg.reply("Ответьте на сообщение участника, укажите @юзер или tg id.")
    if uid == me:
        return await msg.reply("Себя менять нельзя.")
    if is_owner(uid):
        return await msg.reply("Владельца менять нельзя.")

    cur = rank_of(uid)
    wanted, rest = _extract_rank_number(rest)

    if wanted is not None:

        if cur != 0 and cur >= wanted:
            return await msg.reply(
                f"{mention(get_user(uid))} уже на более низкой или равной должности (ранг {cur}).",
                parse_mode="HTML"
            )
        if cur == 0:
            return await msg.reply(f"{mention(get_user(uid))} — обычный участник, понижать некуда.", parse_mode="HTML")
        new = wanted
    else:

        if cur == 0:
            return await msg.reply("У участника и так нет ранга.")
        new = cur + 1 if cur < 3 else 0

    db.execute("UPDATE users SET rank=? WHERE id=?", (new, uid))
    db.commit()
    add_log(me, uid, "rank", new)
    await msg.reply(f"{mention(get_user(uid))} теперь: {rank_name(new)}.", parse_mode="HTML")


@command("разжаловать", "разжалование", "снять", "снять_админку")
async def cmd_discharge(msg: Message, args):
    """Полностью снимает все права администратора, возвращает к обычному участнику."""
    me = msg.from_user.id
    if not is_owner(me):
        return await msg.reply("У вас нет прав на эту команду.")
    uid, _ = await _resolve_rank_target(msg, args)
    if uid is None:
        return await msg.reply("Ответьте на сообщение участника, укажите @юзер или tg id.")
    if uid == me:
        return await msg.reply("Себя разжаловать нельзя.")
    if is_owner(uid):
        return await msg.reply("Владельца разжаловать нельзя.")
    cur = rank_of(uid)
    if cur == 0:
        return await msg.reply(f"{mention(get_user(uid))} и так обычный участник.", parse_mode="HTML")
    db.execute("UPDATE users SET rank=0 WHERE id=?", (uid,))
    db.commit()
    add_log(me, uid, "rank", 0, "разжалован")
    await msg.reply(f"{mention(get_user(uid))} полностью разжалован: теперь обычный участник.", parse_mode="HTML")


@command("награда")
async def cmd_set_reward(msg: Message, args):
    if not has_perm(msg.from_user.id, "set_reward"):
        return await msg.reply("У вас нет прав на эту команду.")
    v = to_int(args[0]) if args else None
    if v is None:
        return await msg.reply(f"Сейчас: {S('reward_amount')} {CUR} за {S('reward_batch')} сообщений. Формат: ?награда 10")
    set_S("reward_amount", v)
    await msg.reply(f"Награда: {v} {CUR} за {S('reward_batch')} сообщений.")


@command("пачка")
async def cmd_set_batch(msg: Message, args):
    if not has_perm(msg.from_user.id, "set_reward"):
        return await msg.reply("У вас нет прав на эту команду.")
    v = to_int(args[0]) if args else None
    if v is None:
        return await msg.reply(f"Сейчас: {S('reward_batch')} сообщений. Формат: ?пачка 100")
    set_S("reward_batch", v)
    await msg.reply(f"Теперь {S('reward_amount')} {CUR} за {v} сообщений.")


def _chat_group_id(msg: Message, args: list):
    """В группе — текущая группа. В личке — id группы из аргументов. -> (id, остаток)."""
    if msg.chat.type != "private":
        return msg.chat.id, args
    for i, a in enumerate(args):
        try:
            v = int(a)
            if v < 0:
                return v, args[:i] + args[i + 1:]
        except ValueError:
            pass
    return None, args


@command("начисления")
async def cmd_earn_toggle(msg: Message, args):
    if not has_perm(msg.from_user.id, "manage_groups"):
        return await msg.reply("У вас нет прав на эту команду.")
    gid, rest = _chat_group_id(msg, args)
    if gid is None:
        return await msg.reply("В личке укажите id группы: ?начисления вкл <id>")
    if not rest or rest[0].lower() not in ("вкл", "выкл"):
        return await msg.reply("Формат: ?начисления вкл  или  ?начисления выкл")
    val = 1 if rest[0].lower() == "вкл" else 0
    db.execute("UPDATE groups SET earn=? WHERE id=?", (val, gid))
    db.commit()
    await msg.reply(f"Начисления за сообщения в группе {gid} " + ("включены." if val else "выключены."))


@command("группа")
async def cmd_group(msg: Message, args):
    if not has_perm(msg.from_user.id, "manage_groups"):
        return await msg.reply("У вас нет прав на эту команду.")
    if not args:
        return await msg.reply(
            "Формат: ?группа добавить [id] / ?группа убрать [id] / "
            "?группа вкл [id] / ?группа выкл [id] / ?группа список"
        )

    sub = args[0].lower()
    if sub == "список":
        rows = db.execute("SELECT id,title,enabled,earn FROM groups ORDER BY title,id").fetchall()
        if not rows:
            return await msg.reply("Подключённых групп нет.")
        text = "\n".join(
            f"{r['id']} — {'бот ВКЛ' if r['enabled'] else 'бот ВЫКЛ'}, "
            f"начисления {'ВКЛ' if r['earn'] else 'ВЫКЛ'}"
            for r in rows
        )
        return await msg.reply("Группы AuricLedger:\n" + text)

    gid, rest = _chat_group_id(msg, args[1:])
    if gid is None:
        return await msg.reply("В личке укажите ID группы, например <id>.")

    if sub == "добавить":
        title = (msg.chat.title if msg.chat.type != "private" else None) or str(gid)
        db.execute(
            "INSERT INTO groups(id,title,enabled,earn) VALUES(?,?,1,1) "
            "ON CONFLICT(id) DO UPDATE SET title=COALESCE(NULLIF(excluded.title,''),groups.title)",
            (gid, title)
        )
        db.commit()
        invalidate_member_cache(group_id=gid)
        return await msg.reply(f"Группа {gid} добавлена и включена.")

    if sub in ("убрать", "удалить", "снять"):
        db.execute("DELETE FROM groups WHERE id=?", (gid,))
        db.execute("DELETE FROM user_group WHERE group_id=?", (gid,))
        db.execute("UPDATE tax_notifications SET status='cancelled' WHERE group_id=? AND status IN ('pending','claimed')", (gid,))
        db.commit()
        invalidate_member_cache(group_id=gid)
        return await msg.reply(f"Группа {gid} убрана.")

    if sub in ("вкл", "включить", "выкл", "выключить"):
        enabled = 1 if sub in ("вкл", "включить") else 0
        cur = db.execute("UPDATE groups SET enabled=? WHERE id=?", (enabled, gid))
        db.commit()
        if not cur.rowcount:
            return await msg.reply("Такой группы нет в списке подключённых.")
        return await msg.reply(
            f"Работа AuricLedger в группе {gid} {'включена' if enabled else 'выключена'}. "
            "Начисления за сообщения настраиваются отдельно командой ?начисления."
        )

    return await msg.reply(
        "Формат: ?группа добавить / убрать / вкл / выкл / список."
    )



@command("логи")
async def cmd_logs(msg: Message, args):
    if not is_owner(msg.from_user.id):
        return await msg.reply("Логи доступны только владельцам.")
    await msg.reply(panel_text_logs(0), reply_markup=panel_kb_logs(0))


AUCTION_LIMIT = 3


KRUZHOK_KEYS = {
    "бонус": ("kruzhok_member_pct", "pct"),
    "глава": ("kruzhok_leader_pct", "pct"),
    "топ1": ("kruzhok_top1_pct", "pct"),
    "топ2": ("kruzhok_top2_pct", "pct"),
    "топ3": ("kruzhok_top3_pct", "pct"),
    "поинт": ("points_price", "amount"),
}
PHRASE_COOLDOWN = 3600


@command("фраза")
async def cmd_phrase(msg: Message, args):
    me = msg.from_user.id
    if not has_perm(me, "phrases"):
        return await msg.reply("У вас нет прав на эту команду.")
    sub = args[0].lower() if args else ""
    if sub == "добавить":
        parts = [p.strip() for p in raw_command_text(msg, skip_words=2).split("|")]
        if len(parts) != 3 or not all(parts):
            return await msg.reply(
                "Формат: ?фраза добавить Слава Фудзираме! | Партия гордится вами! Вы получили {amount} {cur}! | 50\n"
                "В ответе можно писать {amount} и {cur}.")
        trigger, reply_text, amt_text = parts
        amount = parse_amount(amt_text)
        if amount is None:
            return await msg.reply("Сумма должна быть положительным числом.")
        db.execute("INSERT OR REPLACE INTO phrases(trigger,reply,amount) VALUES(?,?,?)",
                   (trigger.lower(), reply_text, str(amount)))
        db.commit()
        return await msg.reply(f"Фраза «{html.escape(trigger)}» добавлена: {fmt(amount)} {CUR}.", parse_mode="HTML")
    if sub == "удалить":
        trigger = raw_command_text(msg, skip_words=2).strip().lower()
        if not trigger:
            return await msg.reply("Формат: ?фраза удалить текст фразы")
        db.execute("DELETE FROM phrases WHERE trigger=?", (trigger,))
        db.commit()
        return await msg.reply("Фраза удалена.")
    return await msg.reply(
        "Фразы:\n"
        "?фраза добавить триггер | ответ | сумма\n"
        "?фраза удалить триггер\n"
        "?фразы — список. Одна фраза награждает участника раз в час.")


@command("фразы")
async def cmd_phrases(msg: Message, args):
    rows = db.execute("SELECT * FROM phrases ORDER BY id").fetchall()
    if not rows:
        return await msg.reply("Фраз пока нет.")
    lines = [f"• {html.escape(r['trigger'])} → {fmt(r['amount'])} {CUR}" for r in rows]
    await msg.reply("Фразы:\n" + "\n".join(lines), parse_mode="HTML")


async def check_phrase(msg: Message, uid: int):
    text = (msg.text or "").strip().lower()
    if not text or text.startswith(S("prefix")):
        return
    row = db.execute("SELECT * FROM phrases WHERE trigger=?", (text,)).fetchone()
    if not row or banned(uid):
        return
    now = int(time.time())
    last = db.execute("SELECT ts FROM phrase_uses WHERE phrase_id=? AND user_id=?", (row["id"], uid)).fetchone()
    if last and now - last["ts"] < PHRASE_COOLDOWN:
        return
    total = int(row["amount"])
    add_balance(uid, total)
    db.execute("INSERT OR REPLACE INTO phrase_uses(phrase_id,user_id,ts) VALUES(?,?,?)", (row["id"], uid, now))
    db.commit()
    add_log(uid, uid, "phrase", total, row["trigger"])
    out = row["reply"].replace("{amount}", fmt(total)).replace("{cur}", CUR)
    await msg.reply(out)


def change_rank(actor: int, uid: int, up: bool) -> str:
    """Шаг по лестнице рангов. Только для владельцев."""
    if not is_owner(actor):
        return "Только владельцы могут менять ранги."
    if uid == actor:
        return "Себя менять нельзя."
    if is_owner(uid):
        return "Владельца менять нельзя."
    cur = rank_of(uid)
    if up:
        if cur == 0:
            new = 3
        elif cur == 3:
            new = 2
        elif cur == 2:
            new = 1
        else:
            return f"{mention(get_user(uid))} уже на максимальной должности (ранг 1)."
    else:
        if cur == 0:
            return "У участника и так нет ранга."
        new = cur + 1 if cur < 3 else 0
    db.execute("UPDATE users SET rank=? WHERE id=?", (new, uid))
    db.commit()
    add_log(actor, uid, "rank", new)
    return f"{mention(get_user(uid))} теперь: {rank_name(new)}."


def set_rank_exact(actor: int, uid: int, new: int) -> str:
    """Выдать ровно указанный ранг (1/2/3) или разжаловать (0). Только для владельцев."""
    if not is_owner(actor):
        return "Только владельцы могут менять ранги."
    if uid == actor:
        return "Себя менять нельзя."
    if is_owner(uid):
        return "Владельца менять нельзя."
    cur = rank_of(uid)
    if new != 0:
        if cur != 0 and cur <= new:
            return f"{mention(get_user(uid))} уже на более высокой или равной должности (ранг {cur})."
    else:
        if cur == 0:
            return f"{mention(get_user(uid))} и так обычный участник."
    db.execute("UPDATE users SET rank=? WHERE id=?", (new, uid))
    db.commit()
    add_log(actor, uid, "rank", new, "разжалован" if new == 0 else "")
    if new == 0:
        return f"{mention(get_user(uid))} полностью разжалован: теперь обычный участник."
    return f"{mention(get_user(uid))} теперь: {rank_name(new)}."


ANON_COOLDOWN = 60


def anon_row(aid: int):
    return db.execute("SELECT * FROM anon WHERE id=?", (aid,)).fetchone()


@command("анонимка")
async def cmd_anon(msg: Message, args):
    """?анонимка @юзер|id текст — в группе (ответом на сообщение тоже работает).
    В личке с ботом: ?анонимка @юзер текст — бот покажет, в какую общую группу
    (по названию, не по id) можно отправить, и сам проверит, что вы оба там состоите."""
    if not optional_feature(ANON_FLAG):
        return await msg.reply("Анонимные письма отключены оператором.")
    me = msg.from_user.id
    in_private = msg.chat.type == "private"
    if not in_private and not is_allowed_group(msg.chat.id):
        return await msg.reply("Эта группа не подключена к AuricLedger.")
    uid, rest = await resolve_target(msg, args)
    body = raw_command_text(msg, skip_words=1)
    if uid is None:
        if in_private:
            return await msg.reply("Укажите получателя: @юзер или id (он должен хоть раз писать в группе с ботом).")
        return await msg.reply("Укажите получателя: ответом на сообщение, @юзер или id.")
    if msg.reply_to_message is None:

        body = " ".join(a for a in body.split() if not (a.startswith("@") or (a.isdigit() and len(a) >= 6))).strip()
    if not body:
        return await msg.reply("Напишите текст анонимки.")
    if len(body) > 1000:
        return await msg.reply("Слишком длинный текст (максимум 1000 символов).")
    if uid == me:
        return await msg.reply("Нельзя отправить анонимку самому себе.")

    if in_private:
        my_groups = await groups_of_user(msg.bot, me)
        target_groups = await groups_of_user(msg.bot, uid)
        common = [g for g in my_groups if g in target_groups]
        if not common:
            return await msg.reply("У вас с получателем нет общей подключённой группы — отправлять некуда.")
        now = int(time.time())
        db.execute(
            "INSERT INTO anon_draft(sender_id,target_id,text,created_ts) VALUES(?,?,?,?) "
            "ON CONFLICT(sender_id) DO UPDATE SET target_id=excluded.target_id, "
            "text=excluded.text, created_ts=excluded.created_ts",
            (me, uid, body, now),
        )
        db.commit()
        grid = [[(group_title(g), f"anon:pick:{g}")] for g in common]
        return await msg.reply(
            f"Куда отправить анонимку для {mention(get_user(uid))}? Выберите группу:",
            parse_mode="HTML", reply_markup=kb(grid),
        )

    last = db.execute("SELECT created_ts FROM anon WHERE sender_id=? ORDER BY id DESC LIMIT 1", (me,)).fetchone()
    now = int(time.time())
    if last and not is_owner(me) and now - last["created_ts"] < ANON_COOLDOWN:
        return await msg.reply(f"Подождите {ANON_COOLDOWN - (now - last['created_ts'])} сек. перед следующей анонимкой.")
    db.execute("INSERT INTO anon(sender_id,target_id,text,created_ts,msg_chat) VALUES(?,?,?,?,?)",
               (me, uid, body, now, msg.chat.id))
    aid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.commit()
    target = get_user(uid)
    sent = await msg.bot.send_message(
        msg.chat.id,
        f"Вам пришло письмо, {mention(target)}! Нажмите кнопку, чтобы прочитать. Личность отправителя и текст доступны оператору бота.",
        parse_mode="HTML",
        reply_markup=kb([[("Открыть анонимку", f"anon:open:{aid}")]]),
    )
    db.execute("UPDATE anon SET msg_id=? WHERE id=?", (sent.message_id, aid))
    db.commit()
    add_log(me, uid, "anon_send", 0, f"анонимка #{aid}")
    try:
        await msg.delete()
    except Exception:
        pass


async def handle_anon_cb(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    parts = d.split(":")

    if parts[1] == "pick":
        gid = int(parts[2])
        if not is_allowed_group(gid) or not is_group_enabled(gid):
            return await cb.answer("Группа не подключена или отключена.", show_alert=True)
        me = uid
        draft = db.execute("SELECT * FROM anon_draft WHERE sender_id=?", (me,)).fetchone()
        if not draft:
            return await cb.answer("Черновик анонимки не найден — отправьте команду заново.", show_alert=True)
        target_id, body = draft["target_id"], draft["text"]
        try:
            m1 = await cb.bot.get_chat_member(gid, me)
            m2 = await cb.bot.get_chat_member(gid, target_id)
            ok = (m1.status in ("member", "administrator", "creator")
                  and m2.status in ("member", "administrator", "creator"))
        except Exception:
            ok = False
        if not ok:
            return await cb.answer("Один из вас больше не состоит в этой группе.", show_alert=True)
        last = db.execute("SELECT created_ts FROM anon WHERE sender_id=? ORDER BY id DESC LIMIT 1", (me,)).fetchone()
        now = int(time.time())
        if last and not is_owner(me) and now - last["created_ts"] < ANON_COOLDOWN:
            return await cb.answer(f"Подождите {ANON_COOLDOWN - (now - last['created_ts'])} сек.", show_alert=True)
        db.execute("INSERT INTO anon(sender_id,target_id,text,created_ts,msg_chat) VALUES(?,?,?,?,?)",
                   (me, target_id, body, now, gid))
        aid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.commit()
        target = get_user(target_id)
        sent = await cb.bot.send_message(
            gid,
            f"Вам пришло письмо, {mention(target)}! Нажмите кнопку, чтобы прочитать. Личность отправителя и текст доступны оператору бота.",
            parse_mode="HTML",
            reply_markup=kb([[("Открыть анонимку", f"anon:open:{aid}")]]),
        )
        db.execute("UPDATE anon SET msg_id=? WHERE id=?", (sent.message_id, aid))
        db.execute("DELETE FROM anon_draft WHERE sender_id=?", (me,))
        db.commit()
        add_log(me, target_id, "anon_send", 0, f"анонимка #{aid}")
        try:
            await cb.message.edit_text(
                f"Анонимка #{aid} отправлена получателю {mention(target)} в группу «{html.escape(group_title(gid))}».",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return await cb.answer("Отправлено.")

    if parts[1] == "open":
        row = anon_row(int(parts[2]))
        if not row:
            return await cb.answer("Анонимка не найдена.", show_alert=True)
        if uid == row["target_id"]:


            text = row["text"]
            popup = text if len(text) <= 195 else text[:195] + "…"
            return await cb.answer(popup, show_alert=True)
        if is_owner(uid):
            db.execute("UPDATE anon SET opened_by_owner=1 WHERE id=?", (row["id"],))
            db.commit()
            try:
                await cb.bot.send_message(uid, f"Анонимка #{row['id']}\nОт: {mention(get_user(row['sender_id']))}\n"
                                              f"Получатель: {mention(get_user(row['target_id']))}\n\n{html.escape(row['text'])}",
                                          parse_mode="HTML")
                return await cb.answer("Отправлено вам в личку.")
            except Exception:
                return await cb.answer("Не удалось написать вам в личку: сначала нажмите Start у бота.", show_alert=True)
        return await cb.answer("Это письмо не для вас.", show_alert=True)
    return await cb.answer()


@command("анонимки")
async def cmd_anon_list(msg: Message, args):
    if not optional_feature(ANON_FLAG):
        return await msg.reply("Анонимные письма отключены.")
    me = msg.from_user.id
    if msg.chat.type != "private":
        return await msg.reply("Список анонимок доступен только в личке с ботом.")
    if not is_owner(me):
        return await msg.reply("Только владельцы могут просматривать анонимки.")
    rows = db.execute("SELECT * FROM anon ORDER BY id DESC LIMIT 15").fetchall()
    if not rows:
        return await msg.reply("Анонимок пока нет.")
    lines, grid = ["Анонимки (видно только владельцам):"], []
    for r in rows:
        lines.append(f"#{r['id']} → {mention(get_user(r['target_id']))}"
                     f"{' · проверено' if r['opened_by_owner'] else ''}")
        grid.append([(f"Раскрыть #{r['id']}", f"anon:reveal:{r['id']}")])
    await msg.reply("\n".join(lines), parse_mode="HTML", reply_markup=kb(grid))


async def handle_anon_reveal(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    if cb.message.chat.type != "private" or not is_owner(uid):
        return await cb.answer("Нет доступа.", show_alert=True)
    row = anon_row(int(d.split(":")[2]))
    if not row:
        return await cb.answer("Анонимка не найдена.", show_alert=True)
    db.execute("UPDATE anon SET opened_by_owner=1 WHERE id=?", (row["id"],))
    db.commit()
    text = (f"Анонимка #{row['id']}\nОт: {mention(get_user(row['sender_id']))}\n"
            f"Получатель: {mention(get_user(row['target_id']))}\n\n{html.escape(row['text'])}")
    await cb.message.answer(text, parse_mode="HTML")
    return await cb.answer()


@command("помощь")
async def cmd_help(msg: Message, args):
    p = S("prefix")
    text = (
        "Команды AuricLedger\n\nТолько условные игровые баллы AL; они не имеют денежной стоимости, не обмениваются и не выводятся.\n\n"
        f"{p}баланс — показать баланс; ответом на сообщение — баланс указанного пользователя.\n"
        f"{p}топ — рейтинг группы; {p}топ всех — общий рейтинг без упоминаний через @.\n"
        f"{p}балансы — полный список балансов, только в личных сообщениях.\n"
        f"{p}сжечь все 10% — массово удалить 10% валюты у всех, кроме владельцев.\n"
        f"{p}попросить кредит 100k — отправить заявку администрации.\n"
        f"{p}кредит рейтинг — свой рейтинг; ответом на сообщение — рейтинг пользователя.\n"
        f"{p}кредит история — своя история; ответом на сообщение — история пользователя.\n"
        f"{p}кредит погасить — погасить собственный кредит.\n"
        f"{p}кредит настройки 50% 7 дней бан баланса 14 дней мут 2 дня — изменить стандартные условия.\n"
        f"{p}кредит выдать 100k 50% 14 дней бан баланса 30 дней — выдать кредит ответом на сообщение.\n"
        f"{p}бан 3 дня / {p}бан 20 секунд / {p}бан баланса 2 часа — блок ответом или @юзер.\n"
        f"{p}мут 20 минут / {p}размут — запрет писать в группах.\n"
        f"{p}поинты купить сумма / {p}кружки топ — поинты и топ кружков.\n"
        f"{p}фраза добавить триггер | ответ | сумма / {p}фразы — настраиваемые фразы.\n"
        f"{p}анонимка — отключаемые письма: отправитель и текст сохраняются в БД и доступны владельцам. Не используйте для секретов.\n"
        f"{p}общий сбор [текст] — тег всех участников этой группы.\n"
        f"{p}сообщение id_группы текст — отправить сообщение в группу.\n\n"
        "Суммы поддерживают k и m: 9k = 9 000, 2.5k = 2 500, 9m = 9 000 000.\n"
        "Время: 20 секунд, 5 минут, 2 часа, 3 дня, 1 неделя; также 20с, 5м, 2ч, 3д."
    )
    if is_owner(msg.from_user.id):
        text += (
            "\n\nКоманды владельцев (ответом на сообщение, по @юзер или по tg id):\n"
            f"{p}повысить — поднять на ступень по лестнице (обычный → 3 → 2 → 1).\n"
            f"{p}повысить 1 / {p}повысить 2 / {p}повысить 3 — выдать конкретный ранг.\n"
            f"{p}понизить — опустить на ступень по лестнице (1 → 2 → 3 → обычный).\n"
            f"{p}понизить 1 / {p}понизить 2 / {p}понизить 3 — выдать конкретный более низкий ранг.\n"
            f"{p}разжаловать — полностью снять права администратора.\n"
            f"{p}бан — помимо блокировки баланса, исключает из групп и полностью "
            f"останавливает работу бота с этим пользователем до {p}разбан."
        )
    if rank_of(msg.from_user.id) in (1, 2, 3):
        text += "\n\nАдминистративные команды отображаются только при наличии соответствующих прав."
    await msg.reply(text)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def admin_capabilities(uid: int) -> str:
    """Кратко показывает админу его ранг и доступные команды."""
    r = rank_of(uid)
    if r not in (1, 2, 3):
        return ""
    if is_owner(uid):
        return (
            "Ваш статус: владелец.\n\n"
            "Доступны все команды и разделы панели, включая Топы и Опасную зону.\n"
            "Дополнительно доступны: ?админы, ?сделка, ?группа, ?кредит, "
            "?повысить, ?понизить, ?разжаловать."
        )
    items = ["?сделка"]
    if has_perm(uid, "give"): items.append("?начислить")
    if has_perm(uid, "fine"): items.append("?штраф")
    if has_perm(uid, "burn"): items.append("?сжечь")
    if has_perm(uid, "ban"): items.extend(["?бан", "?разбан"])
    if has_perm(uid, "market_del"): items.append("?рынок удалить")
    if has_perm(uid, "set_reward"): items.extend(["?награда", "?пачка"])
    if has_perm(uid, "set_daily"): items.append("?ежедневка")
    if has_perm(uid, "set_casino"): items.append("?казино")
    if has_perm(uid, "manage_groups"): items.extend(["?группа", "?начисления"])
    if has_perm(uid, "disputes"): items.append("?сделка N вернуть/оставить")
    if has_perm(uid, "credit"): items.extend(["?кредит выдать", "?кредит настройки"])
    if has_perm(uid, "tax"): items.append("?налог")
    if has_perm(uid, "mass_call"): items.append("?общий сбор [текст] (владельцы в личке: ?общий сбор всех текст)")
    if has_perm(uid, "broadcast"): items.append("?сообщение id_группы текст (владельцы в личке: ?сообщение всем текст)")
    return (f"Ваш статус: администратор (ранг {r}).\n\n"
            "Доступные команды:\n" + ", ".join(items))


def panel_allowed(uid: int, key: str) -> bool:

    if key == "casino" and not optional_feature(POINT_GAMES_FLAG):
        return False
    if key in ("ranks", "tops", "danger"):
        return is_owner(uid)
    if is_owner(uid) or rank_of(uid) == 1:
        return True
    mapping = {
        "reward": "set_reward",
        "daily": "set_daily",
        "casino": "set_casino",
        "groups": "manage_groups",
        "disputes": "disputes",
        "credits": "credit",
        "punish": "ban",
        "phrases": "phrases",
        "stats": "give",
        "users": "give",
    }
    if key in ("perms", "perms2", "perms3", "market", "logs"):
        return False
    perm = mapping.get(key)
    return bool(perm and has_perm(uid, perm))


def main_menu(uid=None):
    rows = []
    if uid is None or panel_allowed(uid, "reward"):
        rows.append([("Награда за сообщения", "m:reward")])
    if uid is None or panel_allowed(uid, "daily"):
        rows.append([("Ежедневка", "m:daily")])
    if uid is None or panel_allowed(uid, "casino"):
        rows.append([("Казино", "m:casino")])
    if uid is None or (rank_of(uid) == 1):
        rows.append([("Права рангов 2 и 3", "m:perms")])
    if uid is None or panel_allowed(uid, "groups"):
        rows.append([("Группы", "m:groups")])
    if uid is None or rank_of(uid) == 1:
        rows.append([("Рынок", "m:market")])
    if uid is not None and panel_allowed(uid, "credits"):
        rows.append([("Кредиты", "m:credits")])
    if uid is None or panel_allowed(uid, "punish"):
        rows.append([("Наказания", "m:punish")])
    if uid is None or panel_allowed(uid, "ranks"):
        rows.append([("Ранги", "m:ranks")])
    if uid is None or panel_allowed(uid, "phrases"):
        rows.append([("Фразы", "m:phrases")])
    if uid is None or panel_allowed(uid, "stats"):
        rows.append([("Статистика и топы", "m:stats")])
    if uid is None or is_owner(uid):
        rows.append([("Топы", "m:tops")])
    if uid in OWNER_IDS:
        rows.append([("Логи", "m:logs"), ("Опасная зона", "m:danger")])
    rows.append([("Обновить", "m:main")])
    return kb(rows)


LOG_WINDOW = 3 * 86400


def logs_rows(page=0, per_page=12):
    page = max(0, int(page))
    offset = page * per_page
    since = int(time.time()) - LOG_WINDOW
    return db.execute(
        "SELECT * FROM log WHERE ts>=? ORDER BY id DESC LIMIT ? OFFSET ?",
        (since, per_page, offset)
    ).fetchall()


def panel_text_logs(page=0):
    rows = logs_rows(page)
    total = db.execute("SELECT COUNT(*) FROM log WHERE ts>=?", (int(time.time()) - LOG_WINDOW,)).fetchone()[0]
    if not rows:
        return f"Логи за 3 дня\n\nЛогов пока нет.\nВсего: {total}"

    lines = [
        f"ЛОГИ AuricLedger за 3 дня — страница {page + 1}",
        f"Всего записей: {total}",
        "",
    ]
    for r in rows:
        ts = time.strftime("%d.%m %H:%M:%S", time.localtime(r["ts"] or 0))
        actor = r["actor"] if r["actor"] is not None else "—"
        target = r["target"] if r["target"] is not None else "—"
        amount = r["amount"] or 0
        note = (r["note"] or "").replace("\n", " ")
        amount_text = f" | {amount} {CUR}" if amount else ""
        note_text = f" | {note}" if note else ""
        lines.append(
            f"#{r['id']} [{ts}] {r['action']}\n"
            f"  actor: {actor} → target: {target}{amount_text}{note_text}"
        )
    return "\n".join(lines)[:4000]


def panel_kb_logs(page=0):
    page = max(0, int(page))
    total = db.execute("SELECT COUNT(*) FROM log WHERE ts>=?", (int(time.time()) - LOG_WINDOW,)).fetchone()[0]
    per_page = 12
    max_page = max(0, (total - 1) // per_page) if total else 0
    rows = []
    nav = []
    if page > 0:
        nav.append((" Назад", f"l:page:{page - 1}"))
    if page < max_page:
        nav.append(("Далее", f"l:page:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(back_row())
    return kb(rows)


def back_row():
    return [("« Назад", "m:main")]


def panel_text_reward():
    return (f"Награда за сообщения\n\nСейчас: {S('reward_amount')} {CUR} за каждые {S('reward_batch')} сообщений.")


def panel_kb_reward():
    return kb([
        [("−1", "r:amt:-1"), ("+1", "r:amt:1"), ("−10", "r:amt:-10"), ("+10", "r:amt:10")],
        [("Пачка −10", "r:bat:-10"), ("Пачка +10", "r:bat:10"), ("Пачка −50", "r:bat:-50"), ("Пачка +50", "r:bat:50")],
        back_row(),
    ])


def panel_text_daily():
    st = "включена" if S("daily_enabled") == "1" else "выключена"
    return f"Ежедневная награда\nСостояние: {st}\nСумма: {S('daily_amount')} {CUR}"


def panel_kb_daily():
    return kb([
        [("−10", "d:amt:-10"), ("+10", "d:amt:10"), ("−100", "d:amt:-100"), ("+100", "d:amt:100")],
        [("Вкл/выкл", "d:toggle")],
        back_row(),
    ])


def panel_text_casino():
    st = "включено" if S("casino_enabled") == "1" else "выключено"
    return (f"Казино\nСостояние: {st}\nМинимальная ставка: {S('casino_min')}\n"
            f"Шанс выигрыша: {S('casino_chance')}%\nМножитель: {S('casino_win_mult')}")


def panel_kb_casino():
    return kb([
        [("Мин −100", "c:min:-100"), ("Мин +100", "c:min:100"), ("Мин −500", "c:min:-500"), ("Мин +500", "c:min:500")],
        [("Мин −1k", "c:min:-1000"), ("Мин +1k", "c:min:1000"), ("Мин −10k", "c:min:-10000"), ("Мин +10k", "c:min:10000")],
        [("Шанс −0.001", "c:ch:-0.001"), ("Шанс +0.001", "c:ch:0.001"), ("Шанс −0.01", "c:ch:-0.01"), ("Шанс +0.01", "c:ch:0.01")],
        [("Шанс −1", "c:ch:-1"), ("Шанс +1", "c:ch:1"), ("Шанс −5", "c:ch:-5"), ("Шанс +5", "c:ch:5")],
        [("Множ. −1", "c:mul:-1"), ("Множ. +1", "c:mul:1"), ("Множ. −10", "c:mul:-10"), ("Множ. +10", "c:mul:10")],
        [("Множ. −100", "c:mul:-100"), ("Множ. +100", "c:mul:100"), ("Множ. −1k", "c:mul:-1000"), ("Множ. +1k", "c:mul:1000")],
        [("Вкл/выкл", "c:toggle")],
        back_row(),
    ])


def panel_kb_perms(rank: int):
    rows = []
    for p, desc in PERMS.items():
        row = db.execute("SELECT allowed FROM perms WHERE rank=? AND perm=?", (rank, p)).fetchone()
        on = bool(row and row["allowed"])
        rows.append([(f"{'ВКЛ' if on else 'ВЫКЛ'} — {desc}", f"pm:{rank}:{p}")])
    other = 3 if rank == 2 else 2
    rows.append([(f"Перейти к рангу {other}", f"m:perms{other}")])
    rows.append(back_row())
    return kb(rows)


def panel_kb_groups():
    rows = []
    for g in db.execute("SELECT * FROM groups ORDER BY title,id").fetchall():
        state = "ВКЛ" if g["enabled"] else "ВЫКЛ"
        title = (g["title"] or str(g["id"]))[:45]
        rows.append([(f"{state} — {title}", f"g:{g['id']}")])
    rows.append(back_row())
    return kb(rows)


def panel_text_market():
    return f"Рынок\nЛимит товаров на человека: {S('market_limit')}"


def panel_kb_market():
    return kb([[("−1", "k:lim:-1"), ("+1", "k:lim:1")], back_row()])


def panel_text_credits():
    return (
        "Настройки кредитов\n\n"
        f"Стандартная ставка: {S('credit_default_rate')}%\n"
        f"Стандартный срок: {S('credit_default_days')} дней\n"
        f"Штраф за просрочку: долг умножается на {S('credit_default_penalty')}\n"
        f"Бан баланса при просрочке: {S('credit_default_ban_days')} дней\n"
        f"Мут при просрочке: {S('credit_default_mute_days')} дней"
    )

def panel_kb_credits():
    return kb([back_row()])


def panel_text_stats():
    users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    deals = db.execute("SELECT COUNT(*) FROM deals").fetchone()[0]
    day_ago = int(time.time()) - 86400
    credits_active = db.execute("SELECT COUNT(*) FROM credits WHERE status IN ('active','overdue')").fetchone()[0]
    logs_day = db.execute("SELECT COUNT(*) FROM log WHERE ts>=?", (day_ago,)).fetchone()[0]
    return ("Статистика AuricLedger\n\n"
            f"Пользователей: {users}\n"
            f"Сделок всего: {deals}\n"
            f"Активных кредитов: {credits_active}\n"
            f"Операций за сутки: {logs_day}")


def panel_kb_stats():
    return kb([[("Обновить", "m:stats")], back_row()])


def panel_text_tops():
    return ("Топы\n\n"
            "Раздел только для владельцев. Выберите категорию топа. "
            "В карточке участника будут показаны id и доступная информация, "
            "а также действия: убрать/вернуть в топ, забанить, изменить ранг.")


def panel_kb_tops():
    return kb([
        [("Топ слива / казино", "tp:cat:casino")],
        [("Топ всех (по балансу)", "tp:cat:all")],
        [("Топ по группам", "tp:cat:groups")],
        back_row(),
    ])


def panel_kb_tops_groups():
    rows = []
    for g in db.execute("SELECT * FROM groups ORDER BY title").fetchall():
        title = (g["title"] or str(g["id"]))[:28]
        rows.append([(title, f"tp:grp:{g['id']}")])
    rows.append([("« Назад", "m:tops")])
    return kb(rows)


def _top_casino_rows(limit=20):
    sums = {}
    for r in db.execute("SELECT actor, amount FROM log WHERE action='casino_lose'"):
        try:
            sums[r["actor"]] = sums.get(r["actor"], 0) + int(r["amount"])
        except (TypeError, ValueError):
            pass
    return sorted(sums.items(), key=lambda kv: kv[1], reverse=True)[:limit]



def _top_balance_rows(group_id=None, limit=20, valid_ids=None):
    if valid_ids is None:
        if group_id is None:
            rows = db.execute("SELECT * FROM users").fetchall()
        else:
            rows = db.execute(
                "SELECT u.* FROM users u JOIN user_group g ON g.user_id=u.id WHERE g.group_id=?",
                (group_id,)
            ).fetchall()
    elif not valid_ids:
        rows = []
    else:
        placeholders = ",".join("?" for _ in valid_ids)
        rows = db.execute(
            f"SELECT * FROM users WHERE id IN ({placeholders})", tuple(valid_ids)
        ).fetchall()
    rows = sorted(rows, key=lambda r: int(r["balance"] or "0"), reverse=True)[:limit]
    return [(r["id"], int(r["balance"] or "0")) for r in rows]




async def panel_kb_top_list(bot: Bot, category: str, group_id=None):
    valid_ids = await active_users_set(
        bot, int(group_id) if category == "groups" and group_id is not None else None,
        force=True
    )
    if category == "casino":
        data = [(uid, value) for uid, value in _top_casino_rows()
                if uid in valid_ids][:20]
        suffix = CUR + " слито"
    else:
        data = _top_balance_rows(
            int(group_id) if category == "groups" and group_id is not None else None,
            valid_ids=valid_ids
        )
        suffix = CUR

    rows = []
    for i, (uid, val) in enumerate(data, 1):
        u = get_user(uid)
        name = (u["username"] or u["name"] or str(uid))[:22]
        rows.append([(f"{i}. {name} — {fmt(val)} {suffix}",
                      f"tp:card:{category}:{group_id or 0}:{uid}")])
    if not rows:
        rows.append([("Пусто", "noop")])
    back_target = f"tp:cat:{category}" if category == "groups" else "m:tops"
    rows.append([("« Назад", back_target)])
    return kb(rows)



def panel_text_top_card(uid: int) -> str:
    u = get_user(uid)
    bal = int(u["balance"] or "0")
    r = rank_of(uid)
    ban_left = banned(uid)
    groups = db.execute(
        "SELECT g.title, ug.msg_count FROM user_group ug JOIN groups g ON g.id=ug.group_id WHERE ug.user_id=?",
        (uid,)).fetchall()
    lost = sum(
        int(row["amount"] or "0") for row in db.execute(
            "SELECT amount FROM log WHERE action='casino_lose' AND actor=?", (uid,)
        )
    )
    won = sum(
        int(row["amount"] or "0") for row in db.execute(
            "SELECT amount FROM log WHERE action='casino_win' AND actor=?", (uid,)
        )
    )
    last_log = db.execute("SELECT ts FROM log WHERE actor=? ORDER BY ts DESC LIMIT 1", (uid,)).fetchone()
    last_seen = time.strftime("%d.%m.%Y %H:%M", time.localtime(last_log["ts"])) if last_log else "нет данных"
    deals = db.execute("SELECT COUNT(*) FROM deals WHERE buyer_id=? OR seller_id=?", (uid, uid)).fetchone()[0]
    credits_active = db.execute("SELECT COUNT(*) FROM credits WHERE user_id=? AND status IN ('active','overdue')", (uid,)).fetchone()[0]

    lines = [
        f"Карточка участника {mention(u)}",
        "",
        f"ID: <code>{uid}</code>",
        f"Username: {html.escape(u['username'])}" if u["username"] else "Username: не указан",
        f"Имя в Telegram: {html.escape(u['name'] or '—')}",
        "",
        f"Баланс: {fmt(bal)} {CUR}",
        f"Ранг: {rank_name(r)}",
        f"Бан баланса: {'до ' + fmt_duration(ban_left) if ban_left else 'нет'}",
        "",
        f"Слито в казино: {fmt(lost)} {CUR}",
        f"Выиграно в казино: {fmt(won)} {CUR}",
        f"Сделок (куплено/продано): {deals}",
        f"Активных кредитов: {credits_active}",
        f"Последняя активность (по логам): {last_seen}",
        "",
        "Группы и сообщения:",
    ]
    if groups:
        for g in groups:
            lines.append(f"• {html.escape(g['title'] or '—')}: {g['msg_count']} сообщ.")
    else:
        lines.append("• нет данных по группам")
    lines.append("")
    lines.append("Номер телефона Telegram боту недоступен без явного согласия пользователя — показать его нельзя.")
    return "\n".join(lines)


def panel_kb_top_card(category: str, group_id, uid: int):
    hidden = db.execute(
        "SELECT 1 FROM log WHERE action='casino_lose_hidden' AND actor=? LIMIT 1", (uid,)).fetchone()
    rows = []
    if category == "casino":
        if hidden:
            rows.append([("Вернуть в топ слива", f"tp:hide:show:{uid}")])
        else:
            rows.append([("Убрать из топа слива", f"tp:hide:hide:{uid}")])
    rows.append([("Забанить (баланс)", f"tp:ban:{uid}"), ("Разбанить", f"tp:unban:{uid}")])
    rows.append([("Открыть раздел «Ранги»", f"rk:pick:{uid}")])
    back_target = f"tp:cat:{category}" if category != "groups" else f"tp:grp:{group_id}"
    rows.append([("« К списку", back_target), ("« В Топы", "m:tops")])
    return kb(rows)


DB_WIPE_PENDING = set()


def panel_text_danger():
    return ("Опасная зона\n\n"
            "Здесь можно полностью удалить SQL базу данных бота (все балансы, ранги, логи, сделки и т.д.). "
            "Действие необратимо. Доступно только владельцам.")


def panel_kb_danger():
    return kb([
        [("Удалить SQL базу", "db:wipe:1")],
        back_row(),
    ])


def wipe_database():
    """Полностью удаляет все данные и пересоздаёт пустую структуру базы."""
    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
    for t in tables:
        db.execute(f"DELETE FROM {t}")
    db.commit()
    init_db()


PUNISH_ACTIONS = {
    "ban_bal": "Бан баланса",
    "unban_bal": "Снять бан баланса",
    "mute": "Мут",
    "unmute": "Размут",
}
PUNISH_NEEDS_TIME = {"ban_bal", "mute"}
PUNISH_DURATIONS = [("10 мин", 600), ("1 час", 3600), ("1 день", 86400),
                    ("3 дня", 259200), ("7 дней", 604800)]


def punish_candidates(limit=12):
    """Участники, которых видел бот в группах: сначала самые активные."""
    rows = db.execute(
        "SELECT u.* FROM users u JOIN user_group g ON g.user_id=u.id "
        "GROUP BY u.id ORDER BY MAX(g.msg_count) DESC LIMIT ?", (limit * 2,)).fetchall()
    return [r for r in rows if not is_owner(r["id"])][:limit]


def panel_text_punish():
    return ("Наказания\n\n"
            "1. Выберите действие.\n2. Выберите участника из списка.\n"
            "3. Для бана и мута выберите срок.\n\n"
            "Баланс участника можно посмотреть командой ?баланс.")


def panel_kb_punish():
    return kb([
        [("Бан баланса", "p:act:ban_bal"), ("Снять бан баланса", "p:act:unban_bal")],
        [("Мут", "p:act:mute"), ("Размут", "p:act:unmute")],
        back_row(),
    ])


async def apply_punish(bot: Bot, actor: int, uid: int, action: str, seconds: int) -> str:
    """Выполняет наказание с теми же проверками, что и команды."""
    if not is_owner(actor) and (is_owner(uid) or (rank_of(uid) != 0 and rank_of(uid) <= rank_of(actor))):
        return "Нельзя наказать владельца или равного/старшего по рангу."
    target = mention(get_user(uid))
    if action == "ban_bal":
        db.execute("UPDATE users SET ban_until=? WHERE id=?", (int(time.time()) + seconds, uid))
        db.commit()
        add_log(actor, uid, "ban", seconds, "баланс")
        return f"Баланс {target} заблокирован на {fmt_duration(seconds)}."
    if action == "unban_bal":
        db.execute("UPDATE users SET ban_until=0 WHERE id=?", (uid,))
        db.commit()
        add_log(actor, uid, "unban", 0, "баланс")
        return f"Бан баланса {target} снят."
    if action == "mute":
        until = int(time.time()) + seconds
        failed, last_err = 0, ""
        for gid in group_ids():
            try:
                await bot.restrict_chat_member(gid, uid, permissions=ChatPermissions(can_send_messages=False), until_date=until)
            except Exception as e:
                failed += 1
                last_err = str(e)
                print(f"Не удалось замутить {uid} в {gid}: {e!r}")
        add_log(actor, uid, "mute", seconds)
        note = "" if not failed else f" (не удалось в {failed} группах — {html.escape(last_err)}. Проверьте, что бот админ с правом «Блокировать участников»)"
        return f"{target} в муте на {fmt_duration(seconds)}.{note}"
    if action == "unmute":
        perms = ChatPermissions(can_send_messages=True, can_send_media_messages=True,
                                can_send_other_messages=True, can_add_web_page_previews=True)
        for gid in group_ids():
            try:
                await bot.restrict_chat_member(gid, uid, permissions=perms)
            except Exception as e:
                print(f"Не удалось размутить {uid} в {gid}: {e!r}")
        add_log(actor, uid, "unmute", 0)
        return f"Мут с {target} снят."
    return "Неизвестное действие."


async def handle_punish_cb(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    if not has_perm(uid, "ban"):
        return await cb.answer("Нет прав.", show_alert=True)
    parts = d.split(":")
    step = parts[1]

    if step == "act":
        action = parts[2]
        if action not in PUNISH_ACTIONS:
            return await cb.answer("Неизвестное действие.", show_alert=True)
        rows, buttons = punish_candidates(), []
        for r in rows:
            name = (r["username"] or r["name"] or str(r["id"]))[:24]
            buttons.append((name, f"p:tgt:{action}:{r['id']}"))
        if not buttons:
            return await cb.answer("Пока некого выбрать: участников бот ещё не видел.", show_alert=True)
        grid = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        grid.append([("« Назад", "m:punish")])
        await cb.message.edit_text(f"{PUNISH_ACTIONS[action]}: выберите участника", reply_markup=kb(grid))
        return await cb.answer()

    if step == "tgt":
        action, target = parts[2], int(parts[3])
        if action in PUNISH_NEEDS_TIME:
            grid = [[(t, f"p:dur:{action}:{target}:{s}") for t, s in PUNISH_DURATIONS[:3]],
                    [(t, f"p:dur:{action}:{target}:{s}") for t, s in PUNISH_DURATIONS[3:]],
                    [("« Назад", f"p:act:{action}")]]
            await cb.message.edit_text(f"{PUNISH_ACTIONS[action]} для {mention(get_user(target))}: выберите срок",
                                       reply_markup=kb(grid), parse_mode="HTML")
            return await cb.answer()
        text = await apply_punish(cb.bot, uid, target, action, 0)
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb([[("« В наказания", "m:punish")]]))
        return await cb.answer("Готово.")

    if step == "dur":
        action, target, seconds = parts[2], int(parts[3]), int(parts[4])
        text = await apply_punish(cb.bot, uid, target, action, seconds)
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb([[("« В наказания", "m:punish")]]))
        return await cb.answer("Готово.")

    return await cb.answer()


def panel_kb_refresh(key: str):
    return kb([[("Обновить", f"m:{key}")], back_row()])


def panel_text_ranks():
    return "Ранги\n\nДоступно только владельцам. Выберите участника, затем назначьте должность."


def panel_kb_ranks():
    rows = []
    for r in punish_candidates():
        name = (r["username"] or r["name"] or str(r["id"]))[:24]
        rows.append([(name, f"rk:pick:{r['id']}")])
    rows.append(back_row())
    return kb(rows)


def panel_text_phrases():
    rows = db.execute("SELECT * FROM phrases ORDER BY id").fetchall()
    lines = ["Фразы", ""]
    if not rows:
        lines.append("Фраз пока нет.")
    lines += [f"• {r['trigger']} → {r['amount']} {CUR}" for r in rows]
    lines += ["", "Добавить: ?фраза добавить триггер | ответ | сумма"]
    return "\n".join(lines)


async def handle_rank_cb(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    if not is_owner(uid):
        return await cb.answer("Только владельцы могут управлять рангами.", show_alert=True)
    parts = d.split(":")
    if parts[1] == "pick":
        target = int(parts[2])
        cur = rank_of(target)
        markup = kb([
            [("Повысить (по лестнице)", f"rk:do:up:{target}"), ("Понизить (по лестнице)", f"rk:do:down:{target}")],
            [("Ранг 1", f"rk:set:1:{target}"), ("Ранг 2", f"rk:set:2:{target}"), ("Ранг 3", f"rk:set:3:{target}")],
            [("Разжаловать", f"rk:set:0:{target}")],
            [("« Назад", "m:ranks")],
        ])
        await cb.message.edit_text(f"Участник {mention(get_user(target))}: {rank_name(cur)}",
                                   parse_mode="HTML", reply_markup=markup)
        return await cb.answer()
    if parts[1] == "do":
        text = change_rank(uid, int(parts[3]), parts[2] == "up")
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb([[("« К рангам", "m:ranks")]]))
        return await cb.answer()
    if parts[1] == "set":
        new_rank = int(parts[2])
        target = int(parts[3])
        text = set_rank_exact(uid, target, new_rank)
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb([[("« К рангам", "m:ranks")]]))
        return await cb.answer()
    return await cb.answer()


async def handle_tops_cb(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    if not is_owner(uid):
        return await cb.answer("Только владельцы могут открывать топы.", show_alert=True)
    parts = d.split(":")

    if parts[1] == "cat":
        category = parts[2]
        if category == "groups":
            await cb.message.edit_text("Топы по группам\n\nВыберите группу.", reply_markup=panel_kb_tops_groups())
            return await cb.answer()
        title = "Топ слива / казино" if category == "casino" else "Топ всех участников (по балансу)"
        await cb.message.edit_text(f"{title}\n\nВыберите участника, чтобы открыть карточку.",
                                   reply_markup=await panel_kb_top_list(cb.bot, category))
        return await cb.answer()

    if parts[1] == "grp":
        group_id = int(parts[2])
        g = db.execute("SELECT title FROM groups WHERE id=?", (group_id,)).fetchone()
        title = (g["title"] if g else str(group_id)) or str(group_id)
        await cb.message.edit_text(f"Топ группы «{html.escape(title)}»\n\nВыберите участника.",
                                   parse_mode="HTML",
                                   reply_markup=await panel_kb_top_list(cb.bot, "groups", group_id))
        return await cb.answer()

    if parts[1] == "card":
        category = parts[2]
        group_id = int(parts[3])
        target = int(parts[4])
        if group_id:
            still_member = await check_group_membership(cb.bot, group_id, target, force=True)
        else:
            still_member = await user_in_allowed_groups(cb.bot, target)
        if still_member is not True:
            return await cb.answer("Участник больше не состоит в подключённых группах.", show_alert=True)
        text = panel_text_top_card(target)
        markup = panel_kb_top_card(category, group_id, target)
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        return await cb.answer()

    if parts[1] == "hide":
        action, target = parts[2], int(parts[3])
        if action == "hide":
            n = db.execute("UPDATE log SET action='casino_lose_hidden' WHERE action='casino_lose' AND actor=?", (target,)).rowcount
            msg_txt = f"{mention(get_user(target))} убран из топа слива ({n} записей)."
        else:
            n = db.execute("UPDATE log SET action='casino_lose' WHERE action='casino_lose_hidden' AND actor=?", (target,)).rowcount
            msg_txt = f"{mention(get_user(target))} возвращён в топ слива ({n} записей)."
        db.commit()
        await cb.message.edit_text(msg_txt, parse_mode="HTML",
                                   reply_markup=panel_kb_top_card("casino", 0, target))
        return await cb.answer()

    if parts[1] == "ban":
        target = int(parts[2])
        until = int(time.time()) + 3600 * 24 * 365 * 10
        db.execute("UPDATE users SET ban_until=? WHERE id=?", (until, target))
        db.commit()
        add_log(uid, target, "ban", until, "из панели Топы")
        failed = 0
        for gid in group_ids():
            try:
                await cb.bot.ban_chat_member(gid, target, until_date=until)
            except Exception:
                failed += 1
        note = "" if not failed else f" (не удалось в {failed} группах)"
        await cb.message.edit_text(f"{mention(get_user(target))} забанен из панели.{note}",
                                   parse_mode="HTML", reply_markup=panel_kb_top_card("all", 0, target))
        return await cb.answer()

    if parts[1] == "unban":
        target = int(parts[2])
        db.execute("UPDATE users SET ban_until=0 WHERE id=?", (target,))
        db.commit()
        failed = 0
        for gid in group_ids():
            try:
                await cb.bot.unban_chat_member(gid, target, only_if_banned=True)
            except Exception:
                failed += 1
        note = "" if not failed else f" (не удалось снять в {failed} группах)"
        await cb.message.edit_text(f"Бан {mention(get_user(target))} снят.{note}",
                                   parse_mode="HTML", reply_markup=panel_kb_top_card("all", 0, target))
        return await cb.answer()

    return await cb.answer()


async def handle_db_wipe_cb(cb: CallbackQuery, d: str):
    uid = cb.from_user.id
    if uid not in OWNER_IDS:
        return await cb.answer("Только для владельцев.", show_alert=True)
    parts = d.split(":")
    if parts[1] == "wipe" and parts[2] == "1":
        DB_WIPE_PENDING.add(uid)
        markup = kb([
            [("Да, удалить безвозвратно", "db:wipe:2")],
            [("Отмена", "m:danger")],
        ])
        await cb.message.edit_text(
            "ВНИМАНИЕ. Вы собираетесь полностью удалить SQL базу данных бота: "
            "все балансы, ранги, историю, сделки, аукционы, кредиты и настройки. "
            "Это действие необратимо.\n\nНажмите ещё раз, чтобы подтвердить окончательно.",
            reply_markup=markup
        )
        return await cb.answer()
    if parts[1] == "wipe" and parts[2] == "2":
        if uid not in DB_WIPE_PENDING:
            await cb.message.edit_text("Подтверждение истекло. Начните заново.", reply_markup=panel_kb_danger())
            return await cb.answer()
        DB_WIPE_PENDING.discard(uid)
        wipe_database()
        await cb.message.edit_text("SQL база данных полностью удалена и пересоздана пустой.",
                                   reply_markup=kb([back_row()]))
        return await cb.answer("База удалена.")
    return await cb.answer()


async def show_panel(cb: CallbackQuery, key: str):
    uid = cb.from_user.id
    if key != "main" and not panel_allowed(uid, key) and not (key == "logs" and uid in OWNER_IDS):
        return await cb.answer("У вас нет прав на этот раздел.", show_alert=True)
    if key == "main":
        text = "Панель управления AuricLedger"
        caps = admin_capabilities(uid)
        if caps:
            text += "\n\n" + caps
        markup = main_menu(uid)
    elif key == "reward":
        text, markup = panel_text_reward(), panel_kb_reward()
    elif key == "daily":
        text, markup = panel_text_daily(), panel_kb_daily()
    elif key == "casino":
        text, markup = panel_text_casino(), panel_kb_casino()
    elif key in ("perms", "perms2", "perms3"):
        rank = 3 if key == "perms3" else 2
        text, markup = f"Права ранга {rank}\nНажмите на право, чтобы изменить его состояние.", panel_kb_perms(rank)
    elif key == "groups":
        text, markup = ("Группы\nНажмите на группу, чтобы включить или выключить работу бота. "
                        "Начисления за сообщения настраиваются отдельно командой ?начисления."), panel_kb_groups()
    elif key == "market":
        text, markup = panel_text_market(), panel_kb_market()
    elif key == "disputes":
        text, markup = panel_text_disputes(), panel_kb_disputes()
    elif key == "credits":
        text, markup = panel_text_credits(), panel_kb_credits()
    elif key == "punish":
        text, markup = panel_text_punish(), panel_kb_punish()
    elif key == "ranks":
        text, markup = panel_text_ranks(), panel_kb_ranks()
    elif key == "phrases":
        text, markup = panel_text_phrases(), panel_kb_refresh("phrases")
    elif key == "stats":
        text, markup = panel_text_stats(), panel_kb_stats()
    elif key == "tops":
        if not is_owner(uid):
            return await cb.answer("Только для владельцев.", show_alert=True)
        text, markup = panel_text_tops(), panel_kb_tops()
    elif key == "danger":
        if uid not in OWNER_IDS:
            return await cb.answer("Только для владельцев.", show_alert=True)
        text, markup = panel_text_danger(), panel_kb_danger()
    elif key == "logs":
        if cb.from_user.id not in OWNER_IDS:
            return await cb.answer("Только для владельцев.", show_alert=True)
        text, markup = panel_text_logs(0), panel_kb_logs(0)
    else:
        return
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


async def run_command(msg: Message, parsed) -> bool:
    """Выполняет команду и НЕ даёт логике сделки перехватить её."""
    if not parsed:
        return False
    name, args = parsed
    name = (name or "").strip().lower()
    args = list(args or [])

    if name == "мой" and args and args[0].lower() == "баланс":
        name = "баланс"
        args = args[1:]
    elif name == "общий" and args and args[0].lower() == "сбор":
        name = "общий_сбор"
        args = args[1:]

    fn = COMMANDS.get(name)
    if fn is None:
        return False

    try:
        await fn(msg, args)
    except Exception as e:
        print(f"Ошибка команды ?{name}: {e!r}")
        try:
            await msg.reply(f"Не удалось выполнить команду ?{name}. Проверьте параметры команды.")
        except Exception:
            pass
    return True


def parse_private_command(text: str):
    """Разбор команд в ЛС. Принимает и ?команду, и старые варианты панели."""
    if not text:
        return None
    text = text.strip()
    low = text.lower()

    if low in ("панель", ".панель", "?панель"):
        return ("__panel__", [])

    if text.startswith("?"):
        return parse_command(text)
    return None


dp = Dispatcher()


@dp.message(F.chat.type == "private")
async def on_private(msg: Message):
    if msg.from_user is None:
        return

    uid = msg.from_user.id
    touch_user(msg.from_user)
    text = (msg.text or msg.caption or "").strip()
    low = text.lower()

    if fully_banned(uid):

        return

    if rank_of(uid) == 0 and not await user_in_allowed_groups(msg.bot, uid):
        return

    panel_words = {"панель", ".панель", "?панель"}
    if low in panel_words:
        if rank_of(uid) not in (1, 2, 3):
            return await msg.answer("Нет доступа к панели.")
        panel_text = "Панель управления AuricLedger"
        caps = admin_capabilities(uid)
        if caps:
            panel_text += "\n\n" + caps
        return await msg.answer(panel_text, reply_markup=main_menu(uid))

    is_start = low in ("/start", "start", "старт") or low.startswith("/start ")
    if is_start and rank_of(uid) in (1, 2, 3):
        panel_text = "Панель управления AuricLedger"
        caps = admin_capabilities(uid)
        if caps:
            panel_text += "\n\n" + caps
        return await msg.answer(panel_text, reply_markup=main_menu(uid))

    if low in ("помощь", "help", "/help", "?помощь"):
        return await cmd_help(msg, [])

    parsed = parse_private_command(text)
    if parsed:
        name, _args = parsed
        if name == "__panel__":
            if rank_of(uid) not in (1, 2, 3):
                return await msg.answer("Нет доступа к панели.")
        elif await run_command(msg, parsed):
            return

    active = get_active_deal(uid)
    if active:
        if active["status"] == "disputed":
            return

        other_id = active["seller_id"] if uid == active["buyer_id"] else active["buyer_id"]
        try:
            save_deal_message(active["id"], msg)
            await msg.bot.copy_message(
                chat_id=other_id,
                from_chat_id=msg.chat.id,
                message_id=msg.message_id,
            )
            return await msg.answer("Сообщение отправлено участнику сделки.")
        except Exception as e:
            print("Ошибка пересылки сообщения по сделке:", repr(e))
            return await msg.answer(
                "Сообщение сохранено в истории сделки, но не удалось доставить его участнику. "
                "Пусть он запустит бота в личке."
            )

    if rank_of(uid) in (1, 2, 3):
        panel_text = "Панель управления AuricLedger"
        caps = admin_capabilities(uid)
        if caps:
            panel_text += "\n\n" + caps
        return await msg.answer(panel_text, reply_markup=main_menu(uid))
    return


@dp.callback_query()
async def on_callback(cb: CallbackQuery):
    uid = cb.from_user.id
    d = cb.data or ""
    if d.startswith("anon:") and not optional_feature(ANON_FLAG):
        return await cb.answer("Анонимные письма отключены.", show_alert=True)

    if rank_of(uid) == 0 and not await user_in_allowed_groups(cb.bot, uid):
        return await cb.answer("Бот доступен только участникам подключённых групп.", show_alert=True)

    if d.startswith("anon:open:"):
        return await handle_anon_cb(cb, d)
    if d.startswith("anon:pick:"):
        return await handle_anon_cb(cb, d)
    if d.startswith("anon:reveal:"):
        return await handle_anon_reveal(cb, d)

    if d.startswith("deal:"):
        return await handle_deal_callback(cb, d)

    if d.startswith("dispute:"):
        return await handle_dispute_callback(cb, d)

    if d.startswith("j:view:"):
        try:
            return await show_dispute(cb, int(d.split(":")[2]))
        except (ValueError, IndexError):
            return await cb.answer("Некорректная жалоба.", show_alert=True)

    if d.startswith("credit:"):
        if not has_perm(uid, "credit"):
            return await cb.answer("Нет прав.", show_alert=True)
        parts = d.split(":")
        if len(parts) != 3:
            return await cb.answer("Некорректная заявка.", show_alert=True)
        action, request_id = parts[1], int(parts[2])
        req = db.execute("SELECT * FROM credit_requests WHERE id=?", (request_id,)).fetchone()
        if not req or req["status"] != "pending":
            return await cb.answer("Заявка уже обработана.", show_alert=True)
        if action == "reject":
            db.execute("UPDATE credit_requests SET status='rejected',decided_ts=?,decided_by=? WHERE id=?", (int(time.time()), uid, request_id))
            db.commit()
            await cb.message.edit_text(f"Заявка на кредит #{request_id} отклонена.")
            try:
                await cb.bot.send_message(req["user_id"], f"Заявка на кредит #{request_id} отклонена администрацией.")
            except Exception:
                pass
            return await cb.answer("Заявка отклонена.")
        if action == "approve":
            now = int(time.time())
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            try:
                current_request = db.execute(
                    "SELECT * FROM credit_requests WHERE id=? AND status='pending'",
                    (request_id,)
                ).fetchone()
                if not current_request:
                    db.rollback()
                    return await cb.answer("Заявка уже обработана.", show_alert=True)
                if active_credit(current_request["user_id"]):
                    db.rollback()
                    return await cb.answer(
                        "У пользователя уже есть непогашенный кредит.", show_alert=True
                    )
                principal = int(current_request["amount"])
                rate = float(S("credit_default_rate"))
                days = int(S("credit_default_days"))
                ban_days = int(S("credit_default_ban_days"))
                mute_days = int(S("credit_default_mute_days"))
                due = credit_due_amount(principal, rate)
                db.execute(
                    "INSERT INTO credits(user_id,principal,rate,due_amount,due_ts,status,"
                    "late_multiplier,ban_days,mute_days,created_ts,approved_by) "
                    "VALUES(?,?,?,?,?,'active',2,?,?,?,?)",
                    (current_request["user_id"], str(principal), rate, str(due),
                     now + days * 86400, ban_days, mute_days, now, uid)
                )
                cid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                db.execute(
                    "UPDATE credit_requests SET status='approved',decided_ts=?,decided_by=? "
                    "WHERE id=? AND status='pending'",
                    (now, uid, request_id)
                )
                _change_balance(current_request["user_id"], principal)
                db.commit()
            except Exception:
                db.rollback()
                raise
            await cb.message.edit_text(f"Заявка #{request_id} одобрена. Кредит #{cid} выдан.")
            try:
                await cb.bot.send_message(req["user_id"], f"Заявка на кредит #{request_id} одобрена. Вам выдано {fmt(principal)} {CUR}. К возврату: {fmt(due)} {CUR}. Срок: {days} дней.")
            except Exception:
                pass
            return await cb.answer("Кредит выдан.")
        return await cb.answer("Неизвестное действие.", show_alert=True)

    if d.startswith("p:"):
        return await handle_punish_cb(cb, d)

    if d.startswith("rk:"):
        return await handle_rank_cb(cb, d)

    if d.startswith("tp:"):
        return await handle_tops_cb(cb, d)

    if d.startswith("db:"):
        return await handle_db_wipe_cb(cb, d)

    if d == "noop":
        return await cb.answer()

    if d.startswith("l:page:"):
        if uid not in OWNER_IDS:
            return await cb.answer("Только для владельцев.", show_alert=True)
        try:
            page = max(0, int(d.split(":")[2]))
        except (ValueError, IndexError):
            return await cb.answer("Некорректная страница.", show_alert=True)
        await cb.message.edit_text(panel_text_logs(page), reply_markup=panel_kb_logs(page))
        return await cb.answer()

    if rank_of(uid) not in (1, 2, 3):
        return await cb.answer("Нет доступа", show_alert=True)

    if d.startswith("m:"):
        await show_panel(cb, d[2:])
    elif d.startswith("r:amt:"):
        if not panel_allowed(uid, "reward"):
            return await cb.answer("Нет прав.", show_alert=True)
        v = max(1, Si("reward_amount") + int(d.split(":")[2]))
        set_S("reward_amount", v)
        await show_panel(cb, "reward")
    elif d.startswith("r:bat:"):
        if not panel_allowed(uid, "reward"):
            return await cb.answer("Нет прав.", show_alert=True)
        v = max(1, Si("reward_batch") + int(d.split(":")[2]))
        set_S("reward_batch", v)
        await show_panel(cb, "reward")
    elif d.startswith("d:amt:"):
        if not panel_allowed(uid, "daily"):
            return await cb.answer("Нет прав.", show_alert=True)
        v = max(0, Si("daily_amount") + int(d.split(":")[2]))
        set_S("daily_amount", v)
        await show_panel(cb, "daily")
    elif d == "d:toggle":
        if not panel_allowed(uid, "daily"):
            return await cb.answer("Нет прав.", show_alert=True)
        set_S("daily_enabled", "0" if S("daily_enabled") == "1" else "1")
        await show_panel(cb, "daily")
    elif d.startswith("c:min:"):
        if not panel_allowed(uid, "casino"):
            return await cb.answer("Нет прав.", show_alert=True)
        set_S("casino_min", max(1, Si("casino_min") + int(d.split(":")[2])))
        await show_panel(cb, "casino")
    elif d.startswith("c:ch:"):
        if not panel_allowed(uid, "casino"):
            return await cb.answer("Нет прав.", show_alert=True)
        v = round(max(0.0, min(100.0, Sf("casino_chance") + float(d.split(":")[2]))), 4)
        set_S("casino_chance", v)
        await show_panel(cb, "casino")
    elif d.startswith("c:mul:"):
        if not panel_allowed(uid, "casino"):
            return await cb.answer("Нет прав.", show_alert=True)
        set_S("casino_win_mult", max(1, Si("casino_win_mult") + int(d.split(":")[2])))
        await show_panel(cb, "casino")
    elif d == "c:toggle":
        if not panel_allowed(uid, "casino"):
            return await cb.answer("Нет прав.", show_alert=True)
        set_S("casino_enabled", "0" if S("casino_enabled") == "1" else "1")
        await show_panel(cb, "casino")
    elif d.startswith("pm:"):
        if rank_of(uid) != 1:
            return await cb.answer("Нет прав.", show_alert=True)
        _, rank, perm = d.split(":")
        rank = int(rank)
        row = db.execute("SELECT allowed FROM perms WHERE rank=? AND perm=?", (rank, perm)).fetchone()
        new = 0 if (row and row["allowed"]) else 1
        db.execute("INSERT OR REPLACE INTO perms(rank,perm,allowed) VALUES(?,?,?)", (rank, perm, new))
        db.commit()
        await show_panel(cb, f"perms{rank}")
    elif d.startswith("g:"):
        if not panel_allowed(uid, "groups"):
            return await cb.answer("Нет прав.", show_alert=True)
        gid = int(d[2:])
        db.execute("UPDATE groups SET enabled=1-enabled WHERE id=?", (gid,))
        db.commit()
        row = db.execute("SELECT enabled FROM groups WHERE id=?", (gid,)).fetchone()
        if not row:
            return await cb.answer("Группа больше не подключена.", show_alert=True)
        await show_panel(cb, "groups")
    elif d.startswith("k:lim:"):
        if not panel_allowed(uid, "market"):
            return await cb.answer("Нет прав.", show_alert=True)
        set_S("market_limit", max(1, Si("market_limit") + int(d.split(":")[2])))
        await show_panel(cb, "market")
    await cb.answer()


@dp.chat_member()
async def on_chat_member(update):
    chat_id = int(update.chat.id)
    if not is_allowed_group(chat_id):
        return
    user = update.new_chat_member.user
    if user.is_bot:
        return

    uid = int(user.id)
    invalidate_member_cache(group_id=chat_id, user_id=uid)
    status = update.new_chat_member
    active = _member_status_active(status)
    if active:
        touch_user(user)
        db.execute(
            "INSERT INTO user_group(user_id,group_id) VALUES(?,?) "
            "ON CONFLICT(user_id,group_id) DO NOTHING",
            (uid, chat_id)
        )
        _MEMBER_CACHE[(chat_id, uid)] = (True, time.monotonic())
    else:
        db.execute("DELETE FROM user_group WHERE user_id=? AND group_id=?", (uid, chat_id))
        db.execute(
            "UPDATE tax_notifications SET status='cancelled' "
            "WHERE user_id=? AND group_id=? AND status IN ('pending','claimed')",
            (uid, chat_id)
        )
        _MEMBER_CACHE[(chat_id, uid)] = (False, time.monotonic())
    db.commit()



@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group(msg: Message):
    if msg.from_user is None or msg.from_user.is_bot:
        return

    uid = msg.from_user.id
    text = msg.text or msg.caption or ""
    parsed = parse_command(text)

    # В неподключённой группе разрешаем только её явное добавление.
    if not is_allowed_group(msg.chat.id):
        if parsed and parsed[0] == "группа":
            args = parsed[1]
            if args and args[0].lower() == "добавить" and has_perm(uid, "manage_groups"):
                db.execute(
                    "INSERT INTO groups(id,title,enabled,earn) VALUES(?,?,1,1) "
                    "ON CONFLICT(id) DO UPDATE SET title=excluded.title",
                    (msg.chat.id, msg.chat.title or str(msg.chat.id))
                )
                db.commit()
                invalidate_member_cache(group_id=msg.chat.id)
                touch_user(msg.from_user)
                return await msg.reply(
                    f"Группа «{html.escape(msg.chat.title or str(msg.chat.id))}» добавлена в AuricLedger.",
                    parse_mode="HTML"
                )
            if has_perm(uid, "manage_groups"):
                return await msg.reply("Эта группа не подключена. Добавить её: ?группа добавить")
        return

    touch_user(msg.from_user)
    db.execute(
        "INSERT INTO user_group(user_id,group_id) VALUES(?,?) "
        "ON CONFLICT(user_id,group_id) DO NOTHING",
        (uid, msg.chat.id)
    )
    db.commit()
    _MEMBER_CACHE[(int(msg.chat.id), int(uid))] = (True, time.monotonic())

    if fully_banned(uid):
        return

    # Эти две команды доступны даже при выключенной группе, чтобы её можно было включить.
    if parsed and parsed[0] in ("группа", "начисления"):
        await run_command(msg, parsed)
        return

    # Отключённая группа полностью молчит на все остальные сообщения и команды.
    if not is_group_enabled(msg.chat.id):
        return

    if parsed and await run_command(msg, parsed):
        return

    await check_phrase(msg, uid)

    # Начисления независимы от общего состояния работы бота.
    group_row = db.execute("SELECT earn FROM groups WHERE id=?", (msg.chat.id,)).fetchone()
    if not group_row or not group_row["earn"] or banned(uid):
        return

    db.execute(
        "UPDATE user_group SET msg_count=msg_count+1 WHERE user_id=? AND group_id=?",
        (uid, msg.chat.id)
    )
    row = db.execute(
        "SELECT msg_count FROM user_group WHERE user_id=? AND group_id=?",
        (uid, msg.chat.id)
    ).fetchone()
    batch = max(1, Si("reward_batch"))
    if row and int(row["msg_count"]) >= batch:
        db.execute(
            "UPDATE user_group SET msg_count=msg_count-? WHERE user_id=? AND group_id=?",
            (batch, uid, msg.chat.id)
        )
        add_balance(uid, Si("reward_amount"))
    db.commit()



async def main():
    if not OWNER_IDS:
        raise RuntimeError("Set AURICLEDGER_OWNER_IDS before starting the bot.")
    token = load_token()
    init_db()
    bot = Bot(token)
    me = await bot.get_me()
    print(f"AuricLedger запущен как @{me.username}")
    worker = asyncio.create_task(credit_worker(bot))
    tax_task = asyncio.create_task(tax_worker(bot))
    try:
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query", "chat_member", "my_chat_member"]
        )
    finally:
        worker.cancel()
        tax_task.cancel()
        for t in (worker, tax_task):
            try:
                await t
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    asyncio.run(main())
