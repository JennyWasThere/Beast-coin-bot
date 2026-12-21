import asyncio
import io
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
import discord
import imagehash
from discord.ext import tasks
from discord.http import Route
from dotenv import load_dotenv
from PIL import Image

Image.MAX_IMAGE_PIXELS = 20_000_000  # reject huge decoded images; a small file can decode to a giant bitmap

load_dotenv()

TOKEN = os.environ.get("DISCORD_TOKEN", "")
GUILD_ID = int(os.environ.get("GUILD_ID") or 0)  # the one server this bot serves
CONFIG_PATH = os.environ.get("CONFIG_PATH", "config.json")  # settings and watched hashes; persists across restarts
BAN_GRACE_SECONDS = 10  # the moderation bot gets this long to ban a user before the strike alert goes out
THUMBNAIL_SIZE = 128  # phash shrinks every image to 32x32, so a small copy gives the same hash
MIN_MESSAGES = 100

STARTED_AT = datetime.now(timezone.utc)

DEFAULT_CONFIG = {
    "min_messages": MIN_MESSAGES,
    "sweep_interval_minutes": 10,  # how long a tracked entry survives; also the cleanup sweep interval, both adjustable via slash commands
    "strike_limit": 12,
    "hash_threshold": 5,
    "mod_channel_id": 0,
    "bot_log_channel_id": 0,
    "ban_log_channel_id": 0,
    "gated_channel_ids": [426286617595215872],
}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("image-watch")


def load_state(config_path):
    """Return (config, watched hashes) from config_path."""
    try:
        with open(config_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"expected an object, got {type(data).__name__}")
    except FileNotFoundError:
        data = {}
    except ValueError as e:  # JSONDecodeError is a ValueError
        log.warning("Ignoring %s: %s", config_path, e)
        data = {}
    saved_hashes = data.pop("watched_hashes", [])
    config = {**DEFAULT_CONFIG, **data}
    for key, minimum in (("min_messages", 0), ("sweep_interval_minutes", 1), ("strike_limit", 1), ("hash_threshold", 0)):
        if not isinstance(config[key], int) or config[key] < minimum:
            log.warning("Ignoring %s=%r: must be an integer of at least %d", key, config[key], minimum)
            config[key] = DEFAULT_CONFIG[key]
    gated = config["gated_channel_ids"]
    if not isinstance(gated, list) or not all(isinstance(i, int) for i in gated):
        log.warning("Ignoring gated_channel_ids=%r: must be a list of channel ids", gated)
        config["gated_channel_ids"] = DEFAULT_CONFIG["gated_channel_ids"]
    hashes = []
    for value in saved_hashes if isinstance(saved_hashes, list) else []:
        try:
            if len(value) != 16:  # phash is 64 bits -> 16 hex chars; other shapes crash the compare
                raise ValueError
            hashes.append(imagehash.hex_to_hash(value))
        except (TypeError, ValueError):
            log.warning("Skipping malformed saved hash: %r", value)
    return config, hashes


def save_state(path, config, hashes):
    """Write through a temp file. A crash mid-write must not truncate the saved data."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({**config, "watched_hashes": [str(h) for h in hashes]}, f)
    os.replace(tmp, path)


config = dict(DEFAULT_CONFIG)  # main() fills this from disk
known_hashes = []  # images a mod marked with /hash-image; a repost of any of them alerts the mod channel
http_session = None  # setup_hook opens it; all image downloads share it


class DiscordLogHandler(logging.Handler):
    """Mirrors log records to a Discord channel. emit() is sync, so sending is scheduled as a task.
    A failed send goes to the asyncio logger, not to log, so it cannot loop back here."""

    def emit(self, record):
        channel = bot.get_channel(config["bot_log_channel_id"])
        if channel:
            bot.loop.create_task(channel.send(self.format(record)[:2000]))

intents = discord.Intents.default()
intents.message_content = True  # without this, Discord sends empty attachments and embeds; nothing gets watched
bot = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(bot)


@dataclass
class UserRecord:
    """One user's image history inside the sweep window."""

    username: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    hashes: list = field(default_factory=list)
    strikes: int = 0
    alerted: bool = False
    activity: list = field(default_factory=list)  # one (channel name, time) pair per message
    channel_ids: set = field(default_factory=set)
    hash_alerts: set = field(default_factory=set)  # watched hashes already reported for this user


