"""Seeds the dev database with users, bots, chats and a few thousand messages of every kind.

    python -m dev.seed [--reset]

Everything goes through the real ingestion code (``log_object``/``update_message``), exactly like
webhook updates would, so the seeded data exercises the same paths as production traffic.
"""

import argparse
import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from dev.env import BOTS, DATA, DB_PATH, PASSWORD, WEBHOOK_SECRETS, apply_defaults

apply_defaults()

from sqlalchemy import delete, select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402
from telegram import Message  # noqa: E402

from app.core.crypto import crypto  # noqa: E402
from app.core.enums import CryptoInfo, UserBotRole, UserRole  # noqa: E402
from app.db.models.telegram.bot import Bot  # noqa: E402
from app.db.models.telegram.bot_webhook import BotWebhook  # noqa: E402
from app.db.models.telegram.bot_message import BotMessage  # noqa: E402
from app.db.models.telegram.message import TelegramMessage  # noqa: E402
from app.db.models.telegram.user import TelegramUser  # noqa: E402
from app.db.models.user import User  # noqa: E402
from app.db.models.user_bot import UserBot  # noqa: E402
import app.db.models  # noqa: E402, F401
from app.db.base import Base  # noqa: E402
from app.db.session import async_session, engine, setup_db  # noqa: E402
from app.services.auth import hash_password  # noqa: E402
from app.services.telegram.entity_logger import log_object, update_message  # noqa: E402
from app.services.telegram.read_state import advance_pointer  # noqa: E402

NOW = int(time.time())
EDIT: Tuple[int, ...] = (-1,)  # marks a log entry that is an edit of the previous message
Entity = Tuple[str, Optional[Union[str, Dict[str, Any]]]]

# --- people ------------------------------------------------------------------------------------

PEOPLE: Dict[int, Tuple[str, Optional[str], Optional[str], bool]] = {
    101: ("Dana", "Whitfield", "dana_w", True),
    102: ("Marcus", "Chen", "marcuschen", True),
    103: ("Priya", "Nair", None, False),
    104: ("Tomás", "Álvarez", "talvarez", True),
    105: ("Sofia", "Rossi", "sofia_r", False),
    106: ("Yuki", "Tanaka", None, True),
    107: ("Omar", "Haddad", "omar_h", False),
    108: ("Lena", "Fischer", "lena_f", True),
    109: ("Ivan", "Petrov", None, False),
    110: ("Grace", "Okafor", "grace_o", True),
    111: ("عمر", "الخطيب", None, False),
    112: ("🚀 Rocket", None, "rocket_fan", False),
}
BOT_USERS = {
    bot_id: {"id": bot_id, "is_bot": True, "first_name": name, "username": username}
    for bot_id, (_, name, username) in BOTS.items()
}


def person(user_id: int) -> Dict[str, Any]:
    if user_id in BOT_USERS:
        return dict(BOT_USERS[user_id])

    first, last, username, _ = PEOPLE[user_id]
    data: Dict[str, Any] = {"id": user_id, "is_bot": False, "first_name": first}
    if last:
        data["last_name"] = last
    if username:
        data["username"] = username

    return data


# --- text helpers ---------------------------------------------------------------------------------


