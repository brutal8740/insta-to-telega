"""Instagram -> Telegram inbox bot for In Plus.

- Meta webhooks arrive at /webhook (GET = verification, POST = events).
- Direct messages and comments are forwarded to one Telegram chat.
- A reply (reply-to) in Telegram goes back to Instagram:
    * reply to a DM            -> direct message to that person;
    * reply to a comment       -> public reply under the comment;
    * reply "/dm text" to a comment -> private message to the comment author.
- Telegram is read with long polling (getUpdates), no Telegram webhook needed.
- Links "Telegram message <-> Instagram object" are kept in SQLite (DB_PATH).
"""

import asyncio
import contextvars
from html import escape as h
import hashlib
import hmac
import json
import logging
import os
import random
import re
import sqlite3
import time

from aiohttp import ClientSession, ClientTimeout, web

import ai
import shop

# ---------------------------------------------------------------- settings
def clean_token(value):
    """Remove what people paste by accident: quotes, spaces, line breaks, 'Bearer', 'NAME='."""
    v = (value or "").strip()
    if "=" in v and v.split("=", 1)[0].strip().upper() in ("IG_ACCESS_TOKEN", "TG_BOT_TOKEN", "ACCESS_TOKEN"):
        v = v.split("=", 1)[1]
    if v.lower().startswith("bearer "):
        v = v[7:]
    return "".join(v.split()).strip("\"'`«»“”")


ENV_TOKEN = clean_token(os.environ.get("IG_ACCESS_TOKEN", ""))
IG_ACCESS_TOKEN = ENV_TOKEN  # current token; an IGAA token is refreshed by the bot and kept in the database
# IGAA... = "Instagram API with Instagram Login" (graph.instagram.com, 60 days, refreshable)
# EAA...  = "Instagram API with Facebook Login" (graph.facebook.com)
IS_IG_LOGIN = ENV_TOKEN.startswith("IG")
IG_USER_ID = os.environ.get("IG_USER_ID", "").strip()
OWN_IDS = set(x for x in [IG_USER_ID] if x)  # ids of our own account: its events are skipped
# an IGAA token lives 60 days; refresh it every 5 days (the variable exists only for tests)
REFRESH_EVERY = int(os.environ.get("TOKEN_REFRESH_SECONDS", str(5 * 24 * 3600)))
IG_APP_SECRET = os.environ.get("IG_APP_SECRET", "").strip()
WEBHOOK_VERIFY_TOKEN = os.environ.get("WEBHOOK_VERIFY_TOKEN", "").strip()
TG_BOT_TOKEN = clean_token(os.environ.get("TG_BOT_TOKEN", ""))
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
TG_ALERT_CHAT_ID = os.environ.get("TG_ALERT_CHAT_ID", "").strip()  # group for "an operator is needed"
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "inbox.db").strip()
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v23.0").strip()
# Only for local tests: real addresses by default.
GRAPH_API = os.environ.get(
    "GRAPH_API", "https://graph.instagram.com" if IS_IG_LOGIN else "https://graph.facebook.com").rstrip("/")
TG_API = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

TOPIC_TTL_DAYS = float(os.environ.get("TOPIC_TTL_DAYS", "7"))  # quiet topics are deleted after this
REMIND_AFTER = float(os.environ.get("REMIND_AFTER", "600"))  # seconds a customer waits before a reminder
REMIND_CHECK = float(os.environ.get("REMIND_CHECK", "30"))
BITO_API_KEY = os.environ.get("BITO_API_KEY", "").strip().strip("\"'").strip()
BITO_API = os.environ.get("BITO_API", "https://api.bito.uz/integration-api/integration/api/v2").rstrip("/")
STOCK_EVERY = float(os.environ.get("STOCK_EVERY", "900"))  # seconds between Bito stock refreshes
STOCK = shop.Stock()
# Telegram user ids allowed to give setup commands (empty: everybody in our groups may)
TG_ADMIN_IDS = set(re.findall(r"\d+", os.environ.get("TG_ADMIN_IDS", "")))
ADMIN_COMMANDS = {"/start", "/check", "/stock", "/catalog", "/bito", "/test", "/help", "/kb", "/examples",
                  "/learn", "/forget", "/forgetex", "/auto", "/price"}
TG_LIMIT = 4000  # Telegram allows 4096 characters per message
# Auto-replies: wait a little so that several quick messages get one answer (seconds).
AUTO_DELAY = float(os.environ.get("AUTO_DELAY", "8"))
PAUSE_AFTER_HUMAN = 60 * 60  # after a manual reply the bot keeps quiet with this customer for an hour
MAX_AUTO_PER_DAY = 30        # per customer, protection from loops and spam
# Public replies under posts: look like a careful live seller, never like a spam bot.
COMMENT_MAX_PER_HOUR = 15        # all posts together
COMMENT_MAX_PER_POST_HOUR = 5    # one post
COMMENT_PER_AUTHOR_DAY = 2       # one person
COMMENT_DELAY = (float(os.environ.get("COMMENT_DELAY_MIN", "25")), float(os.environ.get("COMMENT_DELAY_MAX", "120")))


# ---------------------------------------------------------------- database
def db_open():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS links ("
        " tg_msg_id INTEGER PRIMARY KEY,"
        " kind TEXT NOT NULL,"       # 'dm' or 'comment'
        " ig_id TEXT NOT NULL,"      # sender id (dm) or comment id (comment)
        " who TEXT,"                 # username for display
        " created INTEGER)"
    )
    con.execute("CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, created INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS names (ig_id TEXT PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS kb (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, created INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS examples (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " question TEXT, answer TEXT, created INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ig_id TEXT, role TEXT, text TEXT, ts INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS botans (tg_msg_id INTEGER PRIMARY KEY, question TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS prices (key TEXT PRIMARY KEY, name TEXT, price INTEGER, ts INTEGER,"
                " pending INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS waiting (key TEXT PRIMARY KEY, kind TEXT, ig_id TEXT, who TEXT,"
                " question TEXT, ts INTEGER, reminded INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE IF NOT EXISTS topics (key TEXT PRIMARY KEY, thread_id INTEGER,"
                " kind TEXT, ig_id TEXT, who TEXT, last_ts INTEGER)")
    try:
        con.execute("ALTER TABLE topics ADD COLUMN last_ts INTEGER")  # databases made before this column
    except sqlite3.OperationalError:
        pass
    con.commit()
    return con


def kv_get(k, default=None):
    row = DB.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row[0] if row else default


def kv_set(k, v):
    DB.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, str(v)))
    DB.commit()


# ---------------------------------------------------------------- knowledge for auto-replies
def kb_all():
    return DB.execute("SELECT id, text FROM kb ORDER BY id").fetchall()


def kb_add(text):
    cur = DB.execute("INSERT INTO kb (text, created) VALUES (?,?)", (text, int(time.time())))
    DB.commit()
    return cur.lastrowid


def examples_all():
    return DB.execute("SELECT id, question, answer FROM examples ORDER BY id").fetchall()


def example_add(question, answer):
    cur = DB.execute("INSERT INTO examples (question, answer, created) VALUES (?,?,?)",
                     (question, answer, int(time.time())))
    DB.commit()
    return cur.lastrowid


def history_add(ig_id, role, text):
    DB.execute("INSERT INTO history (ig_id, role, text, ts) VALUES (?,?,?,?)",
               (ig_id, role, text, int(time.time())))
    DB.commit()


def history_get(ig_id, limit=20):
    rows = DB.execute("SELECT role, text FROM history WHERE ig_id=? ORDER BY id DESC LIMIT ?",
                      (ig_id, limit)).fetchall()
    return list(reversed(rows))


def auto_on():
    return ai.enabled() and kv_get("auto", "1") == "1"


def test_user():
    """Test mode: the nick (lowercase, without @) of the only account the bot answers, or ''."""
    return kv_get("test_user", "") or ""


def bot_may_answer(who):
    return not test_user() or (who or "").lstrip("@").lower() == test_user()


def paused(ig_id):
    return time.time() < float(kv_get("pause:" + ig_id, "0") or 0)


def pause(ig_id, seconds=PAUSE_AFTER_HUMAN):
    kv_set("pause:" + ig_id, time.time() + seconds)