tracked_users = {}  # user_id -> UserRecord


def parse_message_link(value):
    """Return (channel_id, message_id) from a Discord message link, or None if the text is not one."""
    parts = value.rstrip("/").split("/")
    try:
        return int(parts[-2]), int(parts[-1])
    except (IndexError, ValueError):
        return None


def find_match(img_hash, hashes):
    """Return the first hash in hashes that matches img_hash, or None."""
    return next((seen for seen in hashes if img_hash - seen <= config["hash_threshold"]), None)


def hash_image_bytes(data):
    with Image.open(io.BytesIO(data)) as img:
        return imagehash.phash(img)


def thumbnail_url(attachment):
    """Return a media proxy URL that asks Discord for a small copy of the image. The aspect ratio stays the same."""
    scale = min(1, THUMBNAIL_SIZE / max(attachment.width, attachment.height))
    size = [("width", max(1, round(attachment.width * scale))), ("height", max(1, round(attachment.height * scale)))]
    parts = urlsplit(attachment.proxy_url)
    return urlunsplit(parts._replace(query=urlencode(parse_qsl(parts.query) + size)))


async def fetch_thumbnail(attachment):
    async with http_session.get(thumbnail_url(attachment)) as response:
        response.raise_for_status()
        return await response.read()


async def hash_attachment(attachment):
    """Return the image hash of an image attachment, or None if it is not an image or cannot be hashed."""
    if not (attachment.content_type or "").startswith("image/") or not attachment.width or not attachment.height:
        return None
    try:
        data = await fetch_thumbnail(attachment)
        return await asyncio.to_thread(hash_image_bytes, data)  # hashing is CPU-bound; keep it off the event loop
    except Exception as e:
        log.warning("Could not hash attachment %s: %s", attachment.filename, e)
        return None


def track_hash(img_hash, username, user_id):
    """Record img_hash against user_id. Strikes only when this user has posted a fuzzy-matching image before."""
    record = tracked_users.setdefault(user_id, UserRecord(username))
    record.username = username
    if find_match(img_hash, record.hashes) is not None:
        record.strikes += 1
    else:
        record.hashes.append(img_hash)
    return record


def purge_stale(tracked, ttl_minutes, now):
    cutoff = now - timedelta(minutes=ttl_minutes)
    stale_keys = [key for key, record in tracked.items() if record.created_at < cutoff]
    return [tracked.pop(key) for key in stale_keys]


def format_activity_report(record):
    """Return a user's activity as one 'channel : time' line per entry."""
    lines = [f"{channel} : {time.strftime('%Y-%m-%d %H:%M:%S')}" for channel, time in record.activity]
    return "\n".join([f"{record.username}:"] + lines)


async def report_expired_activity(records):
    """Log each removed user's activity to the bot log channel when they met the strike limit."""
    channel = bot.get_channel(config["bot_log_channel_id"])
    if not channel:
        return
    for record in records:
        if record.strikes < config["strike_limit"]:
            continue
        try:
            embed = discord.Embed(
                title="Image activity", color=discord.Color.blue(),
                description=f"**Strikes** · {record.strikes}\n**Channels** · {len(record.channel_ids)}\n\n"
                            + format_activity_report(record)[:3900],
            )
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Failed to send activity report to bot log channel")


@tasks.loop(minutes=DEFAULT_CONFIG["sweep_interval_minutes"])  # main() sets the saved interval
async def cleanup_tracked_hashes():
    removed = purge_stale(tracked_users, config["sweep_interval_minutes"], datetime.now(timezone.utc))
    if not removed:
        return
    log.info("Cleaned up %d stale tracked user(s)", len(removed))
    await report_expired_activity(removed)


@bot.event
async def setup_hook():
    global http_session
    http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    guild = discord.Object(GUILD_ID)
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)  # server commands update at once; global ones can take an hour
    handler = DiscordLogHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    log.addHandler(handler)
    cleanup_tracked_hashes.start()


@bot.event
async def on_ready():
    if bot.get_guild(GUILD_ID) is None:
        log.error("I am not in server %s. Check GUILD_ID. I stay in all servers until it is correct.", GUILD_ID)
    else:
        for guild in bot.guilds:
            await leave_if_foreign(guild)
    log.info("Logged in as %s", bot.user)


