# Fix: messages that are in the database but never show up

## Root cause (reproduced, SQLite and PostgreSQL)

`entity_logger.check_entities` decides whether a bot already "has" a message by joining
`bot_messages` on `message_id` and `bot_id` **only**. Telegram message ids are unique per chat,
not globally (private chats and basic groups share one counter per bot; supergroups and
channels each have their own). So when a bot logged message `#10` in chat A and later receives
message `#10` in chat B:

* the new message is inserted into `telegram_messages`, but
* the bot link is skipped ("the bot already has #10") - **no `bot_messages` row is created**, and
* every list endpoint inner-joins `bot_messages`, so the message is invisible forever.

If the id existed in two or more other chats, the join returned duplicate rows and the whole
insert failed with a primary-key error that the webhook / proxy handlers swallowed
(`logger.error(e)`), so the message was not even stored.

The join now matches the full `(chat_id, message_id, bot_id)` key.

## What changed

| File | Change |
|---|---|
| `app/services/telegram/entity_logger.py` | bot link matched on `(chat_id, message_id, bot_id)` |
| `app/routes/telegram/bots.py`, `app/services/telegram/logger.py` | logging failures keep their traceback (`logger.exception`) and roll the session back instead of vanishing silently |
| `app/services/telegram/logger.py` | `copyMessage` logging: `show_caption_above_media` / `reply_markup` overwrote the whole message dict; `del msg_dict["edit_date"]` raised `KeyError` for never-edited messages (so copies were not logged) |
| `app/db/models/...`, `alembic/versions/8d93b754dc25_add_message_lookup_indexes.py` | indexes on `bot_messages(chat_id, message_id)`, `bot_messages(timestamp)`, `telegram_messages(chat_id, id)`, `telegram_messages(chat_id, message_thread_id, id)` |
| `scripts/backfill_orphan_messages.py` | repairs rows that were already stored without a bot link (see below) |
| `tests/` | regression tests on SQLite **and** a real embedded PostgreSQL (they fail on the old code, pass now) |

## Applying

```bash
git apply teleeye-api-v2.patch      # or: patch -p1 < ...
alembic upgrade head                # before starting the new code
```

## Repairing messages that are already orphaned

The bug leaves the old data in place, so run the backfill once after deploying:

```bash
python -m scripts.backfill_orphan_messages --dry-run     # only counts
python -m scripts.backfill_orphan_messages               # chats seen by exactly one bot
python -m scripts.backfill_orphan_messages --all-bots    # also chats seen by several bots
```

An orphan does not record which bot received it, so the default only links messages in chats
where exactly one bot has ever logged anything (safe - no visibility is widened).
`--all-bots` links the rest to every bot of the chat, which can show a message to users of a bot
that never actually received it; use it only if that is acceptable.

## Also found

* On a PostgreSQL schema created from the models (`JSON` columns), `select(TelegramMessage).distinct()`
  - used by the messages and threads endpoints - fails with *"could not identify an equality
  operator for type json"*. If your production columns are `JSONB` (e.g. created by your own
  migrations) you will not see it; the v2 endpoints use `EXISTS` instead of `JOIN + DISTINCT`.
* `log_object` never updates existing chats/users, so titles/usernames go stale (they refresh only
  as a side effect of the avatar endpoint). Not changed here.

## Checks

`pytest` passes on SQLite and PostgreSQL, including these regression tests.