def count_today(ig_id, limit=MAX_AUTO_PER_DAY):
    """Count one more auto-reply for this customer today; False when the daily limit is reached."""
    key = "cnt:%s:%s" % (ig_id, time.strftime("%Y%m%d", time.gmtime(time.time() + 5 * 3600)))
    return take(key, limit)


def take(key, limit):
    n = int(kv_get(key, "0") or 0)
    if n >= limit:
        return False
    kv_set(key, n + 1)
    return True


def trivial(text):
    """Only emojis, punctuation, likes or tags of friends: nothing to answer."""
    t = re.sub(r"@[\w.]+", "", text or "")
    t = re.sub(r"[\W_]+", "", t, flags=re.UNICODE)
    return len(t) < 2


def comment_limit(author_id, media_id):
    """None if the bot may answer this comment, else the reason why not."""
    hour = time.strftime("%Y%m%d%H", time.gmtime())
    if not take("ca:%s:%s" % (author_id, time.strftime("%Y%m%d", time.gmtime())), COMMENT_PER_AUTHOR_DAY):
        return "этому человеку бот уже ответил сегодня"
    if media_id and not take("cp:%s:%s" % (media_id, hour), COMMENT_MAX_PER_POST_HOUR):
        return "много комментариев под этим постом"
    if not take("ch:" + hour, COMMENT_MAX_PER_HOUR):
        return "много комментариев за час"
    return None


def recent_public():
    try:
        return json.loads(kv_get("recent_public", "[]"))
    except Exception:
        return []


def remember_public(reply):
    kv_set("recent_public", json.dumps((recent_public() + [reply])[-15:], ensure_ascii=False))


DB = None


def link_save(tg_msg_id, kind, ig_id, who):
    DB.execute(
        "INSERT OR REPLACE INTO links VALUES (?,?,?,?,?)",
        (tg_msg_id, kind, ig_id, who, int(time.time())),
    )
    DB.commit()


def link_get(tg_msg_id):
    row = DB.execute(
        "SELECT kind, ig_id, who FROM links WHERE tg_msg_id=?", (tg_msg_id,)
    ).fetchone()
    return row


def seen_before(key):
    """True if this event was already handled (Meta repeats webhooks)."""
    try:
        DB.execute("INSERT INTO seen VALUES (?,?)", (key, int(time.time())))
        DB.commit()
        return False
    except sqlite3.IntegrityError:
        return True


# ---------------------------------------------------------------- http helpers
HTTP = None


async def tg(method, **params):
    url = "%s/bot%s/%s" % (TG_API, TG_BOT_TOKEN, method)
    for attempt in range(2):
        async with HTTP.post(url, json=params) as r:
            data = await r.json(content_type=None)
        wait = (data.get("parameters") or {}).get("retry_after")
        if data.get("error_code") == 429 and wait and wait <= 60 and attempt == 0:
            await asyncio.sleep(wait)  # Telegram: too many messages in the group, wait and retry
            continue
        break
    if not data.get("ok"):
        log.warning("telegram %s failed: %s", method, data.get("description"))
    return data


# The topic of the message being handled: answers to the owner go to the same topic.
THREAD = contextvars.ContextVar("thread", default=None)


async def tg_send(chat_id, text, reply_to=None, thread=None, html=False, buttons=None):
    """Send a message. html=True: Telegram HTML; buttons: [[(text, callback_data or url), ...], ...]."""
    if not html and len(text) > TG_LIMIT:
        text = text[:TG_LIMIT] + "…"
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if html:
        params["parse_mode"] = "HTML"
    if thread is None and reply_to:
        thread = THREAD.get()
    if thread:
        params["message_thread_id"] = thread
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = True
    if buttons:
        params["reply_markup"] = {"inline_keyboard": [
            [({"text": t, "url": v} if v.startswith("http") else {"text": t, "callback_data": v}) for t, v in row]
            for row in buttons]}
    data = await tg("sendMessage", **params)
    if not data.get("ok") and html and "entit" in str(data.get("description", "")).lower():
        params.pop("parse_mode")  # broken formatting must not lose the message
        params["text"] = re.sub(r"<[^>]+>", "", text)
        data = await tg("sendMessage", **params)
    if data.get("ok"):
        return data["result"]["message_id"]
    return None


async def graph(method, path, params=None, body=None):
    """Call graph.facebook.com. Returns (ok, json)."""
    url = "%s/%s/%s" % (GRAPH_API, GRAPH_VERSION, path.lstrip("/"))
    q = dict(params or {})
    q["access_token"] = IG_ACCESS_TOKEN
    async with HTTP.request(method, url, params=q, json=body) as r:
        try:
            data = await r.json(content_type=None)
        except Exception:
            data = {"error": {"message": (await r.text())[:500]}}
        return r.status < 300 and "error" not in data, data


def graph_error(data):
    err = data.get("error") if isinstance(data, dict) else None
    if not err:
        return json.dumps(data, ensure_ascii=False)[:500]
    parts = [str(err.get("message", "")).strip()]
    if err.get("code") is not None:
        parts.append("code %s" % err.get("code"))
    if err.get("error_subcode") is not None:
        parts.append("subcode %s" % err.get("error_subcode"))
    return " | ".join(p for p in parts if p)


async def ig_name(ig_id):
    """Username of a person who wrote in Direct (cached). Falls back to the id."""
    row = DB.execute("SELECT name FROM names WHERE ig_id=?", (ig_id,)).fetchone()
    if row:
        return row[0]
    name = None
    try:
        ok, data = await graph("GET", ig_id, {"fields": "username,name"})
        if ok:
            name = data.get("username") and "@" + data["username"] or data.get("name")
    except Exception as e:  # network problems must not stop forwarding
        log.warning("name lookup failed: %s", e)
    if name:
        DB.execute("INSERT OR REPLACE INTO names VALUES (?,?)", (ig_id, name))
        DB.commit()
        return name
    return "id " + ig_id


# ---------------------------------------------------------------- looks of the messages
def who_html(who):
    """@nick as a link to the Instagram profile."""
    if who and who.startswith("@"):
        return '<a href="https://instagram.com/%s">%s</a>' % (h(who[1:], quote=True), h(who))
    return h(who or "?")


def quote(text, limit=2500):
    t = text or ""
    t = t if len(t) <= limit else t[:limit] + "…"
    return "<blockquote>%s</blockquote>" % h(t)


async def post_info(media):
    """Caption and link of a post (cached)."""
    if not media:
        return "", ""
    row = DB.execute("SELECT name FROM names WHERE ig_id=?", ("media:" + media,)).fetchone()
    if row:
        try:
            d = json.loads(row[0])
            return d.get("caption", ""), d.get("link", "")
        except Exception:
            pass
    caption, link = "", ""
    try:
        ok, data = await graph("GET", media, {"fields": "caption,permalink"})
        if ok:
            caption, link = (data.get("caption") or "").strip(), data.get("permalink") or ""
            DB.execute("INSERT OR REPLACE INTO names VALUES (?,?)",
                       ("media:" + media, json.dumps({"caption": caption, "link": link}, ensure_ascii=False)))
            DB.commit()
    except Exception as e:
        log.warning("post lookup failed: %s", e)
    return caption, link


def post_title(caption, media):
    return " ".join((caption or "").split())[:40] or "пост " + (media or "")


# ---------------------------------------------------------------- topics in the group
_forum = {"value": None, "checked": 0}


async def is_forum():
    """True if the group has Topics turned on (checked every 5 minutes)."""
    if not TG_CHAT_ID:
        return False
    if time.time() - _forum["checked"] > 300:
        data = await tg("getChat", chat_id=TG_CHAT_ID)
        _forum["value"] = bool(data.get("ok") and data["result"].get("is_forum"))
        _forum["checked"] = time.time()
    return _forum["value"]


def topic_by_thread(thread_id):
    return DB.execute("SELECT key, kind, ig_id, who FROM topics WHERE thread_id=?", (thread_id,)).fetchone()


def topic_touch(thread_id):
    DB.execute("UPDATE topics SET last_ts=? WHERE thread_id=?", (int(time.time()), thread_id))
    DB.commit()