async def leave_if_foreign(guild):
    if guild.id == GUILD_ID:
        return
    log.warning("Leaving server %s (%s): this bot serves one server only", guild.name, guild.id)
    await guild.leave()


@bot.event
async def on_guild_join(guild):
    await leave_if_foreign(guild)


INFO = discord.Color.blue()
SUCCESS = discord.Color.green()
ERROR = discord.Color.red()


async def reply_to_command(interaction, text, color=INFO, *, followup=False):
    title = interaction.command.name.replace("-", " ").capitalize()
    embed = discord.Embed(title=title, description=text, color=color)
    send = interaction.followup.send if followup else interaction.response.send_message
    await send(embed=embed, ephemeral=True)


@tree.command(name="about", description="Show the source code link")
async def about_command(interaction: discord.Interaction):
    await reply_to_command(interaction, "**Source code** · [Beast Coin Bot](https://github.com/JennyWasThere/Beast-coin-bot)")


async def send_report(interaction, lines, color=INFO):
    """Split long reports at line breaks."""
    page = ""
    followup = False
    for line in lines:
        if len(page) + len(line) + 1 > 2000:
            await reply_to_command(interaction, page.strip(), color, followup=followup)
            followup = True
            page = ""
        page += line + "\n"
    await reply_to_command(interaction, page.strip(), color, followup=followup)


def settings_lines():
    lines = [
        f"**Strike limit** · {config['strike_limit']}",
        f"**Hash threshold** · {config['hash_threshold']}",
        f"**Sweep interval** · {config['sweep_interval_minutes']} min",
        f"**Messages required** · {config['min_messages'] + 1}",
        "",
    ]
    for kind in ("mod", "bot_log", "ban_log"):
        channel_id = config[f"{kind}_channel_id"]
        channel = f"<#{channel_id}>" if channel_id else "Not set"
        lines.append(f"**{kind.replace('_', ' ').capitalize()}** · {channel}")
    return lines


@tree.command(name="status", description="Show the run time, user count, watch list size, and limits")
@discord.app_commands.default_permissions(manage_guild=True)
async def status_command(interaction: discord.Interaction):
    uptime = datetime.now(timezone.utc) - STARTED_AT
    await send_report(interaction, [
        f"**Run time** · {str(uptime).split('.')[0]}",
        f"**Tracked users** · {len(tracked_users)}",
        f"**Watched images** · {len(known_hashes)}",
        f"**Gated channels** · {len(config['gated_channel_ids'])}",
        "",
        *settings_lines(),
    ])


@tree.command(name="settings", description="Show all limits and channels")
@discord.app_commands.default_permissions(manage_guild=True)
async def settings_command(interaction: discord.Interaction):
    lines = settings_lines()
    lines.extend(["", "**Gated channels**"])
    lines.extend([f"<#{i}>" for i in config["gated_channel_ids"]] or ["None"])
    await send_report(interaction, lines)


@tree.command(name="strikes", description="Show the strikes and recent image posts for one user")
@discord.app_commands.default_permissions(manage_guild=True)
async def strikes_command(interaction: discord.Interaction, user: discord.User):
    record = tracked_users.get(user.id)
    if not record:
        await reply_to_command(interaction, f"**User** · {user.mention}\n\nI have no record for this user.")
        return
    lines = [
        f"**User** · {user.mention}",
        f"**Strikes** · {record.strikes} / {config['strike_limit']}",
        f"**Image posts** · {len(record.activity)}",
        "",
        "**Recent posts**",
    ]
    lines.extend(f"#{name} <t:{int(time.timestamp())}:R>" for name, time in record.activity[-10:])
    await send_report(interaction, lines)


@tree.command(name="reset-strikes", description="Clear the image history and strikes for one user")
@discord.app_commands.default_permissions(manage_guild=True)
async def reset_strikes_command(interaction: discord.Interaction, user: discord.User):
    record = tracked_users.pop(user.id, None)
    if not record:
        await reply_to_command(interaction, f"**User** · {user.mention}\n\nI have no record for this user.")
        return
    record.alerted = False
    await reply_to_command(interaction, f"I cleared the record.\n\n**User** · {user.mention}", SUCCESS)


