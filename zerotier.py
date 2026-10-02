"""/zerotier — ephemeral snapshot of the ZeroTier network via the Central API.

Shows the network ID, each member's name, managed IP and node ID (all in
inline code so they tap-to-copy on mobile), and the device count against the
plan limit. Needs ZEROTIER_API_TOKEN (my.zerotier.com → Account → API Access
Tokens) in .env.
"""
from __future__ import annotations

import ipaddress
import os
import time

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv

# ── Config ────────────────────────────────────────────────────────────────────
API_BASE     = "https://api.zerotier.com/api/v1"
DEFAULT_NET  = "233ccaac2703b0e2"  # xvpn; override with ZEROTIER_NETWORK_ID
ROLE_ID      = 1555430301612769300  # "zerotier" role in Xevio Custom — only members with it see the member list
DEFAULT_CAP  = 25                  # free plan cap (not exposed by the API); override with ZEROTIER_DEVICE_LIMIT
ONLINE_MS    = 5 * 60 * 1000  # "last seen" within this window counts as online
COLOR        = 0xFFB441       # ZeroTier orange
DESC_BUDGET  = 4096


async def _get(session: aiohttp.ClientSession, path: str) -> object:
    async with session.get(f"{API_BASE}{path}") as resp:
        if resp.status == 401 or resp.status == 403:
            raise RuntimeError("ZeroTier rejected the API token (401/403).")
        resp.raise_for_status()
        return await resp.json()


async def fetch_network() -> tuple[dict, list[dict]]:
    load_dotenv(override=True)  # pick up .env edits (e.g. a new token) without a restart
    token = os.getenv("ZEROTIER_API_TOKEN")
    if not token:
        raise RuntimeError("`ZEROTIER_API_TOKEN` isn't set in the bot's .env.")
    net_id = os.getenv("ZEROTIER_NETWORK_ID", DEFAULT_NET)
    headers = {"Authorization": f"token {token}"}
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        network = await _get(session, f"/network/{net_id}")
        members = await _get(session, f"/network/{net_id}/member")
    assert isinstance(network, dict) and isinstance(members, list)
    return network, [m for m in members if not m.get("hidden")]


def _ip_key(member: dict) -> tuple[int, int]:
    ips = (member.get("config") or {}).get("ipAssignments") or []
    try:
        return (0, int(ipaddress.ip_address(ips[0])))
    except (IndexError, ValueError):
        return (1, 0)


def _member_line(member: dict, now_ms: int) -> str:
    cfg = member.get("config") or {}
    name = (member.get("name") or "").strip() or "(unnamed)"
    ips = " ".join(f"`{ip}`" for ip in cfg.get("ipAssignments") or []) or "*no IP*"
    node = member.get("nodeId") or cfg.get("address") or "?"
    seen = member.get("lastSeen") or member.get("lastOnline") or 0
    if not cfg.get("authorized"):
        dot = "🔒"
    elif seen and now_ms - seen <= ONLINE_MS:
        dot = "🟢"
    else:
        dot = "⚫"
    return f"{dot} **{discord.utils.escape_markdown(name)}** — {ips} · `{node}`"


def build_embed(network: dict, members: list[dict]) -> discord.Embed:
    now_ms = int(time.time() * 1000)
    cap = int(os.getenv("ZEROTIER_DEVICE_LIMIT", DEFAULT_CAP))
    cfg = network.get("config") or {}
    authorized = sum(1 for m in members if (m.get("config") or {}).get("authorized"))
    online = sum(
        1 for m in members
        if (m.get("config") or {}).get("authorized")
        and now_ms - (m.get("lastSeen") or m.get("lastOnline") or 0) <= ONLINE_MS
    )

    header = f"**Network ID**\n```\n{network.get('id')}\n```\n**Members** ({len(members)})\n"
    lines = [_member_line(m, now_ms) for m in sorted(members, key=_ip_key)]
    body, shown = "", 0
    for line in lines:
        more = f"\n*…and {len(lines) - shown} more*"
        if len(header) + len(body) + len(line) + 1 + len(more) > DESC_BUDGET:
            body += more
            break
        body += line + "\n"
        shown += 1

    embed = discord.Embed(
        title=f"🌐 {cfg.get('name') or 'ZeroTier'}",
        description=header + body.rstrip(),
        color=COLOR,
        url=f"https://my.zerotier.com/network/{network.get('id')}",
    )
    embed.add_field(name="Devices", value=f"**{authorized} / {cap}**", inline=True)
    embed.add_field(name="Online", value=f"{online} 🟢", inline=True)
    embed.set_footer(text="🟢 seen <5 min · ⚫ offline · 🔒 not authorized — tap a value to copy")
    embed.timestamp = discord.utils.utcnow()
    return embed


def build_id_embed() -> discord.Embed:
    net_id = os.getenv("ZEROTIER_NETWORK_ID", DEFAULT_NET)
    return discord.Embed(
        title="🌐 Join the ZeroTier network",
        description=f"**Network ID**\n```\n{net_id}\n```\nJoin it in ZeroTier, then ask an admin to authorize you.",
        color=COLOR,
    )


@app_commands.command(name="zerotier", description="Get the ZeroTier network ID (members with the zerotier role also see the device list)")
@app_commands.guild_only()
async def zerotier_cmd(interaction: discord.Interaction) -> None:
    roles = getattr(interaction.user, "roles", [])
    if not any(r.id == ROLE_ID for r in roles):
        await interaction.response.send_message(embed=build_id_embed(), ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        network, members = await fetch_network()
    except Exception as exc:
        await interaction.followup.send(f"Couldn't reach ZeroTier Central: {exc}", ephemeral=True)
        return
    await interaction.followup.send(embed=build_embed(network, members), ephemeral=True)


def setup(bot: discord.Client) -> None:
    bot.tree.add_command(zerotier_cmd)  # type: ignore[attr-defined]
