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
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time

from aiohttp import ClientSession, ClientTimeout, web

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
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "inbox.db").strip()
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v23.0").strip()
# Only for local tests: real addresses by default.
GRAPH_API = os.environ.get(
    "GRAPH_API", "https://graph.instagram.com" if IS_IG_LOGIN else "https://graph.facebook.com").rstrip("/")
TG_API = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

TG_LIMIT = 4000  # Telegram allows 4096 characters per message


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
    con.commit()
    return con


def kv_get(k, default=None):
    row = DB.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row[0] if row else default


def kv_set(k, v):
    DB.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, str(v)))
    DB.commit()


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
    async with HTTP.post(url, json=params) as r:
        data = await r.json(content_type=None)
    if not data.get("ok"):
        log.warning("telegram %s failed: %s", method, data.get("description"))
    return data


async def tg_send(chat_id, text, reply_to=None):
    if len(text) > TG_LIMIT:
        text = text[:TG_LIMIT] + "…"
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = True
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


# ---------------------------------------------------------------- Instagram -> Telegram
async def forward(text, kind, ig_id, who):
    if not TG_CHAT_ID:
        log.info("TG_CHAT_ID is empty, event not forwarded: %s", text[:200])
        return
    msg_id = await tg_send(TG_CHAT_ID, text)
    if msg_id:
        link_save(msg_id, kind, ig_id, who)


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
        return  # our own outgoing messages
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
    text = "💬 Директ от %s\n\n%s" % (who, "\n".join(p for p in (body, extra) if p) or "(без текста)")
    text += "\n\n↩️ Ответьте реплаем — ответ уйдёт в директ."
    await forward(text, "dm", sender, who)


async def on_comment(value):
    cid = value.get("id")
    if not cid:
        return
    author = value.get("from") or {}
    if author.get("id") and author.get("id") in OWN_IDS:
        return  # our own comments and replies
    if seen_before("c:" + cid):
        return
    who = "@" + author["username"] if author.get("username") else "id " + str(author.get("id", "?"))
    media = (value.get("media") or {}).get("id", "")
    where = "ответ на комментарий" if value.get("parent_id") else "комментарий"
    text = "🗨 Новый %s от %s\n\n%s" % (where, who, value.get("text") or "(без текста)")
    if media:
        text += "\n\nПост: %s" % media
    text += "\n\n↩️ Реплай — публичный ответ.\n↩️ Реплай «/dm текст» — личное сообщение автору."
    await forward(text, "comment", cid, who)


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


async def on_tg_message(msg):
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not TG_CHAT_ID:
        await tg_send(chat_id, "Ваш chat_id: %s\nВпишите его в Railway в переменную TG_CHAT_ID." % chat_id)
        return
    if chat_id != TG_CHAT_ID:
        return  # strangers are ignored
    if text in ("/start", "/id"):
        await tg_send(chat_id, "Бот работает. chat_id: %s\n/check — проверить токен Instagram." % chat_id,
                      msg.get("message_id"))
        return
    if text == "/check":
        await tg_send(chat_id, await token_report(), msg.get("message_id"))
        return
    reply = msg.get("reply_to_message")
    if not reply:
        if text:
            await tg_send(chat_id, "Чтобы ответить клиенту, нажмите «Ответить» (реплай) на его сообщение.",
                          msg.get("message_id"))
        return
    link = link_get(reply.get("message_id"))
    if not link:
        await tg_send(chat_id, "Не знаю, кому ответить: реплайте на сообщение бота с директом или комментарием.",
                      msg.get("message_id"))
        return
    if not text:
        await tg_send(chat_id, "Пока можно отправлять только текст.", msg.get("message_id"))
        return
    try:
        ok, data, where = await send_reply(link, text)
    except Exception as e:
        ok, data, where = False, {"error": {"message": str(e)}}, ""
    if ok:
        sent = await tg_send(chat_id, "✅ Отправлено %s" % where, msg.get("message_id"))
        if sent:
            link_save(sent, *link)  # a reply to the confirmation also works
    else:
        await tg_send(chat_id, "❌ Не отправлено.\nОшибка Instagram: %s" % graph_error(data),
                      msg.get("message_id"))


async def tg_polling(app):
    offset = 0
    await tg("deleteWebhook")  # long polling does not work while a Telegram webhook is set
    while True:
        try:
            data = await tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message"])
            for upd in data.get("result") or []:
                offset = upd["update_id"] + 1
                msg = upd.get("message")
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


async def on_cleanup(app):
    for name in ("poller", "keeper"):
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