def topic_link(thread_id):
    cid = str(TG_CHAT_ID)
    return "https://t.me/c/%s/%s" % (cid[4:] if cid.startswith("-100") else cid.lstrip("-"), thread_id)


async def topic_for(key, name, kind, ig_id, who, intro=None):
    """The topic for a customer or a post: found in the database or created now. None without Topics."""
    if not await is_forum():
        return None
    row = DB.execute("SELECT thread_id FROM topics WHERE key=?", (key,)).fetchone()
    if row:
        return row[0]
    data = await tg("createForumTopic", chat_id=TG_CHAT_ID, name=name[:120])
    if not data.get("ok"):
        return None  # the bot is not an admin with "Manage topics": write to the main chat
    thread = data["result"]["message_thread_id"]
    DB.execute("INSERT OR REPLACE INTO topics (key, thread_id, kind, ig_id, who, last_ts) VALUES (?,?,?,?,?,?)",
               (key, thread, kind, ig_id, who, int(time.time())))
    DB.commit()
    if intro:
        await tg_send(TG_CHAT_ID, intro, thread=thread, html=True)
    return thread


async def post(text, key=None, name=None, kind=None, ig_id=None, who=None, intro=None, buttons=None):
    """Send (HTML) to the topic of key or to the main chat. Returns (message_id, thread_id)."""
    thread = await topic_for(key, name, kind, ig_id, who, intro) if key else None
    msg_id = await tg_send(TG_CHAT_ID, text, thread=thread, html=True, buttons=buttons)
    if not msg_id and thread:  # the topic was deleted or closed: make a new one
        DB.execute("DELETE FROM topics WHERE key=?", (key,))
        DB.commit()
        thread = await topic_for(key, name, kind, ig_id, who, intro)
        msg_id = await tg_send(TG_CHAT_ID, text, thread=thread, html=True, buttons=buttons)
    if msg_id and thread:
        topic_touch(thread)
    return msg_id, thread


def dm_topic(sender, who):
    return {"key": "dm:" + sender, "name": "💬 " + who, "kind": "dm", "ig_id": sender, "who": who}


async def post_topic(media):
    """Topic of a post: named after the start of its caption."""
    key = "post:" + (media or "none")
    if not media:
        return {"key": key, "name": "🗨 Комментарии", "kind": "post", "ig_id": "", "who": ""}
    caption, link = await post_info(media)
    intro = "<b>🗨 КОММЕНТАРИИ ПОД ПОСТОМ</b>%s\n%s<i>Реплай на комментарий — публичный ответ. " \
            "Кнопка «✉️ В директ» — личное сообщение автору.</i>" % (
                (' · <a href="%s">открыть пост</a>' % h(link, quote=True)) if link else "",
                quote(caption, 300) if caption else "")
    return {"key": key, "name": "🗨 " + post_title(caption, media), "kind": "post", "ig_id": media, "who": "",
            "intro": intro}


def post_kw(t):
    t = t or {}
    return dict(key=t.get("key"), name=t.get("name"), kind=t.get("kind"), ig_id=t.get("ig_id"), who=t.get("who"),
                intro=t.get("intro"))


async def alert(text, thread=None, link=None):
    """'An operator is needed': to the operators' group (TG_ALERT_CHAT_ID) or the main chat (General)."""
    target = TG_ALERT_CHAT_ID or TG_CHAT_ID
    if not target:
        return
    text += "\n<i>↩️ Реплай на это сообщение — ответ уйдёт клиенту.</i>"
    msg_id = await tg_send(target, text, html=True)
    if msg_id and link:
        link_save(msg_id, *link)  # a reply to the alert also goes to the customer


async def topic_cleaner(app):
    """Delete topics where nobody wrote for TOPIC_TTL_DAYS days. History stays in the database."""
    while True:
        await asyncio.sleep(3600)
        try:
            if not await is_forum():
                continue
            old = int(time.time()) - TOPIC_TTL_DAYS * 86400
            for key, thread in DB.execute("SELECT key, thread_id FROM topics WHERE COALESCE(last_ts, 0) < ?",
                                          (old,)).fetchall():
                await tg("deleteForumTopic", chat_id=TG_CHAT_ID, message_thread_id=thread)
                DB.execute("DELETE FROM topics WHERE key=?", (key,))
                DB.commit()
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("topic cleaner failed")


# ---------------------------------------------------------------- stock (Bito) and prices (Telegram)
def fresh_prices():
    return DB.execute("SELECT name, price FROM prices WHERE price > 0 AND ts >= ?",
                      (int(time.time() - shop.PRICE_MAX_DAYS * 86400),)).fetchall()


def catalog_for(who=None):
    """Stock lines for the model. Off for customers until /catalog on; always on for the /test account."""
    test = test_user()
    if not (kv_get("catalog") == "1" or (test and who and bot_may_answer(who))) or not STOCK.fresh():
        return ""
    return shop.catalog(STOCK.items, fresh_prices())


