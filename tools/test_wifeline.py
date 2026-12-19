"""Offline test for wifeline.py against a mock Discord API. Sends nothing real.

    python3 tools/test_wifeline.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp
from aiohttp import web

import wifeline

KEY = "test-key-not-real"
RID = "1234567890123456789"  # fake; > 2**53 so it must stay a string end to end
os.environ["WIFELINE_RECIPIENT_ID"] = RID
os.environ["WIFELINE_INVITE_KEY_SHA256"] = hashlib.sha256(KEY.encode()).hexdigest()


class FakeUser:
    def __init__(self) -> None:
        self.dm_channel = type("DM", (), {"id": 4242})()


class FakeBot:
    http = type("H", (), {"token": "fake-bot-token"})()
    ready = True
    def is_ready(self) -> bool: return self.ready
    def get_user(self, uid: int):
        assert str(uid) == RID, uid
        return FakeUser()


# ── mock Discord ──────────────────────────────────────────────────────────────
mode = {"v": "ok", "delay": 0.0}
posts: list[dict] = []


async def discord_messages(request: web.Request) -> web.Response:
    assert request.headers["Authorization"] == "Bot fake-bot-token"
    posts.append(await request.json())
    await asyncio.sleep(mode["delay"])
    m = mode["v"]
    if m == "ok":
        return web.json_response({"id": "1"})
    if m == "blocked":
        return web.json_response({"code": 50007, "message": "Cannot send messages to this user"}, status=403)
    if m == "ratelimit":
        return web.json_response({"retry_after": 2.5, "global": False}, status=429)
    if m == "5xx":
        return web.Response(status=502)
    if m == "hang":
        await asyncio.sleep(60)
    return web.Response(status=500)


async def main() -> None:
    mock = web.Application()
    mock.router.add_post("/api/v10/channels/{cid}/messages", discord_messages)
    mr = web.AppRunner(mock); await mr.setup()
    await web.TCPSite(mr, "127.0.0.1", 18796).start()
    wifeline.API = "http://127.0.0.1:18796/api/v10"

    bot = FakeBot()
    os.environ["WIFELINE_PORT"] = "18795"
    await wifeline.start(bot)
    url = "http://127.0.0.1:18795/wifeline/invite"
    good = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}

    fails = 0
    async with aiohttp.ClientSession() as s:
        async def call(headers=None, data="{}", method="POST"):
            async with s.request(method, url, headers=headers or {}, data=data) as r:
                return r.status, await r.json()

        def check(name, got, want_http, want_status, want_posts):
            nonlocal fails
            ok = got[0] == want_http and got[1]["status"] == want_status and len(posts) == want_posts
            fails += not ok
            print(("PASS " if ok else "FAIL ") + f"{name}: {got} posts={len(posts)}")

        def reset():
            wifeline._state.last_attempt = float("-inf")

        check("no auth", await call(), 401, "unauthorized", 0)
        check("wrong key", await call({"Authorization": "Bearer nope"}), 401, "unauthorized", 0)
        check("recipient override", await call(good, json.dumps({"recipient": "1"})), 400, "bad_request", 0)
        check("text override", await call(good, json.dumps({"content": "hi"})), 400, "bad_request", 0)
        check("non-json", await call(good, "garbage"), 400, "bad_request", 0)
        check("GET", await call(good, None, "GET"), 405, "method_not_allowed", 0)
        bot.ready = False
        check("bot not ready", await call(good), 503, "unavailable", 0)
        bot.ready = True

        check("send {}", await call(good), 200, "sent", 1)
        p = posts[-1]
        assert p["content"] == "Hunter wants to talk ♥", p
        assert p["allowed_mentions"] == {"parse": []} and p["flags"] & 4
        btn = p["components"][0]["components"][0]
        assert btn == {"type": 2, "style": 5, "label": "Open WifeLine", "url": "https://wifeline.xevio.org/?ping=1"}, btn
        print("PASS payload: fixed text, link button, no mentions, previews suppressed")

        st = await call(good)
        check("cooldown", st, 429, "cooldown", 1)
        assert 0 < st[1]["retry_after"] <= 30

        reset()
        check("empty body", await call(good, ""), 200, "sent", 2)

        reset(); mode["delay"] = 0.5
        r1, r2 = await asyncio.gather(call(good), call(good))
        mode["delay"] = 0.0
        statuses = sorted([r1[1]["status"], r2[1]["status"]])
        ok = statuses == ["busy", "sent"] and len(posts) == 3
        fails += not ok
        print(("PASS " if ok else "FAIL ") + f"double click: {statuses} posts={len(posts)}")

        reset(); mode["v"] = "blocked"
        check("DMs blocked", await call(good), 403, "dm_blocked", 4)
        reset(); mode["v"] = "ratelimit"
        check("Discord 429", await call(good), 429, "rate_limited", 5)
        reset(); mode["v"] = "5xx"
        check("Discord 502 (no retry)", await call(good), 504, "uncertain", 6)

        reset(); os.environ["WIFELINE_RECIPIENT_ID"] = ""
        check("unconfigured", await call(good), 503, "unavailable", 6)

    await wifeline._state.runner.cleanup()
    await mr.cleanup()
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)


asyncio.run(main())
