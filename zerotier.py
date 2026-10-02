"""/zerotier — ephemeral snapshot of the ZeroTier network via the Central API,
plus /zerotier-admin authorize|rename|deauthorize|remove for server admins.

Shows the network ID, each member's name, managed IP and node ID (all in
inline code so they tap-to-copy on mobile), and the device count against the
plan limit. Needs ZEROTIER_API_TOKEN (my.zerotier.com → Account → API Access
Tokens) in .env.
"""
from __future__ import annotations

import ipaddress
import os
import re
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
NODE_RE      = re.compile(r"^[0-9a-f]{10}$")
CACHE_TTL    = 20  # seconds autocomplete reuses the last member fetch

_member_cache: list = [0.0, []]  # [fetched_at (monotonic), members]


def _net_id() -> str:
    return os.getenv("ZEROTIER_NETWORK_ID", DEFAULT_NET)


def _session() -> aiohttp.ClientSession:
    load_dotenv(override=True)  # pick up .env edits (e.g. a new token) without a restart
    token = os.getenv("ZEROTIER_API_TOKEN")
    if not token:
        raise RuntimeError("`ZEROTIER_API_TOKEN` isn't set in the bot's .env.")
    return aiohttp.ClientSession(
        headers={"Authorization": f"token {token}"},
        timeout=aiohttp.ClientTimeout(total=15),
    )


async def _call(session: aiohttp.ClientSession, method: str, path: str, body: dict | None = None) -> object:
    async with session.request(method, f"{API_BASE}{path}", json=body) as resp:
        if resp.status == 401 or resp.status == 403:
            raise RuntimeError("ZeroTier rejected the API token (401/403).")
        if resp.status == 404:
            raise RuntimeError("ZeroTier says that network/member doesn't exist (404).")
        resp.raise_for_status()
        return await resp.json(content_type=None) if resp.content_length != 0 else None


async def fetch_network() -> tuple[dict, list[dict]]:
    net_id = _net_id()
    async with _session() as session:
        network = await _call(session, "GET", f"/network/{net_id}")
        members = await _call(session, "GET", f"/network/{net_id}/member")
    assert isinstance(network, dict) and isinstance(members, list)
    members = [m for m in members if not m.get("hidden")]
    _member_cache[:] = [time.monotonic(), members]
    return network, members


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
    net_id = _net_id()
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


# ── Admin: authorize / deauthorize / remove ───────────────────────────────────

class AdminGroup(app_commands.Group):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # default_permissions hides the commands, but server overrides can re-expose them — enforce here too
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms and perms.administrator:
            return True
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message("🔒 Only server admins can manage ZeroTier devices.", ephemeral=True)
        return False


admin_group = AdminGroup(
    name="zerotier-admin",
    description="Authorize, rename, deauthorize or remove ZeroTier devices",
    default_permissions=discord.Permissions(administrator=True),
    guild_only=True,
)


async def _cached_members() -> list[dict]:
    fetched_at, members = _member_cache
    if time.monotonic() - fetched_at > CACHE_TTL:
        _, members = await fetch_network()
    return members


def _choice(member: dict) -> app_commands.Choice[str]:
    cfg = member.get("config") or {}
    node = member.get("nodeId") or ""
    name = (member.get("name") or "").strip() or "(unnamed)"
    ip = (cfg.get("ipAssignments") or ["no IP"])[0]
    state = "" if cfg.get("authorized") else " · ⏳ not authorized"
    return app_commands.Choice(name=f"{node} — {name} ({ip}){state}"[:100], value=node)


def _member_autocomplete(prefer_authorized: bool | None):
    """Suggest every device as "id — name (ip)"; *prefer_authorized* sorts that group first."""
    async def autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        try:
            members = await _cached_members()
        except Exception:
            return []
        q = current.strip().lower()
        hits = [m for m in members if q in (m.get("nodeId") or "") or q in (m.get("name") or "").lower()]
        hits.sort(key=lambda m: (
            prefer_authorized is not None and bool((m.get("config") or {}).get("authorized")) != prefer_authorized,
            (m.get("name") or "~").lower(),
        ))
        return [_choice(m) for m in hits[:25]]
    return autocomplete


def _clean_id(raw: str) -> str | None:
    node = raw.strip().lower()
    return node if NODE_RE.match(node) else None


async def _respond(interaction: discord.Interaction, text: str) -> None:
    await interaction.followup.send(text, ephemeral=True)