def day_start():
    """Unix time of today's midnight in Tashkent (UTC+5)."""
    return int((time.time() + 18000) // 86400 * 86400 - 18000)


def greet_note(ig_id):
    said = DB.execute("SELECT 1 FROM history WHERE ig_id=? AND role='assistant' AND ts >= ?",
                      (ig_id, day_start())).fetchone()
    return ("The store has already talked to this customer today: do not greet again." if said
            else "This is the first reply to this customer today: greet once.")


HELLO = {"salom", "салом", "assalomu", "assalom", "alaykum", "aleykum", "ассалому", "алайкум", "ассалом",
         "alik", "привет", "здравствуйте", "salomalaykum", "asalomu", "aka", "opa", "ака", "опа"}


def only_hello(text):
    words = re.findall(r"\w+", (text or "").lower())
    return bool(words) and len(words) <= 4 and all(w in HELLO for w in words)


def hellos_today(ig_id):
    rows = DB.execute("SELECT text FROM history WHERE ig_id=? AND role='user' AND ts >= ?",
                      (ig_id, day_start())).fetchall()
    return sum(1 for r in rows if only_hello(r[0]))


def save_prices(items, ts):
    """Store a price list. Returns [(name, old, new)] of suspicious jumps that were not applied."""
    jumps = []
    for name, price in items:
        key = shop.key_of(name)
        row = DB.execute("SELECT price, ts, pending FROM prices WHERE key=?", (key,)).fetchone()
        if row and row[0] and ts < row[1]:
            continue  # an older list does not replace a newer one
        if row and row[0] and abs(price - row[0]) > row[0] * shop.PRICE_JUMP and row[2] != price:
            DB.execute("UPDATE prices SET pending=? WHERE key=?", (price, key))
            jumps.append((name, row[0], price))
            continue
        DB.execute("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,NULL)", (key, name, price, ts))
    DB.commit()
    return jumps


async def on_price_message(msg):
    items = shop.parse_prices(msg.get("text") or msg.get("caption") or "")
    if not items:
        return
    origin = msg.get("forward_origin") or {}
    ts = origin.get("date") or msg.get("forward_date") or msg.get("date") or int(time.time())
    jumps = save_prices(items, int(ts))
    text = "💰 Прайс прочитан: %d позиций от %s." % (len(items), time.strftime("%d.%m", time.gmtime(ts + 18000)))
    if time.time() - ts > shop.PRICE_MAX_DAYS * 86400:
        text += "\n⚠️ Прайс старше %d дней: цены из него бот клиентам не называет." % shop.PRICE_MAX_DAYS
    if jumps:
        text += "\n⚠️ Цена изменилась больше чем на 15% — не применил:\n" + "\n".join(
            "• %s: %s → %s" % (n, shop.money(o), shop.money(v)) for n, o, v in jumps[:10])
        text += "\nЕсли это верно, перешлите этот прайс ещё раз."
    await tg_send(TG_CHAT_ID, text)


def may_command(msg):
    return not TG_ADMIN_IDS or str((msg.get("from") or {}).get("id")) in TG_ADMIN_IDS


async def price_group(msg, chat_id, text):
    """A group that is not ours: only /price and the messages of the chosen price topic matter."""
    thread = msg.get("message_thread_id") if msg.get("is_topic_message") else 0
    where = "%s:%s" % (chat_id, thread or 0)
    if text == "/price":
        # anyone can add the bot to their own group, so the price topic is set only by our own people
        if TG_ADMIN_IDS:
            trusted = may_command(msg)
        else:
            data = await tg("getChatMember", chat_id=TG_CHAT_ID, user_id=(msg.get("from") or {}).get("id"))
            trusted = data.get("ok") and data["result"].get("status") not in ("left", "kicked")
        if not trusted:
            log.info("/price refused in chat %s", chat_id)
            return
        kv_set("price_topic", where)
        await tg_send(chat_id, "✅ Беру цены из этой темы. Перешлите сюда последний прайс.",
                      thread=thread or None)
        await tg_send(TG_CHAT_ID, "💰 Тема с прайсом подключена.")
    elif kv_get("price_topic") == where:
        await on_price_message(msg)


async def stock_report(query):
    """/stock <words>: what the bot sees and what price it would tell."""
    if not STOCK.ts:
        return "Остатки из Bito ещё не загружены%s" % (": " + STOCK.error if STOCK.error else ", подождите минуту.")
    prices = fresh_prices()
    head = "📦 В наличии названий: %d · цен из прайса (свежих): %d\nКлиентам каталог: %s" % (
        len(STOCK.items), len(prices), "включён" if kv_get("catalog") == "1" else "выключен (только /test)")
    if not query:
        return head + "\nНапример: /stock iphone 13"
    words = shop.tokens(query)
    found = {n: b for n, b in STOCK.items.items() if words <= shop.tokens(n)}
    used = sum(1 for n in found if shop.is_used(n))
    lines = shop.catalog(found, prices).replace("price: manager", "цену называет менеджер").split("\n")
    body = "\n".join(x for x in lines[:40] if x) or "новых не найдено"
    return "%s\n\n%s%s" % (head, body, "\n\nБ/у (цену называет оператор): %d" % used if used else "")


async def stock_keeper(app):
    while True:
        await STOCK.refresh(HTTP, BITO_API, BITO_API_KEY)
        await asyncio.sleep(STOCK_EVERY)


# ---------------------------------------------------------------- who answered, who is waiting
SENT = []  # (time, text) of what was sent from the bot or Telegram, to tell it apart from the Instagram app
CLOSING = {"ok", "ок", "okey", "xop", "hop", "хоп", "rahmat", "raxmat", "рахмат", "спасибо", "хорошо", "tushunarli",
           "понял", "поняла", "ясно", "mayli", "boldi"}


def note_sent(text):
    now = time.time()
    SENT[:] = [x for x in SENT if now - x[0] < 900][-300:]
    SENT.append((now, (text or "").strip()))


def was_ours(text):
    t = (text or "").strip()
    return bool(t) and any(x[1] == t for x in SENT)


def closing(text):
    """'ok', 'rahmat'... — the customer is not waiting for anything."""
    words = re.findall(r"\w+", (text or "").lower().replace("'", "").replace("\u2019", "").replace("\u2018", ""))
    return bool(words) and len(words) <= 3 and all(w in CLOSING or w == "katta" for w in words)


def waiting_add(kind, ig_id, who, question):
    """Start the 10-minute clock (it keeps running if the customer is already waiting)."""
    key = "%s:%s" % (kind, ig_id)
    row = DB.execute("SELECT reminded FROM waiting WHERE key=?", (key,)).fetchone()
    if row and not row[0]:
        DB.execute("UPDATE waiting SET question=? WHERE key=?", (question, key))
    else:
        DB.execute("INSERT OR REPLACE INTO waiting VALUES (?,?,?,?,?,?,0)",
                   (key, kind, ig_id, who, question, int(time.time())))
    DB.commit()


def waiting_clear(kind, ig_id):
    DB.execute("DELETE FROM waiting WHERE key=?", ("%s:%s" % ("comment" if kind == "pm" else kind, ig_id),))
    DB.commit()


async def remind_waiting():
    now = time.time()
    DB.execute("DELETE FROM waiting WHERE ts < ?", (int(now - 86400),))
    DB.commit()
    for key, kind, ig_id, who, question in DB.execute(
            "SELECT key, kind, ig_id, who, question FROM waiting WHERE reminded=0 AND ts <= ?",
            (now - REMIND_AFTER,)).fetchall():
        DB.execute("UPDATE waiting SET reminded=1 WHERE key=?", (key,))
        DB.commit()
        await alert("<b>⏰ КЛИЕНТ ЖДЁТ %d МИНУТ · %s</b>\n<i>%s</i>\n%s"
                    % (max(1, round(REMIND_AFTER / 60)), h(who), "директ" if kind == "dm" else "коммент",
                       quote(question)), None, (kind, ig_id, who))


async def reminder(app):
    while True:
        await asyncio.sleep(REMIND_CHECK)
        try:
            await remind_waiting()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reminder failed")


async def on_app_reply(ev):
    """Somebody answered a customer in the Instagram app itself: the bot steps back."""
    message = ev.get("message") or {}
    customer = (ev.get("recipient") or {}).get("id", "")
    mid = message.get("mid")
    if not customer or customer in OWN_IDS or not mid or seen_before("e:" + mid):
        return
    body = message.get("text") or ""
    extra = attachments_text(message)
    if message.get("is_deleted") or was_ours(body):
        return  # sent by the bot or from Telegram
    pause(customer)
    LATEST.pop(customer, None)
    waiting_clear("dm", customer)
    content = "\n".join(p for p in (body, extra) if p) or "(без текста)"
    history_add(customer, "assistant", content)
    who = await ig_name(customer)
    if await is_forum() and not DB.execute("SELECT 1 FROM topics WHERE key=?", ("dm:" + customer,)).fetchone():
        return  # no conversation in Telegram yet: nothing to show
    await forward("<b>👤 ОПЕРАТОР ОТВЕТИЛ В INSTAGRAM</b>\n%s<i>Бот молчит с этим клиентом 1 час.</i>" % quote(content),
                  "dm", customer, who, dm_topic(customer, who))


# ---------------------------------------------------------------- Instagram -> Telegram
async def forward(text, kind, ig_id, who, topic=None, buttons=None):
    if not TG_CHAT_ID:
        log.info("TG_CHAT_ID is empty, event not forwarded: %s", text[:200])
        return None
    msg_id, thread = await post(text, buttons=buttons, **post_kw(topic))
    if msg_id:
        link_save(msg_id, kind, ig_id, who)
    return thread


def attachments_text(message):
    lines = []
    for a in message.get("attachments") or []:
        kind = a.get("type", "file")
        url = (a.get("payload") or {}).get("url", "")
        lines.append("[%s] %s" % (kind, url) if url else "[%s]" % kind)
    return "\n".join(lines)


async def on_messaging(ev):
    message = ev.get("message")
    if not message:
        return  # read receipts, reactions, etc.
    if message.get("is_echo"):
        await on_app_reply(ev)  # sent from the shop's account
        return
    sender = (ev.get("sender") or {}).get("id", "")
    if not sender or sender in OWN_IDS:
        return
    mid = message.get("mid") or "%s:%s" % (sender, ev.get("timestamp"))
    if seen_before("m:" + mid):
        return
    who = await ig_name(sender)
    body = message.get("text") or ""
    extra = attachments_text(message)
    if message.get("is_deleted"):
        body = "(сообщение удалено)"
    content = "\n".join(p for p in (body, extra) if p) or "(без текста)"
    text = "<b>💬 ДИРЕКТ · %s</b>\n%s" % (who_html(who), quote(content))
    if await is_forum():
        if not DB.execute("SELECT 1 FROM topics WHERE key=?", ("dm:" + sender,)).fetchone():
            text += "<i>✍️ Пишите в эту тему — сообщение уйдёт клиенту в директ.</i>"
    else:
        text += "<i>↩️ Реплай — ответ уйдёт в директ.</i>"
    await forward(text, "dm", sender, who, dm_topic(sender, who))
    customer_text = "\n".join(p for p in (body, "[вложение: %s]" % extra if extra else "") if p)
    history_add(sender, "user", customer_text or "(без текста)")
    quiet = (trivial(body) or closing(body)) and not extra
    if not bot_may_answer(who):
        return  # test mode: operators handle everybody else, no reminders
    if auto_on() and not paused(sender) and not (trivial(body) and not extra):
        LATEST[sender] = mid
        asyncio.ensure_future(auto_reply_dm(sender, who, mid))
    elif not quiet and not message.get("is_deleted"):
        waiting_add("dm", sender, who, content)  # a person has to answer


async def on_comment(value):
    cid = value.get("id")
    if not cid:
        return
    author = value.get("from") or {}
    if author.get("id") and author.get("id") in OWN_IDS:
        if value.get("parent_id") and not was_ours(value.get("text")):
            waiting_clear("comment", value["parent_id"])  # answered in the Instagram app
        return  # our own comments and replies
    if seen_before("c:" + cid):
        return
    who = "@" + author["username"] if author.get("username") else "id " + str(author.get("id", "?"))
    media = (value.get("media") or {}).get("id", "")
    forum = await is_forum()
    if forum and trivial(value.get("text")):
        return  # only emojis or tags: not worth a message in the group
    caption, link = await post_info(media)
    label = "ОТВЕТ НА КОММЕНТ" if value.get("parent_id") else "КОММЕНТ"
    title = h(post_title(caption, media))
    under = ('под постом <a href="%s">«%s»</a>' % (h(link, quote=True), title)) if link else "под постом «%s»" % title
    text = "<b>🗨 %s · %s</b>\n<i>%s</i>\n%s" % (label, who_html(who), under,
                                               quote(value.get("text") or "(без текста)"))
    go = False
    if test_user():
        text += "<i>🧪 Режим проверки: под постами бот не отвечает.</i>"
    elif auto_on():
        if trivial(value.get("text")):
            text += "<i>🤐 Только смайлы/отметки — бот не отвечает.</i>"
        else:
            why = comment_limit(str(author.get("id", cid)), media)
            if why:
                text += "<i>⏸ Бот не отвечает: %s (защита от спама). Ответьте сами, если нужно.</i>" % h(why)
            else:
                go = True
    if not forum:
        text += "<i>↩️ Реплай — публичный ответ.</i>"
    topic = await post_topic(media) if forum else None
    await forward(text, "comment", cid, who, topic, buttons=[[("✉️ В директ", "pm")]])
    if go:
        asyncio.ensure_future(auto_reply_comment(cid, who, value.get("text"), topic))


LATEST = {}  # customer id -> id of the newest message (several quick messages get one answer)


async def report_auto(reply, need, err, kind, ig_id, who, question, where, topic=None):
    """Show in Telegram what the bot did; call an operator when needed."""
    if not TG_CHAT_ID:
        return
    what = "директ" if kind == "dm" else "коммент"
    if need or (err and not reply):
        waiting_add(kind, ig_id, who, question)
    if err and not reply:
        _, thread = await post("<b>⚠️ АВТООТВЕТ НЕ СРАБОТАЛ</b>\n<i>%s</i>\nОтветьте сами." % h(err), **post_kw(topic))
        await alert("<b>⚠️ НУЖЕН ОПЕРАТОР · %s</b>\n<i>%s, бот не смог ответить</i>\n%s"
                    % (h(who), what, quote(question)), thread, (kind, ig_id, who))
        return
    head = "<b>🙋 НУЖЕН ЧЕЛОВЕК</b>\n" if need else ""
    if kind == "dm":
        text = "%s<b>🤖 БОТ ОТВЕТИЛ</b>\n%s" % (head, quote(reply))
        buttons = [[("✏️ Исправить", "fix"), ("🙋 Отвечу сам", "own")]]
    else:
        text = "%s<b>🤖 БОТ ОТВЕТИЛ ПУБЛИЧНО → %s</b>\n%s" % (head, who_html(who), quote(reply))
        buttons = [[("✏️ Исправить", "fix"), ("✉️ В директ", "pm")]]
    msg_id, thread = await post(text, buttons=buttons, **post_kw(topic))
    if msg_id:
        link_save(msg_id, kind, ig_id, who)
        DB.execute("INSERT OR REPLACE INTO botans VALUES (?,?)", (msg_id, question))
        DB.commit()
    if need:
        await alert("<b>🙋 НУЖЕН ОПЕРАТОР · %s</b>\n<i>%s</i>\n%s<i>Бот ответил:</i>\n%s"
                    % (h(who), what, quote(question), quote(reply)), thread, (kind, ig_id, who))


async def auto_reply_dm(sender, who, mid):
    await asyncio.sleep(AUTO_DELAY)
    if LATEST.get(sender) != mid or paused(sender) or not auto_on() or not bot_may_answer(who):
        return  # a newer message will be answered, a human took over, or test mode
    history = history_get(sender)
    question = "\n".join(t for r, t in history[-3:] if r == "user")
    if history and history[-1][0] == "user" and only_hello(history[-1][1]) and hellos_today(sender) >= 3:
        if take("hello:%s:%d" % (sender, day_start()), 1):
            waiting_add("dm", sender, who, question)
            await alert("<b>🙋 НУЖЕН ОПЕРАТОР · %s</b>\n<i>клиент несколько раз здоровается</i>\n%s"
                        % (h(who), quote(question)), None, ("dm", sender, who))
        return
    if not count_today(sender):
        waiting_add("dm", sender, who, question)
        return
    ex = [(q, a) for _, q, a in examples_all()]
    reply, need, skip, err = await ai.answer(kb_all(), ex, history, "dm", catalog=catalog_for(who),
                                             note=greet_note(sender))
    if skip:
        return
    if reply and LATEST.get(sender) == mid and not paused(sender):
        note_sent(reply)
        ok, data = await graph("POST", "%s/messages" % sender_path(),
                               body={"recipient": {"id": sender}, "message": {"text": reply}})
        if not ok:
            reply, err = None, "Instagram: " + graph_error(data)
        else:
            history_add(sender, "assistant", reply)
    elif reply:
        return
    await report_auto(reply, need, err, "dm", sender, who, question, "в директ", dm_topic(sender, who))


async def auto_reply_comment(cid, who, text, topic=None):
    await asyncio.sleep(random.uniform(*COMMENT_DELAY))  # a live seller does not answer in one second
    if not auto_on() or test_user():
        return
    ex = [(q, a) for _, q, a in examples_all()]
    reply, need, skip, err = await ai.answer(kb_all(), ex, [("user", text)], "comment", recent_public(),
                                             catalog=catalog_for())
    if skip:
        return
    if reply and reply in recent_public():
        reply, err = None, "ответ совпал с недавним — не отправил, чтобы не выглядеть как спам"
    if reply:
        note_sent(reply)
        ok, data = await graph("POST", "%s/replies" % cid, params={"message": reply})
        if not ok:
            reply, err = None, "Instagram: " + graph_error(data)
        else:
            remember_public(reply)
    await report_auto(reply, need, err, "comment", cid, who, text, "под комментарием", topic)


async def on_button(cb):
    """Buttons under messages: fix / own / pm."""
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    if chat_id not in (TG_CHAT_ID, TG_ALERT_CHAT_ID) or not chat_id:
        return
    link = link_get(msg.get("message_id"))
    action = cb.get("data")
    thread = msg.get("message_thread_id") if msg.get("is_topic_message") else None
    if not link:
        await tg("answerCallbackQuery", callback_query_id=cb["id"], text="Сообщение устарело.")
        return
    kind, ig_id, who = link
    if action == "own":
        pause(ig_id, 24 * 3600)
        await tg("answerCallbackQuery", callback_query_id=cb["id"], text="Бот молчит с этим клиентом 24 часа.")
        await tg_send(chat_id, "<b>👤 ОТВЕЧАЕТЕ ВЫ</b>\n<i>Бот молчит с %s 24 часа. Вернуть бота: реплай «/bot».</i>"
                      % h(who), thread=thread, html=True)
        return
    if action == "fix":
        prompt = "<b>✏️ ИСПРАВИТЬ</b>\n<i>Нажмите «Ответить» на это сообщение и напишите правильный ответ. " \
                 "Он уйдёт %s, а бот запомнит его.</i>" % h(who)
    elif action == "pm":
        prompt = "<b>✉️ В ДИРЕКТ · %s</b>\n<i>Нажмите «Ответить» на это сообщение и напишите текст — " \
                 "он уйдёт автору комментария в директ.</i>" % who_html(who)
        kind = "pm"
    else:
        return
    await tg("answerCallbackQuery", callback_query_id=cb["id"])
    sent = await tg_send(chat_id, prompt, thread=thread, html=True)
    if sent:
        link_save(sent, kind, ig_id, who)
        row = DB.execute("SELECT question FROM botans WHERE tg_msg_id=?", (msg.get("message_id"),)).fetchone()
        if action == "fix" and row:
            DB.execute("INSERT OR REPLACE INTO botans VALUES (?,?)", (sent, row[0]))
            DB.commit()


async def handle_event(payload):
    for entry in payload.get("entry") or []:
        for ev in entry.get("messaging") or []:
            try:
                await on_messaging(ev)
            except Exception:
                log.exception("messaging event failed")
        for ch in entry.get("changes") or []:
            try:
                if ch.get("field") in ("comments", "live_comments"):
                    await on_comment(ch.get("value") or {})
            except Exception:
                log.exception("comment event failed")


# ---------------------------------------------------------------- web server
async def h_alive(request):
    return web.Response(text="alive")


async def h_verify(request):
    q = request.query
    if q.get("hub.mode") == "subscribe" and WEBHOOK_VERIFY_TOKEN and \
            hmac.compare_digest(q.get("hub.verify_token", ""), WEBHOOK_VERIFY_TOKEN):
        log.info("webhook verified by Meta")
        return web.Response(text=q.get("hub.challenge", ""))
    log.warning("webhook verification refused")
    return web.Response(status=403, text="forbidden")


def signature_ok(raw, header):
    if not IG_APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    good = hmac.new(IG_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[7:], good)


async def h_event(request):
    raw = await request.read()
    if not signature_ok(raw, request.headers.get("X-Hub-Signature-256", "")):
        log.warning("webhook with bad signature refused")
        return web.Response(status=403, text="bad signature")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return web.Response(status=400, text="bad json")
    asyncio.ensure_future(handle_event(payload))  # answer Meta at once
    return web.Response(text="EVENT_RECEIVED")


# ---------------------------------------------------------------- Telegram -> Instagram
def sender_path():
    """Who sends: 'me' for an Instagram Login token, the account id for a Facebook Login token."""
    return "me" if IS_IG_LOGIN else IG_USER_ID


async def send_reply(link, text):
    kind, ig_id, who = link
    if kind == "pm" and not text.startswith("/dm"):
        text = "/dm " + text
    note_sent(text[3:] if kind != "dm" and text.startswith("/dm") else text)
    if kind == "dm":
        ok, data = await graph("POST", "%s/messages" % sender_path(),
                               body={"recipient": {"id": ig_id}, "message": {"text": text}})
        return ok, data, "в директ %s" % who
    if text.startswith("/dm"):
        private = text[3:].strip()
        if not private:
            return False, {"error": {"message": "после /dm нужен текст"}}, ""
        ok, data = await graph("POST", "%s/messages" % sender_path(),
                               body={"recipient": {"comment_id": ig_id}, "message": {"text": private}})
        return ok, data, "личным сообщением %s" % who
    ok, data = await graph("POST", "%s/replies" % ig_id, params={"message": text})
    return ok, data, "ответом под комментарием %s" % who


async def token_report():
    """Explain the state of IG_ACCESS_TOKEN without showing it."""
    t = IG_ACCESS_TOKEN
    lines = ["Проверка токена Instagram (сам токен не показывается):"]
    if not t:
        return lines[0] + "\n❌ IG_ACCESS_TOKEN пустой."
    lines.append("• длина: %d символов" % len(t))
    if t.startswith("IGAA") or t.startswith("IG"):
        lines.append("• вид: IGAA (вход через Instagram), бот продлевает его сам")
        last = int(kv_get("refreshed_at", "0") or 0)
        if last:
            lines.append("• обновлён: %s (UTC)" % time.strftime("%d.%m.%Y %H:%M", time.gmtime(last)))
        exp = int(kv_get("expires_at", "0") or 0)
        if exp:
            lines.append("• действует до: %s (UTC)" % time.strftime("%d.%m.%Y", time.gmtime(exp)))
    elif t.startswith("EAA"):
        lines.append("• вид: EAA (вход через Facebook)")
    else:
        lines.append("• вид: НЕ токен (должен начинаться на IGAA или EAA), начало: %s…" % t[:3])
    bad = sorted(set(c for c in t if not (c.isalnum() and c.isascii()) and c not in "-_.|"))
    lines.append("• лишние символы: %s" % (" ".join(repr(c) for c in bad) if bad else "нет"))
    try:
        if IS_IG_LOGIN:
            ok, data = await graph("GET", "me", {"fields": "user_id,username"})
        else:
            ok, data = await graph("GET", IG_USER_ID or "me", {"fields": "id,username"})
    except Exception as e:
        ok, data = False, {"error": {"message": str(e)}}
    if ok:
        lines.append("✅ Instagram принял токен: @%s" % data.get("username", "?"))
        if IS_IG_LOGIN and IG_USER_ID and data.get("user_id") and str(data["user_id"]) != IG_USER_ID:
            lines.append("⚠️ ID аккаунта %s не совпадает с IG_USER_ID — бот всё равно работает" % data["user_id"])
        if IS_IG_LOGIN:
            lines.append("• подписка на вебхуки: %s" % (kv_get("subscribed", "") or "ещё не проверена"))
    else:
        lines.append("❌ Instagram не принял токен: %s" % graph_error(data))
    return "\n".join(lines)


HELP = """Команды:
/learn текст — научить бота факту (цена, наличие, рассрочка, адрес…). Можно несколько строк.
   Также работает: «запомни …»
/kb — что бот знает (с номерами)
/forget 3 — забыть факт №3
/examples — примеры правильных ответов
/forgetex 3 — забыть пример №3
/auto on | /auto off — включить или выключить автоответы
/test @ник — режим проверки: бот отвечает только этому аккаунту; /test off — снова всем
/check — проверить токен Instagram
/bito — проверить связь с Bito (склады и число товаров)
/stock iphone 13 — что в наличии и какую цену назовёт бот
/catalog on | off — наличие и цены для всех клиентов (для /test включено всегда)
/price — написать в теме с прайсом: брать цены оттуда

Исправить бота: реплай на сообщение «🤖 Бот ответил…» — ваш текст уйдёт клиенту и станет примером.
Ответили клиенту сами — бот молчит с ним 1 час. Реплай «/bot» на сообщение клиента — бот снова отвечает ему."""


async def groups_report():
    """State of the main group (topics) and of the operators' group."""
    _forum["checked"] = 0
    lines = ["Основная группа TG_CHAT_ID=%s: %s" % (TG_CHAT_ID or "(пусто)",
                                                    "темы включены ✅" if await is_forum() else "темы выключены ❌")]
    if not TG_ALERT_CHAT_ID:
        lines.append("Группа операторов: TG_ALERT_CHAT_ID пустой — «нужен оператор» идёт в General основной группы.")
    else:
        data = await tg("sendMessage", chat_id=TG_ALERT_CHAT_ID, text="✅ Проверка: сюда будут приходить «нужен оператор».")
        lines.append("Группа операторов TG_ALERT_CHAT_ID=%s: %s" % (
            TG_ALERT_CHAT_ID, "работает ✅" if data.get("ok") else "ошибка ❌ " + str(data.get("description"))))
    return "\n".join(lines)


async def bito(path, body):
    """Read from Bito. Returns (ok, data, error text). Only list requests are used: nothing is changed."""
    try:
        async with HTTP.post("%s/%s" % (BITO_API, path), json=body,
                             headers={"api-key": BITO_API_KEY, "Accept-Language": "ru"}) as r:
            data = await r.json(content_type=None)
    except Exception as e:
        return False, None, "нет связи с Bito (%s)" % type(e).__name__
    if not isinstance(data, dict) or data.get("code") != 0:
        d = data if isinstance(data, dict) else {}
        return False, None, "%s (код %s)" % (d.get("message") or "неизвестный ответ", d.get("code"))
    return True, data.get("data") or {}, ""


async def bito_report():
    """/bito: is the key accepted and what may it read. Purchase prices are never shown."""
    if not BITO_API_KEY:
        return "❌ BITO_API_KEY пустой. Впишите ключ в Railway → Variables."
    lines = ["Проверка Bito (ключ не показывается):"]
    if ":" not in BITO_API_KEY:
        lines.append("⚠️ В ключе нет двоеточия. Нужен api_key целиком: компания:длинный_код")
    ok, data, err = await bito("warehouse/get-paging", {"page": 1, "limit": 50})
    if ok:
        names = [str(w.get("name") or "?") for w in data.get("data") or []]
        lines.append("✅ Склады (%s): %s" % (data.get("total", len(names)), ", ".join(names) or "нет"))
    else:
        lines.append("❌ Склады: %s" % err)
    for path, title in (("product/get-paging", "Товары"), ("product-stock/get-paging", "Остатки (записей)")):
        ok, data, err = await bito(path, {"page": 1, "limit": 1})
        lines.append("✅ %s: %s" % (title, data.get("total", "?")) if ok else "❌ %s: %s" % (title, err))
    return "\n".join(lines)


async def test_command(chat_id, text, mid):
    arg = text[5:].strip()
    if not arg:
        state = "включён: отвечаю только @%s" % test_user() if test_user() else "выключен"
        await tg_send(chat_id, "🧪 Режим проверки %s.\n/test @ник — включить, /test off — выключить." % state, mid)
        return
    if arg.lower() == "off":
        kv_set("test_user", "")
        await tg_send(chat_id, "Режим проверки выключен. Бот снова отвечает всем ✅"
                      if auto_on() else "Режим проверки выключен. Автоответы выключены (/auto on).", mid)
        return
    nick = arg.rstrip("/").split("/")[-1].lstrip("@").lower()  # "@nick", "nick" or a profile link
    if not re.fullmatch(r"[a-z0-9._]{1,30}", nick):
        await tg_send(chat_id, "Напишите ник из Instagram, например: /test @azizbekp0", mid)
        return
    kv_set("test_user", nick)
    kv_set("auto", "1")
    for (ig_id,) in DB.execute("SELECT ig_id FROM names WHERE lower(name)=?", ("@" + nick,)).fetchall():
        kv_set("pause:" + ig_id, "0")  # the bot may have been silenced for this account earlier
    DB.execute("DELETE FROM waiting")
    DB.commit()
    await tg_send(chat_id, "🧪 Режим проверки: отвечаю только @%s. Остальным отвечают операторы, "
                  "под постами молчу. Выключить: /test off" % nick, mid)


async def send_long(chat_id, text, reply_to=None):
    while text:
        part, text = text[:TG_LIMIT], text[TG_LIMIT:]
        await tg_send(chat_id, part, reply_to)
        reply_to = None


async def teach_command(chat_id, text, mid):
    low = text.lower()
    if text == "/help":
        await tg_send(chat_id, HELP, mid)
    elif text.startswith("/learn") or low.startswith("запомни"):
        fact = text[6:] if text.startswith("/learn") else text[7:]
        fact = fact.lstrip(" :,-—\n").strip()
        if not fact:
            await tg_send(chat_id, "Напишите факт после /learn, например:\n/learn iPhone 15 128GB — 11 500 000 сум, "
                                   "есть чёрный и синий", mid)
            return
        n = kb_add(fact)
        await tg_send(chat_id, "📚 Запомнил (факт %d). Всего фактов: %d." % (n, len(kb_all())), mid)
    elif text == "/kb":
        rows = kb_all()
        await send_long(chat_id, "📚 Что знает бот:\n\n" + "\n".join("%d. %s" % r for r in rows)
                        if rows else "Бот пока ничего не знает. Научите: /learn текст", mid)
    elif text == "/examples":
        rows = examples_all()
        await send_long(chat_id, "\n\n".join("%d. Клиент: %s\nОтвет: %s" % r for r in rows)
                        if rows else "Примеров пока нет. Они появляются, когда вы исправляете ответ бота.", mid)
    elif text.startswith("/forgetex"):
        n = text[9:].strip()
        cur = DB.execute("DELETE FROM examples WHERE id=?", (int(n) if n.isdigit() else -1,))
        DB.commit()
        await tg_send(chat_id, "🗑 Пример %s удалён." % n if cur.rowcount else "Нет примера с таким номером.", mid)
    elif text.startswith("/forget"):
        n = text[7:].strip()
        cur = DB.execute("DELETE FROM kb WHERE id=?", (int(n) if n.isdigit() else -1,))
        DB.commit()
        await tg_send(chat_id, "🗑 Факт %s забыт." % n if cur.rowcount else "Нет факта с таким номером. Список: /kb", mid)
    elif text.startswith("/auto"):
        arg = text[5:].strip().lower()
        if arg in ("on", "off"):
            kv_set("auto", "1" if arg == "on" else "0")
        if not ai.enabled():
            state = "выключены: в Railway нет ключа ANTHROPIC_API_KEY"
        else:
            state = "включены ✅" if auto_on() else "выключены ⏸"
        await tg_send(chat_id, "Автоответы %s.\n/auto on — включить, /auto off — выключить." % state, mid)


async def send_owner_reply(chat_id, msg, text, link, reply):
    """The owner's text from Telegram goes to the customer in Instagram."""
    if not text:
        await tg_send(chat_id, "Пока можно отправлять только текст.", msg.get("message_id"))
        return
    try:
        ok, data, where = await send_reply(link, text)
    except Exception as e:
        ok, data, where = False, {"error": {"message": str(e)}}, ""
    if ok:
        kind, ig_id = link[0], link[1]
        waiting_clear(kind, ig_id)
        if kind == "dm":
            history_add(ig_id, "assistant", text)
            pause(ig_id)
        row = DB.execute("SELECT question FROM botans WHERE tg_msg_id=?", (reply.get("message_id"),)).fetchone()
        if row and row[0] and not text.startswith("/dm"):
            n = example_add(row[0], text)
            where += "\n📚 Запомнил как правильный ответ (пример %d)." % n
        sent = await tg_send(chat_id, "✅ Отправлено %s" % where, msg.get("message_id"))
        if sent:
            link_save(sent, *link)  # a reply to the confirmation also works
    else:
        await tg_send(chat_id, "❌ Не отправлено.\nОшибка Instagram: %s" % graph_error(data),
                      msg.get("message_id"))


async def on_tg_message(msg):
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    in_group = chat.get("type") in ("group", "supergroup")
    thread = msg.get("message_thread_id") if msg.get("is_topic_message") else None
    THREAD.set(thread)  # bot answers go to the same topic
    text = (msg.get("text") or "").strip()
    if text.startswith("/"):  # in groups commands look like /learn@inplusinboxbot
        first, _, rest = text.partition(" ")
        first, _, rest_nl = first.partition("\n")
        tail = " ".join(x for x in (rest_nl, rest) if x) if rest_nl else rest
        text = (first.split("@", 1)[0] + (" " + tail if tail else "")).strip()
    if text == "/id":  # works in any chat: tells the chat id to put into TG_CHAT_ID
        await tg_send(chat_id, "chat_id этого чата: %s\nВпишите его в Railway в переменную TG_CHAT_ID." % chat_id,
                      msg.get("message_id"))
        return
    if not TG_CHAT_ID:
        if not in_group:
            await tg_send(chat_id, "Ваш chat_id: %s\nВпишите его в Railway в переменную TG_CHAT_ID." % chat_id)
        return
    if in_group and chat_id not in (TG_CHAT_ID, TG_ALERT_CHAT_ID):
        await price_group(msg, chat_id, text)
        return
    if chat_id not in (TG_CHAT_ID, TG_ALERT_CHAT_ID):
        if msg.get("migrate_to_chat_id"):
            log.warning("group %s became %s: put the new id into TG_CHAT_ID", chat_id, msg["migrate_to_chat_id"])
        return  # strangers are ignored
    teaching_word = text.lower().startswith("запомни") and not msg.get("reply_to_message")
    if text.startswith("/"):
        parts = text.split()
        if parts[0] in ADMIN_COMMANDS and not may_command(msg):
            return  # setup commands are for the admins only; answering customers stays open to operators
    elif teaching_word and not may_command(msg):
        return
    if text == "/start":
        await tg_send(chat_id, "Бот работает. chat_id: %s\n\n%s" % (chat_id, HELP), msg.get("message_id"))
        return
    if text == "/check":
        await tg_send(chat_id, await token_report() + "\n\n" + await groups_report(), msg.get("message_id"))
        return
    if text == "/stock" or text.startswith("/stock "):
        await send_long(chat_id, await stock_report(text[6:].strip()), msg.get("message_id"))
        return
    if text in ("/catalog on", "/catalog off"):
        kv_set("catalog", "1" if text.endswith("on") else "0")
        await tg_send(chat_id, "Наличие и цены для всех клиентов: %s." %
                      ("включены ✅" if text.endswith("on") else "выключены"), msg.get("message_id"))
        return
    if text == "/bito":
        await tg_send(chat_id, await bito_report(), msg.get("message_id"))
        return
    if text == "/test" or text.startswith("/test "):
        await test_command(chat_id, text, msg.get("message_id"))
        return
    is_command = text in ("/help", "/kb", "/examples") or text.startswith(("/learn", "/forget", "/auto")) \
        or (text.lower().startswith("запомни") and not msg.get("reply_to_message"))
    if is_command:
        await teach_command(chat_id, text, msg.get("message_id"))
        return
    reply = msg.get("reply_to_message")
    if reply and thread and (reply.get("forum_topic_created") or reply.get("message_id") == thread):
        reply = None  # in a topic every message "replies" to the topic start: that is not a real reply
    topic = topic_by_thread(thread) if thread else None
    if topic:
        topic_touch(thread)  # the owner wrote here: keep the topic
    if topic and not reply and text and not text.startswith("/"):
        if topic[1] != "dm":
            await tg_send(chat_id, "Под постом много комментариев: нажмите «Ответить» на нужный комментарий.",
                          msg.get("message_id"))
            return
        # plain text in a customer's topic: it goes to that customer
        reply = {"message_id": None}
        link = ("dm", topic[2], topic[3])
        await send_owner_reply(chat_id, msg, text, link, reply)
        return
    if in_group and not text.startswith("/") and (not reply or not link_get(reply.get("message_id"))):
        return  # ordinary talk in the group: not for the bot
    if not reply:
        if text:
            await tg_send(chat_id, "Чтобы ответить клиенту, нажмите «Ответить» (реплай) на его сообщение.",
                          msg.get("message_id"))
        return
    link = link_get(reply.get("message_id"))
    if link and text == "/bot":
        kv_set("pause:" + link[1], "0")
        await tg_send(chat_id, "🤖 Бот снова отвечает %s сам." % link[2], msg.get("message_id"))
        return
    if not link:
        await tg_send(chat_id, "Не знаю, кому ответить: реплайте на сообщение бота с директом или комментарием.",
                      msg.get("message_id"))
        return
    await send_owner_reply(chat_id, msg, text, link, reply)


async def tg_polling(app):
    offset = 0
    await tg("deleteWebhook")  # long polling does not work while a Telegram webhook is set
    while True:
        try:
            data = await tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "edited_message", "callback_query"])
            for upd in data.get("result") or []:
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                edited = upd.get("edited_message")
                if edited:
                    chat = edited.get("chat") or {}
                    thread = edited.get("message_thread_id") if edited.get("is_topic_message") else 0
                    if kv_get("price_topic") == "%s:%s" % (chat.get("id"), thread or 0):
                        try:
                            await on_price_message(dict(edited, date=edited.get("edit_date") or edited.get("date")))
                        except Exception:
                            log.exception("price edit failed")
                if upd.get("callback_query"):
                    try:
                        await on_button(upd["callback_query"])
                    except Exception:
                        log.exception("button failed")
                if msg:
                    try:
                        await on_tg_message(msg)
                    except Exception:
                        log.exception("telegram message failed")
            if not data.get("ok"):
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("telegram polling error: %s", e)
            await asyncio.sleep(5)


