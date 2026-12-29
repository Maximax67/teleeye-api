# TeleEye API contract (v2)

This is the contract between the API workstream (`/home/claude/teleeye-api`) and the frontend
workstream (`/home/claude/teleeye-web`). Tags: **[existing]** unchanged · **[changed]** behaviour
changed · **[new]** new. Anything not listed here keeps its current behaviour — read the route
source for the details (`/home/claude/teleeye-api/app/routes/...`).

## 0. Conventions

- Base URL = `API_URL` (frontend default `/api`) + `API_PREFIX`. Telegram routes live under `/telegram`.
- Auth: `Authorization: Bearer <access JWT>`. A 401 means "refresh once, then retry".
- Errors: `{ "detail": string | ValidationError[] }`. HTTP 429 carries `Retry-After` (seconds).
- `date` / `edit_date` are **unix seconds (float)**. All other ids are integers (Telegram ids fit in JS
  numbers; no BigInt needed).
- **A Telegram message id is only unique per chat. Never key on `message_id` alone — always `(chat_id, message_id)`.**
  (Private chats and basic groups share one id counter per bot; supergroups/channels have their own
  per-chat counter, so ids collide across chats. This is the root cause of the "message is in the DB
  but not in the UI" bug.)
- Ids are **not contiguous**. Never infer "missing messages" from id arithmetic.
- `bots` query param: comma-separated Telegram bot ids. Omitted ⇒ every bot the caller may see
  (admin/god: all bots; user: the bots linked to them). 403 if the caller may not use a listed bot.
- **Visibility**: a message is visible to the caller iff a `bot_messages` row exists for
  `(chat_id, message_id, bot_id)` with `bot_id` in the allowed set. Implement it as an `EXISTS`
  sub-query, not as a JOIN + DISTINCT.
- **Own messages**: a message is "ours" (outgoing) when `from.id` is the id of one of the caller's bots.

## Deviations of the shipped API from this document

- "The caller's own bots" (own messages are never unread) are all bots linked to the user,
  owner **or** viewer links; admins/gods: every bot.
- `name_source` is `edited | created | reply | null` (`default` is never sent: a missing name is
  `null`, and the client shows "General" / "Topic N").
- A scope without a read pointer has `unread_count = 0`; "never opened" is the absence of an
  entry in `read_messages`.
- `GET /chats/sync` without `since` returns the 50 newest chats.
- The webhook route limit is configurable too (`RATE_LIMIT_WEBHOOK`, default 600/minute).

## 1. Data shapes

```ts
type ChatType = 'private' | 'group' | 'supergroup' | 'channel';
type MessageType = 'text'|'photo'|'audio'|'document'|'video'|'animation'|'voice'|'video_note'|'paid_media'
  |'location'|'venue'|'contact'|'poll'|'checklist'|'dice'|'sticker'|'story'|'invoice'|'game'|'giveaway'
  |'passport'|'service';                                     // [existing] app/core/enums.py

interface ChatDto {                                          // [existing] + [new] fields
  id: number; type: ChatType;
  title: string | null; username: string | null; first_name: string | null; last_name: string | null;
  is_forum: boolean; is_direct_messages: boolean | null;
  last_message: MessageDto | null;                           // newest visible message (max message_id)
  read_messages: { message_thread_id: number; message_id: number }[];  // caller's read pointers (one per thread)
  unread_count: number;     // [new] chat-wide, see §3. Capped at 1000; UI shows "999+" for >= 1000
  bot_ids: number[];        // [new] visible bots (∩ `bots` filter ∩ allowed) that have messages in this chat
  can_send: boolean;        // [new] role allows sending AND send_bot_ids is non-empty
  send_bot_ids: number[];   // [new] subset of bot_ids the caller may send with
  pinned_at: number | null; // [new] unix seconds (float) when the caller pinned it; null = not pinned
  is_archived: boolean;     // [new] archived by the caller (§7)
}

interface MessageDto {       // = Bot API `Message` as produced by python-telegram-bot `to_dict()`, with:
  message_id: number;        //   - `chat` removed (the caller knows the chat)
  message_type: MessageType; //   - [existing] added by the API
  message_thread_id: number | null;
  is_topic_message: boolean;
  date: number; edit_date: number | null;
  text: string | null; caption: string | null;
  from?: UserDto | null; sender_chat?: ChatDto-lite | null; sender_business_bot?: UserDto | null;
  bot_ids?: number[];        //   - [new] allowed bots that logged this message (list/get/send endpoints only)
  // + every other Bot API Message field (entities, photo[], video, document, reply_to_message,
  //   reply_markup, forum_topic_created, new_chat_members, …) with nested `file_id` removed.
  //   Files are addressed by `file_unique_id` only → GET /telegram/files/{file_unique_id}.
  // Absent / null / false values are all possible for optional fields; never assume presence.
}

interface UserDto { id: number; is_bot: boolean; is_premium: boolean | null; first_name: string;
                    last_name: string | null; username: string | null; language_code: string | null }

interface ThreadDto {                                        // [new]
  thread_id: number;        // forum: topic id (General = 1) · non-forum: id of the reply-thread root message
  kind: 'topic' | 'reply';
  is_general: boolean;      // forum topic 1
  name: string | null;      // forum topics only; null ⇒ client shows "Topic {id}" (General: "General")
  name_source: 'edited' | 'created' | 'reply' | 'default' | null;  // diagnostics
  icon_color: number | null; icon_custom_emoji_id: string | null;
  is_closed: boolean; is_hidden: boolean;
  last_message: MessageDto | null;   // null only for a General topic that has no messages
  root_message: MessageDto | null;   // reply threads: the root message when visible
  message_count: number;             // visible messages in the thread (reply threads: replies only)
  unread_count: number;              // forum: per-topic (see §3) · reply threads: always 0
}
interface ThreadsResponse { is_forum: boolean; items: ThreadDto[] }

interface MessagesPage { items: MessageDto[]; has_more_older: boolean; has_more_newer: boolean }
interface ChatsPage { items: ChatDto[]; total: number; page: number; size: number; pages: number }
interface ChatsSync { server_time: number; items: ChatDto[]; truncated: boolean }
```

**Item order in responses is unspecified** — the client always sorts by `message_id`.

## 2. Thread semantics (important)

| Chat               | `message_thread_id=T` selects                                                     | Notes                                                                                                                                                                                                                                                          |
| ------------------ | --------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Forum (`is_forum`) | messages whose **effective topic** is `T`                                         | `effective_topic = CASE WHEN is_topic_message THEN COALESCE(message_thread_id, 1) ELSE 1 END`. Messages with no thread, or non-topic replies (which carry `message_thread_id = replied message id` but `is_topic_message = false`), belong to **General (1)**. |
| Non-forum          | the reply thread rooted at message `T`: `message_thread_id = T OR message_id = T` | Root message included.                                                                                                                                                                                                                                         |
| any                | `message_thread_id` omitted                                                       | the whole chat, every message                                                                                                                                                                                                                                  |

**Topic names** (the frontend does the same derivation for robustness; the server value wins when non-null):

1. text of the newest `forum_topic_edited` service message of that topic that has `name`;
2. `forum_topic_created.name` of the creation service message (`message_id == thread_id`);
3. `reply_to_message.forum_topic_created.name` embedded in any message of the topic — a plain
   (non-reply) message in a topic carries a `reply_to_message` that is the topic-creation message;
4. otherwise `null`. General (1) is always named "General" by the client.
   Also derive `icon_color`, `icon_custom_emoji_id`, `is_closed` (latest of `forum_topic_closed` /
   `forum_topic_reopened`), `is_hidden` (`general_forum_topic_hidden` / `…_unhidden`).

## 3. Read state & unread counts

- `read_messages` PK becomes `(user_id, chat_id, message_thread_id)`; `message_thread_id` is the
  **effective** thread for forum chats and `1` for non-forum chats (one pointer for the whole chat).
- Unread in a scope = visible messages **not from the caller's own bots** (`from_user_id` not in `bots.id`),
  with `message_id > pointer` (no pointer ⇒ 0), evaluated only over `message_id > max(pointer, last_id − 1000)`
  so the cost is bounded; the result is capped at 1000.
- Chat-level `unread_count`: forum chats = sum over topics; others = the single pointer.
- Reply-thread views in non-forum chats have no read state of their own.

## 4. Endpoints

### 4.1 `GET /telegram/chats` [changed]

Query: `page` (≥1), `size` (default 50, ≤100), `bots`, `chat_types` (comma list), `search`,
`archived` (`true` = only archived chats, `false` = leave them out, omitted = all) and
`folder_id` (only the chats of that folder; 404 unless it is the caller's). See §7.

- `search` escapes `%` and `_`; matches title/username/first_name/last_name (case-insensitive).
- Returns `ChatsPage` with the **new** `ChatDto` fields. Order: the caller's pinned chats (latest
  pin first), then newest `last_message.date` first.

### 4.2 `GET /telegram/chats/sync?since=<unix seconds, float>&bots=` [new]

Declared **before** `/{chat_id}`. Returns chats that changed after `since` — a visible message was linked
to an allowed bot (`bot_messages.timestamp >= since`) **or** the message edit time `>= since`, **or** the
caller's own read pointer changed, **or** the caller pinned / archived it (either way) — as full
`ChatDto`s. `server_time` is the server's clock at query
start; the client calls next time with `since = server_time − 15` (overlap absorbs commit skew).
`since` omitted ⇒ the newest 50 chats. Cap 200 items, then `truncated: true` (client refetches `/chats`).

### 4.3 `GET /telegram/chats/{chat_id}` [changed]

Same `ChatDto`; 404 when the chat has no visible message.

### 4.4 `GET /telegram/chats/{chat_id}/messages` [changed]

Query: `bots`, `message_thread_id` (§2), `limit` (1–200, default 50), and **at most one** of
`before_id`, `after_id`, `around_id` (400 otherwise).

- none: the newest `limit` messages. `has_more_newer=false`.
- `before_id=N`: the newest `limit` messages with `id < N`. `has_more_newer=true`.
- `after_id=N`: the oldest `limit` messages with `id > N`. `has_more_older=true`.
- `around_id=N` [new]: up to `limit/2` messages with `id <= N` (closest first) **and** the rest with `id > N`.
  Contiguous window. Never 404 for a missing `N` — the window is simply the neighbours.
- **`has_more_older` / `has_more_newer` are exact in every mode** (fetch `limit+1`, or an `EXISTS` probe).
- Empty scope: 200 with `items: []` and both flags `false` (no 404 for an empty scope of a known chat;
  404 only if the chat itself has no visible messages at all).
- Items include `bot_ids`.
- Must return messages that have **no** `message_thread_id` (General / non-threaded).

### 4.5 `GET /telegram/chats/{chat_id}/messages/{message_id}` [new]

One message (`MessageDto`), 404 if not visible.

### 4.6 `POST /telegram/chats/{chat_id}/messages` [new] — send

Body:

```ts
{ text: string /*1..4096*/; bot_id?: number; reply_to_message_id?: number; message_thread_id?: number;
  parse_mode?: 'HTML' | 'MarkdownV2' | null; disable_notification?: boolean; disable_link_preview?: boolean }
```

- Allowed for role admin/god, or the caller is `UserBotRole.OWNER` of the sending bot; viewers only when
  `settings.VIEWERS_CAN_SEND` (default `False`). Otherwise 403.
- `bot_id` omitted ⇒ candidates = allowed bots with rows in this chat, most recent
  `bot_messages.timestamp` first; try in order, moving on only for "bot can't write here" errors
  (Forbidden / chat not found / kicked). `bot_id` given ⇒ must be a candidate (403 otherwise).
- `message_thread_id`: forwarded to Telegram only when the chat is a forum **and** the id ≠ 1; ignored otherwise.
  In non-forum reply threads the client sends `reply_to_message_id` (default: the thread root).
- Telegram errors: 400 (bad request / message too long / thread not found), 403 (bot blocked/kicked/no rights),
  429 (+`Retry-After`), 502 (network/other). `detail` carries Telegram's human text.
- On success: log the returned message through the normal ingestion path (`log_object` + the
  bot link), commit, then return the **DB-serialized** `MessageDto` (+`bot_ids`) so the client can replace its optimistic copy.
- Rate limit ≈ 30/min per user.

### 4.7 `PUT /telegram/chats/{chat_id}/messages/read` [changed]

Body `{ message_thread_id?: number; message_id?: number }`. `message_thread_id` defaults to 1;
`message_id` defaults to the newest visible message in scope. **Monotonic**: the pointer never moves
backwards; a `message_id` beyond the newest visible one is **clamped**, not a 400. Upsert (portable
between SQLite and Postgres). Returns **200**
`{ message_thread_id, message_id, thread_unread_count, chat_unread_count }` (was 204).
`DELETE …/messages/read` [existing] resets the pointer(s).

### 4.8 `GET /telegram/chats/{chat_id}/threads?bots=` [changed — rewritten]

Returns `ThreadsResponse`, computed with SQL aggregates (never loads all messages).

- Forum chat: every topic that has ≥1 visible message **plus General (1) always**; names per §2.
- Non-forum chat: reply-thread roots that have ≥1 visible reply (`kind:'reply'`).
- Sorted by `last_message.date` desc.

### 4.9 [existing] — only limits/caching change

`GET /telegram/chats/{id}/avatar`, `GET /telegram/users/{id}/avatar`, `GET /telegram/files/{file_unique_id}[?bot_id=]`,
`GET …/files/{id}/info`, `/telegram/bots*`, `/auth/*`, `/users/*`. Add `Cache-Control`
(`private, max-age=31536000, immutable` for files; `private, max-age=3600` for avatars).

## 5. Rate limits

Read/list/sync/threads/read-state: ≈ 600/min per user · files/avatars: ≈ 600/min per user · send: 30/min per user ·
bot proxy `/bot{token}/…` and webhooks: unchanged · auth endpoints: unchanged strict per-IP.
All configurable through settings (env). Limiter key = verified JWT subject, falling back to the client IP.

## 6. Message ingestion fixes the frontend relies on

- `check_entities` links the bot for `(bot_id, chat_id, message_id)` — the `chat_id` is part of the key.
- `bot_messages.timestamp` is assigned in Python at insert time.
- Failures while logging are logged (`logger.exception`) and rolled back, never silently swallowed.
- Indexes: `bot_messages(chat_id, message_id)`, `bot_messages(timestamp)`, `telegram_messages(chat_id, id)`,
  `telegram_messages(chat_id, message_thread_id, id)`.

## 7. Organising the chat list [new]

Everything here is **private to the signed-in user** (synced across their devices) and never touches
Telegram. All routes need authorization; only chats the caller can see are ever listed, and a chat
the caller cannot see is 404 (or silently skipped where a list of ids is sent). Rate limit: the
read limit of §5.

| Endpoint                                        | Body                                                      | Result                                                                                                                                                            |
| ----------------------------------------------- | --------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PATCH /telegram/chats/{chat_id}/preferences`   | `{ pinned?: boolean; archived?: boolean }` (at least one) | the `ChatDto`. Archiving also unpins unless `pinned` is sent too; pinning a pinned chat keeps its place. A new message does **not** unarchive.                    |
| `POST /telegram/chats/mark-read`                | `{ chat_ids: number[] }` (1–200)                          | `{ items: ChatDto[] }`. Reads everything: every topic of a forum.                                                                                                 |
| `GET /telegram/chats/summary?bots=`             |                                                           | `{ unread: { chat_id, unread_count, is_archived }[]; archived_count: number }` for badges (the chat list is paginated). Never-opened chats are not "unread" (§3). |
| `GET /telegram/folders`                         |                                                           | `{ folders: FolderDto[]; max_folders: 20; max_chats: 200 }` in the user's order                                                                                   |
| `POST /telegram/folders`                        | `{ name: string /*1..32*/; chat_ids?: number[] }`         | 201 `FolderDto` (409 at 20 folders or above 200 chats)                                                                                                            |
| `PATCH /telegram/folders/{id}`                  | `{ name?: string; chat_ids?: number[] }`                  | `FolderDto`; `chat_ids` replaces the folder's chats (409 above 200)                                                                                               |
| `DELETE /telegram/folders/{id}`                 |                                                           | 204; the chats stay                                                                                                                                               |
| `PUT /telegram/folders/{id}/chats/{chat_id}`    |                                                           | `FolderDto` (idempotent; 409 when full)                                                                                                                           |
| `DELETE /telegram/folders/{id}/chats/{chat_id}` |                                                           | `FolderDto`                                                                                                                                                       |
| `PUT /telegram/folders/order`                   | `{ ids: number[] }` (every folder once)                   | same as `GET /telegram/folders`                                                                                                                                   |

```ts
interface FolderDto {
  id: number;
  name: string;
  chat_ids: number[]; // only chats visible to the caller
}
```

A folder lists whatever was put in it, archived chats included. The limits are the settings
`MAX_USER_FOLDERS` (20) and `MAX_FOLDER_CHATS` (200).
