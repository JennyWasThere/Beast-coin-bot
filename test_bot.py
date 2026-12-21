import asyncio
import io
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import imagehash
from PIL import Image

import bot
from bot import UserRecord, find_match, format_activity_report, parse_message_link, purge_stale, track_hash


@patch.object(bot, "tracked_users", {})
def test_track_hash():
    tracked = bot.tracked_users
    a = imagehash.hex_to_hash("ffff0000ffff0000")
    b = imagehash.hex_to_hash("ffff0000ffff0001")  # fuzzy-matches a
    c = imagehash.hex_to_hash("0000000000000000")  # far from a/b -> distinct image

    track_hash(a, "spammer", 123)
    assert tracked[123].strikes == 0
    assert len(tracked[123].hashes) == 1

    track_hash(b, "spammer", 123)  # same user reposts a fuzzy-matching image
    assert tracked[123].strikes == 1
    assert len(tracked[123].hashes) == 1  # repeat, not a new entry in their list

    track_hash(c, "spammer", 123)  # same user, but a genuinely new image
    assert tracked[123].strikes == 1  # no strike for a first sighting
    assert len(tracked[123].hashes) == 2

    track_hash(a, "someone_else", 456)  # different user, first time seeing this image
    assert tracked[456].strikes == 0


def test_purge_stale():
    now = datetime.now(timezone.utc)
    stale = UserRecord("old", created_at=now - timedelta(minutes=11))
    tracked = {123: stale, 456: UserRecord("new", created_at=now - timedelta(minutes=1))}

    removed = purge_stale(tracked, ttl_minutes=10, now=now)

    assert removed == [stale]
    assert list(tracked) == [456]


def test_format_activity_report():
    record = UserRecord("spammer", activity=[
        ("memes", datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)),
        ("general", datetime(2024, 1, 1, 12, 5, tzinfo=timezone.utc)),
    ])

    report = format_activity_report(record)

    assert report == "spammer:\nmemes : 2024-01-01 12:00:00\ngeneral : 2024-01-01 12:05:00"


def test_parse_message_link():
    assert parse_message_link("https://discord.com/channels/111/222/333") == (222, 333)
    assert parse_message_link("https://discord.com/channels/@me/222/333") == (222, 333)
    assert parse_message_link("https://discord.com/channels/111/222/333/") == (222, 333)
    assert parse_message_link("12345") is None
    assert parse_message_link("not a link") is None


def test_find_match():
    watched = imagehash.hex_to_hash("ffff0000ffff0000")
    near = imagehash.hex_to_hash("ffff0000ffff0001")  # 1 bit different -> match
    far = imagehash.hex_to_hash("0000000000000000")  # far away -> no match

    with patch.dict(bot.config, hash_threshold=5):
        assert find_match(near, [watched]) == watched
        assert find_match(far, [watched]) is None


def _state_path():
    return os.path.join(tempfile.mkdtemp(), "config.json")


def test_state_round_trip():
    path = _state_path()
    h = imagehash.hex_to_hash("ffff0000ffff0000")
    bot.save_state(path, {**bot.DEFAULT_CONFIG, "strike_limit": 3}, [h])
    cfg, hashes = bot.load_state(path)
    assert cfg["strike_limit"] == 3
    assert hashes == [h]


def test_load_state_survives_bad_values():
    path = _state_path()
    with open(path, "w") as f:
        json.dump({"sweep_interval_minutes": -5, "watched_hashes": ["ffff0000ffff0000", None, 123, "ffff"]}, f)
    cfg, hashes = bot.load_state(path)
    assert cfg["sweep_interval_minutes"] == bot.DEFAULT_CONFIG["sweep_interval_minutes"]
    assert hashes == [imagehash.hex_to_hash("ffff0000ffff0000")]  # malformed entries are skipped


def test_handle_watch_hit_alerts_once():
    forward = AsyncMock(return_value=(None, True))
    record = UserRecord("spammer")
    watched = imagehash.hex_to_hash("ffff0000ffff0000")
    with patch.object(bot, "send_alert", forward):
        asyncio.run(bot.handle_watch_hit(_gated_message(), record, {watched}))
        asyncio.run(bot.handle_watch_hit(_gated_message(), record, {watched}))  # same user, same image
    forward.assert_awaited_once()
    assert record.hash_alerts == {watched}