# ---------------------------------------------------------------- IGAA token: keep, refresh, subscribe
def load_token():
    """Use the refreshed token from the database unless the owner put a new one into Railway."""
    global IG_ACCESS_TOKEN
    env_hash = hashlib.sha256(ENV_TOKEN.encode()).hexdigest()
    if kv_get("env_hash") == env_hash and kv_get("token"):
        IG_ACCESS_TOKEN = kv_get("token")
    else:
        kv_set("env_hash", env_hash)
        kv_set("token", ENV_TOKEN)
        kv_set("refreshed_at", int(time.time()))
        DB.execute("DELETE FROM kv WHERE k IN ('expires_at','warned_at')")
        DB.commit()
        IG_ACCESS_TOKEN = ENV_TOKEN


async def refresh_token():
    """Exchange the IGAA token for a fresh one (another 60 days)."""
    global IG_ACCESS_TOKEN
    url = "%s/refresh_access_token" % GRAPH_API
    async with HTTP.get(url, params={"grant_type": "ig_refresh_token",
                                     "access_token": IG_ACCESS_TOKEN}) as r:
        data = await r.json(content_type=None)
    if r.status < 300 and data.get("access_token"):
        IG_ACCESS_TOKEN = data["access_token"]
        now = int(time.time())
        kv_set("token", IG_ACCESS_TOKEN)
        kv_set("refreshed_at", now)
        if data.get("expires_in"):
            kv_set("expires_at", now + int(data["expires_in"]))
        log.info("instagram token refreshed")
        return True, data
    log.warning("instagram token refresh failed: %s", graph_error(data))
    return False, data


