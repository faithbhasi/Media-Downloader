# Media Downloader

A self-hosted dashboard that downloads movies **straight onto your NAS** and files them by language, from:

- **Telegram** — search your movie bot or every channel you've joined, press a button (or switch on auto-download) and the file is saved. Paste a `t.me/...` message link and it downloads that message's file.
- **Web links** — paste a direct file link (`https://host/movie.mkv`) or a page that embeds a video. Direct files are streamed and resumed; pages and streaming sites go through [yt-dlp](https://github.com/yt-dlp/yt-dlp), which understands a very large number of sites.

```
/media/movies/Malayalam/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv
/media/movies/Tamil/Vikram (2022)/Vikram (2022).mkv
/media/movies/English/Dune (2021)/Dune (2021).mkv
```

That layout works as-is as a Jellyfin or Plex movie library (one library per language folder, or one library over the whole thing).

> Only download things you have the right to have. The app doesn't bypass DRM or paywalls; what you fetch with it is your responsibility.

## What it does

- **Login page:** single admin user/password from `.env`; the Telegram session is only reachable after that.
- **Paste link:** the search bar's third mode (a pasted `http(s)://` link works in any mode). Direct files resume after a dropped connection; sites are handled by yt-dlp (first video of a page/playlist, best quality, merged to `.mkv`).
- **Web Telegram:** chat list, message view, send messages, and press bots' inline buttons (most movie bots answer with a list of buttons).
- **Search bar:**
  - *Ask bot* sends your query to the bot set in Settings and opens that chat so you see its replies.
  - *Search chats* searches video and file messages across every chat, group and channel you've joined.
  - *Paste link* downloads from a URL or `t.me` link.
- **Download to NAS** on any video, with an optional language override. Downloads run in a queue with progress, speed and ETA.
- **Reliable downloads:**
  - Connection drops are retried with back-off (`MAX_ATTEMPTS`) and **resume where they stopped** — Telegram downloads continue from the last chunk, web downloads use HTTP Range.
  - Telegram rate limits (`FloodWait`) are waited out; if Telegram disconnects, running downloads wait for it to reconnect.
  - After a restart, anything that was in flight goes back in the queue and resumes from its partial file.
  - Free space is checked before a download starts, and the final size is verified.
  - Finished files are copied to a hidden temp name and renamed into place, so Jellyfin/Plex never see half a movie, and two downloads of the same film never overwrite each other.
- **Auto-download:** switch it on for a chat (e.g. your movie bot) and every video that arrives there downloads and gets sorted with no clicks. A minimum size skips trailers and samples.
- **Language sorting.** Three methods are tried in an order you choose:
  1. **Filename/caption:** "Malayalam", "Tamil", "Hindi", "Telugu", "Kannada", "Eng", and so on. Subtitle mentions ("English Subs", "ESub", "Subtitles: English") are ignored.
  2. **Audio track:** the language tag inside the file, read with `ffprobe`.
  3. **TMDB:** the film's original language (optional, needs a free TMDB key).

  If nothing matches, the file goes to `Unsorted/`. You can move any finished movie to another language folder from the Downloads page.
- **Library:** what's on the NAS, grouped by language.

## Setup

### 1. Get Telegram API keys (only for Telegram downloads)
Go to <https://my.telegram.org> → **API development tools** → create an app (any name). Copy the **api_id** and **api_hash**.

> This logs in as **your user account**, not a bot. Bots can only download files up to 20 MB, and movies are much bigger. User accounts can download files up to 2 GB (4 GB with Premium).

Skip this step if you only want web links; leave `TG_API_ID`/`TG_API_HASH` empty.

### 2. Configure
```bash
cp .env.example .env
nano .env        # set ADMIN_PASSWORD, SECRET_KEY, TG_API_ID, TG_API_HASH
mkdir -p data    # the container user (PUID/PGID) must be able to write here
```
**Where movies are saved** is set in the dashboard under **Settings → Where movies are saved**, so you don't need to mount anything:

- **Network share (SMB):** enter the NAS address, share name, an optional folder inside it, and a username and password. Press **Test connection**, then **Save location**. The app signs in to the share itself, and it only saves the location once it has connected and written a test file. The password is stored encrypted in `./data` (keyed to `SECRET_KEY`) and is never sent back to the browser. On TrueNAS, use an SMB share with a user that has write access.
- **Folder on the Docker host:** the old way. Set `NAS_MOVIES_PATH` in `.env` to a folder on the Docker VM (for example where you mounted the NAS yourself), and `PUID`/`PGID` to the user that owns it.

**Staging area.** Downloads are staged in `./data/incoming` on the Docker VM, then copied to the NAS when they finish, so the VM needs enough free disk for the movies being downloaded at once. With "Folder on the Docker host" you can avoid the copy by setting `INCOMING_DIR=/media/movies/.incoming`, so staging happens on the NAS itself (hidden folders are ignored by Jellyfin/Plex and by the Library page).

If you change `SECRET_KEY` later, re-enter the share password in Settings.

### 3. Run
```bash
docker compose up -d --build
docker compose logs -f
```
Open `http://<docker-host>:8081` (or whatever `HOST_PORT` is in `.env`), sign in, then (for Telegram) connect: enter your phone number, the code Telegram sends to your app, and your 2-step verification password if you use one. The session is stored in `./data/telegram.session`, so this is a one-time step.

### 4. First use
- **Web link:** choose **Paste link** (or just paste a URL into the search bar), press Search, and watch it on **Downloads**.
- **Telegram:**
  1. **Settings → Search bot:** enter your movie bot's username (e.g. `@SomeMovieBot`). Start the bot once in your normal Telegram app if you never have.
  2. Type a movie name in the search bar and press **Search**. The bot chat opens and its reply appears.
  3. Press the bot's buttons as you normally would. When the file arrives, press **Download to NAS**, or switch on **Auto-download videos** in the chat header so it happens automatically from then on.
- When a file finishes, Downloads shows its final NAS path and the language it detected (hover the chip to see how).

## Settings reference

| Setting | Default | Notes |
|---|---|---|
| Path template | `{language}/{title} ({year})/{title} ({year}){ext}` | `({year})` is dropped cleanly when the year is unknown. Only `{language}`, `{title}`, `{year}`, `{ext}` are allowed; anything else is rejected when you save |
| Detection order | filename → audio → TMDB | Untick a method to skip it; untick all to always use the fallback folder |
| Min auto size | 100 MB | Auto-download only |
| Downloads at once | 2 | 1–5 |
| Unknown language folder | `Unsorted` | |
| Non-video files | `_Other files` | |

Environment-only options: `INCOMING_DIR`, `MAX_ATTEMPTS`, `RETRY_BASE_SECONDS`, `TG_WAIT_SECONDS`, `YTDLP_MAX_HEIGHT`, `YTDLP_FORMAT` (see `.env.example`).

## Security notes
- Anyone who can sign in to this dashboard can read and send messages as your Telegram account, and make the server fetch any URL it can reach. Use a strong `ADMIN_PASSWORD` (the app refuses the example one) and keep it on your LAN or behind Tailscale or a VPN. Don't port-forward it.
- If you put it behind an HTTPS reverse proxy, set `COOKIE_SECURE=true`.
- `./data/telegram.session` is effectively a logged-in Telegram device. Protect it like a password. You can revoke it any time in Telegram → Settings → Devices.

## Troubleshooting
- **Container exits with "Permission denied" on `/data`:** `mkdir -p data && chown <PUID>:<PGID> data` on the host.
- **"NAS unreachable" pill (network share):** hover it for the reason, or click it to open Settings and press **Test connection**. The usual causes are a wrong password, a share name typo, or the NAS being off. Use the NAS's IP address: names like `nas.local` often don't resolve inside Docker.
- **"NAS not writable" pill (folder on the Docker host):** the container user can't write to `/media/movies`. Check `NAS_MOVIES_PATH`, `PUID`/`PGID` and the folder's permissions.
- **"Not enough free space":** the check covers both the staging folder and the NAS share. Free some space and press Retry; the partial file is kept and resumed.
- **Downloads are slow:** Telegram limits per-connection speed. `cryptg` is included to keep CPU from being the bottleneck. Raising "Downloads at once" helps when several files are queued.
- **The wrong language was picked:** use the "Move to…" dropdown on the download, or change the detection order. Multi-audio releases use the file's *default* audio track.
- **A bot sends links instead of files:** link buttons open in your browser. Only files sent into the chat can be downloaded — or paste the link into **Paste link**.
- **A site link fails with "Unsupported URL" / "Sign in":** yt-dlp doesn't know that site, or it needs an account. Direct file links always work. Keep yt-dlp current by rebuilding the image (`docker compose build --pull`), since sites change often.
- **A failed download keeps its partial file** so Retry can resume it; removing the entry (✕) deletes the partial file too.

## Development and tests
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt     # needs ffmpeg/ffprobe on PATH
python -m pytest
```
The suite (no internet or Telegram account needed) runs the real app against a local web server that supports Range requests, drops connections on demand and serves a page with an embedded video, plus a fake Telethon client for the Telegram path. It covers the API, language/title detection, path building, the download queue (retry, resume, cancel, restart recovery), and a real yt-dlp download.

## Project layout
```
app/main.py        FastAPI routes + auth
app/tg.py          Telegram client (Telethon): login, chats, search, buttons, resumable download, auto-download hook
app/web.py         Web links: direct-file streaming with resume, yt-dlp for sites, t.me link parsing
app/downloader.py  Download queue, retry/resume/cancel, progress, move between language folders
app/sorter.py      Title/year (guessit), language detection, NAS path building, safe move onto the NAS
app/db.py          SQLite (settings + downloads), with in-place migrations for older databases
app/static/        Dashboard UI (plain HTML/CSS/JS, no build step)
tests/             pytest suite
```