@tree.command(name="list-hashes", description="Show the image hashes on the watch list")
@discord.app_commands.default_permissions(manage_guild=True)
async def list_hashes_command(interaction: discord.Interaction):
    if not known_hashes:
        await reply_to_command(interaction, "**Watch list** · Empty")
        return
    lines = [f"**Watched images** · {len(known_hashes)}", ""]
    lines.extend(f"`{h}`" for h in known_hashes)
    await send_report(interaction, lines)


@tree.command(name="remove-hash", description="Remove one exact hash from the watch list")
@discord.app_commands.default_permissions(manage_guild=True)
async def remove_hash_command(interaction: discord.Interaction, image_hash: str):
    value = image_hash.strip().lower()
    for watched in known_hashes:
        if str(watched) == value:
            known_hashes.remove(watched)
            for record in tracked_users.values():
                record.hash_alerts.discard(watched)
            save_state(CONFIG_PATH, config, known_hashes)
            await reply_to_command(interaction, f"I removed the hash.\n\n**Hash** · `{value}`", SUCCESS)
            return
    await reply_to_command(interaction, "I cannot find this hash.\n\n**Next step** · Use /list-hashes.", ERROR)


@tree.command(name="set-min-messages", description="Set the message limit for gated channels")
@discord.app_commands.default_permissions(manage_guild=True)
async def set_min_messages_command(interaction: discord.Interaction, count: discord.app_commands.Range[int, 0]):
    config["min_messages"] = count
    trusted_users.clear()
    save_state(CONFIG_PATH, config, known_hashes)
    await reply_to_command(interaction, f"I set the limit for gated channels.\n\n**Messages required** · {count + 1}", SUCCESS)


@tree.command(name="test-permissions", description="Check my permissions in the channels you set")
@discord.app_commands.default_permissions(manage_guild=True)
async def test_permissions_command(interaction: discord.Interaction):
    checks = [
        ("Mod", config["mod_channel_id"], ["embed_links"]),
        ("Bot log", config["bot_log_channel_id"], ["read_message_history", "embed_links"]),
        ("Ban log", config["ban_log_channel_id"], []),
    ]
    checks.extend(("Gate", i, ["manage_messages", "read_message_history"]) for i in config["gated_channel_ids"])
    lines = []
    color = SUCCESS
    for label, channel_id, extra in checks:
        channel = interaction.guild.get_channel(channel_id)
        if not channel:
            color = ERROR
            result = f"Channel {channel_id} is missing." if channel_id else "No channel set."
            lines.append(f"**{label}** · {result}")
            continue
        permissions = channel.permissions_for(interaction.guild.me)
        required = ["view_channel", "send_messages", *extra]
        missing = [key.replace("_", " ") for key in required if not getattr(permissions, key)]
        if missing:
            color = ERROR
        result = "Missing " + ", ".join(missing) if missing else "OK"
        lines.append(f"**{label}** · {channel.mention} · {result}")
    await send_report(interaction, lines, color)


@tree.command(name="purge", description="Clear all user records")
@discord.app_commands.default_permissions(manage_guild=True)
async def purge_command(interaction: discord.Interaction):
    removed = list(tracked_users.values())
    tracked_users.clear()
    if not removed:
        await reply_to_command(interaction, "**User records** · None")
        return
    await reply_to_command(interaction, f"I cleared all user records.\n\n**Records removed** · {len(removed)}", SUCCESS)
    await report_expired_activity(removed)


@tree.command(name="set-threshold", description="Set the strike limit or the hash threshold")
@discord.app_commands.default_permissions(manage_guild=True)
async def set_threshold_command(
    interaction: discord.Interaction, kind: Literal["strike", "hash"], threshold: discord.app_commands.Range[int, 0]
):
    if kind == "strike" and threshold < 1:  # a strike limit of 0 alerts on every image
        await reply_to_command(interaction, f"Enter a strike limit of at least 1.\n\n**Value** · {threshold}", ERROR)
        return
    config["strike_limit" if kind == "strike" else "hash_threshold"] = threshold
    save_state(CONFIG_PATH, config, known_hashes)
    label = "Strike limit" if kind == "strike" else "Hash threshold"
    await reply_to_command(interaction, f"I saved the setting.\n\n**{label}** · {threshold}", SUCCESS)


