# yt2mp3

Telegram bot that downloads YouTube audio or video in its original quality (no re-encoding)
and delivers it to the chat, Dropbox, Google Drive or a local folder (admin only).
A rewrite of the old `ytpldwl` (Flask + youtube-dl + Dropbox + Pushbullet).

## Input
- **Links in the chat**: videos, shorts, YouTube Music, or whole playlists (already downloaded items are skipped).
- **Inbox playlist** (optional): videos added to it get downloaded and then moved to a "history" playlist.

## Naming and tags
Files are named from a template chosen in the wizard (`{artista} - {titulo}`,
`{artista}/{album}/{pista:02} - {titulo}`, the original YouTube title, or your own; `/` makes
subfolders). For audio, each song is identified by its fingerprint (AcoustID → MusicBrainz:
artist, album, year, track, Cover Art Archive cover); when there is no confident match, YouTube's
data is used instead. Tags are written with mutagen: the audio is never re-encoded.

## Setup
1. `cp .env.example .env` and fill in `TELEGRAM_TOKEN` (from @BotFather) and `ADMIN_IDS`
   (write to the bot and it will tell you your ID).
2. `./run.sh` (it creates the venv on first run). `.tg-service` keeps it running.
3. In Telegram: `/start` runs the setup wizard. Nothing is processed until you activate it.

Optional:
- **ffmpeg** in PATH or `~/.local/bin`: needed for cover art and tags, and to merge HD video.
  Without it, audio comes out as plain m4a and video in a single low-quality file.
- **Dropbox**: create an app at https://www.dropbox.com/developers/apps (Scoped, App folder or
  Full Dropbox, with the `files.content.write` permission) and set `DROPBOX_APP_KEY`.
  Only the key is needed (PKCE).
- **Google (Drive and/or YouTube playlists)**: in Google Cloud, enable *YouTube Data API v3* and
  *Google Drive API*, set up the OAuth consent screen (External) and **publish it to production**
  (otherwise tokens expire every 7 days; for personal use you just get an "unverified app"
  warning). Create an OAuth client of type **TVs and Limited Input devices** and set
  `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.
- **AcoustID**: `ACOUSTID_KEY` (the *application* key, from https://acoustid.org/new-application)
  and `fpcalc` (Chromaprint) in PATH or `~/.local/bin`.
- **Cookies** (`COOKIES_FILE`): only if YouTube starts asking "confirm you're not a bot".

## Commands
`/estado` `/config` `/revisar` `/cancelar` `/pausa` `/reanudar` `/desconectar` `/ayuda`

## Development
`.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest -q`

Data (SQLite, encryption key for credentials, logs) lives in `data/`. yt-dlp updates itself
every day and the bot restarts when idle.
