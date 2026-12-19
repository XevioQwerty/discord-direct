"""WifeLine invite — a tiny authenticated HTTP endpoint that makes the bot DM one
fixed person a "Hunter wants to talk ♥" message with an **Open WifeLine** link.

    POST /wifeline/invite
    Authorization: Bearer <WifeLine-only invite key>
    Content-Type: application/json
    body: {}   (empty body also accepted; anything else is rejected)

The client chooses nothing: recipient, text and link are fixed server-side, so a
leaked key can only ever send this one message, at most once per COOLDOWN.

Config (.env, never committed):
    WIFELINE_RECIPIENT_ID        Discord user ID, decimal string
    WIFELINE_INVITE_KEY_SHA256   hex SHA-256 of the invite key (the key itself is not stored here)
    WIFELINE_PORT                optional, default 8795 (bound to 127.0.0.1; exposed via the Cloudflare tunnel)
If the recipient or key hash is missing the server still starts but answers 503.

Responses are JSON {"ok": bool, "status": str, ...}:
    200 sent            Discord accepted the message
    400 bad_request     body was not empty / {}
    401 unauthorized    missing or wrong key
    403 dm_blocked      Discord refused: she has DMs from this server off / blocked the bot
    409 busy            another invite is in flight
    429 cooldown        within COOLDOWN of the last attempt; retry_after (s)
    429 rate_limited    Discord rate-limited us; nothing sent; retry_after (s)
    502 rejected        Discord refused for another definite reason; nothing sent
    503 unavailable     not configured, or bot not connected yet
    504 uncertain       timeout / 5xx after the request left: it MAY have been delivered. Not retried.

The message POST is done with a single raw request instead of discord.py's
`send()`, because discord.py silently retries 5xx responses, which could
produce duplicate DMs. Opening the DM channel goes through discord.py (that
call is idempotent, so its retries are harmless).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time

import aiohttp
import discord
from aiohttp import web

# ── Fixed message ─────────────────────────────────────────────────────────────
TALK_URL   = "https://wifeline.xevio.org/?ping=1"  # public talk link — never a pairing/gift URL
DM_TEXT    = "Hunter wants to talk ♥"
LINK_LABEL = "Open WifeLine"
COOLDOWN   = 30.0   # seconds between attempts that reached Discord
MAX_BODY   = 1024
API        = "https://discord.com/api/v10"

_FLAG_SUPPRESS_EMBEDS = 1 << 2


class _State:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.last_attempt = float("-inf")
        self.runner: web.AppRunner | None = None


_state = _State()


def _config() -> tuple[str | None, bytes | None]:
    rid = (os.getenv("WIFELINE_RECIPIENT_ID") or "").strip()
    khash = (os.getenv("WIFELINE_INVITE_KEY_SHA256") or "").strip().lower()
    rid_ok = rid if rid.isdigit() else None
    try:
        kh = bytes.fromhex(khash) if len(khash) == 64 else None
    except ValueError:
        kh = None
    return rid_ok, kh


def _reply(http: int, status: str, ok: bool = False, **extra) -> web.Response:
    headers = {"Cache-Control": "no-store"}
    if "retry_after" in extra:
        headers["Retry-After"] = str(max(1, int(extra["retry_after"] + 0.999)))
    return web.json_response({"ok": ok, "status": status, **extra}, status=http, headers=headers)


def _authorized(request: web.Request, key_hash: bytes) -> bool:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    given = hashlib.sha256(auth[7:].strip().encode()).digest()
    return hmac.compare_digest(given, key_hash)


def _message_payload() -> dict:
    return {
        "content": DM_TEXT,
        "allowed_mentions": {"parse": []},
        "flags": _FLAG_SUPPRESS_EMBEDS,
        "components": [{
            "type": 1,
            "components": [{"type": 2, "style": 5, "label": LINK_LABEL, "url": TALK_URL}],
        }],
    }


async def _post_message_once(bot: discord.Client, channel_id: int) -> web.Response:
    """Single attempt, no retries. Classifies the outcome for the client."""
    url = f"{API}/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {bot.http.token}",
        "User-Agent": "DiscordBot (discogoon-wifeline, 1.0)",
    }
    timeout = aiohttp.ClientTimeout(total=15, connect=5)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=_message_payload(), headers=headers) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except (json.JSONDecodeError, aiohttp.ContentTypeError, ValueError):
                    data = {}
    except aiohttp.ClientConnectorError:
        # never connected → request did not reach Discord
        return _reply(502, "rejected", reason="discord_unreachable")
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
        return _reply(504, "uncertain")

    code = data.get("code") if isinstance(data, dict) else None
    if 200 <= status < 300:
        return _reply(200, "sent", ok=True)
    if status == 429:
        ra = float(data.get("retry_after", 5)) if isinstance(data, dict) else 5.0
        return _reply(429, "rate_limited", retry_after=ra)
    if status == 403 and code == 50007:
        return _reply(403, "dm_blocked")
    if status >= 500:
        return _reply(504, "uncertain")
    print(f"[wifeline] Discord refused invite: HTTP {status} code {code}")
    return _reply(502, "rejected", reason=f"discord_{status}")


def _make_app(bot: discord.Client) -> web.Application:
    async def invite(request: web.Request) -> web.Response:
        recipient, key_hash = _config()
        if recipient is None or key_hash is None:
            return _reply(503, "unavailable", reason="not_configured")
        if not _authorized(request, key_hash):
            return _reply(401, "unauthorized")

        if request.content_length is not None and request.content_length > MAX_BODY:
            return _reply(400, "bad_request")
        raw = await request.content.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            return _reply(400, "bad_request")
        if raw.strip():
            try:
                body = json.loads(raw)
            except ValueError:
                return _reply(400, "bad_request")
            if body != {}:
                # no recipient / text / link overrides — or anything else
                return _reply(400, "bad_request")

        if not bot.is_ready():
            return _reply(503, "unavailable", reason="bot_not_ready")
        if _state.lock.locked():
            return _reply(409, "busy")

        async with _state.lock:
            wait = _state.last_attempt + COOLDOWN - time.monotonic()
            if wait > 0:
                return _reply(429, "cooldown", retry_after=round(wait, 1))

            try:
                user = bot.get_user(int(recipient)) or await bot.fetch_user(int(recipient))
                dm = user.dm_channel or await user.create_dm()
            except discord.Forbidden:
                return _reply(403, "dm_blocked")
            except discord.HTTPException as e:
                print(f"[wifeline] could not open DM channel: HTTP {e.status}")
                return _reply(502, "rejected", reason="dm_channel")

            _state.last_attempt = time.monotonic()
            resp = await _post_message_once(bot, dm.id)
            print(f"[wifeline] invite → {resp.status}")
            return resp

    async def method_not_allowed(_: web.Request) -> web.Response:
        return _reply(405, "method_not_allowed")

    app = web.Application(client_max_size=MAX_BODY)
    app.router.add_post("/wifeline/invite", invite)
    app.router.add_route("*", "/wifeline/invite", method_not_allowed)
    return app


async def start(bot: discord.Client) -> None:
    """Call from setup_hook. Binds to localhost only; the tunnel provides HTTPS."""
    if _state.runner is not None:
        return
    port = int(os.getenv("WIFELINE_PORT", "8795"))
    runner = web.AppRunner(_make_app(bot), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
    except OSError as e:
        print(f"[wifeline] could not bind 127.0.0.1:{port}: {e}")
        await runner.cleanup()
        return
    _state.runner = runner
    recipient, key_hash = _config()
    configured = "configured" if recipient and key_hash else "NOT configured (503)"
    print(f"[wifeline] listening on 127.0.0.1:{port} — {configured}")