@tree.command(name="set-sweep-interval", description="Set the time in minutes between sweeps")
@discord.app_commands.default_permissions(manage_guild=True)
async def set_sweep_interval_command(interaction: discord.Interaction, minutes: discord.app_commands.Range[int, 1]):
    config["sweep_interval_minutes"] = minutes
    save_state(CONFIG_PATH, config, known_hashes)
    cleanup_tracked_hashes.change_interval(minutes=minutes)
    await reply_to_command(interaction, f"I saved the setting.\n\n**Sweep interval** · {minutes} min", SUCCESS)


@tree.command(name="set-channel", description="Set the mod, bot log, or ban log channel")
@discord.app_commands.default_permissions(manage_guild=True)
async def set_channel_command(
    interaction: discord.Interaction, kind: Literal["mod", "bot_log", "ban_log"], channel: discord.TextChannel
):
    config[f"{kind}_channel_id"] = channel.id
    save_state(CONFIG_PATH, config, known_hashes)
    await reply_to_command(interaction, f"I saved the channel.\n\n**{kind.replace('_', ' ').capitalize()}** · {channel.mention}", SUCCESS)


@tree.command(name="gated-channel", description="Add, remove, or list gated channels")
@discord.app_commands.default_permissions(manage_guild=True)
async def gated_channel_command(
    interaction: discord.Interaction, action: Literal["add", "remove", "list"], channel: discord.TextChannel = None
):
    ids = config["gated_channel_ids"]
    if action == "list":
        await send_report(interaction, [f"**Gated channels** · {len(ids)}", ""] + [f"<#{i}>" for i in ids])
        return
    if channel is None:
        await reply_to_command(interaction, f"Select a channel.\n\n**Action** · {action}", ERROR)
        return
    if action == "add" and channel.id in ids:
        await reply_to_command(interaction, f"**Channel** · {channel.mention}\n\nThis channel is already on the list.")
        return
    if action == "remove" and channel.id not in ids:
        await reply_to_command(interaction, f"**Channel** · {channel.mention}\n\nThis channel is not on the list.")
        return
    # Build a new list. The default list must not change.
    if action == "add":
        config["gated_channel_ids"] = ids + [channel.id]
    else:
        config["gated_channel_ids"] = [i for i in ids if i != channel.id]
    save_state(CONFIG_PATH, config, known_hashes)
    reply = "I added the channel. I need Manage Messages there." if action == "add" else "I removed the channel."
    await reply_to_command(interaction, f"{reply}\n\n**Channel** · {channel.mention}", SUCCESS)


@tree.command(name="hash-image", description="Add the images in a linked message to the watch list")
@discord.app_commands.default_permissions(manage_guild=True)
async def hash_image_command(interaction: discord.Interaction, message_link: str):
    parsed = parse_message_link(message_link)
    if parsed is None:
        await reply_to_command(interaction, "Enter a message link.\n\n**Next step** · Select Copy Message Link in Discord.", ERROR)
        return
    channel_id, message_id = parsed
    await interaction.response.defer(ephemeral=True)
    try:
        channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
    except discord.HTTPException:
        await reply_to_command(interaction, "I could not read the message.\n\n**Next step** · Check the link. Check my channel permissions.", ERROR, followup=True)
        return
    if message.guild is None or message.guild.id != interaction.guild_id:
        await reply_to_command(interaction, "That link is from another server.\n\n**Next step** · Use a link from this server.", ERROR, followup=True)
        return
    added = await add_message_hashes(message)
    save_state(CONFIG_PATH, config, known_hashes)
    result = "I updated the watch list." if added else "I found no new images."
    await reply_to_command(interaction, f"{result}\n\n**Hashes added** · {added}",
                           SUCCESS if added else INFO, followup=True)


@tree.command(name="clear-hashes", description="Clear the watch list")
@discord.app_commands.default_permissions(manage_guild=True)
async def clear_hashes_command(interaction: discord.Interaction):
    count = len(known_hashes)
    if not count:
        await reply_to_command(interaction, "**Watch list** · Empty")
        return
    known_hashes.clear()
    for record in tracked_users.values():
        record.hash_alerts.clear()
    save_state(CONFIG_PATH, config, known_hashes)
    await reply_to_command(interaction, f"I cleared the watch list.\n\n**Hashes removed** · {count}", SUCCESS)