@admin_group.command(name="authorize", description="Let a device onto the network (and name it)")
@app_commands.describe(
    member_id="Pick a device (waiting ones listed first) or paste any 10-character ID to pre-authorize",
    name="Name to show for this device, e.g. \"Bobby PC\"",
)
@app_commands.autocomplete(member_id=_member_autocomplete(prefer_authorized=False))
async def admin_authorize(interaction: discord.Interaction, member_id: str, name: str | None = None) -> None:
    node = _clean_id(member_id)
    if not node:
        await interaction.response.send_message(f"`{member_id}` isn't a ZeroTier address (10 hex characters).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    body: dict = {"config": {"authorized": True}}
    if name:
        body["name"] = name.strip()[:100]
    try:
        async with _session() as session:
            member = await _call(session, "POST", f"/network/{_net_id()}/member/{node}", body)
    except Exception as exc:
        await _respond(interaction, f"Couldn't authorize `{node}`: {exc}")
        return
    _member_cache[0] = 0.0
    shown = (isinstance(member, dict) and member.get("name")) or name or "(unnamed)"
    await _respond(interaction, f"✅ Authorized **{discord.utils.escape_markdown(shown)}** (`{node}`). It gets an IP within a few seconds.")


@admin_group.command(name="rename", description="Change the name shown for a device")
@app_commands.describe(member_id="Device to rename", name="New name, e.g. \"Bobby PC\"")
@app_commands.autocomplete(member_id=_member_autocomplete(prefer_authorized=None))
async def admin_rename(interaction: discord.Interaction, member_id: str, name: str) -> None:
    node = _clean_id(member_id)
    if not node:
        await interaction.response.send_message(f"`{member_id}` isn't a ZeroTier address (10 hex characters).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    new = name.strip()[:100]
    try:
        members = await _cached_members()
        old = next((m.get("name") for m in members if m.get("nodeId") == node), None) or "(unnamed)"
        async with _session() as session:
            await _call(session, "POST", f"/network/{_net_id()}/member/{node}", {"name": new})
    except Exception as exc:
        await _respond(interaction, f"Couldn't rename `{node}`: {exc}")
        return
    _member_cache[0] = 0.0
    esc = discord.utils.escape_markdown
    await _respond(interaction, f"✏️ Renamed `{node}`: **{esc(old)}** → **{esc(new)}**")


@admin_group.command(name="deauthorize", description="Kick a device off the network but keep it listed (re-authorize later)")
@app_commands.describe(member_id="Device to deauthorize")
@app_commands.autocomplete(member_id=_member_autocomplete(prefer_authorized=True))
async def admin_deauthorize(interaction: discord.Interaction, member_id: str) -> None:
    node = _clean_id(member_id)
    if not node:
        await interaction.response.send_message(f"`{member_id}` isn't a ZeroTier address (10 hex characters).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        async with _session() as session:
            member = await _call(session, "POST", f"/network/{_net_id()}/member/{node}", {"config": {"authorized": False}})
    except Exception as exc:
        await _respond(interaction, f"Couldn't deauthorize `{node}`: {exc}")
        return
    _member_cache[0] = 0.0
    shown = (isinstance(member, dict) and member.get("name")) or "(unnamed)"
    await _respond(interaction, f"⛔ Deauthorized **{discord.utils.escape_markdown(shown)}** (`{node}`). It's still listed — `/zerotier-admin authorize` brings it back.")


@admin_group.command(name="remove", description="Delete a device from the network entirely (frees a device slot)")
@app_commands.describe(member_id="Device to remove")
@app_commands.autocomplete(member_id=_member_autocomplete(prefer_authorized=None))
async def admin_remove(interaction: discord.Interaction, member_id: str) -> None:
    node = _clean_id(member_id)
    if not node:
        await interaction.response.send_message(f"`{member_id}` isn't a ZeroTier address (10 hex characters).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        members = await _cached_members()
        shown = next((m.get("name") for m in members if m.get("nodeId") == node), None) or "(unnamed)"
        async with _session() as session:
            await _call(session, "DELETE", f"/network/{_net_id()}/member/{node}")
    except Exception as exc:
        await _respond(interaction, f"Couldn't remove `{node}`: {exc}")
        return
    _member_cache[0] = 0.0
    await _respond(
        interaction,
        f"🗑️ Removed **{discord.utils.escape_markdown(shown)}** (`{node}`). "
        "If it tries to join again it'll show up as pending.",
    )


def setup(bot: discord.Client) -> None:
    bot.tree.add_command(zerotier_cmd)  # type: ignore[attr-defined]
    bot.tree.add_command(admin_group)  # type: ignore[attr-defined]
