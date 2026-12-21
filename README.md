# Beast Coin Bot

The bot watches for image spam. A user can post the same picture, or a
near-identical one, many times. The bot counts these posts. After too many
repeats, the bot forwards one of the user's messages to a mod channel. A
human then reviews it.

The bot also watches for honeypot bans. When the moderation bot posts a ban
notice for a honeypot trigger, this bot forwards that notice to a ban log
channel.

The bot can delete posts in gated channels. The bot does not ban users.

## How it works

### Image spam detection

- The bot fingerprints every image posted in the server. It downloads a
  small copy of each image from Discord, not the full file. This fingerprint is
  a "perceptual hash." The hash matches visually similar images, even after
  a resize or a small edit.
- A repost of a matching image counts as a strike for that user.
- After a user reaches the strike limit, the bot forwards their message to
  the mod channel.
- At each sweep, the bot removes records older than the sweep interval.
  A record can stay for up to two intervals.

### Watched images

- A mod can point the bot at one known-bad post with `/hash-image` and a
  message link. The bot fingerprints each image in that post. It saves these
  fingerprints to disk.
- Any later repost of a watched image, in any channel, forwards that message
  to the mod channel. The bot alerts once per user per watched image, within
  the sweep window.
- Watched images survive restarts. `/clear-hashes` wipes them all.

### Honeypot ban forwarding

- The bot watches the bot log channel for moderation-bot messages.
- When a message embed contains the phrase "Triggered honeypot channel,"
  the bot forwards it to the ban log channel. The bot adds no alert.

### Gated channels

The bot checks the number of messages from the user in the server.
By default, the user needs more than 100 messages.
The bot remembers users who pass the check until a restart or a limit change.

If the count is too low, the bot tries to forward the post to the moderators.
Then the bot tries to delete the post. Give the bot Manage Messages in each gated channel.

If Discord gives no count, the bot waits two seconds. Then it tries again.
If the second check fails, the bot keeps the post. It sends a link to the mod channel.
Set the mod channel before you use this feature.

## Alerts

Give the bot Embed Links in the mod and bot log channels.
Run `/test-permissions` to check these permissions.

For the mod channel, the bot sends an alert first. Then it forwards the original message below the alert.
If the original message is missing, the bot adds a note to the alert.

- Red alerts show image spam.
- Orange alerts show new matches from the watch list.
- Yellow alerts show posts from users with too few messages.
  The bot updates the alert after it tries to remove the post.
- Blue alerts show a failed count check.

For image spam, the duration starts at the first image post in the record.
It ends at the last image post in the record.
The bot sends a separate activity report to the bot log when it clears the record.

## Commands

The bot shows each command reply only to the person who ran the command.
Green shows a successful change or a passed check.
Red shows an error or a failed check.
Blue shows information. The bot also uses blue when no change is necessary.


By default, all commands except `/about` require Manage Server.

- `/status` shows the run time, record counts, and limits.
- `/settings` shows all limits and channels.
- `/strikes user` shows the strike count and up to 10 recent image posts.
- `/reset-strikes user` clears one user's record. This includes watch alerts.
- `/list-hashes` shows the hashes on the watch list.
- `/remove-hash image_hash` removes one exact hash. Copy it from `/list-hashes`.
- `/test-permissions` checks channel permissions. It sends no test posts.
- `/gated-channel` adds, removes, or lists gated channels.
- `/set-min-messages count` sets the limit for all gated channels.
  For example, set 100 to require at least 101 messages.
- `/about`: link to this repo.
- `/purge`: clear all tracked users now.
- `/set-threshold kind:strike`: set how many matching posts trigger an alert.
- `/set-threshold kind:hash`: set how similar two images must be to count as a
  match.
- `/set-sweep-interval` sets the time in minutes between sweeps.
- `/set-channel kind:mod`: set where flagged messages get forwarded.
- `/set-channel kind:bot_log`: set where the bot's internal logs get
  mirrored, and where the bot watches for honeypot ban notices.
- `/set-channel kind:ban_log`: set where honeypot ban notices get forwarded.
- `/hash-image`: add the images in a message from this server to the watch
  list.
- `/clear-hashes`: wipe every watched image hash.

## Setup

1. Copy `.env.example` to `.env`. Fill in `DISCORD_TOKEN` and `GUILD_ID`.
2. Run `pip install -r requirements.txt`.
3. Run `python bot.py`.
4. Run `/set-channel` for the mod, bot log, and ban log channels.

The bot serves one server: the server in `GUILD_ID`. The bot leaves any other
server that adds it. Slash commands register in that server only.

Settings and watched image hashes save to `config.json`. This file survives
restarts when it sits on a mounted volume.