def test_handle_watch_hit_retries_after_forward_failure():
    record = UserRecord("spammer")
    with patch.object(bot, "send_alert", AsyncMock(return_value=(None, False))):
        asyncio.run(bot.handle_watch_hit(_gated_message(), record, {imagehash.hex_to_hash("ffff0000ffff0000")}))
    assert record.hash_alerts == set()  # not claimed, so the next repost tries again


def _attachment(data):
    return SimpleNamespace(content_type="image/png", filename="image.png", width=16, height=16, data=data)


def test_thumbnail_url_keeps_signature_and_aspect_ratio():
    attachment = SimpleNamespace(width=1000, height=500, proxy_url="https://media.discordapp.net/a/b.png?ex=1&hm=2")
    assert bot.thumbnail_url(attachment) == "https://media.discordapp.net/a/b.png?ex=1&hm=2&width=128&height=64"

    small = SimpleNamespace(width=40, height=20, proxy_url="https://media.discordapp.net/a/b.png")
    assert bot.thumbnail_url(small) == "https://media.discordapp.net/a/b.png?width=40&height=20"  # never upscale


def test_add_message_hashes():
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(buf, format="PNG")
    png = buf.getvalue()

    with patch.object(bot, "known_hashes", []), \
            patch.object(bot, "fetch_thumbnail", AsyncMock(side_effect=lambda a: a.data)):
        message = SimpleNamespace(attachments=[_attachment(png), _attachment(b"not an image")])
        assert asyncio.run(bot.add_message_hashes(message)) == 1
        assert len(bot.known_hashes) == 1

        same = SimpleNamespace(attachments=[_attachment(png)])
        assert asyncio.run(bot.add_message_hashes(same)) == 0  # already watched


def test_forward_to_returns_none_when_message_deleted():
    deleted = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
    message = SimpleNamespace(forward=AsyncMock(side_effect=deleted))
    with patch.object(bot.bot, "get_channel", return_value=object()):
        assert asyncio.run(bot.forward_to(message, 999, "Mod")) is None


def test_handle_strike_limit_alerts_by_user_when_message_gone():
    message = _gated_message()
    message.guild.fetch_member = AsyncMock()
    mod = AsyncMock()
    record = UserRecord("spammer", strikes=12, channel_ids={1, 2})
    now = datetime.now(timezone.utc)
    record.activity = [("a", now), ("b", now + timedelta(minutes=3))]
    with patch.object(bot.bot, "get_channel", return_value=mod), patch.object(bot.asyncio, "sleep", AsyncMock()), patch.object(bot, "forward_to", AsyncMock(return_value=None)):
        asyncio.run(bot.handle_strike_limit(message, record))
    embed = mod.send.return_value.edit.await_args.kwargs["embed"]
    assert embed.title == "Image spam"
    assert "3 min 0 s" in embed.description
    assert "unavailable" in embed.footer.text
    assert "View message" not in embed.description
    assert record.alerted is True