def is_honeypot_ban_notice(message):
    parts = []
    for embed in message.embeds:
        parts += [embed.title, embed.description]
        parts += [f"{f.name} {f.value}" for f in embed.fields]
    return any(part and "triggered honeypot channel" in part.lower() for part in parts)


async def forward_to(message, channel_id, label):
    """Forward message to channel_id.
    Returns True on success, False on a failure that can retry, and None if the source message is gone."""
    channel = bot.get_channel(channel_id)
    if not channel:
        if channel_id:
            log.warning("%s channel %s not found", label, channel_id)
        return False
    try:
        await message.forward(channel)
        return True
    except discord.NotFound:
        return None  # the source message was deleted; a retry cannot help
    except discord.HTTPException:
        log.exception("Failed to forward message to %s channel", label)
        return False


alert_lock = asyncio.Lock()


async def send_alert(message, embed, *, link=True):
    """Send the alert first. Keep each pair of messages together."""
    channel_id = config["mod_channel_id"]
    channel = bot.get_channel(channel_id)
    if not channel:
        log.warning("I cannot find the alert channel %s.", channel_id)
        return None, False
    description = embed.description
    if link:
        embed.description += f"\n\n[View message]({message.jump_url})"
    async with alert_lock:
        sent = None
        try:
            sent = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("I could not send the alert to channel %s.", channel_id)
        result = await forward_to(message, channel_id, "Mod")
        if not result:
            embed.set_footer(text="The original message is unavailable." if result is None
                             else "I could not forward the original message.")
            if result is None:
                embed.description = description
            if sent:
                await update_alert(sent, embed)
            else:
                try:
                    await channel.send(f"**{embed.title}**\n{embed.description}\n{embed.footer.text}",
                                       allowed_mentions=discord.AllowedMentions.none())
                    return None, result is None
                except discord.HTTPException:
                    log.exception("I could not send the text alert.")
        return sent, bool(result or (result is None and sent))


async def update_alert(sent, embed):
    try:
        await sent.edit(embed=embed)
    except discord.HTTPException:
        log.exception("I could not update the alert.")


async def add_message_hashes(message):
    """Add every new image hash in message to the watch list. Returns how many hashes were added."""
    added = 0
    for attachment in message.attachments:
        img_hash = await hash_attachment(attachment)
        if img_hash is None or find_match(img_hash, known_hashes) is not None:
            continue
        known_hashes.append(img_hash)
        added += 1
    return added


async def handle_watch_hit(message, record, matches):
    """Alert the mod channel once per user per watched image."""
    new = matches - record.hash_alerts
    if not new:
        return
    record.hash_alerts.update(new)
    hashes = ", ".join(f"`{h}`" for h in sorted(map(str, new)))
    embed = discord.Embed(
        title="Watched image detected", color=discord.Color.orange(),
        description=f"{message.author.mention} posted an image from the watch list.\n\n"
                    f"**Channel** · {message.channel.mention}\n**New matches** · {len(new)}\n**Hashes** · {hashes}",
    )
    _, delivered = await send_alert(message, embed)
    if not delivered:
        record.hash_alerts.difference_update(new)


async def handle_strike_limit(message, record):
    if record.alerted:
        return
    record.alerted = True  # claim it now, before the sleep, so a concurrent duplicate can't slip through

    try:
        await asyncio.sleep(BAN_GRACE_SECONDS)
        if not record.alerted:
            return

        try:
            await message.guild.fetch_member(message.author.id)
        except discord.NotFound:
            record.alerted = False  # if they rejoin and spam again, we should still catch it
            return

        times = [time for _, time in record.activity]
        duration = int((max(times) - min(times)).total_seconds()) if times else 0
        minutes, seconds = divmod(duration, 60)
        embed = discord.Embed(
            title="Image spam", color=discord.Color.red(),
            description=f"{message.author.mention} reached the strike limit.\n\n"
                        f"**Strikes** · {record.strikes} / {config['strike_limit']}\n"
                        f"**Channels** · {len(record.channel_ids)}\n**Duration** · {minutes} min {seconds} s",
        )
        _, delivered = await send_alert(message, embed)
        if not delivered:
            record.alerted = False
    except Exception:
        log.exception("Alert flow failed for %s; will retry on next qualifying message", message.author)
        record.alerted = False


