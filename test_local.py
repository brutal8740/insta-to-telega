"""Local end-to-end test: runs bot.py against fake Telegram and Meta servers.
No real keys are used. Run: .venv/bin/python test_local.py
"""

import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import tempfile

from aiohttp import ClientSession, web

MOCK_PORT, BOT_PORT = 9100, 9101
TOKEN, SECRET, VERIFY, IGID, CHAT = "TEST:tg", "testsecret", "verifyword", "17841460213110167", "555"

sent, graph_calls, updates = [], [], []
FORUMS, topics, dead_topics = {"-100888"}, [], set()
next_id = [100]
fail_graph = [False]


async def m_tg(request):
    method = request.match_info["method"]
    body = await request.json() if request.can_read_body else {}
    if method == "getUpdates":
        for _ in range(20):
            if updates:
                batch = list(updates)
                updates.clear()
                return web.json_response({"ok": True, "result": batch})
            await asyncio.sleep(0.05)
        return web.json_response({"ok": True, "result": []})
    if method == "getChat":
        return web.json_response({"ok": True, "result": {"id": body["chat_id"],
                                                         "is_forum": str(body["chat_id"]) in FORUMS}})
    if method == "getChatMember":
        return web.json_response({"ok": True, "result": {"status": "left" if body.get("user_id") == 666 else "member"}})
    if method == "createForumTopic":
        next_id[0] += 1
        topics.append((body["name"], next_id[0]))
        return web.json_response({"ok": True, "result": {"message_thread_id": next_id[0], "name": body["name"]}})
    if method == "sendMessage":
        if body.get("message_thread_id") in dead_topics:
            return web.json_response({"ok": False, "error_code": 400, "description": "message thread not found"})
        next_id[0] += 1
        sent.append(dict(body, message_id=next_id[0]))
        return web.json_response({"ok": True, "result": {"message_id": next_id[0]}})
    return web.json_response({"ok": True, "result": True})


async def m_bito(request):
    path = request.match_info["path"]
    if request.headers.get("api-key") != "shop:secret":
        return web.json_response({"code": 11000, "message": "wrong key"}, status=400)
    if path == "warehouse/get-paging":
        return web.json_response({"code": 0, "data": {"total": 2, "data": [
            {"_id": "w1", "name": "ОСНОВНОЙ Urganch"}, {"_id": "w2", "name": "Shovot"}]}})
    if path == "product-warehouse/get-paging":
        rows = [("p1", "w1", 1), ("p2", "w2", 2), ("p3", "w1", 1), ("p4", "w1", 0), ("p5", "w1", 3)]
        return web.json_response({"code": 0, "data": {"total": len(rows), "data": [
            {"product_id": a, "warehouse_id": b, "amount": c} for a, b, c in rows]}})
    if path == "product-stock/get-paging":
        return web.json_response({"code": 10003, "message": "no permission"}, status=403)
    names = ["iPhone 13 128gb Black", "iPhone 13 128gb Blue", "B/U iPhone 15 Pro 128gb Natural",
             "iPhone 14 128gb Red", "Chexol silikon"]
    return web.json_response({"code": 0, "data": {"total": 1043, "data": [
        {"_id": "p%d" % (i + 1), "name": n, "cost": 999} for i, n in enumerate(names)]}})


async def m_graph(request):
    body = await request.json() if request.can_read_body else None
    graph_calls.append((request.method, request.match_info["path"], dict(request.query), body))
    if fail_graph[0]:
        return web.json_response({"error": {"message": "Outside of allowed window", "code": 10,
                                            "error_subcode": 2534022}}, status=400)
    if request.method == "GET" and request.match_info["path"] == "me":
        return web.json_response({"user_id": IGID, "id": "app-scoped-1", "username": "inplus.mobile.uz"})
    if request.method == "GET":
        return web.json_response({"username": "client1", "id": request.match_info["path"]})
    return web.json_response({"id": "ok123"})


async def m_refresh(request):
    graph_calls.append(("GET", "refresh_access_token", dict(request.query), None))
    return web.json_response({"access_token": "IGAAnew", "token_type": "bearer", "expires_in": 5184000})


claude_calls = []
claude_mode = ["ok"]


async def m_claude(request):
    body = await request.json()
    claude_calls.append({"body": body, "headers": dict(request.headers)})
    if claude_mode[0] == "error":
        return web.json_response({"type": "error", "error": {"type": "invalid_request_error",
                                                             "message": "test error"}}, status=400)
    last = body["messages"][-1]["content"]
    if "kredit" in last:
        out = {"reply": "Menejer tez orada javob beradi.", "need_human": True, "skip": False}
    elif "zo'r" in last:
        out = {"reply": "", "need_human": False, "skip": True}
    else:
        n = len(claude_calls)
        out = {"reply": "iPhone 15 128GB — 11 500 000 so'm." + (" (%d)" % n if "Public" in last else ""),
               "need_human": False, "skip": False}
    return web.json_response({"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                              "content": [{"type": "text", "text": json.dumps(out)}],
                              "stop_reason": "end_turn", "stop_sequence": None,
                              "usage": {"input_tokens": 10, "output_tokens": 5}})