async def ig_setup():
    """Learn our own account ids and subscribe the account to webhooks (idempotent)."""
    try:
        ok, data = await graph("GET", "me", {"fields": "user_id,username"})
        if ok:
            OWN_IDS.update(str(data[k]) for k in ("user_id", "id") if data.get(k))
        ok, data = await graph("POST", "me/subscribed_apps",
                               params={"subscribed_fields": "messages,comments"})
        kv_set("subscribed", "✅ messages, comments" if ok else "❌ " + graph_error(data))
    except Exception as e:
        log.warning("instagram setup failed: %s", e)


async def token_keeper(app):
    await ig_setup()
    while True:
        try:
            last = int(kv_get("refreshed_at", "0") or 0)
            if time.time() - last > REFRESH_EVERY:
                ok, data = await refresh_token()
                if not ok and TG_CHAT_ID and time.time() - int(kv_get("warned_at", "0") or 0) > 86400:
                    kv_set("warned_at", int(time.time()))
                    await tg_send(TG_CHAT_ID, "⚠️ Не удалось продлить токен Instagram: %s\n"
                                  "Если ответы перестанут уходить, вставьте новый токен в Railway."
                                  % graph_error(data))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("token keeper error: %s", e)
        await asyncio.sleep(6 * 3600)


# ---------------------------------------------------------------- start
async def on_startup(app):
    global DB, HTTP
    DB = db_open()
    HTTP = ClientSession(timeout=ClientTimeout(total=70))
    missing = [n for n in ("IG_ACCESS_TOKEN", "IG_USER_ID", "WEBHOOK_VERIFY_TOKEN", "TG_BOT_TOKEN")
               if not os.environ.get(n, "").strip()]
    if missing:
        log.warning("missing variables: %s", ", ".join(missing))
    if IS_IG_LOGIN:
        load_token()
        app["keeper"] = asyncio.ensure_future(token_keeper(app))
    if TG_BOT_TOKEN:
        app["poller"] = asyncio.ensure_future(tg_polling(app))
        app["cleaner"] = asyncio.ensure_future(topic_cleaner(app))
        app["reminder"] = asyncio.ensure_future(reminder(app))
    if BITO_API_KEY:
        app["stock"] = asyncio.ensure_future(stock_keeper(app))


async def on_cleanup(app):
    for name in ("poller", "keeper", "cleaner", "reminder", "stock"):
        task = app.get(name)
        if task:
            task.cancel()
    if HTTP:
        await HTTP.close()
    if DB:
        DB.close()


def make_app():
    app = web.Application()
    app.router.add_get("/", h_alive)
    app.router.add_get("/webhook", h_verify)
    app.router.add_post("/webhook", h_event)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), port=PORT)
