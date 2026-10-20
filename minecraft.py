"""/minecraft — ephemeral status panel with one tab per Minecraft server (Hardcore 26.3,
Beyond Depth), plus /minecraft-admin whitelist-add|whitelist-remove|whitelist for server admins.

Each tab shows the address (inline code + a Copy IP button for mobile), systemd
status/uptime, players and TPS (via RCON) and the last few console lines. The tab
buttons carry a 🟢/🟡/🔴 dot per server. Every tab has Refresh / Copy IP / Backup; an admin's
panel also gets Start / Restart / Stop buttons (restart/stop confirm in place), which run
`sudo -n systemctl <action> <service>`. The two servers never run together (the units
conflict, there is not enough RAM), so starting one confirms first when the other is up.

RCON listens on the VPS only; each server's password is read from its server.properties on
every call, so nothing lives in .env. Buttons use `mc:<action>[:<server>]` custom_ids routed
through on_interaction, so panels keep working across bot restarts (no server = hardcore26,
which is what panels from before the tabs were added carry).
"""
from __future__ import annotations

import asyncio
import re
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import discord
from discord import app_commands, ui

# ── Config ────────────────────────────────────────────────────────────────────
COLOR_ONLINE   = 0x98FB98
COLOR_PENDING  = 0xFFCE1B
COLOR_OFFLINE  = 0xED4245
CONSOLE_LINES  = 8
CONSOLE_BUDGET = 1000  # embed field limit is 1024 incl. the code fence


@dataclass(frozen=True)
class Server:
    key: str            # custom_id suffix
    name: str
    service: str        # systemd unit
    dir: Path
    address: str
    footer: str
    backup: Path        # run as `python3 <backup> player <name>`
    log_line: re.Pattern   # group 1 = HH:MM:SS, group 2 = message
    noise: re.Pattern      # log lines that are pure noise in a Discord panel
    tps: str            # RCON command that reports tick time
    tps_pattern: re.Pattern
    info: Callable[[Path], str] | None = None  # extra "Modpack" field


def _beyonddepth_info(root: Path) -> str:
    forge = next((p.name.split("-", 1)[-1] for p in (root / "libraries/net/minecraftforge/forge").glob("*")), "?")
    mods = sum(1 for _ in (root / "mods").glob("*.jar"))
    return f"Beyond Depth Ver13.0.3 · Forge {forge} · {mods} mods"


HARDCORE = Server(
    key="hc",
    name="Hardcore 26.3",
    service="hardcore26",
    dir=Path("/home/ubuntu/hardcore26"),
    address="mc.xevio.org",
    footer="Fabric 26.3 · Hardcore",
    backup=Path("/home/ubuntu/hardcore26-tools/hcbackup.py"),
    log_line=re.compile(r"^\[(\d\d:\d\d:\d\d)\] \[[^\]]+\]: (?:System chat: )?(.*)"),
    noise=re.compile(
        r"DH-|Distant Horizons|DhServer|\[Chunky\] Task running|standing on air|ShulkerBoxTooltip|"
        r"RCON|Thread\[|plugin from Jade|Registry insert|Saving chunks for level"
    ),
    tps="tick query",
    tps_pattern=re.compile(r"Average time per tick: ([\d.]+)ms"),
)
BEYOND_DEPTH = Server(
    key="bd",
    name="Beyond Depth",
    service="beyonddepth",
    dir=Path("/home/ubuntu/beyonddepth"),
    address="mc.xevio.org:25566",
    footer="Forge 1.20.1 · Beyond Depth",
    backup=Path("/home/ubuntu/beyonddepth-tools/bdbackup.py"),
    log_line=re.compile(r"^\[\d\d[A-Za-z]{3}\d{4} (\d\d:\d\d:\d\d)\.\d+\] \[[^\]]+\] \[[^\]]+\]: (.*)"),
    noise=re.compile(
        r"RCON|Thread\[|ThreadedAnvilChunkStorage|Saving the game|Saved the game|Automatic saving|"
        r"forceload tickets|voicechat|pingwheel|UUID of player|No player was found|logged in with entity id|"
        r"NetworkRegistry|rejected vanilla|Disconnecting VANILLA|lost connection: Disconnected|IO worker|"
        r"Auto-subscribing|Saving chunks for level|Closed |Shutting down"
    ),
    tps="forge tps",  # Forge 1.20.1 has no `tick query`
    tps_pattern=re.compile(r"Overall: Mean tick time: ([\d.]+) ms"),
    info=_beyonddepth_info,
)
SERVERS: dict[str, Server] = {s.key: s for s in (HARDCORE, BEYOND_DEPTH)}
DEFAULT = HARDCORE

