# TeleEye API — changes for the new frontend

Everything the reworked UI needs, plus the fixes for messages that were stored but never shown
(or never stored). The wire format is documented in [`docs/API_CONTRACT.md`](docs/API_CONTRACT.md).
Existing endpoints keep their paths; responses only gained fields, except where noted below.

## 1. Deploy in this order

1. **Back up the database.**
2. Upgrade the schema **before the new code starts**, with `sqlalchemy.url` set as you usually do:
   ```
   alembic upgrade head
   ```
   Three revisions follow `79d92a6db6ff`:
   - `8d93b754dc25` — indexes for message lookups.
   - `c7065bdeaeb9` — the primary key of `read_messages` becomes
     `(user_id, chat_id, message_thread_id)` (existing positions are kept), plus two indexes.
   - `9b48ebcca71f` — new tables `chat_preferences`, `chat_folders`, `chat_folder_items`
     (section 6). Existing data is not touched.
3. Deploy the new image (new settings below are optional, the defaults are sensible).
4. Link the messages that were stored without a bot link before the fix (see
   `FIX_MISSING_MESSAGES.md`): `python -m scripts.backfill_orphan_messages --dry-run`, then without
   `--dry-run`.

## 2. Bugs fixed

| Symptom                                                  | Cause                                                                                                                                                                                                                                         | Fix                                                                                       |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| New messages are in the database but not in the UI       | `check_entities` joined `bot_messages` on `(message_id, bot_id)` without `chat_id`; ids repeat across chats, so a message got no bot link (invisible to every user) or the insert failed and was swallowed. Details: `FIX_MISSING_MESSAGES.md` | join on `(chat_id, message_id, bot_id)`; failures are logged with a traceback and rolled back |
| Location / venue / live-location messages never appear   | `find_instances` / `find_objects_with_attributes` walk every attribute of a Telegram object; `float.imag` creates a new float on each access, so any object with a float recursed until `RecursionError`. The update failed, the error was swallowed, **nothing was stored** | primitives are skipped by both walkers (`tests/test_logging_floats.py`)                    |
| `copyMessage` of a never-edited message raised `KeyError`| `del msg_dict["edit_date"]`                                                                                                                                                                                                                   | `pop("edit_date", None)`; `show_caption_above_media` and `reply_markup` are kept          |
| Photos / stickers downloaded as `application/octet-stream`| the Bot API gives no mime type for them                                                                                                                                                                                                       | guessed from Telegram's `file_path`; `Cache-Control` on files (immutable) and avatars (1 h) |
| 5 file downloads per minute per IP, 15 avatars           | hard-coded limits (a chat with a dozen images was already throttled)                                                                                                                                                                          | per-user, configurable limits (section 4)                                                 |
| Webhook limited to 60 updates per minute per IP          | Telegram delivers all bots' updates from a few IPs; over the limit it gets 429 and holds updates back                                                                                                                                         | `RATE_LIMIT_WEBHOOK` (default 600/minute)                                                 |
| `GET …/threads` loaded every message and skipped General | N/A                                                                                                                                                                                                                                           | rewritten with SQL aggregates (below)                                                     |
| `bot_messages.timestamp` came from the DB transaction clock | N/A                                                                                                                                                                                                                                         | assigned in Python at insert time                                                         |

## 3. Endpoints (`/telegram/chats…`)

