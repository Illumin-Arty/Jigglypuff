[![Tested on Python 3.12](https://img.shields.io/badge/Tested%20-Python%203.12-blue.svg?logo=python&style=flat-square)](https://www.python.org/downloads)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

# Jigglypuff

A Discord music bot that plays YouTube and YouTube Music links in a voice
channel.

## Description

Jigglypuff accepts a YouTube / YouTube Music link (video, playlist, or album)
or a song name, builds a queue, and streams the audio into your Discord voice
channel.

Audio is resolved directly from YouTube with `yt-dlp` — the same link you paste
is the source that gets streamed, so there is no metadata-to-search matching
step and no third-party music API.

> **Use responsibly:** stream only content you have the rights to play and
> respect the YouTube Terms of Service.

## Architecture

Jigglypuff runs as a single Python process on your PC. Discord sends slash
commands and message-command interactions to the bot. The bot reads the
YouTube/YouTube Music link, builds a queue with `yt-dlp`, and pipes the resolved
audio through FFmpeg into the voice channel.

```mermaid
flowchart TB
    subgraph Discord["Discord Platform"]
        U["User"]
        GW["Discord Gateway / API"]
        VC["Voice Channel"]
    end

    subgraph Bot["Jigglypuff Bot Process (your PC)"]
        C["discord.Client<br/>Venom_bot.py"]
        T["CommandTree<br/>/play · message command"]
        P["parse_youtube_link<br/>video / playlist"]
        R["YouTubeResolver<br/>yt-dlp metadata + audio URL"]
        Q["GuildPlayer<br/>queue + current track"]
        B["PlayerControls<br/>Previous · Pause/Play · Next · Stop · Loop"]
        F["FFmpegPCMAudio"]
        ERR["Global Error Handler<br/>tree.error"]
        CFG[".env<br/>token · FFMPEG_PATH"]
    end

    subgraph External["External Service"]
        YT["YouTube / YouTube Music<br/>metadata + audio stream"]
    end

    U -->|"link / search / command / button"| GW
    GW -->|"interactions"| C
    C -->|"responses"| GW
    C --> T
    T --> P
    P --> R
    R <-->|"metadata + direct audio URL"| YT
    R -->|"Track objects"| Q
    T --> Q
    Q -->|"next track"| R
    Q -->|"attaches"| B
    B -->|"pause / resume / skip / previous"| Q
    Q --> F
    F -->|"PCM audio"| VC
    T -.->|"errors"| ERR
    CFG --> C
```

### Key components

| Component | Responsibility |
| --- | --- |
| `discord.Client` | Maintains the Discord Gateway connection and dispatches interactions. |
| `app_commands.CommandTree` | Registers slash commands, the message command, and routes interactions. |
| `parse_youtube_link` | Detects video and playlist links across YouTube / YouTube Music URL forms. |
| `YouTubeResolver` | Uses `yt-dlp` to read video, playlist, and search metadata, then resolves the direct audio URL for each track. |
| `GuildPlayer` | Owns the per-server queue, current track, playback history, auto-advance, pause/resume/skip. |
| `PlayerControls` | Buttons (Previous / Pause-Play / Next / Stop / Loop) attached to now-playing messages; drives the guild player and loop mode. |
| `FFmpegPCMAudio` | Decodes the resolved audio stream and sends PCM audio to Discord. |
| `tree.error` | Catches command failures and reports a friendly message. |
| `.env` | Holds the Discord token and optional paths. |
| `on_ready` | Syncs slash commands and the message command to the configured guild. |

### `/play` flow

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant D as Discord
    participant B as Bot Process
    participant Y as yt-dlp / YouTube
    participant F as FFmpeg
    participant V as Voice Channel

    U->>D: /play <YouTube link or song name>
    D->>B: Interaction
    B->>D: Defer response
    B->>Y: Read video / playlist metadata
    Y-->>B: Track list
    B->>V: Connect / move to user's channel
    B->>B: Enqueue tracks
    B->>Y: Resolve direct audio URL for current track
    Y-->>B: Audio URL + headers
    B->>F: Start FFmpegPCMAudio
    F-->>V: Stream PCM audio
    B->>D: Now playing embed
    Note over B,V: When a track ends, the next queued track starts automatically
```

## Commands

| Command | What it does |
| --- | --- |
| `/ping` | Shows the bot's latency. |
| `/join` | Joins your current voice channel. |
| `/play <query>` | Plays a YouTube / YouTube Music **video**, **playlist**, or **album** link, or searches YouTube for a song name. |
| `/queue` | Shows the current track and the next tracks in the queue. |
| `/nowplaying` | Shows details about the current track. |
| `/pause` | Pauses the current track. |
| `/resume` | Resumes a paused track. |
| `/skip` | Skips to the next queued track. |
| `/stop` | Stops playback, clears the queue, and disconnects. |
| `/disconnect` | Disconnects the bot and clears its queue. |
| `/help` | Lists all available commands. |

### Playback buttons

Every now-playing message — from `/play`, automatic track changes,
`/nowplaying`, or `/queue` — includes five buttons, so you do not need to type
a command:

| Button | Action |
| --- | --- |
| **Previous** | Returns to the previously played track. The current track is queued next, so **Next** can return to it. |
| **Pause / Resume** | Toggles pause and resume. The label and icon update to match the current state. |
| **Next** | Skips to the next queued track. |
| **Stop** | Stops playback and clears the queue and history, but keeps the bot in the voice channel. Use `/disconnect` to leave. |
| **Loop** | Cycles the mode on each click: **Loop: All** (replays the whole playlist) → **Loop: One** (repeats the current song) → **Loop** (off). |

**Stop** and **Loop** stay greyed out (disabled) whenever nothing is playing,
and become active again as soon as a track starts. Paused playback still counts
as active.

**Next** and **Previous** always override **Loop: One** for that one
transition, so you can skip out of a looping song.

You must be in the same voice channel as the bot to use the buttons. Each
now-playing message keeps its buttons active for up to 24 hours; buttons on
messages from before a bot restart stop working.

### Accepted links

```text
https://www.youtube.com/watch?v=<video-id>
https://music.youtube.com/watch?v=<video-id>
https://youtu.be/<video-id>
https://www.youtube.com/shorts/<video-id>
https://www.youtube.com/playlist?list=<playlist-id>
https://music.youtube.com/playlist?list=<playlist-id>
```

A `watch` link that also contains a `list` parameter is treated as a **single
video** (the song you shared). To queue the whole playlist, use a `playlist`
link.

You can also use search text instead of a link:

```text
/play despacito
/play blinding lights the weeknd
```

### Play a link from an existing message

Right-click a message containing a YouTube/YouTube Music link, open **Apps**,
and choose **Play YouTube link**. This works without the Message Content intent.

### Optional: auto-play pasted links

Set `AUTO_PLAY_LINKS=1` in `.env` if you want any YouTube/YouTube Music link
posted in chat to be queued automatically. This requires enabling the **Message
Content** intent for your bot in the Discord Developer Portal. To limit it to
one channel, also set `AUTO_PLAY_CHANNEL_ID`.

If auto-play is enabled but the Message Content intent is not enabled in the
portal, Discord will reject the bot login.

## Requirements

- Python **3.10 or newer** (tested on Python 3.12)
- [FFmpeg](https://ffmpeg.org/download.html) installed and available on `PATH`
- A Discord application/bot token
- Internet access to YouTube

Python dependencies:

- `discord.py`
- `python-dotenv`
- `PyNaCl` (required by Discord for voice connections)
- `yt-dlp` (metadata + audio stream resolution)

## Getting Started

### 1. Install Python dependencies

From the `Jigglypuff` folder:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell blocks the activation script, run this once in the current
terminal and try again:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

### 2. Install FFmpeg

On Windows, the easiest option is Winget:

```powershell
winget install --id Gyan.FFmpeg -e
```

After installing, **open a new terminal** and verify it works:

```powershell
ffmpeg -version
```

If FFmpeg is installed somewhere but not on `PATH`, set `FFMPEG_PATH` in `.env`.

### 3. Configure `.env`

Copy `.env.example` to `.env` and fill in your values:

```dotenv
BOT_TOKEN=your_bot_token_here
GUILD_ID=your_discord_server_id

# Optional
# FFMPEG_PATH=C:\ffmpeg\bin\ffmpeg.exe
# AUTO_PLAY_LINKS=0
# AUTO_PLAY_CHANNEL_ID=123456789012345678
# YTDLP_COOKIES_FILE=C:\path\to\cookies.txt
```

| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | Yes | Your Discord bot token. Never share or commit this. |
| `GUILD_ID` | Recommended | Your server ID. Commands sync instantly to this server. If omitted, global sync can take up to an hour. |
| `FFMPEG_PATH` | No | Full path to `ffmpeg.exe` when FFmpeg is not on `PATH`. |
| `AUTO_PLAY_LINKS` | No | Set to `1` to auto-play links posted in chat. Requires the Message Content intent. |
| `AUTO_PLAY_CHANNEL_ID` | No | Restricts auto-play to one text channel ID. |
| `YTDLP_COOKIES_FILE` | No | Optional cookies file for age-restricted or region-locked YouTube videos. |

### 4. Create and invite the bot

1. Create an application at the [Discord Developer Portal](https://discord.com/developers/applications).
2. Open **Bot**, reset/copy the token, and put it in `.env` as `BOT_TOKEN`.
3. Leave privileged intents disabled **unless** you enable
   `AUTO_PLAY_LINKS=1`; in that case enable **Message Content**.
4. Invite the bot with the `bot` and `applications.commands` scopes. The bot
   needs at least **View Channels**, **Send Messages**, **Embed Links**,
   **Connect**, and **Speak** permissions.
5. Make sure the bot's role can **Connect** and **Speak** in the voice channel
   you want to use.

### 5. Run the bot

```powershell
cd C:\Users\shubh\Desktop\Bot\Jigglypuff
.\.venv\Scripts\python.exe Venom_bot.py
```

The bot loads `.env` from its own folder, so it also works if you launch it from
another directory:

```powershell
python C:\Users\shubh\Desktop\Bot\Jigglypuff\Venom_bot.py
```

On first login you should see something like:

```text
Logged in as: YourBot#1234 (ID: 123456789012345678)
Synced 12 command(s) to guild 123456789012345678
```

## Troubleshooting

**`YouTube lookup failed`**

The link may be private, deleted, or region-locked. Try opening it in a browser
first.

**`No playable tracks were found`**

The playlist may be empty or contain only private/deleted videos. Try a
different playlist or a direct video link.

**`Could not find audio for ...`**

`yt-dlp` could not extract an audio stream. Update it:

```powershell
.\.venv\Scripts\python.exe -m pip install -U yt-dlp
```

Age-restricted or region-locked videos may need `YTDLP_COOKIES_FILE`.

**The bot joins but there is no sound**

- Check that the bot has **Speak** permission in that voice channel.
- Check the bot console for `Audio playback error` or `Could not find audio`.
- Make sure FFmpeg is installed and working.

**Slash commands do not appear**

- Check that `GUILD_ID` is the correct server ID.
- Re-invite the bot with the `applications.commands` scope.
- Restart the bot and wait a moment.

**Login fails with `PrivilegedIntentsRequired`**

You enabled `AUTO_PLAY_LINKS=1` but did not enable **Message Content** in the
Discord Developer Portal. Enable it there, or set `AUTO_PLAY_LINKS=0`.

## Limitations

- Audio comes from YouTube / YouTube Music through `yt-dlp`; availability is
  subject to YouTube restrictions, age gates, and region locks.
- Playlists are capped at **200 tracks** per request.
- A `watch?...&list=...` link plays the single video, not the whole playlist.
- There is currently no volume or seek command.
- Stop and Loop are available through the message buttons only (no slash command).
- Each guild has one queue/player.
- Playback history keeps the last 50 tracks per session.
- Buttons on messages from before a bot restart stop working.
- Auto-play from pasted links is disabled by default because it requires a
  privileged Discord intent.

## Project Structure

```text
Bot/
└── Jigglypuff/
    ├── Venom_bot.py       # The current bot
    ├── .env               # Local secrets (never commit)
    ├── .env.example       # Template
    ├── requirements.txt
    └── README.md
```

The root-level `bot2.py`, `test.py`, and `test2.py` files are older experiments.
The maintained bot is `Jigglypuff/Venom_bot.py`.

## Features

- Plays YouTube / YouTube Music **videos, playlists, and albums**, or a song
  name search.
- Per-guild queue with automatic advancement.
- **Previous / Pause-Play / Next / Stop / Loop** buttons on every now-playing message.
- Loop the current song or the entire playlist from the buttons.
- `/queue`, `/nowplaying`, `/pause`, `/resume`, and `/skip`.
- A **Play YouTube link** message command.
- Optional auto-play for posted links.
- Direct `yt-dlp` audio streaming with FFmpeg.

## Security

- Never commit `.env` or share your Discord token.
- If the token is exposed, reset it in the Discord Developer Portal.
- A `YTDLP_COOKIES_FILE` contains account cookies; treat it as a secret.
- Use the bot only with content you have the rights to play, and respect the
  YouTube Terms of Service.
- The included `.gitignore` excludes `.env`, virtual environments, and Python
  cache files.

## Built With

- Python
- [discord.py](https://github.com/Rapptz/discord.py)
- [python-dotenv](https://github.com/theskumar/python-dotenv)
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- [FFmpeg](https://ffmpeg.org/)
- [PyNaCl](https://pynacl.readthedocs.io/)

## Authors

- Animesh
- Shashwat
- Shubham
- Kshir

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE).