IP_ADDR     = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
FORMAT_CODE = re.compile(r"§.")
USERNAME    = re.compile(r"^[A-Za-z0-9_]{3,16}$")
RCON_ERRORS = (OSError, ConnectionError, asyncio.TimeoutError, asyncio.IncompleteReadError)
RUNNING     = ("active", "activating", "reloading")


# ── RCON ──────────────────────────────────────────────────────────────────────

def _server_props(server: Server) -> dict[str, str]:
    props: dict[str, str] = {}
    try:
        for line in (server.dir / "server.properties").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                props[key.strip()] = value.strip()
    except OSError:
        pass
    return props


async def rcon(server: Server, command: str, timeout: float = 4.0) -> str:
    """Run one console command over RCON and return its output (formatting stripped)."""
    props = _server_props(server)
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


async def whitelisted(server: Server) -> list[str]:
    m = re.search(r"There are (\d+) whitelisted player(?:\(s\)|s)?:(.*)", await rcon(server, "whitelist list"))
    return sorted((n.strip() for n in m.group(2).split(",") if n.strip()), key=str.lower) if m else []


# ── Status ────────────────────────────────────────────────────────────────────

async def _run(*args: str, timeout: float = 200.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode or 0, out.decode(errors="replace").strip()


async def service_state(server: Server) -> tuple[str, float | None]:
    """(systemd ActiveState, unix time it entered that state)."""
    _, out = await _run(
        "systemctl", "show", server.service, "-p", "ActiveState", "-p", "ActiveEnterTimestamp",
        "--timestamp=unix", timeout=10,
    )
    info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    since = info.get("ActiveEnterTimestamp", "").lstrip("@")
    return info.get("ActiveState", "unknown"), float(since) if since.isdigit() else None


def console_tail(server: Server, count: int = CONSOLE_LINES) -> list[str]:
    try:
        with open(server.dir / "logs" / "latest.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            raw = f.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    lines = []
    for line in raw:
        m = server.log_line.match(line)
        if m and not server.noise.search(line):
            lines.append(f"[{m.group(1)}] {IP_ADDR.sub('x.x.x.x', m.group(2))}")
    return lines[-count:]


def _uptime(seconds: float) -> str:
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {rem // 60}m" if hours else f"{rem // 60}m"


async def build_panel(server: Server) -> discord.Embed:
    state, since = await service_state(server)
    players = max_players = None
    names: list[str] = []
    mspt = None
    if state == "active":
        try:
            if m := re.search(r"There are (\d+) of a max of (\d+) players online:(.*)", await rcon(server, "list")):
                players, max_players = int(m.group(1)), int(m.group(2))
                names = [n.strip() for n in m.group(3).split(",") if n.strip()]
            if m := server.tps_pattern.search(await rcon(server, server.tps)):
                mspt = float(m.group(1))
        except RCON_ERRORS:
            pass  # still booting — shown as "Starting…"

    online = players is not None
    if online:
        color, status = COLOR_ONLINE, "🟢 Online" + (f" · up {_uptime(time.time() - since)}" if since else "")
    elif state in RUNNING:
        color, status = COLOR_PENDING, "🟡 Starting…"
    elif state == "deactivating":
        color, status = COLOR_PENDING, "🟡 Stopping…"
    else:
        color, status = COLOR_OFFLINE, "🔴 Offline"

    embed = discord.Embed(title=f"⛏️ {server.name}", color=color)
    embed.add_field(name="Server IP", value=f"`{server.address}`", inline=True)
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
    if server.info:
        embed.add_field(name="Modpack", value=server.info(server.dir), inline=False)
    if lines := console_tail(server):
        body = "\n".join(lines).replace("```", "'''")
        while len(body) > CONSOLE_BUDGET and "\n" in body:
            body = body.split("\n", 1)[1]
        embed.add_field(name="Console", value=f"```\n{body[-CONSOLE_BUDGET:]}\n```", inline=False)
    embed.set_footer(text=server.footer)
    embed.timestamp = discord.utils.utcnow()
    return embed


async def tab_dots() -> dict[str, str]:
    """🟢/🟡/🔴 per server from systemd alone (no RCON), for the tab buttons."""
    dots = {}
    for server, (state, _) in zip(SERVERS.values(), await asyncio.gather(*(service_state(s) for s in SERVERS.values()))):
        dots[server.key] = "🟢" if state == "active" else "🟡" if state in RUNNING or state == "deactivating" else "🔴"
    return dots


async def default_server() -> Server:
    """Open on whichever server is up; Hardcore when neither (or both) is."""
    for server in SERVERS.values():
        if (await service_state(server))[0] in RUNNING:
            return server
    return DEFAULT


async def build_panel_view(server: Server, admin: bool) -> ui.View:
    """Panels are ephemeral, so admin buttons are only ever seen by the admin who opened
    them; every admin action re-checks permissions anyway."""
    dots = await tab_dots()
    view = ui.View(timeout=None)
    for s in SERVERS.values():
        view.add_item(ui.Button(
            custom_id=f"mc:tab:{s.key}", label=s.name, emoji=dots[s.key], row=0,
            style=discord.ButtonStyle.primary if s is server else discord.ButtonStyle.secondary,
        ))
    view.add_item(ui.Button(custom_id=f"mc:refresh:{server.key}", label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(ui.Button(custom_id=f"mc:ip:{server.key}", label="Copy IP", emoji="📋", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(ui.Button(custom_id=f"mc:backup:{server.key}", label="Backup", emoji="💾", style=discord.ButtonStyle.secondary, row=1))
    if admin:
        view.add_item(ui.Button(custom_id=f"mc:start:{server.key}", label="Start", emoji="▶️", style=discord.ButtonStyle.success, row=2))
        view.add_item(ui.Button(custom_id=f"mc:restart:{server.key}", label="Restart", emoji="🔁", style=discord.ButtonStyle.primary, row=2))
        view.add_item(ui.Button(custom_id=f"mc:stop:{server.key}", label="Stop", emoji="⏹", style=discord.ButtonStyle.danger, row=2))
    return view


def build_confirm_view(action: str, server: Server) -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(ui.Button(custom_id=f"mc:yes-{action}:{server.key}", label=f"Yes, {action}", style=discord.ButtonStyle.danger))
    view.add_item(ui.Button(custom_id=f"mc:cancel:{server.key}", label="Cancel", style=discord.ButtonStyle.secondary))
    return view


def _is_admin(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


# ── /minecraft ────────────────────────────────────────────────────────────────

@app_commands.command(name="minecraft", description="Minecraft server status, IP and players")
@app_commands.guild_only()
async def minecraft_cmd(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    server = await default_server()
    await interaction.followup.send(
        embed=await build_panel(server), view=await build_panel_view(server, _is_admin(interaction)), ephemeral=True
    )


async def _control(interaction: discord.Interaction, server: Server, action: str) -> None:
    """Run start/restart/stop and keep the (ephemeral) admin panel this came from up to date.
    Everything is edited through the interaction token, which works on ephemeral messages."""
    await interaction.response.edit_message(content=f"⏳ Running `{action}`…", embed=await build_panel(server), view=None)
    print(f"[minecraft] {interaction.user} -> systemctl {action} {server.service}")
    try:
        code, out = await _run("sudo", "-n", "systemctl", action, server.service)
    except asyncio.TimeoutError:
        code, out = 1, "timed out"
    if code != 0:
        note = f"❌ `systemctl {action}` failed: {out[:300] or code}"
    else:
        note = f"✅ `{action}` done." + (" Booting — this updates when it's up." if action != "stop" else "")

    try:
        embed = await build_panel(server)
        await interaction.edit_original_response(content=note, embed=embed, view=await build_panel_view(server, True))
        if code == 0 and action != "stop":
            for _ in range(18):  # boot takes ~30s (Beyond Depth ~1-2 min); keep the panel fresh until RCON answers
                if embed.color and embed.color.value == COLOR_ONLINE:
                    break
                await asyncio.sleep(5)
                embed = await build_panel(server)
                await interaction.edit_original_response(embed=embed)
    except discord.HTTPException:
        pass


async def _backup(interaction: discord.Interaction, server: Server) -> None:
    """Same script, slots and cooldown as the in-game /trigger backup (Hardcore) / bd-backup (Beyond Depth)."""
    who = re.sub(r"[^A-Za-z0-9_]", "", interaction.user.name)[:16] or "discord"
    await interaction.response.send_message(f"⏳ Saving a {server.name} backup…", ephemeral=True)
    print(f"[minecraft] {interaction.user} -> backup {server.key}")
    try:
        code, out = await _run("python3", str(server.backup), "player", f"{who}-discord", timeout=600)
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


async def _other_running(server: Server) -> list[Server]:
    return [s for s in SERVERS.values() if s is not server and (await service_state(s))[0] in RUNNING]


async def _on_interaction(interaction: discord.Interaction) -> None:
    if interaction.type is not discord.InteractionType.component:
        return
    cid = str((interaction.data or {}).get("custom_id", ""))
    if not cid.startswith("mc:"):
        return
    _, action, *rest = cid.split(":")
    server = SERVERS.get(rest[0], DEFAULT) if rest else DEFAULT
    admin = _is_admin(interaction)

    if action == "tab":
        await interaction.response.edit_message(content=None, embed=await build_panel(server), view=await build_panel_view(server, admin))
    elif action == "refresh":
        await interaction.response.defer()
        await interaction.edit_original_response(embed=await build_panel(server), view=await build_panel_view(server, admin))
    elif action == "ip":
        # Plain message so mobile users can long-press → Copy Text.
        await interaction.response.send_message(server.address, ephemeral=True)
    elif action == "backup":
        await _backup(interaction, server)
    elif action in ("start", "restart", "stop", "yes-start", "yes-restart", "yes-stop", "cancel"):
        if not admin:
            await interaction.response.send_message("🔒 Only server admins can do that.", ephemeral=True)
        elif action in ("restart", "stop"):
            await interaction.response.edit_message(
                content=f"**{action.capitalize()}** the {server.name} server? Players get kicked (the world is saved first).",
                view=build_confirm_view(action, server),
            )
        elif action == "start":
            if others := await _other_running(server):
                # the units conflict, so systemd stops the other server first
                await interaction.response.edit_message(
                    content=f"**Start** {server.name}? This stops **{others[0].name}** first (not enough RAM for both) — "
                            "its players get kicked, the world is saved first.",
                    view=build_confirm_view("start", server),
                )
            else:
                await _control(interaction, server, "start")
        elif action == "cancel":
            await interaction.response.edit_message(content=None, embed=await build_panel(server), view=await build_panel_view(server, True))
        else:
            await _control(interaction, server, action.removeprefix("yes-"))


# ── /minecraft-admin ──────────────────────────────────────────────────────────

class AdminGroup(app_commands.Group):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # default_permissions hides the commands, but server overrides can re-expose them — enforce here too
        if _is_admin(interaction):
            return True
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message("🔒 Only server admins can manage the Minecraft servers.", ephemeral=True)
        return False


admin_group = AdminGroup(
    name="minecraft-admin",
    description="Manage a Minecraft server's whitelist",
    default_permissions=discord.Permissions(administrator=True),
    guild_only=True,
)
SERVER_CHOICES = [app_commands.Choice(name=s.name, value=s.key) for s in SERVERS.values()]


async def _whitelist_change(interaction: discord.Interaction, server: Server, verb: str, username: str) -> None:
    if not USERNAME.match(username):
        await interaction.response.send_message("❌ That's not a valid Minecraft username (3–16 letters, numbers or _).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        out = await rcon(server, f"whitelist {verb} {username}", timeout=10)
    except RCON_ERRORS:
        await interaction.followup.send(f"❌ {server.name} isn't running.", ephemeral=True)
        return
    print(f"[minecraft] {interaction.user} -> {server.key} whitelist {verb} {username}")
    ok = out.startswith(("Added", "Removed"))
    await interaction.followup.send(f"{'✅' if ok else '⚠️'} {server.name}: {out or 'No response.'}", ephemeral=True)


async def _whitelisted_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    chosen = getattr(interaction.namespace, "server", None)  # the server option, if already filled in
    try:
        names = await whitelisted(SERVERS.get(chosen, DEFAULT) if isinstance(chosen, str) else DEFAULT)
    except RCON_ERRORS:
        return []
    return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]


@admin_group.command(name="whitelist-add", description="Add a player to the whitelist")
@app_commands.describe(username="Minecraft username", server="Which server (default: Hardcore 26.3)")
@app_commands.choices(server=SERVER_CHOICES)
async def admin_whitelist_add(interaction: discord.Interaction, username: str, server: str = DEFAULT.key) -> None:
    await _whitelist_change(interaction, SERVERS[server], "add", username)


@admin_group.command(name="whitelist-remove", description="Remove a player from the whitelist")
@app_commands.describe(username="Minecraft username", server="Which server (default: Hardcore 26.3)")
@app_commands.choices(server=SERVER_CHOICES)
@app_commands.autocomplete(username=_whitelisted_autocomplete)
async def admin_whitelist_remove(interaction: discord.Interaction, username: str, server: str = DEFAULT.key) -> None:
    await _whitelist_change(interaction, SERVERS[server], "remove", username)


@admin_group.command(name="whitelist", description="Show who's whitelisted")
@app_commands.describe(server="Which server (default: Hardcore 26.3)")
@app_commands.choices(server=SERVER_CHOICES)
async def admin_whitelist_list(interaction: discord.Interaction, server: str = DEFAULT.key) -> None:
    target = SERVERS[server]
    await interaction.response.defer(ephemeral=True)
    try:
        names = await whitelisted(target)
    except RCON_ERRORS:
        await interaction.followup.send(f"❌ {target.name} isn't running.", ephemeral=True)
        return
    text = f"**{target.name} whitelist ({len(names)})**\n" + ", ".join(f"`{n}`" for n in names) if names else "The whitelist is empty."
    await interaction.followup.send(text[:1900], ephemeral=True)


def setup(bot: discord.Client) -> None:
    bot.tree.add_command(minecraft_cmd)  # type: ignore[attr-defined]
    bot.tree.add_command(admin_group)  # type: ignore[attr-defined]
    bot.add_listener(_on_interaction, "on_interaction")  # type: ignore[attr-defined]