| Endpoint                                      | What changed                                                                                                                                                                                                                      |
| --------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /chats`                                  | each chat gains `unread_count`, `bot_ids`, `send_bot_ids`, `can_send`; `read_messages` lists every thread pointer; `search` escapes `%` / `_`; the last message is found per chat through the `(chat_id, message_id)` index          |
| `GET /chats/sync?since=<unix seconds>`        | **new**: chats with a new message, an edit or a moved read pointer since `since` (max 200, `truncated`), plus `server_time`. Poll with `since = server_time − 15`                                                                    |
| `GET /chats/{id}`                             | same fields as the list                                                                                                                                                                                                           |
| `GET /chats/{id}/messages`                    | `before_id` / `after_id` / **`around_id`** (mutually exclusive), `limit` ≤ 200, **exact** `has_more_older` / `has_more_newer`, `bot_ids` per message, `message_thread_id` selects a forum topic (General included) or a reply thread |
| `GET /chats/{id}/messages/{message_id}`       | **new**: one message (reply targets, deep links)                                                                                                                                                                                  |
| `POST /chats/{id}/messages`                   | **new**: send text (`text`, optional `bot_id`, `reply_to_message_id`, `message_thread_id`, `parse_mode`, `disable_notification`, `disable_link_preview`). Returns the stored message                                              |
| `PUT /chats/{id}/messages/read`               | monotonic upsert per `(user, chat, thread)`; `message_id` is clamped to the newest message **of the thread** (the old code answered 400); returns the pointer and `thread_unread_count` / `chat_unread_count`                       |
| `DELETE /chats/{id}/messages/read`            | unchanged (optionally one thread)                                                                                                                                                                                                 |
| `GET /chats/{id}/threads`                     | `{is_forum, items[]}`: forum topics with `name`, `name_source`, icon, `is_closed`, `is_hidden`, `last_message`, `message_count`, `unread_count` (General is always listed), or the reply threads of a normal chat with their root message |
| avatars / files                               | caching headers, mime types, per-user limits                                                                                                                                                                                      |

Topic names come from, in this order: the newest `forum_topic_edited` service message, the
`forum_topic_created` service message (its id is the topic id), and the pseudo reply to the creation
message that ordinary messages inside a topic carry. A topic can therefore be named even when its
creation message was never logged.

**Sending.** Admins and gods may send with any bot that has seen the chat; other users only with a bot
they **own** (set `VIEWERS_CAN_SEND=true` to let viewers send too). Without `bot_id` the bot that was
active in the chat most recently is used; if Telegram refuses (kicked, blocked, chat not found) the
next bot is tried. Errors: 400 (Telegram rejected the request), 403 (no bot may send / Telegram
forbids it), 429 with `Retry-After`, 502 (Telegram unreachable). The sent message is logged like any
other update, so it appears for every user who can see the chat.

## 4. Settings (all optional)

| Variable             | Default       | Meaning                                                                    |
| -------------------- | ------------- | -------------------------------------------------------------------------- |
| `RATE_LIMIT_READ`    | `600/minute`  | chat list, messages, threads, sync, read state — per user                  |
| `RATE_LIMIT_FILES`   | `600/minute`  | file and avatar downloads — per user                                       |
| `RATE_LIMIT_SEND`    | `30/minute`   | `POST …/messages` — per user                                               |
| `RATE_LIMIT_WEBHOOK` | `600/minute`  | Telegram → API webhook — per IP                                            |
| `VIEWERS_CAN_SEND`   | `false`       | whether viewers of a bot may send with it                                  |
| `MAX_USER_FOLDERS`   | `20`          | chat folders per user                                                      |
| `MAX_FOLDER_CHATS`   | `200`         | chats per folder                                                           |

"Per user" means the verified JWT subject; requests without a valid token are limited per IP. Auth
and bot-management endpoints keep their strict per-IP limits.

## 5. Read state semantics

- One pointer per `(user, chat, thread)`; `thread` is the effective topic for forum chats and `1`
  otherwise. A message is *unread* when it is visible to the user, newer than the pointer and **not
  written by one of the user's bots**. Only the newest 1000 ids of a chat are inspected, so counts
  are capped at 1000 and stay cheap.
- A chat or topic without a pointer has `unread_count = 0` — the client shows it as "never opened".

## 6. Pins, archive, folders, mark as read

Private per user, synced across their devices, nothing is sent to Telegram. Endpoints and shapes
are in section 7 of the contract.

- `GET /chats` gains `archived` and `folder_id`, lists pinned chats first, and each chat gains
  `pinned_at` / `is_archived`; `GET /chats/sync` also reports chats whose pin or archive changed.
- New: `PATCH /chats/{id}/preferences`, `POST /chats/mark-read`, `GET /chats/summary`,
  and `/folders` (list, create, change, delete, add / remove a chat, reorder).
- Limits: `MAX_USER_FOLDERS` (default 20) and `MAX_FOLDER_CHATS` (default 200).

**Also fixed:** `alembic downgrade base` followed by `upgrade head` failed with
`type "telegram_file_type" already exists`, because the initial revision's `downgrade()` left the
PostgreSQL enum types behind. It drops them now; `tests/test_migrations.py` does the round trip.
This only changes `downgrade()`, so databases that already ran the revision are not affected.

## 7. Code map

`app/services/telegram/`: `access.py` (visibility predicates), `messages.py` (paging),
`read_state.py`, `threads.py`, `chat_list.py`, `organizer.py` (pins, archive, folders),
`sending.py`; routes in `app/routes/telegram/chats.py` and `folders.py`.
Tests: `tests/test_api_v2_*.py`, `tests/test_logging_floats.py`,
`tests/test_message_bot_link.py`, `tests/test_backfill_orphans.py` — they run on SQLite **and** on an
embedded PostgreSQL (`pip install -r requirements-dev.txt`; skipped when missing).

### Changing the schema later

1. Change the model, then `alembic revision --autogenerate -m "..."` and read the result.
2. Autogenerate **misses** primary key changes and new enum values. Write those by hand
   (for an enum: `op.execute("ALTER TYPE message_type ADD VALUE IF NOT EXISTS 'NEW'")`).
3. `pytest tests/test_migrations.py` fails while the models and the revisions disagree.

## 8. Local development stack (`dev/`, optional)

```
pip install pillow                      # dev only; ffmpeg is needed for the sample videos
python -m dev.run [--reset] [--frontend ../teleeye-web/out]
python -m dev.inject --every 2          # live messages through the real webhook route
```

Seeds a SQLite database with about 4000 messages in 9 chats (every message kind, albums, replies,
forwards, edits, a forum with renamed / closed / nameless topics, reply threads, a 2500-message
archive), starts a fake Telegram on :8081 (placeholder media, avatars, `sendMessage`) and the API on
:8000 under `/api`. Logins `admin`, `alice`, `bob`, password `Dev-pass-123` (alice owns bot 7001 and
views 7002, bob owns 7002, nobody but admin sees 7003).

## 9. Not changed / known limitations

- Bot API limitations apply: no deletions, no link-preview content, no poll vote updates reach
  bots that did not send the poll.
- Reactions are not collected (Telegram sends them only to admin bots that ask for them).
- `log_object` never refreshes an existing chat or user, so renamed chats keep their first title.
- A first edit of a message already linked to a *different* bot only adds the link; the new text is
  not applied (existing behaviour of `update_message`).
- Direct-messages topics of channels (`direct_messages_topic`) are not modelled.
