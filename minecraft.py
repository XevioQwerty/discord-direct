"""/minecraft — ephemeral status panel for the Hardcore 26.3 server, plus
/minecraft-admin whitelist-add|whitelist-remove|whitelist for server admins.

The panel shows the address (inline code + a Copy IP button for mobile),
systemd status/uptime, players and TPS (via RCON `list` / `tick query`) and the
last few console lines. An admin's panel also gets Start / Restart / Stop
buttons (restart/stop confirm in place), which run
`sudo -n systemctl <action> hardcore26`.

RCON listens on the VPS only (25575 is firewalled); its password is read from
the server's server.properties on every call, so nothing lives in .env.
Buttons use `mc:*` custom_ids routed through on_interaction, so panels keep
working across bot restarts.
"""
from __future__ import annotations

import asyncio
import re
import struct
import time
from pathlib import Path

import discord
from discord import app_commands, ui

# ── Config ────────────────────────────────────────────────────────────────────
SERVER_DIR     = Path("/home/ubuntu/hardcore26")
HCBACKUP       = Path("/home/ubuntu/hardcore26-tools/hcbackup.py")
SERVICE        = "hardcore26"
SERVER_ADDRESS = "mc.xevio.org"
SERVER_NAME    = "Hardcore 26.3"
COLOR_ONLINE   = 0x98FB98
COLOR_PENDING  = 0xFFCE1B
COLOR_OFFLINE  = 0xED4245
CONSOLE_LINES  = 8
CONSOLE_BUDGET = 1000  # embed field limit is 1024 incl. the code fence

# Log lines that are pure noise in a Discord panel.
CONSOLE_NOISE = re.compile(
    r"DH-|Distant Horizons|DhServer|\[Chunky\] Task running|standing on air|ShulkerBoxTooltip|"
    r"RCON|Thread\[|plugin from Jade|Registry insert|Saving chunks for level"
)
LOG_LINE    = re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[[^\]]+\]: (?:System chat: )?(.*)")
IP_ADDR     = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
FORMAT_CODE = re.compile(r"§.")
USERNAME    = re.compile(r"^[A-Za-z0-9_]{3,16}$")
RCON_ERRORS = (OSError, ConnectionError, asyncio.TimeoutError, asyncio.IncompleteReadError)


# ── RCON ──────────────────────────────────────────────────────────────────────

def _server_props() -> dict[str, str]:
    props: dict[str, str] = {}
    try:
        for line in (SERVER_DIR / "server.properties").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                props[key.strip()] = value.strip()
    except OSError:
        pass
    return props


async def rcon(command: str, timeout: float = 4.0) -> str:
    """Run one console command over RCON and return its output (formatting stripped)."""
    props = _server_props()
    if props.get("enable-rcon") != "true" or not props.get("rcon.password"):
        raise ConnectionError("RCON is not enabled")
    port = int(props.get("rcon.port", "25575"))

    async def talk() -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            async def send(req_id: int, kind: int, body: str) -> None:
                payload = struct.pack("<ii", req_id, kind) + body.encode() + b"\x00\x00"
                writer.write(struct.pack("<i", len(payload)) + payload)
                await writer.drain()

            async def recv() -> tuple[int, str]:
                (length,) = struct.unpack("<i", await reader.readexactly(4))
                data = await reader.readexactly(length)
                req_id, _kind = struct.unpack("<ii", data[:8])
                return req_id, data[8:-2].decode(errors="replace")

            await send(1, 3, props["rcon.password"])
            if (await recv())[0] == -1:
                raise ConnectionError("RCON authentication failed")
            await send(2, 2, command)
            return FORMAT_CODE.sub("", (await recv())[1])
        finally:
            writer.close()

    return await asyncio.wait_for(talk(), timeout)


async def whitelisted() -> list[str]:
    m = re.search(r"There are (\d+) whitelisted player(?:\(s\)|s)?:(.*)", await rcon("whitelist list"))
    return sorted((n.strip() for n in m.group(2).split(",") if n.strip()), key=str.lower) if m else []


# ── Status ────────────────────────────────────────────────────────────────────