def u16(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def rich(*parts: Union[str, Tuple[str, Union[str, Dict[str, Any]]]]) -> Dict[str, Any]:
    """``rich("a ", ("bold", "b"), ("link", {"type": "text_link", "url": ...}))`` -> text + entities."""
    out, entities = "", []
    for part in parts:
        if isinstance(part, str):
            out += part
            continue

        body, kind = part
        entity: Dict[str, Any] = {"offset": u16(out), "length": u16(body)}
        if isinstance(kind, dict):
            entity.update(kind)
        else:
            entity["type"] = kind
        entities.append(entity)
        out += body

    return {"text": out, "entities": entities}


# --- media -------------------------------------------------------------------------------------------


def file_obj(
    kind: str, key: str, ext: str, size: Optional[int] = None, **extra: Any
) -> Dict[str, Any]:
    name = f"{kind}-{key}"
    return {
        "file_id": f"{name}.{ext}",
        "file_unique_id": name,
        "file_size": size or 40_000,
        **extra,
    }


def photo(key: str, w: int = 1280, h: int = 960) -> List[Dict[str, Any]]:
    sizes = [(90, int(90 * h / w)), (320, int(320 * h / w)), (w, h)]
    return [
        file_obj("photo", f"{key}-{pw}x{ph}", "jpg", pw * ph // 8, width=pw, height=ph)
        for pw, ph in sizes
    ]


def thumb(key: str, w: int = 320, h: int = 180) -> Dict[str, Any]:
    return file_obj("thumb", f"{key}-{w}x{h}", "jpg", 6_000, width=w, height=h)


def video(key: str, w: int = 640, h: int = 360, **kw: Any) -> Dict[str, Any]:
    return file_obj(
        "video", f"{key}-{w}x{h}", "mp4", 900_000, width=w, height=h, duration=6,
        mime_type="video/mp4", file_name=f"{key}.mp4", thumbnail=thumb(key, 320, int(320 * h / w)), **kw,
    )  # fmt: skip


# --- chats and message factory ----------------------------------------------------------------------


@dataclass
class Chat:
    id: int
    kind: str  # private | group | supergroup | channel
    title: str
    bots: Sequence[int]
    forum: bool = False
    username: Optional[str] = None
    avatar: bool = True
    start_ago: int = 3600 * 24 * 14
    sparse: bool = False
    mid: int = 0
    ts: int = 0
    log: List[Tuple[Message, Sequence[int]]] = field(default_factory=list)
    rng: random.Random = field(default_factory=lambda: random.Random(7))

    def __post_init__(self) -> None:
        self.ts = NOW - self.start_ago
        self.rng = random.Random(self.id)

    def info(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"id": self.id, "type": self.kind}
        if self.kind == "private":
            first, last, username, _ = PEOPLE[self.id]
            data["first_name"] = first
            if last:
                data["last_name"] = last
            if username:
                data["username"] = username
        else:
            data["title"] = self.title
            if self.username:
                data["username"] = self.username
            if self.forum:
                data["is_forum"] = True

        return data

    def tick(self, gap: Optional[int] = None) -> Tuple[int, int]:
        self.mid += self.rng.randint(1, 3) if self.sparse else 1
        self.ts += (
            gap if gap is not None else self.rng.choice([5, 12, 40, 90, 300, 900, 3600])
        )
        return self.mid, self.ts


def msg(
    chat: Chat,
    sender: Optional[int],
    content: Dict[str, Any],
    *,
    gap: Optional[int] = None,
    seen_by: Optional[Sequence[int]] = None,
    edit: Optional[Dict[str, Any]] = None,
    **extra: Any,
) -> int:
    mid, ts = chat.tick(gap)
    data: Dict[str, Any] = {
        "message_id": mid,
        "date": ts,
        "chat": chat.info(),
        **content,
        **extra,
    }
    if chat.kind == "channel":
        data["sender_chat"] = chat.info()
        data["author_signature"] = "Editorial"
    elif sender is not None:
        data["from"] = person(sender)

    message = Message.de_json(data)
    assert message is not None
    chat.log.append((message, seen_by or chat.bots))
    if edit is not None:
        edited = Message.de_json({**data, **edit, "edit_date": ts + 120})
        assert edited is not None
        chat.log.append((edited, EDIT))

    return mid


def say(
    chat: Chat, sender: Optional[int], body: Union[str, Dict[str, Any]], **kw: Any
) -> int:
    content = {"text": body} if isinstance(body, str) else body
    return msg(chat, sender, content, **kw)


def ref(chat: Chat, mid: int) -> Dict[str, Any]:
    """A reply target: the Bot API embeds the whole replied message."""
    for message, _ in reversed(chat.log):
        if message.message_id == mid:
            data = message.to_dict()
            data.pop("reply_to_message", None)
            return data

    raise KeyError(mid)


WORDS = (
    "deploy rollback ticket customer invoice release build review merge sprint backlog bug "
    "feature roadmap latency metrics dashboard retry timeout cache migration schema index "
    "onboarding feedback pricing quote renewal contract demo staging production hotfix"
).split()


def chatter(
    chat: Chat, n: int, speakers: Sequence[int], bot: Optional[int] = None, **kw: Any
) -> List[int]:
    ids = []
    for i in range(n):
        sender = bot if bot and chat.rng.random() < 0.15 else chat.rng.choice(speakers)
        sentence = " ".join(
            chat.rng.choice(WORDS) for _ in range(chat.rng.randint(2, 14))
        )
        ids.append(
            say(
                chat,
                sender,
                sentence.capitalize() + chat.rng.choice([".", "!", "?", ""]),
                **kw,
            )
        )

    return ids


# --- the data set ----------------------------------------------------------------------------------------

L = "https://example.com"


def build_dm_dana() -> Chat:
    """Support DM with Dana: one of every media kind (sparse ids, like a real private chat)."""
    c = Chat(101, "private", "Dana", [7001], sparse=True, start_ago=3600 * 30)
    b = 7001
    say(c, 101, "Hi! Is this the support line?")
    say(c, b, "Hello Dana 👋 Yes it is. How can we help?")
    say(
        c,
        101,
        rich(
            "Quick one: ",
            ("bold", "bold"),
            ", ",
            ("italic", "italic"),
            ", ",
            ("underline", "underline"),
            ", ",
            ("strikethrough", "strikethrough"),
            ", ",
            ("hidden", "spoiler"),
            ", ",
            ("code()", "code"),
            ".",
        ),
    )
    say(
        c,
        101,
        rich(
            "Links: ",
            (L, "url"),
            " and ",
            ("a text link", {"type": "text_link", "url": L + "/docs"}),
            " and mail ",
            ("dana@example.com", "email"),
            " call ",
            ("+1 555 0100", "phone_number"),
            " ",
            ("#invoice", "hashtag"),
            " ",
            ("@teleeye_support_bot", "mention"),
            " ",
            ("/start", "bot_command"),
            " ",
            ("$USD", "cashtag"),
        ),
    )
    code = "def add(a, b):\n    return a + b\n"
    say(
        c,
        b,
        rich(
            "Try this:\n",
            (code, {"type": "pre", "language": "python"}),
            "and ",
            ("quote", "blockquote"),
        ),
        gap=40,
    )
    say(
        c,
        101,
        rich(
            ("A blockquote\nthat spans lines", "blockquote"),
            "\n",
            (
                "An expandable one\nline two\nline three\nline four",
                "expandable_blockquote",
            ),
        ),
    )
    say(c, 101, "😀", gap=60)
    say(c, 101, "🎉🎉🎉")
    say(c, 101, "مرحبا، هل يمكنكم مساعدتي في الفاتورة؟ Thanks!")
    say(c, b, "x" * 900 + " (a very long unbroken word to test wrapping)")
    long = " ".join(
        ["This is a long message that wraps over several lines and keeps going."] * 14
    )
    say(c, 101, long)
    first = say(
        c,
        101,
        {"photo": photo("screenshot"), "caption": "Here is the error screenshot"},
    )
    say(c, b, "Thanks, looking at it", reply_to_message=ref(c, first))
    say(c, 101, {"photo": photo("tall", 600, 1400), "caption": "Tall photo"}, gap=300)
    wide = rich("Wide ", ("photo", "bold"))
    say(
        c,
        101,
        {
            "photo": photo("wide", 1600, 500),
            "caption": wide["text"],
            "caption_entities": wide["entities"],
            "show_caption_above_media": True,
        },
    )
    say(c, 101, {"photo": photo("spoiler", 800, 800), "has_media_spoiler": True})
    say(c, 101, {"video": video("demo"), "caption": "Screen recording"}, gap=600)
    say(
        c,
        101,
        {
            "animation": file_obj(
                "anim",
                "loop-480x270",
                "mp4",
                300_000,
                width=480,
                height=270,
                duration=3,
                mime_type="video/mp4",
                file_name="loop.mp4",
                thumbnail=thumb("loop", 320, 180),
            )
        },
    )
    say(
        c,
        101,
        {
            "video_note": file_obj(
                "vnote",
                "note-240x240",
                "mp4",
                200_000,
                length=240,
                duration=3,
                thumbnail=thumb("note", 240, 240),
            )
        },
    )
    say(
        c,
        101,
        {
            "voice": file_obj(
                "voice", "v1", "ogg", 20_000, duration=7, mime_type="audio/ogg"
            )
        },
    )
    say(
        c,
        b,
        {
            "audio": file_obj(
                "audio",
                "a1",
                "mp3",
                400_000,
                duration=30,
                performer="Dev Band",
                title="Placeholder Tone",
                mime_type="audio/mpeg",
                file_name="tone.mp3",
            )
        },
        gap=120,
    )
    say(
        c,
        101,
        {
            "document": file_obj(
                "doc",
                "invoice",
                "pdf",
                52_000,
                file_name="Invoice-2026-117.pdf",
                mime_type="application/pdf",
            ),
            "caption": "The invoice",
        },
    )
    say(
        c,
        101,
        {
            "document": file_obj(
                "doc",
                "notes",
                "txt",
                4_000,
                file_name="notes.txt",
                mime_type="text/plain",
            )
        },
    )
    say(
        c,
        101,
        {
            "sticker": file_obj(
                "sticker",
                "hi",
                "webp",
                20_000,
                type="regular",
                width=512,
                height=512,
                is_animated=False,
                is_video=False,
                emoji="👋",
                set_name="dev_pack",
            )
        },
    )
    say(c, 101, {"location": {"latitude": 48.8584, "longitude": 2.2945}})
    say(
        c,
        101,
        {
            "venue": {
                "location": {"latitude": 48.8606, "longitude": 2.3376},
                "title": "Louvre Museum",
                "address": "Rue de Rivoli, 75001 Paris",
            }
        },
    )
    say(
        c,
        101,
        {
            "contact": {
                "phone_number": "+15550123",
                "first_name": "Marcus",
                "last_name": "Chen",
                "user_id": 102,
            }
        },
    )
    say(c, 101, {"dice": {"emoji": "🎲", "value": 5}})
    say(
        c,
        101,
        {
            "poll": {
                "id": "p1",
                "question": "Which plan fits us?",
                "options": [
                    {"persistent_id": "o1", "text": "Starter", "voter_count": 2},
                    {"persistent_id": "o2", "text": "Team", "voter_count": 5},
                    {"persistent_id": "o3", "text": "Enterprise", "voter_count": 1},
                ],
                "total_voter_count": 8,
                "is_closed": False,
                "is_anonymous": True,
                "type": "regular",
                "allows_multiple_answers": False,
                "allows_revoting": False,
                "members_only": False,
            }
        },
    )
    say(
        c,
        101,
        {
            "poll": {
                "id": "p2",
                "question": "2 + 2 = ?",
                "options": [
                    {"persistent_id": "o4", "text": "3", "voter_count": 0},
                    {"persistent_id": "o5", "text": "4", "voter_count": 9},
                ],
                "total_voter_count": 9,
                "is_closed": True,
                "is_anonymous": False,
                "type": "quiz",
                "correct_option_id": 1,
                "allows_multiple_answers": False,
                "allows_revoting": False,
                "members_only": False,
                "explanation": "Basic arithmetic",
            }
        },
    )
    say(c, 101, "Original wording", edit={"text": "Edited wording"})
    say(
        c,
        b,
        rich("Approve the refund?"),
        reply_markup={
            "inline_keyboard": [
                [
                    {"text": "Approve", "callback_data": "ok"},
                    {"text": "Decline", "callback_data": "no"},
                ],
                [{"text": "Open dashboard", "url": L}],
            ]
        },
    )
    say(
        c,
        101,
        {
            "text": "Forwarded from Marcus",
            "forward_origin": {
                "type": "user",
                "date": NOW - 90000,
                "sender_user": person(102),
            },
        },
    )
    say(
        c,
        101,
        {
            "text": "Forwarded from a hidden user",
            "forward_origin": {
                "type": "hidden_user",
                "date": NOW - 90000,
                "sender_user_name": "Hidden Person",
            },
        },
    )
    say(
        c,
        101,
        {
            "text": "Forwarded channel post",
            "forward_origin": {
                "type": "channel",
                "date": NOW - 90000,
                "chat": {
                    "id": -1001000000004,
                    "type": "channel",
                    "title": "TeleEye News",
                },
                "message_id": 12,
                "author_signature": "Editorial",
            },
        },
    )
    quoted = say(c, 101, "The deploy window is Friday 18:00 UTC, please confirm")
    say(
        c,
        b,
        "Confirmed ✅",
        reply_to_message=ref(c, quoted),
        quote={"text": "deploy window is Friday", "position": 4, "is_manual": True},
    )
    say(c, 101, {"text": "Sent via a bot", "via_bot": person(7002)})
    say(c, b, "Last message from support, thanks Dana!", gap=3600)
    return c


def build_support_group() -> Chat:
    c = Chat(-400123001, "group", "Support Team", [7001], start_ago=3600 * 24 * 6)
    team = [102, 103, 104, 108]
    say(c, 102, {"group_chat_created": True}, gap=1)
    for uid in team:
        say(c, 102, {"new_chat_members": [person(uid)]})
    say(c, 102, {"new_chat_title": "Support Team"})
    for i in range(8):
        chatter(c, 14, team, bot=7001)
        if i == 2:
            say(
                c,
                103,
                {
                    "photo": photo(f"ticket{i}", 1024, 768),
                    "caption": "Customer screenshot",
                },
            )
        if i == 3:
            say(
                c,
                104,
                {
                    "sticker": file_obj(
                        "sticker",
                        "ok",
                        "webp",
                        20_000,
                        type="regular",
                        width=512,
                        height=512,
                        is_animated=False,
                        is_video=False,
                        emoji="👍",
                    )
                },
            )
        if i == 4:
            say(c, 108, {"left_chat_member": person(109)})
            say(
                c,
                102,
                {
                    "message_auto_delete_timer_changed": {
                        "message_auto_delete_time": 86400
                    }
                },
            )
        if i == 5:
            target = say(c, 104, "Can someone take the Acme ticket?")
            say(c, 103, "On it", reply_to_message=ref(c, target))
            say(c, 102, {"pinned_message": {**ref(c, target)}})
        if i == 6:
            say(c, 104, {"video_chat_started": {}})
            say(c, 104, {"video_chat_ended": {"duration": 1834}})
    return c


def build_product_updates() -> Chat:
    c = Chat(
        -1001000000002,
        "supergroup",
        "Product Updates",
        [7001, 7002],
        username="product_updates",
        start_ago=3600 * 24 * 21,
    )
    crew = [101, 102, 105, 106, 110]
    roots: List[int] = []
    for block in range(30):
        ids = chatter(c, 18, crew, bot=7001)
        roots.append(ids[3])
        if block % 5 == 1:  # an album of photos
            gid = f"album{block}"
            first = say(
                c,
                105,
                {
                    "photo": photo(f"alb{block}a", 1200, 800),
                    "caption": f"Album {block}",
                    "media_group_id": gid,
                },
            )
            for suffix in "bcd"[: 2 + block % 2]:
                say(
                    c,
                    105,
                    {
                        "photo": photo(f"alb{block}{suffix}", 1200, 800),
                        "media_group_id": gid,
                    },
                    gap=1,
                )
            roots.append(first)
        if block % 7 == 3:
            say(c, 106, {"video": video(f"clip{block}"), "caption": "Quick demo"})
        if block % 9 == 4:
            say(
                c,
                110,
                {
                    "document": file_obj(
                        "doc",
                        f"spec{block}",
                        "pdf",
                        90_000,
                        file_name=f"spec-v{block}.pdf",
                        mime_type="application/pdf",
                    )
                },
            )
    # reply threads rooted at some messages
    for n, root in enumerate(roots[2:12:2]):
        for k in range(3 + n * 2):
            say(
                c,
                crew[(n + k) % len(crew)],
                f"Thread {n}: reply number {k + 1}",
                message_thread_id=root,
                reply_to_message=ref(c, root),
            )
        chatter(c, 6, crew)
    chatter(c, 40, crew, bot=7002, seen_by=[7001, 7002])
    return c


def build_forum() -> Tuple[Chat, Dict[str, Any]]:
    c = Chat(
        -1001000000003,
        "supergroup",
        "Engineering Forum",
        [7001, 7002],
        forum=True,
        username="eng_forum",
        start_ago=3600 * 24 * 9,
    )
    crew = [102, 104, 106, 108, 110]
    topics: Dict[str, int] = {}

    def create(name: str, color: int, emoji: Optional[str] = None) -> int:
        body: Dict[str, Any] = {"name": name, "icon_color": color}
        if emoji:
            body["icon_custom_emoji_id"] = emoji
        mid = c.mid + 1  # the creation message is the root of its own topic
        msg(
            c,
            102,
            {"forum_topic_created": body},
            gap=60,
            message_thread_id=mid,
            is_topic_message=True,
        )
        topics[name] = mid
        return mid

    def post(topic: int, n: int, who: Sequence[int] = crew, **kw: Any) -> None:
        creation = next(m for m, _ in c.log if m.message_id == topic)
        pseudo = {
            "message_id": topic,
            "date": creation.date and int(creation.date.timestamp()),
            "chat": c.info(),
            "from": person(102),
            "message_thread_id": topic,
            "is_topic_message": True,
            "forum_topic_created": creation.forum_topic_created.to_dict()
            if creation.forum_topic_created
            else {},
        }
        for _ in range(n):
            sender = c.rng.choice(who)
            sentence = " ".join(
                c.rng.choice(WORDS) for _ in range(c.rng.randint(2, 16))
            ).capitalize()
            say(
                c,
                sender,
                sentence,
                message_thread_id=topic,
                is_topic_message=True,
                reply_to_message=pseudo,
                **kw,
            )

    chatter(c, 12, crew)  # General (no thread id at all)
    releases = create("Releases", 7322096, "5312016608254762256")
    bugs = create("Bugs", 16766590)
    random_ = create("Random", 13338331)
    design = create("Design", 9367192)
    create("Ideas", 16749490)
    post(releases, 60)
    post(bugs, 90)
    chatter(c, 6, crew)
    post(design, 30)
    post(releases, 30, seen_by=[7001, 7002])
    post(bugs, 160)
    post(random_, 25)
    # renamed topic, closed topic, replies in General that look like thread replies
    msg(
        c,
        108,
        {"forum_topic_edited": {"name": "Bugs & Triage"}},
        message_thread_id=bugs,
        is_topic_message=True,
    )
    post(bugs, 120)
    msg(
        c,
        102,
        {"forum_topic_closed": {}},
        message_thread_id=random_,
        is_topic_message=True,
    )
    target = say(c, 104, "General question: who owns the staging cluster?")
    say(
        c,
        110,
        "I do. Ping me anytime.",
        message_thread_id=target,
        reply_to_message=ref(c, target),
    )
    post(design, 12)
    chatter(c, 8, crew, bot=7001)
    return c, {"design": design, "topics": topics}


def build_channel() -> Chat:
    c = Chat(
        -1001000000004,
        "channel",
        "TeleEye News",
        [7001],
        username="teleeye_news",
        start_ago=3600 * 24 * 40,
    )
    for i in range(10):
        say(c, None, f"Release notes #{i + 1}: improvements and fixes", gap=3600 * 12)
    gid = "newsalbum"
    say(
        c,
        None,
        {
            "photo": photo("news1", 1280, 720),
            "caption": "Roadmap 2027",
            "media_group_id": gid,
        },
        gap=3600,
    )
    say(c, None, {"photo": photo("news2", 1280, 720), "media_group_id": gid}, gap=1)
    say(
        c,
        None,
        rich(
            "We are hiring! ", ("Apply here", {"type": "text_link", "url": L + "/jobs"})
        ),
        gap=3600 * 5,
    )
    return c


def build_sales() -> Chat:
    c = Chat(
        -1001000000005, "supergroup", "Sales EMEA", [7002], start_ago=3600 * 24 * 4
    )
    chatter(c, 80, [103, 107, 111, 112], bot=7002)
    return c


def build_ops() -> Chat:
    c = Chat(-400123002, "group", "Ops War Room", [7003], start_ago=3600 * 5)
    chatter(c, 25, [107, 109], bot=7003)
    say(
        c,
        7003,
        rich("🔥 ", ("ALERT", "bold"), " CPU > 90% on api-3"),
        reply_markup={"inline_keyboard": [[{"text": "Ack", "callback_data": "ack"}]]},
    )
    return c


def build_dm_omar() -> Chat:
    c = Chat(107, "private", "Omar", [7003], sparse=True, start_ago=3600 * 3)
    chatter(c, 6, [107], bot=7003)
    return c


def build_archive() -> Chat:
    c = Chat(
        -1001000000006,
        "supergroup",
        "General Chatter",
        [7001],
        start_ago=3600 * 24 * 120,
    )
    chatter(c, 2500, [101, 102, 103, 104, 105, 106, 107, 108], bot=7001, gap=None)
    return c


# --- writing it all ------------------------------------------------------------------------------------


async def ingest(db: AsyncSession, chats: Sequence[Chat]) -> int:
    total = failed = 0
    for chat in chats:
        for message, seen_by in chat.log:
            try:
                if tuple(seen_by) == EDIT:
                    await update_message(db, message, chat.bots[0])
                else:
                    for bot_id in seen_by:
                        await log_object(db, message, bot_id)
                    total += 1
            except RecursionError:
                await db.rollback()
                failed += 1
                keys = sorted(
                    k for k in message.to_dict() if k not in ("chat", "from", "date")
                )
                print(
                    f"! {chat.title} #{message.message_id} failed (recursion): {keys}"
                )
            if total % 200 == 0:
                await db.commit()
        await db.commit()

    if failed:
        print(f"{failed} messages could not be ingested")
    return total


async def seed(reset: bool) -> None:
    if reset and DB_PATH.exists():
        DB_PATH.unlink()
    DATA.mkdir(parents=True, exist_ok=True)

    await setup_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with async_session() as db:
        if (await db.execute(select(User.id).limit(1))).first() is not None:
            print("database already seeded (use --reset to start over)")
            return

        password_hash = hash_password(PASSWORD)
        users = {}
        for name, role in (
            ("admin", UserRole.ADMIN),
            ("alice", UserRole.USER),
            ("bob", UserRole.USER),
        ):
            user = User(
                email=f"{name}@example.com",
                username=name,
                password_hash=password_hash,
                email_verified=True,
                role=role,
            )
            db.add(user)
            users[name] = user

        for uid in PEOPLE:
            first, last, username, _ = PEOPLE[uid]
            db.add(
                TelegramUser(
                    id=uid,
                    is_bot=False,
                    is_premium=False,
                    first_name=first,
                    last_name=last,
                    username=username,
                )
            )
        for bot_id, (token, first_name, username) in BOTS.items():
            db.add(
                TelegramUser(
                    id=bot_id,
                    is_bot=True,
                    is_premium=False,
                    first_name=first_name,
                    username=username,
                )
            )
        await db.flush()
        for bot_id, (token, *_rest) in BOTS.items():
            db.add(
                Bot(
                    id=bot_id,
                    token=crypto.encrypt_data(
                        token.split(":", 1)[1], CryptoInfo.BOT_TOKEN
                    ),
                    can_join_groups=True,
                    can_read_all_group_messages=False,
                    supports_inline_queries=False,
                    can_connect_to_business=False,
                    has_main_web_app=False,
                )
            )
            db.add(
                BotWebhook(
                    bot_id=bot_id,
                    secret_token=crypto.encrypt_data(
                        WEBHOOK_SECRETS[bot_id], CryptoInfo.WEBHOOK_TOKEN
                    ),
                )
            )
        await db.flush()
        for name, bot_id, link_role in (
            ("alice", 7001, UserBotRole.OWNER),
            ("alice", 7002, UserBotRole.VIEWER),
            ("bob", 7002, UserBotRole.OWNER),
        ):
            db.add(UserBot(user_id=users[name].id, bot_id=bot_id, role=link_role))
        await db.commit()
        alice = users["alice"].id

        dm, support, product, (forum, forum_meta), news = (
            build_dm_dana(),
            build_support_group(),
            build_product_updates(),
            build_forum(),
            build_channel(),
        )
        sales, ops, omar, archive = (
            build_sales(),
            build_ops(),
            build_dm_omar(),
            build_archive(),
        )
        chats = [archive, news, product, support, sales, ops, omar, forum, dm]
        total = await ingest(db, chats)

        # The "Design" topic is known only through the pseudo replies of its messages.
        design = forum_meta["design"]
        await db.execute(
            delete(BotMessage).where(
                BotMessage.chat_id == forum.id, BotMessage.message_id == design
            )
        )
        await db.execute(
            delete(TelegramMessage).where(
                TelegramMessage.chat_id == forum.id, TelegramMessage.id == design
            )
        )

        # Read pointers of alice (others have none: "never opened").
        await advance_pointer(db, alice, dm.id, 1, dm.mid)
        await advance_pointer(db, alice, support.id, 1, support.mid - 30)
        await advance_pointer(db, alice, forum.id, 1, forum.mid)
        await advance_pointer(
            db,
            alice,
            forum.id,
            forum_meta["topics"]["Releases"],
            forum_meta["topics"]["Releases"] + 40,
        )
        await advance_pointer(db, alice, sales.id, 1, sales.mid - 20)
        await db.commit()

    world: Dict[str, Any] = {"chats": {}, "users": {}}
    for chat in chats:
        entry = chat.info()
        entry["avatar"] = chat.avatar and chat.kind != "private"
        world["chats"][str(chat.id)] = entry
    for uid, (first, last, username, avatar) in PEOPLE.items():
        world["users"][str(uid)] = {**person(uid), "type": "private", "avatar": avatar}
    (DATA / "world.json").write_text(json.dumps(world, indent=1))
    print(
        f"seeded {total} messages in {len(chats)} chats; logins: admin / alice / bob, password {PASSWORD}"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--reset", action="store_true", help="delete the dev database first"
    )
    asyncio.run(seed(parser.parse_args().reset))


if __name__ == "__main__":
    main()
