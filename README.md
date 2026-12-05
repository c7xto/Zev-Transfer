<p align="center"><img src="assets/banner.svg" alt="Zev Transfer" width="900"></p>

<p align="center"><b>Copy the Telegram files listed in your MongoDB into your own channel, and keep it up to date.</b></p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="Telegram bot" src="https://img.shields.io/badge/Telegram-bot-229ED9?logo=telegram&logoColor=white">
  <img alt="MongoDB" src="https://img.shields.io/badge/MongoDB-Motor-47A248?logo=mongodb&logoColor=white">
  <img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-green">
</p>

<p align="center"><img src="assets/demo.svg" alt="Example: home screen, a transfer filling to 100%, then live sync" width="760"></p>

> The animation above shows example screens. It is not a recording.

## What it does

- **Sends missing files.** It reads the saved Telegram file IDs in your collection and posts each file to your channel.
- **Never posts twice.** Every sent file is recorded, so a restart or a second run skips what is already there.
- **Live sync.** It watches the database and posts new files as soon as they are added.
- **Survives restarts.** A transfer that a restart cuts off carries on by itself from the saved position.
- **One tidy message.** Buttons update the same message instead of sending a new one each time.
- **Handles Telegram limits.** When Telegram says "wait", it waits and then carries on, and the file is not lost.
- **Reads, never re-uploads.** It works with file IDs only. Nothing is downloaded and no server storage is used.
- **Simple screens.** One home screen, five commands, coloured buttons, and a confirmation before anything is erased.

## How it works

```mermaid
flowchart LR
    A[(Your MongoDB<br>file list)] -->|file IDs| B[Zev Transfer]
    B -->|sends through| C[Your sender bot]
    C --> D[Your Telegram channel]
    B -. remembers what was sent .-> E[(Sent history)]
```

The sender bot must be the bot that saved those file IDs. Telegram file IDs only work for the bot that owns them.

## Commands

| Command | What it does |
|---|---|
| `/start` | Home screen with live numbers |
| `/status` | Same as home, refreshed |
| `/stop` | Stops whatever is running. Your place is saved |
| `/settings` | Source, channel, sender bot and speed |
| `/help` | How it works and how to set it up |

Older command names (`/transfer`, `/monitor`, `/stats`, `/config`, `/wipe`…) still work.

## What you need

| You need | Where to get it |
|---|---|
| Python 3.11 or newer | [python.org](https://www.python.org/downloads/) |
| A bot to control the transfer | [@BotFather](https://t.me/BotFather) |
| Telegram API ID and hash | [my.telegram.org](https://my.telegram.org) → App configuration |
| A MongoDB database for the bot's own settings | [MongoDB Atlas](https://cloud.mongodb.com) (the free tier works) |
| The sender bot's token and the source MongoDB link | From the bot that saved the files |
| A Telegram channel | Add the sender bot as an admin |

## Install

```bash
git clone https://github.com/c7xto/Zev-Transfer.git
cd Zev-Transfer
pip install -r requirements.txt
cp .env.example .env      # then fill it in
python mdb.py
```

Fill in `.env`:

| Setting | Required | What it is |
|---|---|---|
| `BOT_TOKEN` | yes | Token of the bot you control the transfer with |
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | yes | From my.telegram.org |
| `MONGO_URI` | yes | Database for the bot's own settings and sent history |
| `ADMIN_ID` | no | Your Telegram user ID, which shows the admin screen |
| `STATE_MONGO_URI` | no | A separate database for the sent history (defaults to `MONGO_URI`) |
| `ENCRYPTION_KEY` | no | Needed only for "Check channel first" |
| `BOT_NAME` | no | Name shown in the bot (default `Zev Transfer`) |
| `CONTACT_LINK` | no | Your @username or a link for the Contact button (default: the author, `@meencurry`). Set it to yours |
| `PORT` | no | Health check port (default 8080) |

Then open your bot in Telegram, send `/setup`, and follow the 3 steps: **sender bot → database → channel**.
Messages that contain a token or a database link are deleted as soon as the bot has read them.

Run with Docker instead:

```bash
docker build -t zev-transfer .
docker run --env-file .env zev-transfer
```

## Using it

1. **Send missing files** posts everything that is not in the channel yet. You can pause or stop at any time, and stopping keeps your place.
2. **Live sync** keeps the channel up to date after that. Turn it on from the home screen.
3. After the bot has been offline, run **Send missing files** once to catch anything added in the meantime. Turn live sync off first, because only one job runs at a time.

**Settings → Advanced** holds the rare options:

| Option | What it does |
|---|---|
| Check channel first | Reads the channel to find files that are already there. This needs a Telegram account login |
| Start from the beginning | Rechecks every file. Nothing is posted twice |
| Erase sent history | Makes the bot forget what it sent. It asks twice |
| Run setup again | Clears the settings and asks again. Your sent history is kept |

Speed: **Safe** (5.5 s), **Normal** (3.5 s) or **Fast** (2.5 s) between sends. Fast makes Telegram ask the bot to wait more often.

## After a restart

The bot remembers what it was doing, so a server restart or crash does not lose your place.

| Before the restart | After the restart |
|---|---|
| A transfer was running | It carries on by itself from where it stopped |
| You paused it | It stays paused, and the bot asks if you want to continue |
| You stopped it | It stays stopped. Your place is still saved |
| Live sync was on | Live sync turns back on, after the transfer finishes if one was running. If the bot asked you instead, turn live sync on yourself |

The bot carries on by itself up to 3 times. If those 3 tries send nothing, it asks you on the next restart instead.

## Common problems

| Problem | Fix |
|---|---|
| The bot cannot post to the channel | Make the sender bot an admin with permission to post. The channel ID starts with `-100` |
| A file fails to send | Its file ID belongs to another bot. Use the bot that saved the files |
| Files are skipped | They are already in the sent history. Check the home screen numbers |
| New files do not appear | Turn on live sync, and check that new records go into the chosen collection |

## Keep it safe

- Never commit `.env`. It is already in `.gitignore`.
- Give the source database a **read-only** user. The bot only reads it and keeps its own records in your database.
- Database links that point to private or local addresses are refused.
- If a token or password leaks, change it right away.

## Development

```bash
pip install -r requirements-dev.txt
pytest -q
```

### Profile picture

<img src="assets/avatar/zev_transfer_preview.gif" alt="Animated Zev Transfer logo" width="120" align="right">

`assets/avatar/` holds the bot's picture: a 1280 px still, the 800x800 five-second animation, and a GIF preview.
BotFather's `/setuserpic` only takes the still. The animated version has to be uploaded by the bot's owner through the Telegram API (`photos.uploadProfilePhoto` with `bot` and `video`).

## Contact

Made by **Zev Movies**. Questions, bugs or ideas: [@meencurry](https://t.me/meencurry) on Telegram.

## Licence

[MIT](LICENSE)