def test_hash_image_rejects_other_guild():
    link = "https://discord.com/channels/111/222/333"
    message = SimpleNamespace(attachments=[], guild=SimpleNamespace(id=999))
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
    interaction = SimpleNamespace(command=bot.hash_image_command, guild_id=111, response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
    before = list(bot.known_hashes)

    with patch.object(bot.bot, "get_channel", return_value=channel):
        asyncio.run(bot.hash_image_command.callback(interaction, link))

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.color == discord.Color.red()
    assert "another server" in embed.description
    assert bot.known_hashes == before


def test_leaves_only_other_servers():
    home = SimpleNamespace(id=1, name="home", leave=AsyncMock())
    other = SimpleNamespace(id=2, name="other", leave=AsyncMock())
    with patch.object(bot, "GUILD_ID", 1):
        asyncio.run(bot.on_guild_join(home))
        asyncio.run(bot.on_guild_join(other))
    home.leave.assert_not_awaited()
    other.leave.assert_awaited_once()


def _gated_message():
    author = SimpleNamespace(id=123, mention="<@123>")
    channel = SimpleNamespace(send=AsyncMock(), mention="<#9>")
    return SimpleNamespace(jump_url="https://discord.com/channels/1/9/2", forward=AsyncMock(), author=author, channel=channel, guild=SimpleNamespace(id=1), delete=AsyncMock())


@patch.object(bot, "trusted_users", set())
def test_gate_removes_post_from_low_activity_user():
    message = _gated_message()
    message.channel.mention = "<#9>"
    mod_channel = SimpleNamespace(send=AsyncMock())
    with patch.object(bot, "count_user_messages", AsyncMock(return_value=bot.MIN_MESSAGES)), \
            patch.object(bot.bot, "get_channel", return_value=mod_channel):
        assert asyncio.run(bot.gate_low_activity_post(message)) is True
    embed = mod_channel.send.return_value.edit.await_args.kwargs["embed"]
    assert embed.title == "Post removed"
    assert "101" in embed.description
    message.forward.assert_awaited_once_with(mod_channel)
    message.delete.assert_awaited_once()
    assert "<@123>" in message.channel.send.await_args.args[0]


@patch.object(bot, "trusted_users", set())
def test_gate_trusts_active_user_and_skips_next_search():
    message = _gated_message()
    count = AsyncMock(return_value=bot.MIN_MESSAGES + 1)
    with patch.object(bot, "count_user_messages", count):
        assert asyncio.run(bot.gate_low_activity_post(message)) is False
        assert asyncio.run(bot.gate_low_activity_post(message)) is False
    count.assert_awaited_once()  # the second post uses the trusted set
    message.delete.assert_not_awaited()


@patch.object(bot, "trusted_users", set())
def test_gate_keeps_post_when_count_unknown():
    message = _gated_message()
    message.jump_url = "link"
    mod = SimpleNamespace(send=AsyncMock())
    count = AsyncMock(return_value=None)
    with patch.object(bot, "count_user_messages", count), patch.object(bot.asyncio, "sleep", AsyncMock()), patch.object(bot.bot, "get_channel", return_value=mod):
        assert asyncio.run(bot.gate_low_activity_post(message)) is False
    message.delete.assert_not_awaited()
    assert count.await_count == 2
    embed = mod.send.await_args.kwargs["embed"]
    assert "link" in embed.description
    assert embed.title == "Message count unavailable"
    message.forward.assert_awaited_once_with(mod)


@patch.object(bot, "trusted_users", set())
def test_gate_retries_search():
    message = _gated_message()
    count = AsyncMock(side_effect=[None, 101])
    with patch.object(bot, "count_user_messages", count), patch.object(bot.asyncio, "sleep", AsyncMock()):
        assert asyncio.run(bot.gate_low_activity_post(message)) is False
    assert message.author.id in bot.trusted_users


@patch.object(bot, "tracked_users", {})
def test_multiple_watch_hits():
    a, b = map(imagehash.hex_to_hash, ["ffff0000ffff0000", "0000000000000000"])
    message = _gated_message()
    message.guild.id = bot.GUILD_ID
    message.channel.id = 1
    message.channel.name = "test"
    message.author.bot = False
    message.created_at = datetime.now(timezone.utc)
    forward = AsyncMock(return_value=(None, True))
    with patch.object(bot, "known_hashes", [a, b]), patch.object(bot, "send_alert", forward), patch.object(bot, "hash_attachment", AsyncMock(side_effect=[a, a, b, b])):
        for size, expected in [(1, 1), (2, 2), (1, 2)]:
            message.attachments = range(size)
            asyncio.run(bot.on_message(message))
            assert forward.await_count == expected
    assert bot.tracked_users[123].hash_alerts == {a, b}


def test_load_state_rejects_bad_gated_channels():
    path = _state_path()
    with open(path, "w") as f:
        json.dump({"gated_channel_ids": "426286617595215872"}, f)
    cfg, _ = bot.load_state(path)
    assert cfg["gated_channel_ids"] == bot.DEFAULT_CONFIG["gated_channel_ids"]


def _command(name, *args, guild=None, color=discord.Color.blue()):
    command = bot.tree.get_command(name)
    if name != "about":
        assert command.default_permissions.manage_guild
    send = AsyncMock()
    interaction = SimpleNamespace(command=command, guild=guild, guild_id=1, response=SimpleNamespace(send_message=send, defer=AsyncMock()),
                                  followup=SimpleNamespace(send=send))
    asyncio.run(command.callback(interaction, *args))
    assert send.await_count
    assert all(call.kwargs["embed"].color == color for call in send.await_args_list)
    assert all(call.kwargs["ephemeral"] for call in send.await_args_list)
    assert all(call.kwargs["embed"].title == name.replace("-", " ").capitalize() for call in send.await_args_list)
    return [call.kwargs["embed"].description for call in send.await_args_list]


@patch.object(bot, "tracked_users", {})
@patch.object(bot, "known_hashes", [])
def test_moderator_commands():
    user = SimpleNamespace(id=1, mention="<@1>")
    record = UserRecord("test", strikes=3, alerted=True)
    record.activity.append(("photos", datetime.now(timezone.utc)))
    bot.tracked_users.update({1: record, 2: UserRecord("other")})
    assert "**Tracked users** \u00b7 2" in _command("status")[0]
    assert "**Strikes** \u00b7 3 / 12" in _command("strikes", user)[0]
    assert "#photos" in _command("strikes", user)[0]
    _command("reset-strikes", user, color=discord.Color.green())
    assert set(bot.tracked_users) == {2}
    assert not record.alerted
    assert "no record" in _command("strikes", user)[0]


@patch.object(bot, "trusted_users", {123})
@patch.dict(bot.config)
def test_change_min_messages():
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "config.json")
        with patch.object(bot, "CONFIG_PATH", path):
            _command("set-min-messages", 200, color=discord.Color.green())
        assert bot.load_state(path)[0]["min_messages"] == 200
    assert not bot.trusted_users
    assert "**Messages required** \u00b7 201" in _command("settings")[0]
    message = _gated_message()
    with patch.object(bot, "count_user_messages", AsyncMock(return_value=200)), patch.object(bot, "send_alert", AsyncMock(return_value=(None, True))):
        assert asyncio.run(bot.gate_low_activity_post(message))


