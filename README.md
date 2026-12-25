# AuricLedger

Telegram community economy bot for **fictional, non-redeemable points (AL)**. This is a standalone distribution derived from an existing Python/aiogram project, with isolated configuration and storage.

[Русский](README.ru.md)

## Features

- Per-group earning rules, virtual point balances and daily rewards.
- Point transfers, rankings, a virtual-item marketplace and transaction history.
- Moderation/admin permission ranks and group configuration.
- SQLite-backed state, including transaction rollback for funded transfers.
- Optional simulated-only modules ship disabled by default; no real-world payment, deposit, cashout, paid entry, prize redemption or money exchange integration is included.

AL points have no monetary value. Do not sell them or accept money for them. The marketplace is for fictional/community game items only; do not exchange real-world goods, services or money. The bot is not a bank or a financial product.

## Quick start

Requires Python 3.10+ and an **independently created** Telegram bot token from BotFather. The existing installation is not needed.

```bash
python -m venv .venv
# Activate the virtual environment for your platform.
python -m pip install -r requirements.txt
```

Set these environment variables privately before running the bot:

| Variable | Required | Meaning |
|---|---|---|
| `AURICLEDGER_BOT_TOKEN` | Yes | Your own bot token; never commit/share it. |
| `AURICLEDGER_OWNER_IDS` | Yes | Comma-separated positive numeric Telegram owner IDs. |
| `AURICLEDGER_GROUP_IDS` | No | Comma-separated negative numeric IDs of authorized groups. Starts with no groups if empty. |
| `AURICLEDGER_DB_PATH` | No | Path to a new dedicated SQLite file; defaults to `auricledger.db` alongside the script. |

Use your OS's environment settings or service secret store. The app does not load dotenv files, ask you to paste secrets interactively, or persist the bot token. Keep the environment and database private. Start with a new database. Do not reuse another installation's token or DB.

```bash
python auricledger.py
```

Add the bot to a group you administer. In the bot's private chat, an authorized owner may connect a group explicitly, or send `?группа добавить` from the authorized group. Only grant Telegram administration permissions required by the features you choose to use. Without suitable permissions, membership checks and moderation may not work. Commands are currently in Russian; README is bilingual.

Useful commands: `?помощь` (help), `?баланс` (balance), `?ежедневка` (daily reward), `?перевести 10k` (reply to a community member to transfer fictional points), `?топ` (ranking), `?рынок` (virtual marketplace), `?панель` (admin panel, authorized private chat). Existing moderation and community-economy command semantics are retained unless restricted below.

## Privacy and default settings

The bot maintains Telegram numeric IDs, display names/usernames, balances, membership records, command actions and optional transaction-related message text in its **local** SQLite database. Ordinary group-message content is not archived by the basic earning counter. The operator is responsible for consent/notice, restricting access, retention and deletion of data. Do not send sensitive information through the bot. Market conversation history may be accessible to authorized dispute moderators. Anonymous letters (an optional legacy module) are not end-to-end encrypted and are not anonymous to bot owners.

Fresh installations disable the point-staking game, mass mentions/broadcasts and anonymous letters. They are also guarded by process-level opt-in switches so changing a database setting or pressing a panel button cannot enable the module unintentionally. Leave them disabled unless you have an appropriate, authorized test environment; never attach monetary value to points. New groups are empty by default. No secret, existing admin ID, group ID, private endpoint, database, chat transcript or prior deployment log is distributed.

## Verification

```bash
python -m unittest -v test_offline.py
```

Tests use an in-memory SQLite database and an explicit, network-free aiogram import stub. They check configuration, defaults, amount parsing, authorization, points accounting, transactions and database initialization. No Telegram account, real user, message, or payment is contacted. These are unit checks, not a live Telegram deployment test. The most recent saved source matched the original local copy by SHA-256; the live service was not accessed or compared. Input amounts are bounded to 120 digits to avoid pathological allocations.

Copyright/redistribution terms have not been selected by the owner; no license is implied by this repository.
