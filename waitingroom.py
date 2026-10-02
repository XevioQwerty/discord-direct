"""Waiting-room knock — when someone joins the "^ Waiting Room ^" VC, shadow-ping
everyone in The Goon Squad VC via its text chat (the message deletes itself
after a few seconds, but the ping notification still lands).

Uses only voice-state data (default intents), so no members intent is needed.
"""
from __future__ import annotations

import time

import discord

# ── Config ────────────────────────────────────────────────────────────────────
WAITING_ROOM = 1273853602242494464  # ❗｜^ Waiting Room ^
GOON_SQUAD   = 1271154176285737093  # 🔒｜The Goon Squad (pings go in its text chat)
IGNORED      = {
    1337196590120697940,  # mr.assetto — self-bot (a user account, so the bot check can't catch it)
}  # real bot accounts (GOONFLIX, GooneyTunes, …) are skipped automatically
DELETE_AFTER = 5   # seconds before the ping message disappears
COOLDOWN     = 60  # seconds before the same person can trigger another ping

_last_ping: dict[int, float] = {}
_is_bot: dict[int, bool] = {}  # user id → bot flag (never changes, so cache forever)


async def _bot_account(guild: discord.Guild, uid: int) -> bool:
    """Members already in a VC when we connect aren't cached (no members intent), so fall back to REST."""
    if uid not in _is_bot:
        member = guild.get_member(uid)
        if member is None:
            try:
                member = await guild.fetch_member(uid)
            except discord.HTTPException:
                return False
        _is_bot[uid] = member.bot
    return _is_bot[uid]


async def _on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
    if member.bot or after.channel is None or after.channel.id != WAITING_ROOM:
        return
    if before.channel is not None and before.channel.id == WAITING_ROOM:
        return  # mute/deafen/stream toggles inside the waiting room
    now = time.monotonic()
    if now - _last_ping.get(member.id, 0.0) < COOLDOWN:
        return

    squad = member.guild.get_channel(GOON_SQUAD)
    if not isinstance(squad, discord.VoiceChannel):
        return
    targets = [
        uid for uid in squad.voice_states
        if uid not in IGNORED and uid != member.id and not await _bot_account(member.guild, uid)
    ]
    if not targets:
        return

    _last_ping[member.id] = now
    pings = " ".join(f"<@{uid}>" for uid in targets)
    try:
        await squad.send(
            f"{pings}\n🚪 {member.mention} is requesting to join — they're in <#{WAITING_ROOM}>.",
            # only the people in the call get notified; the joiner's mention is just a label
            allowed_mentions=discord.AllowedMentions(users=[discord.Object(uid) for uid in targets], roles=False, everyone=False),
            delete_after=DELETE_AFTER,
        )
    except discord.HTTPException as exc:
        print(f"[waitingroom] couldn't ping Goon Squad: {exc}")
        return
    print(f"[waitingroom] {member} joined the waiting room → pinged {len(targets)} in Goon Squad")


def setup(bot: discord.Client) -> None:
    bot.add_listener(_on_voice_state_update, "on_voice_state_update")  # type: ignore[attr-defined]