@patch.object(bot, "tracked_users", {})
def test_remove_one_exact_hash():
    hashes = [imagehash.hex_to_hash(f"{i:016x}") for i in range(120)]
    first, second = hashes[:2]
    record = UserRecord("test", hash_alerts={first, second})
    bot.tracked_users[1] = record
    with tempfile.TemporaryDirectory() as folder, patch.object(bot, "known_hashes", hashes):
        path = os.path.join(folder, "config.json")
        with patch.object(bot, "CONFIG_PATH", path):
            pages = _command("list-hashes")
            assert len(pages) == 2
            assert all(len(page) <= 2000 for page in pages)
            _command("remove-hash", str(first), color=discord.Color.green())
            assert "cannot find" in _command("remove-hash", str(first), color=discord.Color.red())[0]
        assert record.hash_alerts == {second}
        assert len(hashes) == 119
        assert bot.load_state(path)[1] == hashes


@patch.dict(bot.config, gated_channel_ids=[5], mod_channel_id=8)
def test_permission_report():
    permissions = discord.Permissions.all()
    permissions.manage_messages = False
    channel = SimpleNamespace(mention="<#5>", permissions_for=lambda member: permissions)
    guild = SimpleNamespace(me=object(), get_channel={5: channel}.get)
    report = _command("test-permissions", guild=guild, color=discord.Color.red())[0]
    assert "Missing manage messages" in report
    assert "Channel 8 is missing" in report


def test_alert_order():
    events = []

    async def send(embed, allowed_mentions):
        events.append(embed.title)
        await asyncio.sleep(0)
        return AsyncMock()

    async def post(name):
        message = _gated_message()

        async def forward(channel):
            events.append(f"Forward {name}")

        message.forward = forward
        await bot.send_alert(message, discord.Embed(title=name, description="Test"))

    async def run():
        await asyncio.gather(post("A"), post("B"))

    with patch.object(bot.bot, "get_channel", return_value=SimpleNamespace(send=send)), patch.object(bot, "alert_lock", asyncio.Lock()):
        asyncio.run(run())
    assert events == ["A", "Forward A", "B", "Forward B"]