def sign(raw):
    return "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()


async def wait_for(cond, what, t=5):
    for _ in range(int(t / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timeout: " + what)


def start_bot(db, chat_id, token=' "EAAtest"\n', extra=None):
    env = dict(os.environ, IG_ACCESS_TOKEN=token, IG_USER_ID=IGID, IG_APP_SECRET=SECRET,
               WEBHOOK_VERIFY_TOKEN=VERIFY, TG_BOT_TOKEN=TOKEN, TG_CHAT_ID=chat_id, PORT=str(BOT_PORT),
               DB_PATH=db, GRAPH_API="http://127.0.0.1:%d/graph" % MOCK_PORT,
               TG_API="http://127.0.0.1:%d/tg" % MOCK_PORT)
    env.update({"ANTHROPIC_API_KEY": ""}, **(extra or {}))
    here = os.path.dirname(os.path.abspath(__file__))
    return subprocess.Popen([sys.executable, os.path.join(here, "bot.py")], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


async def wait_up(http):
    for _ in range(100):
        try:
            async with http.get("http://127.0.0.1:%d/" % BOT_PORT) as r:
                return await r.text()
        except Exception:
            await asyncio.sleep(0.1)
    raise AssertionError("bot did not start")


def tg_msg(text, reply_to=None, chat=CHAT, mid=[1000], kind="private", thread=None, user=5):
    mid[0] += 1
    m = {"message_id": mid[0], "chat": {"id": int(chat), "type": kind}, "text": text,
         "from": {"id": user}, "date": int(time.time())}
    if thread:
        m["is_topic_message"] = True
        m["message_thread_id"] = thread
        if not reply_to:
            m["reply_to_message"] = {"message_id": thread, "forum_topic_created": {"name": "x"}}
    if reply_to:
        m["reply_to_message"] = {"message_id": reply_to}
    updates.append({"update_id": mid[0], "message": m})


async def main():
    app = web.Application()
    app.router.add_post("/bito/{path:.*}", m_bito)
    app.router.add_post("/tg/bot%s/{method}" % TOKEN, m_tg)
    app.router.add_get("/graph/refresh_access_token", m_refresh)
    app.router.add_post("/claude/v1/messages", m_claude)
    app.router.add_route("*", "/graph/v23.0/{path:.*}", m_graph)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", MOCK_PORT).start()

    tmp = tempfile.mkdtemp()
    ok = []
    bot = start_bot(os.path.join(tmp, "sub", "inbox.db"), CHAT)
    base = "http://127.0.0.1:%d" % BOT_PORT
    try:
        async with ClientSession() as http:
            assert await wait_up(http) == "alive"; ok.append("alive")

            q = {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "42"}
            async with http.get(base + "/webhook", params=q) as r:
                assert r.status == 200 and await r.text() == "42"
            q["hub.verify_token"] = "wrong"
            async with http.get(base + "/webhook", params=q) as r:
                assert r.status == 403
            ok.append("verify token")

            async def post(payload, good=True):
                raw = json.dumps(payload).encode()
                h = {"X-Hub-Signature-256": sign(raw) if good else "sha256=00", "Content-Type": "application/json"}
                async with http.post(base + "/webhook", data=raw, headers=h) as r:
                    return r.status

            dm = {"object": "instagram", "entry": [{"id": IGID, "messaging": [
                {"sender": {"id": "9001"}, "recipient": {"id": IGID}, "timestamp": 1,
                 "message": {"mid": "mid.1", "text": "Salom, iPhone 15 bormi?"}}]}]}
            assert await post(dm, good=False) == 403; ok.append("bad signature refused")
            assert await post(dm) == 200
            await wait_for(lambda: len(sent) == 1, "dm forwarded")
            assert "@client1" in sent[0]["text"] and "iPhone 15" in sent[0]["text"]
            dm_tg = sent[0]["message_id"]; ok.append("dm -> telegram")

            assert await post(dm) == 200  # Meta repeats the same event
            echo = {"entry": [{"messaging": [{"sender": {"id": IGID}, "recipient": {"id": "9001"},
                                              "message": {"mid": "mid.2", "text": "x", "is_echo": True}}]}]}
            assert await post(echo) == 200
            await asyncio.sleep(0.5)
            assert len(sent) == 2 and "ОПЕРАТОР ОТВЕТИЛ" in sent[1]["text"]
            ok.append("duplicate ignored, app answer shown")

            cm = {"object": "instagram", "entry": [{"id": IGID, "changes": [{"field": "comments", "value": {
                "id": "c77", "text": "Narxi qancha?", "from": {"id": "9002", "username": "buyer2"},
                "media": {"id": "m1"}}}]}]}
            assert await post(cm) == 200
            await wait_for(lambda: len(sent) == 3, "comment forwarded")
            assert "@buyer2" in sent[2]["text"]
            cm_tg = sent[2]["message_id"]; ok.append("comment -> telegram")

            tg_msg("Ha, bor", reply_to=dm_tg)
            await wait_for(lambda: any(c[1].endswith("/messages") for c in graph_calls), "dm reply")
            call = [c for c in graph_calls if c[1].endswith("/messages")][-1]
            assert call[1] == IGID + "/messages" and call[3] == {"recipient": {"id": "9001"}, "message": {"text": "Ha, bor"}}
            assert call[2]["access_token"] == "EAAtest"
            await wait_for(lambda: "✅" in sent[-1]["text"], "dm confirmation"); ok.append("reply -> direct")

            tg_msg("12 mln so'm", reply_to=cm_tg)
            await wait_for(lambda: any(c[1] == "c77/replies" for c in graph_calls), "comment reply")
            call = [c for c in graph_calls if c[1] == "c77/replies"][-1]
            assert call[2]["message"] == "12 mln so'm"; ok.append("reply -> comment")

            n = len(graph_calls)
            tg_msg("/dm Directga yozdim", reply_to=cm_tg)
            await wait_for(lambda: len(graph_calls) > n, "/dm reply")
            assert graph_calls[-1][3] == {"recipient": {"comment_id": "c77"}, "message": {"text": "Directga yozdim"}}
            ok.append("/dm -> private reply")

            n = len(sent)
            tg_msg("hack", reply_to=dm_tg, chat="999")
            await asyncio.sleep(0.6)
            assert len(sent) == n; ok.append("stranger ignored")

            tg_msg("/check")
            await wait_for(lambda: "Instagram" in sent[-1]["text"] and "@" in sent[-1]["text"], "/check")
            assert "EAAtest" not in sent[-1]["text"] and "✅" in sent[-1]["text"]; ok.append("/check, token hidden, quotes cleaned")

            fail_graph[0] = True
            tg_msg("late answer", reply_to=dm_tg)
            await wait_for(lambda: "Не отправлено" in sent[-1]["text"], "error shown")
            assert "2534022" in sent[-1]["text"]; ok.append("instagram error shown")
            fail_graph[0] = False
    finally:
        bot.terminate()
        out = bot.communicate(timeout=10)[0].decode()

    # second run: TG_CHAT_ID empty -> bot tells chat_id
    sent.clear()
    bot = start_bot(os.path.join(tmp, "inbox2.db"), "")
    try:
        async with ClientSession() as http:
            await wait_up(http)
            await asyncio.sleep(1.5)  # let the first bot's unfinished long poll on the fake server expire
            tg_msg("/start", chat="777")
            await wait_for(lambda: sent and "777" in sent[-1]["text"], "chat id answer")
            ok.append("empty TG_CHAT_ID -> shows chat_id")
    finally:
        bot.terminate()
        out += bot.communicate(timeout=10)[0].decode()

    # third run: IGAA token (Instagram Login) -> me/messages, subscription, auto refresh
    sent.clear(); graph_calls.clear()
    bot = start_bot(os.path.join(tmp, "inbox3.db"), CHAT, token="IGAAold", extra={"TOKEN_REFRESH_SECONDS": "0"})
    try:
        async with ClientSession() as http:
            await wait_up(http)
            await wait_for(lambda: any(c[1] == "refresh_access_token" for c in graph_calls), "token refreshed")
            assert [c for c in graph_calls if c[1] == "refresh_access_token"][0][2]["access_token"] == "IGAAold"
            sub = [c for c in graph_calls if c[1] == "me/subscribed_apps"]
            assert sub and sub[0][2]["subscribed_fields"] == "messages,comments"; ok.append("IGAA: account subscribed to webhooks")
            await asyncio.sleep(1.5)
            raw = json.dumps({"entry": [{"messaging": [{"sender": {"id": "9005"}, "recipient": {"id": IGID},
                              "message": {"mid": "mid.ig", "text": "salom"}}]}]}).encode()
            async with http.post("http://127.0.0.1:%d/webhook" % BOT_PORT, data=raw,
                                 headers={"X-Hub-Signature-256": sign(raw)}) as r:
                assert r.status == 200
            await wait_for(lambda: sent and "salom" in sent[-1]["text"], "IGAA dm forwarded")
            tg_msg("javob", reply_to=sent[-1]["message_id"])
            await wait_for(lambda: any(c[1] == "me/messages" for c in graph_calls), "IGAA reply")
            call = [c for c in graph_calls if c[1] == "me/messages"][-1]
            assert call[2]["access_token"] == "IGAAnew", call[2]; ok.append("IGAA: refreshed token used, me/messages")
            tg_msg("/check")
            await wait_for(lambda: "IGAA" in sent[-1]["text"], "IGAA /check")
            assert "IGAAnew" not in sent[-1]["text"] and "✅ messages" in sent[-1]["text"]; ok.append("IGAA: /check")
    finally:
        bot.terminate()
        out += bot.communicate(timeout=10)[0].decode()

    # fourth run: auto-replies with Claude (fake Claude server)
    sent.clear(); graph_calls.clear()
    bot = start_bot(os.path.join(tmp, "inbox4.db"), CHAT, extra={
        "ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_BASE_URL": "http://127.0.0.1:%d/claude" % MOCK_PORT,
        "AUTO_DELAY": "0.4", "COMMENT_DELAY_MIN": "0", "COMMENT_DELAY_MAX": "0.1"})

    async def post4(payload):
        raw = json.dumps(payload).encode()
        async with http.post("http://127.0.0.1:%d/webhook" % BOT_PORT, data=raw,
                             headers={"X-Hub-Signature-256": sign(raw)}) as r:
            assert r.status == 200

    def dm4(sender, mid, text):
        return {"entry": [{"messaging": [{"sender": {"id": sender}, "recipient": {"id": IGID},
                                          "message": {"mid": mid, "text": text}}]}]}

    def ig_msgs(to):
        return [c for c in graph_calls if c[1] == IGID + "/messages" and c[3]["recipient"].get("id") == to]

    try:
        async with ClientSession() as http:
            await wait_up(http)
            await asyncio.sleep(1.5)
            tg_msg("/learn iPhone 15 128GB — 11 500 000 so'm, qora va ko'k")
            await wait_for(lambda: sent and "Запомнил" in sent[-1]["text"], "learn")
            tg_msg("/kb")
            await wait_for(lambda: "11 500 000" in sent[-1]["text"], "kb list"); ok.append("AI: /learn and /kb")

            await post4(dm4("7001", "a1", "Salom"))
            await post4(dm4("7001", "a2", "iPhone 15 narxi qancha?"))
            await wait_for(lambda: ig_msgs("7001"), "auto reply sent")
            await asyncio.sleep(0.6)
            assert len(claude_calls) == 1, len(claude_calls)  # two quick messages -> one answer
            call = claude_calls[0]
            b = call["body"]
            assert b["model"] == "claude-opus-5-5" and b["fallbacks"] == "default"
            assert "server-side-fallback-2026-07-01" in call["headers"].get("anthropic-beta", "")
            assert "11 500 000" in b["system"][0]["text"] and b["output_config"]["format"]["type"] == "json_schema"
            assert "Salom" in b["messages"][-1]["content"] and "narxi" in b["messages"][-1]["content"]
            assert ig_msgs("7001")[0][3]["message"]["text"].startswith("iPhone 15 128GB")
            await wait_for(lambda: "БОТ ОТВЕТИЛ" in sent[-1]["text"] and sent[-1].get("parse_mode") == "HTML", "owner sees auto reply")
            bot_ans = sent[-1]["message_id"]; ok.append("AI: DM auto reply (two messages -> one answer)")

            tg_msg("iPhone 15 128GB 11 500 000 so'm, rassrochka ham bor", reply_to=bot_ans)
            await wait_for(lambda: "Запомнил как правильный ответ" in sent[-1]["text"], "correction saved")
            assert len(ig_msgs("7001")) == 2; ok.append("AI: correction sent and saved as example")

            n = len(claude_calls)
            await post4(dm4("7001", "a3", "Rahmat"))
            await asyncio.sleep(1.0)
            assert len(claude_calls) == n; ok.append("AI: quiet after a human reply")
            cust_msg = [m for m in sent if m["text"].startswith("<b>💬") and "Rahmat" in m["text"]][-1]["message_id"]
            tg_msg("/bot", reply_to=cust_msg)
            await wait_for(lambda: "снова отвечает" in sent[-1]["text"], "/bot")

            await post4(dm4("7002", "b1", "kredit qilib beraszmi?"))
            await wait_for(lambda: len(claude_calls) == n + 1 and "НУЖЕН ОПЕРАТОР" in sent[-1]["text"] and "НУЖЕН ЧЕЛОВЕК" in sent[-2]["text"], "need human")
            assert "rassrochka ham bor" in claude_calls[-1]["body"]["system"][0]["text"]  # example in prompt
            ok.append("AI: need_human alert, example used in prompt")

            cm = {"entry": [{"changes": [{"field": "comments", "value": {
                "id": "c90", "text": "narxi?", "from": {"id": "7003", "username": "ali"}, "media": {"id": "m1"}}}]}]}
            await post4(cm)
            await wait_for(lambda: any(c[1] == "c90/replies" for c in graph_calls), "comment auto reply")
            assert claude_calls[-1]["body"]["messages"][-1]["content"].startswith("[Public comment")
            ok.append("AI: comment auto reply")

            def cmt(i, text, author, media="m2"):
                return {"entry": [{"changes": [{"field": "comments", "value": {
                    "id": "k%d" % i, "text": text, "from": {"id": author, "username": "u" + author},
                    "media": {"id": media}}}]}]}
            n = len(claude_calls)
            await post4(cmt(1, "🔥🔥😍", "801"))
            await post4(cmt(2, "@dostim", "802"))
            await wait_for(lambda: "Только смайлы" in sent[-1]["text"], "emoji comment marked")
            await asyncio.sleep(0.5)
            assert len(claude_calls) == n; ok.append("comments: emojis and tags skipped without AI")
            await post4(cmt(3, "zo'r telefon", "803"))
            await wait_for(lambda: len(claude_calls) == n + 1, "praise sent to AI")
            await asyncio.sleep(0.5)
            assert not any(c[1] == "k3/replies" for c in graph_calls); ok.append("comments: praise skipped by AI")
            for i in range(4, 10):
                await post4(cmt(i, "narxi qancha?", "9%02d" % i))
            await wait_for(lambda: "много комментариев под этим постом" in sent[-1]["text"], "per-post limit")
            await asyncio.sleep(0.6)
            replied = [c for c in graph_calls if c[1].startswith("k") and c[1].endswith("/replies")]
            assert len(replied) == 4, len(replied)  # 5 per post per hour: k3 (skipped) + 4
            texts = [c[2]["message"] for c in replied]
            assert len(set(texts)) == len(texts)
            assert "latest public replies" in claude_calls[-1]["body"]["messages"][-1]["content"]
            await post4(cmt(20, "rangi bormi?", "904", media="m3"))
            await post4(cmt(21, "yana savol", "904", media="m3"))
            await post4(cmt(22, "uchinchi savol", "904", media="m3"))
            await wait_for(lambda: any("уже ответил сегодня" in m["text"] for m in sent[-4:]), "per-author limit")
            ok.append("comments: per-post and per-person limits, replies differ")

            claude_mode[0] = "error"
            await post4(dm4("7004", "d1", "salom"))
            await wait_for(lambda: "НЕ СРАБОТАЛ" in sent[-2]["text"] and "НУЖЕН ОПЕРАТОР" in sent[-1]["text"], "ai error")
            claude_mode[0] = "ok"; ok.append("AI: error reported to owner")

            n = len(sent)
            tg_msg("/id@inplusinboxbot", chat="-100500", kind="supergroup")
            await wait_for(lambda: len(sent) > n and "-100500" in sent[-1]["text"], "/id in a group")
            ok.append("group: /id@bot shows the group id")

            tg_msg("/auto off")
            await wait_for(lambda: "выключены" in sent[-1]["text"], "auto off")
            n = len(claude_calls)
            await post4(dm4("7005", "e1", "narxi?"))
            await asyncio.sleep(1.0)
            assert len(claude_calls) == n; ok.append("AI: /auto off")
    finally:
        bot.terminate()
        out += bot.communicate(timeout=10)[0].decode()

    # fifth run: the bot lives in a group (TG_CHAT_ID = group id)
    sent.clear(); graph_calls.clear()
    G = "-100777"
    bot = start_bot(os.path.join(tmp, "inbox5.db"), G)
    try:
        async with ClientSession() as http:
            await wait_up(http)
            await asyncio.sleep(1.5)
            tg_msg("/learn@inplusinboxbot Samsung A55 — 5 200 000 so'm", chat=G, kind="supergroup")
            await wait_for(lambda: sent and "Запомнил" in sent[-1]["text"], "learn in group")
            n = len(sent)
            tg_msg("Ruslan aka, narxlar to'g'rimi?", chat=G, kind="supergroup")
            tg_msg("ha", reply_to=999999, chat=G, kind="supergroup")
            await asyncio.sleep(0.8)
            assert len(sent) == n; ok.append("group: /learn@bot works, ordinary talk ignored")
    finally:
        bot.terminate()
        out += bot.communicate(timeout=10)[0].decode()

    # sixth run: the group has Topics -> a topic per customer and per post
    sent.clear(); graph_calls.clear()
    F = "-100888"
    bot = start_bot(os.path.join(tmp, "inbox6.db"), F, extra={
        "ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_BASE_URL": "http://127.0.0.1:%d/claude" % MOCK_PORT,
        "AUTO_DELAY": "0.3", "COMMENT_DELAY_MIN": "0", "COMMENT_DELAY_MAX": "0.1",
        "TG_ALERT_CHAT_ID": "-100777"})
    try:
        async with ClientSession() as http:
            async def post6(payload):
                raw = json.dumps(payload).encode()
                async with http.post("http://127.0.0.1:%d/webhook" % BOT_PORT, data=raw,
                                     headers={"X-Hub-Signature-256": sign(raw)}) as r:
                    assert r.status == 200
            await wait_up(http)
            await asyncio.sleep(1.5)
            dm = lambda mid, t: {"entry": [{"messaging": [{"sender": {"id": "7101"}, "recipient": {"id": IGID},
                                                            "message": {"mid": mid, "text": t}}]}]}
            await post6(dm("t1", "Salom, narxi qancha?"))
            await wait_for(lambda: any("БОТ ОТВЕТИЛ" in m["text"] for m in sent), "auto reply in topic")
            assert [t[0] for t in topics] == ["💬 @client1"], topics
            th = topics[0][1]
            dm_msgs = [m for m in sent if m.get("message_thread_id") == th]
            assert len(dm_msgs) >= 2 and all("message_thread_id" in m for m in sent if "🤖" in m["text"])
            await post6(dm("t2", "rangi?"))
            await asyncio.sleep(0.8)
            assert len(topics) == 1; ok.append("topics: one topic per customer, bot answers inside")

            n = len([c for c in graph_calls if c[1] == IGID + "/messages"])
            tg_msg("Ha, qora rangi bor", chat=F, kind="supergroup", thread=th)
            await wait_for(lambda: len([c for c in graph_calls if c[1] == IGID + "/messages"]) == n + 1, "plain text")
            assert [c for c in graph_calls if c[1] == IGID + "/messages"][-1][3]["message"]["text"] == "Ha, qora rangi bor"
            await wait_for(lambda: "✅" in sent[-1]["text"] and sent[-1].get("message_thread_id") == th, "confirm in topic")
            ok.append("topics: plain text in the customer's topic goes to the customer")

            n = len(sent)
            cmt = lambda i, t: {"entry": [{"changes": [{"field": "comments", "value": {
                "id": "f%d" % i, "text": t, "from": {"id": "88%d" % i, "username": "f%d" % i}, "media": {"id": "m5"}}}]}]}
            await post6(cmt(1, "😍😍🔥"))
            await asyncio.sleep(0.6)
            assert len(sent) == n; ok.append("topics: emoji comments not sent to the group")
            await post6(cmt(2, "kredit bormi?"))
            await wait_for(lambda: any(t[0].startswith("🗨") for t in topics), "post topic")
            await wait_for(lambda: any("НУЖЕН ОПЕРАТОР" in m["text"] and "reply_markup" not in m and "href" not in m["text"]
                                       and "message_thread_id" not in m for m in sent), "alert in General")
            ok.append("topics: post topic, 'need a human' alert with a link in General")

            A = "-100777"
            assert any(m["chat_id"] == A and "НУЖЕН ОПЕРАТОР" in m["text"] for m in sent)
            ok.append("operators: alert goes to the operators' group")

            def press(data, m, thread):
                next_id[0] += 1
                updates.append({"update_id": next_id[0], "callback_query": {"id": "cb%d" % next_id[0], "data": data,
                    "message": {"message_id": m["message_id"], "chat": {"id": int(F)},
                                "is_topic_message": True, "message_thread_id": thread}}})
            botmsg = [m for m in sent if "БОТ ОТВЕТИЛ" in m["text"] and m.get("message_thread_id") == th][-1]
            press("fix", botmsg, th)
            await wait_for(lambda: "ИСПРАВИТЬ" in sent[-1]["text"], "fix prompt")
            n = len(graph_calls)
            tg_msg("To'g'ri javob", reply_to=sent[-1]["message_id"], chat=F, kind="supergroup", thread=th)
            await wait_for(lambda: any("Запомнил" in m["text"] for m in sent[-2:]), "fix learned")
            assert graph_calls[n][3]["message"]["text"] == "To'g'ri javob"
            press("own", botmsg, th)
            await wait_for(lambda: "ОТВЕЧАЕТЕ ВЫ" in sent[-1]["text"], "own")
            cm = [m for m in sent if "КОММЕНТ" in m["text"] and "kredit" in m["text"]][-1]
            press("pm", cm, cm["message_thread_id"])
            await wait_for(lambda: "В ДИРЕКТ" in sent[-1]["text"], "pm prompt")
            n = len(graph_calls)
            tg_msg("Batafsil yozdim", reply_to=sent[-1]["message_id"], chat=F, kind="supergroup",
                   thread=cm["message_thread_id"])
            await wait_for(lambda: len(graph_calls) > n, "pm sent")
            assert graph_calls[n][3]["recipient"] == {"comment_id": "f2"}, graph_calls[n]
            ok.append("buttons: fix (learns), own (pause), pm (private reply)")

            dead_topics.add(th)
            await post6(dm("t3", "yana savol"))
            await wait_for(lambda: len([t for t in topics if t[0] == "💬 @client1"]) == 2, "topic recreated")
            ok.append("topics: deleted topic is created again")
    finally:
        bot.terminate()
        out += bot.communicate(timeout=10)[0].decode()

    # seventh run: answers in the Instagram app, reminders for waiting customers
    sent.clear(); graph_calls.clear()
    bot = start_bot(os.path.join(tmp, "inbox7.db"), F, extra={
        "ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_BASE_URL": "http://127.0.0.1:%d/claude" % MOCK_PORT,
        "BITO_API_KEY": "shop:secret", "BITO_API": "http://127.0.0.1:%d/bito" % MOCK_PORT,
        "TG_ADMIN_IDS": "5, 2027",
        "AUTO_DELAY": "0.3", "TG_ALERT_CHAT_ID": "-100777", "REMIND_AFTER": "2", "REMIND_CHECK": "0.2"})
    try:
        async with ClientSession() as http:
            async def post7(ev):
                raw = json.dumps({"entry": [{"messaging": [ev]}]}).encode()
                async with http.post("http://127.0.0.1:%d/webhook" % BOT_PORT, data=raw,
                                     headers={"X-Hub-Signature-256": sign(raw)}) as r:
                    assert r.status == 200
            inc = lambda who, mid, t: {"sender": {"id": who}, "recipient": {"id": IGID}, "message": {"mid": mid, "text": t}}
            echo = lambda who, mid, t: {"sender": {"id": IGID}, "recipient": {"id": who},
                                        "message": {"mid": mid, "text": t, "is_echo": True}}
            alerts = lambda word: [m for m in sent if m["chat_id"] == "-100777" and word in m["text"]]
            dms = lambda: [c for c in graph_calls if c[1] == IGID + "/messages"]
            await wait_up(http)
            await asyncio.sleep(1.5)

            await post7(inc("7201", "w1", "iPhone bormi?"))
            await wait_for(lambda: len(dms()) == 1, "bot answers")
            await post7(echo("7201", "e1", dms()[0][3]["message"]["text"]))  # echo of the bot's own answer
            await asyncio.sleep(0.5)
            assert not any("В INSTAGRAM" in m["text"] for m in sent)
            ok.append("echo: the bot's own message is not taken for an operator")

            await post7(echo("7201", "e2", "Ha bor, keling"))
            await wait_for(lambda: any("В INSTAGRAM" in m["text"] for m in sent), "operator shown in topic")
            await post7(inc("7201", "w2", "qachon kelay?"))
            await asyncio.sleep(1)
            assert len(dms()) == 1; ok.append("echo: operator answered in Instagram -> bot keeps quiet")

            await wait_for(lambda: alerts("ЖДЁТ"), "reminder")
            await asyncio.sleep(1)
            assert len(alerts("ЖДЁТ")) == 1 and "qachon kelay" in alerts("ЖДЁТ")[0]["text"]
            ok.append("reminder: once, to the operators' group, with the question")

            await post7(inc("7201", "w3", "narxi?"))
            await asyncio.sleep(0.5)
            await post7(echo("7201", "e3", "5 mln"))
            await asyncio.sleep(2.8)
            assert len(alerts("ЖДЁТ")) == 1; ok.append("reminder: cancelled by the operator's answer")

            await post7(inc("7201", "w4", "rahmat"))
            await asyncio.sleep(2.8)
            assert len(alerts("ЖДЁТ")) == 1; ok.append("reminder: 'rahmat' does not ring")

            tg_msg("/bito", chat=F, kind="supergroup")
            await wait_for(lambda: any("Проверка Bito" in m["text"] for m in sent), "/bito")
            rep = [m["text"] for m in sent if "Проверка Bito" in m["text"]][-1]
            assert "Urganch, Shovot" in rep and "1043" in rep and "no permission" in rep
            assert "secret" not in rep and "999" not in rep
            ok.append("/bito: warehouses and counts, key and prices hidden")

            tg_msg("/test @somebody.else", chat=F, kind="supergroup")
            await wait_for(lambda: any("отвечаю только @somebody.else" in m["text"] for m in sent), "test mode on")
            n = len(dms())
            await post7(inc("9002", "w5", "salom, narxi?"))  # not the test account
            await asyncio.sleep(2.8)
            assert len(dms()) == n and len(alerts("ЖДЁТ")) == 1
            tg_msg("/test https://instagram.com/Client1/", chat=F, kind="supergroup")
            await wait_for(lambda: any("отвечаю только @client1" in m["text"] for m in sent), "test account set")
            await post7(inc("7201", "w6", "salom, narxi?"))  # the test account, pause lifted
            await wait_for(lambda: len(dms()) == n + 1, "test account answered")
            assert dms()[-1][3]["recipient"] == {"id": "7201"}
            tg_msg("/test off", chat=F, kind="supergroup")
            await wait_for(lambda: any("выключен" in m["text"] for m in sent[-2:]), "test mode off")
            await post7(inc("9002", "w7", "yana savol"))
            await wait_for(lambda: len(dms()) == n + 2, "everybody answered again")
            ok.append("test mode: only the test account is answered, /test off restores")

            # stock from Bito and prices from another group's topic
            P = "-100999"
            price_list = "#Apple\niPhone 13 128gb 6 420 000\niPhone 14 128gb 7 000 000"
            stock_of = lambda: str(claude_calls[-1]["body"]["system"])
            before = len(sent)
            tg_msg("/stock", chat=F, kind="supergroup", user=77)
            tg_msg("/learn сюрприз", chat=F, kind="supergroup", user=77)
            tg_msg("запомни сюрприз", chat=F, kind="supergroup", user=77)
            await asyncio.sleep(0.7)
            assert len(sent) == before, sent[before:]
            tg_msg("/kb", chat=F, kind="supergroup", user=2027)
            await wait_for(lambda: len(sent) == before + 1, "second admin")
            assert "сюрприз" not in sent[-1]["text"]
            ok.append("commands: only the admin ids, others are ignored")

            tg_msg("/price", chat=P, kind="supergroup", thread=7, user=666)  # a stranger
            tg_msg(price_list, chat=P, kind="supergroup", thread=7)
            await asyncio.sleep(0.5)
            assert not any("Прайс прочитан" in m["text"] for m in sent); ok.append("/price: strangers cannot set it")
            tg_msg("/price", chat=P, kind="supergroup", thread=7)
            await wait_for(lambda: any("Тема с прайсом подключена" in m["text"] for m in sent), "price topic")
            tg_msg("iPhone 13 128gb 1 000 000", chat=P, kind="supergroup", thread=8)  # another topic
            tg_msg(price_list, chat=P, kind="supergroup", thread=7)
            await wait_for(lambda: any("Прайс прочитан: 2" in m["text"] for m in sent), "price list read")
            tg_msg("iPhone 13 128gb 642 000", chat=P, kind="supergroup", thread=7)  # a typo
            await wait_for(lambda: any("не применил" in m["text"] for m in sent), "price jump")
            ok.append("prices: read from the chosen topic only, a typo is not applied")

            tg_msg("/stock iphone", chat=F, kind="supergroup")
            await wait_for(lambda: any("В наличии названий" in m["text"] for m in sent), "/stock")
            rep_ = [m["text"] for m in sent if "В наличии названий" in m["text"]][-1]
            assert "iPhone 13 128gb Black | Urganch | 6 520 000" in rep_, rep_
            assert "iPhone 13 128gb Blue | Shovot | 6 520 000" in rep_
            assert "Red" not in rep_ and "B/U iPhone" not in rep_ and "Б/у" in rep_ and "999" not in rep_
            ok.append("/stock: in stock only, price + 100 000, used devices counted apart")

            n = len(dms())
            await post7(inc("9002", "w8", "iphone 13 bormi"))  # an ordinary customer, catalog is off
            await wait_for(lambda: len(dms()) == n + 1, "answer without catalog")
            assert "6 520 000" not in stock_of() and "do not greet again" in str(claude_calls[-1]["body"]["messages"])
            tg_msg("/catalog on", chat=F, kind="supergroup")
            await wait_for(lambda: any("включены" in m["text"] for m in sent), "catalog on")
            await post7(inc("9100", "w9", "iphone 13 bormi"))
            await wait_for(lambda: len(dms()) == n + 2, "answer with catalog")
            assert "6 520 000" in stock_of() and "1 000 000" not in stock_of()
            assert "first reply to this customer today" in str(claude_calls[-1]["body"]["messages"])
            ok.append("catalog: hidden until /catalog on; greeting note once a day")

            n = len(dms())
            for i, word in enumerate(("salom", "салом", "salom aka")):
                await post7(inc("9200", "h%d" % i, word))
                await asyncio.sleep(1)
            assert len(dms()) == n + 2, len(dms()) - n
            assert any("здоровается" in m["text"] for m in alerts("НУЖЕН ОПЕРАТОР"))
            ok.append("third 'salom' of the day: no answer, the operator is called")
    finally:
        bot.terminate()
        out += bot.communicate(timeout=10)[0].decode()

    await runner.cleanup()
    errors = [l for l in out.splitlines() if "Traceback" in l or "ERROR" in l]
    print("\n".join("OK  " + x for x in ok))
    print("bot errors:", errors)
    assert not errors


asyncio.run(main())