trusted_users = set()


async def count_user_messages(guild_id, user_id):
    """Return how many messages user_id has in the server, or None if Discord cannot tell.
    The search endpoint is in Discord's preview API. It needs the Message Content intent."""
    route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=guild_id)
    try:
        data = await bot.http.request(route, params={"author_id": user_id, "include_nsfw": "true", "limit": 1})
    except (discord.HTTPException, aiohttp.ClientError, OSError):
        log.exception("Message search failed for user %s", user_id)
        return None
    return data.get("total_results")  # missing on a 202: the search index is not ready yet


async def gate_low_activity_post(message):
    """Remove a gated-channel post from a user with too few messages. Returns True if the bot removed it."""
    if message.author.id in trusted_users:
        return False
    count = await count_user_messages(message.guild.id, message.author.id)
    if count is None:
        await asyncio.sleep(2)
        count = await count_user_messages(message.guild.id, message.author.id)
    if count is None:
        log.warning("I could not check the message count for user %s.", message.author.id)
        embed = discord.Embed(
            title="Message count unavailable", color=discord.Color.blue(),
            description=f"I could not check the message count for {message.author.mention} after two attempts.\n\n"
                        f"**Channel** · {message.channel.mention}\n**Action** · I kept the post.",
        )
        await send_alert(message, embed)
        return False
    minimum = config["min_messages"]
    if count > minimum:
        trusted_users.add(message.author.id)
        return False

    embed = discord.Embed(
        title="Gated post", color=discord.Color.gold(),
        description=f"{message.author.mention} has too few messages to post here.\n\n"
                    f"**Channel** · {message.channel.mention}\n**Message count** · {count}\n**Required** · {minimum + 1}",
    )
    sent, _ = await send_alert(message, embed, link=False)
    try:
        await message.delete()
        embed.title = "Post removed"
    except discord.NotFound:
        embed.title = "Post already removed"
    except discord.HTTPException:
        log.exception("Could not delete the gated post from %s in %s", message.author, message.channel)
        if sent:
            embed.title = "I could not remove the post"
            embed.description += f"\n\n[View message]({message.jump_url})"
            await update_alert(sent, embed)
        return False
    if sent:
        await update_alert(sent, embed)
    try:
        await message.channel.send(
            f"{message.author.mention}, you need at least {minimum + 1} messages to post here.",
            allowed_mentions=discord.AllowedMentions(users=[message.author]),
        )
    except discord.HTTPException:
        log.exception("Could not notify %s in %s", message.author, message.channel)
    return True


@bot.event
async def on_message(message):
    if message.guild is None or message.guild.id != GUILD_ID:
        return

    if message.author.bot:
        if message.channel.id == config["bot_log_channel_id"] and is_honeypot_ban_notice(message):
            await forward_to(message, config["ban_log_channel_id"], "Ban log")
        return

    if message.channel.id in config["gated_channel_ids"] and await gate_low_activity_post(message):
        return

    record = None
    matches = set()
    for attachment in message.attachments:
        img_hash = await hash_attachment(attachment)
        if img_hash is None:
            continue

        record = track_hash(img_hash, str(message.author), message.author.id)
        match = find_match(img_hash, known_hashes)
        if match is not None:
            matches.add(match)

    if record:
        record.channel_ids.add(message.channel.id)
        record.activity.append((message.channel.name, message.created_at))

    if matches:
        await handle_watch_hit(message, record, matches)

    if record and record.strikes >= config["strike_limit"]:
        await handle_strike_limit(message, record)


def main():
    if not GUILD_ID:
        raise SystemExit("Set GUILD_ID to the id of the server this bot serves.")
    loaded_config, loaded_hashes = load_state(CONFIG_PATH)
    config.update(loaded_config)
    known_hashes[:] = loaded_hashes
    cleanup_tracked_hashes.change_interval(minutes=config["sweep_interval_minutes"])
    bot.run(TOKEN)


if __name__ == "__main__":
    main()
