# Telegram announcements

When an editor publishes a post, the app can post an announcement (title, excerpt, link) to a Telegram channel. This is optional and off by default.

## How it works

- Publishing (`blog/workflow.py: publish`) only writes an entry to the outbox (`core/outbox.py`), in the same transaction. It never waits for Telegram and never fails because of it.
- The worker sends it. It is the only container that is given the bot token. Before sending, it checks again that the post is still published and has not been announced (`_deliver_telegram_announcement`).
- `blog/services/telegram.py` — `announce(post, link)` sends one plain-text message via [`python-telegram-bot`](https://docs.python-telegram-bot.org/), with short time limits. Markup in a title or excerpt is shown as typed.
- The link is built from `ACCOUNT_EMAIL_ORIGIN`, the configured address of the site, never from a request. Without it nothing is sent.
- Each post is announced at most once, also after unpublishing and publishing again.

What happens when it fails:

| Outcome | What follows |
|---|---|
| Not configured, or the post is no longer published | Skipped, nothing is sent |
| Telegram was not reached, or refused the message | Tried again later, a limited number of times, then marked as failed |
| The answer never came, so the message may or may not be in the channel | Marked as unclear and **not** repeated: a second announcement cannot be taken back quietly |

Failed and unclear announcements are listed in the admin (Outbox events), named in the worker's log, and handled with `manage.py outbox_dispatch --retry` or `--settle`: see section 6 of [operations-security.md](docs/security/operations-security.md).

## Setup

1. Message [@BotFather](https://t.me/BotFather) on Telegram, run `/newbot`, and copy the token it gives you (looks like `123456789:AAF...`).
2. Add the bot as an **admin** of the target channel (Channel → Administrators → Add Admin). Without admin rights the bot can't post.
3. Get the channel identifier — either its public `@username` (if it has one) or its numeric chat ID (if private; e.g. via a bot like `@userinfobot` or the `getUpdates` API).
4. Set the values in your local `.env` (never in `.env.example` — that file is committed and must stay blank). The link needs an address that your readers can open:

   ```
   TELEGRAM_BOT_TOKEN=123456789:AAF...
   TELEGRAM_CHANNEL_ID=@yourchannel
   ACCOUNT_EMAIL_ORIGIN=https://<your site>
   ```

   The token can be a file instead: `TELEGRAM_BOT_TOKEN_FILE`.
5. Recreate the worker: `docker compose up -d worker`. Publish a post to confirm the announcement lands in the channel.

## Disabling

Leave `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHANNEL_ID` unset (the default) — publishing works exactly as before, with no Telegram calls made.

## Notes / limitations

- One-way only: this sends announcements out, it does not run a bot that listens for commands/updates (no polling, no webhook).
- Only publishing announces. Approving and the other transitions do not.
- The dashboards show whether a post was announced, not why it was not.