async def _run(*args: str, timeout: float = 200.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode or 0, out.decode(errors="replace").strip()


async def service_state() -> tuple[str, float | None]:
    """(systemd ActiveState, unix time it entered that state)."""
    _, out = await _run(
        "systemctl", "show", SERVICE, "-p", "ActiveState", "-p", "ActiveEnterTimestamp",
        "--timestamp=unix", timeout=10,
    )
    info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    since = info.get("ActiveEnterTimestamp", "").lstrip("@")
    return info.get("ActiveState", "unknown"), float(since) if since.isdigit() else None


def console_tail(count: int = CONSOLE_LINES) -> list[str]:
    try:
        with open(SERVER_DIR / "logs" / "latest.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            raw = f.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    lines = []
    for line in raw:
        m = LOG_LINE.match(line)
        if m and not CONSOLE_NOISE.search(line):
            lines.append(f"[{m.group(1)}] {IP_ADDR.sub('x.x.x.x', m.group(2))}")
    return lines[-count:]


def _uptime(seconds: float) -> str:
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {rem // 60}m" if hours else f"{rem // 60}m"


async def build_panel() -> discord.Embed:
    state, since = await service_state()
    players = max_players = None
    names: list[str] = []
    mspt = None
    if state == "active":
        try:
            if m := re.search(r"There are (\d+) of a max of (\d+) players online:(.*)", await rcon("list")):
                players, max_players = int(m.group(1)), int(m.group(2))
                names = [n.strip() for n in m.group(3).split(",") if n.strip()]
            if m := re.search(r"Average time per tick: ([\d.]+)ms", await rcon("tick query")):
                mspt = float(m.group(1))
        except RCON_ERRORS:
            pass  # still booting — shown as "Starting…"

    online = players is not None
    if online:
        color, status = COLOR_ONLINE, "🟢 Online" + (f" · up {_uptime(time.time() - since)}" if since else "")
    elif state in ("active", "activating", "reloading"):
        color, status = COLOR_PENDING, "🟡 Starting…"
    elif state == "deactivating":
        color, status = COLOR_PENDING, "🟡 Stopping…"
    else:
        color, status = COLOR_OFFLINE, "🔴 Offline"

    embed = discord.Embed(title=f"⛏️ {SERVER_NAME}", color=color)
    embed.add_field(name="Server IP", value=f"`{SERVER_ADDRESS}`", inline=True)
    embed.add_field(name="Status", value=status, inline=True)
    if online:
        tps = min(20.0, 1000.0 / mspt) if mspt else 20.0
        embed.add_field(
            name="TPS", value=f"{tps:.1f}" + (f" · {mspt:.1f} ms/tick" if mspt is not None else ""), inline=True
        )
        embed.add_field(
            name=f"Players ({players}/{max_players})",
            value=", ".join(discord.utils.escape_markdown(n) for n in names) or "Nobody online",
            inline=False,
        )
    if lines := console_tail():
        body = "\n".join(lines).replace("```", "'''")
        while len(body) > CONSOLE_BUDGET and "\n" in body:
            body = body.split("\n", 1)[1]
        embed.add_field(name="Console", value=f"```\n{body[-CONSOLE_BUDGET:]}\n```", inline=False)
    embed.set_footer(text="Fabric 26.3 · Hardcore")
    embed.timestamp = discord.utils.utcnow()
    return embed


def build_panel_view(admin: bool) -> ui.View:
    """Panels are ephemeral, so admin buttons are only ever seen by the admin who opened
    them; every admin action re-checks permissions anyway."""
    view = ui.View(timeout=None)
    view.add_item(ui.Button(custom_id="mc:refresh", label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary))
    view.add_item(ui.Button(custom_id="mc:ip", label="Copy IP", emoji="📋", style=discord.ButtonStyle.secondary))
    view.add_item(ui.Button(custom_id="mc:backup", label="Backup", emoji="💾", style=discord.ButtonStyle.secondary))
    if admin:
        view.add_item(ui.Button(custom_id="mc:start", label="Start", emoji="▶️", style=discord.ButtonStyle.success, row=1))
        view.add_item(ui.Button(custom_id="mc:restart", label="Restart", emoji="🔁", style=discord.ButtonStyle.primary, row=1))
        view.add_item(ui.Button(custom_id="mc:stop", label="Stop", emoji="⏹", style=discord.ButtonStyle.danger, row=1))
    return view


def build_confirm_view(action: str) -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(ui.Button(custom_id=f"mc:yes-{action}", label=f"Yes, {action}", style=discord.ButtonStyle.danger))
    view.add_item(ui.Button(custom_id="mc:cancel", label="Cancel", style=discord.ButtonStyle.secondary))
    return view


def _is_admin(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


# ── /minecraft ────────────────────────────────────────────────────────────────

@app_commands.command(name="minecraft", description=f"{SERVER_NAME} server status, IP and players")
@app_commands.guild_only()
async def minecraft_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    await interaction.followup.send(
        embed=await build_panel(), view=build_panel_view(admin=_is_admin(interaction)), ephemeral=True
    )


async def _control(interaction: discord.Interaction, action: str) -> None:
    """Run start/restart/stop and keep the (ephemeral) admin panel this came from up to date.
    Everything is edited through the interaction token, which works on ephemeral messages."""
    await interaction.response.edit_message(content=f"⏳ Running `{action}`…", embed=await build_panel(), view=None)
    print(f"[minecraft] {interaction.user} -> systemctl {action} {SERVICE}")
    try:
        code, out = await _run("sudo", "-n", "systemctl", action, SERVICE)
    except asyncio.TimeoutError:
        code, out = 1, "timed out"
    if code != 0:
        note = f"❌ `systemctl {action}` failed: {out[:300] or code}"
    else:
        note = f"✅ `{action}` done." + (" Booting — this updates when it's up." if action != "stop" else "")

    try:
        embed = await build_panel()
        await interaction.edit_original_response(content=note, embed=embed, view=build_panel_view(admin=True))
        if code == 0 and action != "stop":
            for _ in range(18):  # boot takes ~30s; keep the panel fresh until RCON answers
                if embed.color and embed.color.value == COLOR_ONLINE:
                    break
                await asyncio.sleep(5)
                embed = await build_panel()
                await interaction.edit_original_response(embed=embed)
    except discord.HTTPException:
        pass


async def _backup(interaction: discord.Interaction) -> None:
    """Same script, slots and cooldown as the in-game /trigger backup."""
    who = re.sub(r"[^A-Za-z0-9_]", "", interaction.user.name)[:16] or "discord"
    await interaction.response.send_message("⏳ Saving a backup…", ephemeral=True)
    print(f"[minecraft] {interaction.user} -> backup")
    try:
        code, out = await _run("python3", str(HCBACKUP), "player", f"{who}-discord", timeout=600)
    except asyncio.TimeoutError:
        code, out = 1, "timed out"
    if code == 0:
        msg = f"✅ Backup saved. {out.split('(')[-1].rstrip(')')}" if "(" in out else "✅ Backup saved."
    elif code == 3:
        msg = f"⏳ Backups are on cooldown — try again in {out.split(': ')[-1]}."
    elif code == 75:
        msg = "⏳ Another backup is running — try again in a minute."
    else:
        msg = f"❌ Backup failed: {out[-300:]}"
    await interaction.edit_original_response(content=msg)


async def _on_interaction(interaction: discord.Interaction) -> None:
    if interaction.type is not discord.InteractionType.component:
        return
    cid = str((interaction.data or {}).get("custom_id", ""))
    if not cid.startswith("mc:"):
        return
    action = cid[3:]

    if action == "refresh":
        await interaction.response.defer()
        await interaction.edit_original_response(embed=await build_panel())
    elif action == "ip":
        # Plain message so mobile users can long-press → Copy Text.
        await interaction.response.send_message(SERVER_ADDRESS, ephemeral=True)
    elif action == "backup":
        await _backup(interaction)
    elif action in ("start", "restart", "stop", "yes-restart", "yes-stop", "cancel"):
        if not _is_admin(interaction):
            await interaction.response.send_message("🔒 Only server admins can do that.", ephemeral=True)
        elif action in ("restart", "stop"):
            await interaction.response.edit_message(
                content=f"**{action.capitalize()}** the {SERVER_NAME} server? Players get kicked (the world is saved first).",
                view=build_confirm_view(action),
            )
        elif action == "cancel":
            await interaction.response.edit_message(content=None, embed=await build_panel(), view=build_panel_view(admin=True))
        else:
            await _control(interaction, action.removeprefix("yes-"))


# ── /minecraft-admin ──────────────────────────────────────────────────────────

class AdminGroup(app_commands.Group):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # default_permissions hides the commands, but server overrides can re-expose them — enforce here too
        if _is_admin(interaction):
            return True
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message("🔒 Only server admins can manage the Minecraft server.", ephemeral=True)
        return False


admin_group = AdminGroup(
    name="minecraft-admin",
    description=f"Manage the {SERVER_NAME} whitelist",
    default_permissions=discord.Permissions(administrator=True),
    guild_only=True,
)


async def _whitelist_change(interaction: discord.Interaction, verb: str, username: str) -> None:
    if not USERNAME.match(username):
        await interaction.response.send_message("❌ That's not a valid Minecraft username (3–16 letters, numbers or _).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        out = await rcon(f"whitelist {verb} {username}", timeout=10)
    except RCON_ERRORS:
        await interaction.followup.send("❌ The server isn't running.", ephemeral=True)
        return
    print(f"[minecraft] {interaction.user} -> whitelist {verb} {username}")
    ok = out.startswith(("Added", "Removed"))
    await interaction.followup.send(f"{'✅' if ok else '⚠️'} {out or 'No response.'}", ephemeral=True)


async def _whitelisted_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    try:
        names = await whitelisted()
    except RCON_ERRORS:
        return []
    return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]


@admin_group.command(name="whitelist-add", description="Add a player to the whitelist")
@app_commands.describe(username="Minecraft username")
async def admin_whitelist_add(interaction: discord.Interaction, username: str) -> None:
    await _whitelist_change(interaction, "add", username)


@admin_group.command(name="whitelist-remove", description="Remove a player from the whitelist")
@app_commands.describe(username="Minecraft username")
@app_commands.autocomplete(username=_whitelisted_autocomplete)
async def admin_whitelist_remove(interaction: discord.Interaction, username: str) -> None:
    await _whitelist_change(interaction, "remove", username)


@admin_group.command(name="whitelist", description="Show who's whitelisted")
async def admin_whitelist_list(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        names = await whitelisted()
    except RCON_ERRORS:
        await interaction.followup.send("❌ The server isn't running.", ephemeral=True)
        return
    text = f"**Whitelist ({len(names)})**\n" + ", ".join(f"`{n}`" for n in names) if names else "The whitelist is empty."
    await interaction.followup.send(text[:1900], ephemeral=True)


def setup(bot: discord.Client) -> None:
    bot.tree.add_command(minecraft_cmd)  # type: ignore[attr-defined]
    bot.tree.add_command(admin_group)  # type: ignore[attr-defined]
    bot.add_listener(_on_interaction, "on_interaction")  # type: ignore[attr-defined]