@patch.object(bot, "trusted_users", set())
def test_gate_deletion_failure():
    message = _gated_message()
    message.delete.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
    mod = AsyncMock()
    with patch.object(bot, "count_user_messages", AsyncMock(return_value=4)), patch.object(bot.bot, "get_channel", return_value=mod), patch.object(bot.log, "exception"):
        assert not asyncio.run(bot.gate_low_activity_post(message))
    embed = mod.send.return_value.edit.await_args.kwargs["embed"]
    assert "could not remove" in embed.title
    assert message.jump_url in embed.description
    message.channel.send.assert_not_awaited()


@patch.dict(bot.config, bot_log_channel_id=12, ban_log_channel_id=13)
def test_honeypot_alert():
    message = _gated_message()
    message.guild.id = bot.GUILD_ID
    message.author.bot = True
    message.channel.id = 12
    message.embeds = [discord.Embed(description="Triggered honeypot channel")]
    ban = AsyncMock()
    with patch.object(bot.bot, "get_channel", side_effect={13: ban}.get):
        asyncio.run(bot.on_message(message))
    ban.send.assert_not_awaited()
    message.forward.assert_awaited_once_with(ban)


def test_watch_alert_lists_new_hashes():
    message = _gated_message()
    mod = AsyncMock()
    hashes = {imagehash.hex_to_hash("ffff0000ffff0000"), imagehash.hex_to_hash("0000000000000000")}
    with patch.object(bot.bot, "get_channel", return_value=mod):
        asyncio.run(bot.handle_watch_hit(message, UserRecord("test"), hashes))
    embed = mod.send.await_args.kwargs["embed"]
    assert embed.title == "Watched image detected"
    assert all(str(h) in embed.description for h in hashes)
    message.forward.assert_awaited_once_with(mod)


@patch.dict(bot.config, gated_channel_ids=[])
@patch.object(bot, "tracked_users", {1: UserRecord("alex")})
@patch.object(bot, "known_hashes", [imagehash.hex_to_hash("ffff0000ffff0000")])
@patch.object(bot, "save_state")
def test_command_style(save):
    green, red = discord.Color.green(), discord.Color.red()
    channel = SimpleNamespace(id=5, mention="<#5>", permissions_for=lambda me: discord.Permissions.all())
    guild = SimpleNamespace(me=object(), get_channel=lambda i: channel if i else None)
    assert "**Source code**" in _command("about")[0]
    assert "\n\n**Strike limit**" in _command("status")[0]
    _command("set-threshold", "strike", 0, color=red)
    _command("set-threshold", "hash", 5, color=green)
    with patch.object(bot.cleanup_tracked_hashes, "change_interval"):
        _command("set-sweep-interval", 10, color=green)
    for kind in ("mod", "bot_log", "ban_log"):
        _command("set-channel", kind, channel, color=green)
    _command("test-permissions", guild=guild, color=green)
    _command("gated-channel", "add", color=red)
    _command("gated-channel", "add", channel, color=green)
    _command("gated-channel", "add", channel)
    _command("gated-channel", "list")
    _command("gated-channel", "remove", channel, color=green)
    _command("gated-channel", "remove", channel)
    _command("hash-image", "invalid", color=red)
    source = SimpleNamespace(guild=SimpleNamespace(id=1))
    channel.fetch_message = AsyncMock(return_value=source)
    with patch.object(bot.bot, "get_channel", return_value=channel), patch.object(bot, "add_message_hashes", AsyncMock(side_effect=[1, 0])):
        _command("hash-image", "https://discord.com/channels/1/5/6", color=green)
        _command("hash-image", "https://discord.com/channels/1/5/6")
    _command("clear-hashes", color=green)
    _command("list-hashes")
    _command("purge", color=green)
    _command("purge")
    _command("clear-hashes")
    bot.config["gated_channel_ids"] = list(range(150))
    assert len(_command("test-permissions", guild=guild, color=red)) > 1


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("ok")
