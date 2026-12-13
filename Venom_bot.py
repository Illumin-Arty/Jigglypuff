import asyncio
import collections
import itertools
import logging
import os
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv

# Load .env from the script folder so the bot works no matter which
# directory it is launched from.
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE if ENV_FILE.is_file() else None)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("venom-bot")

GUILD_ID = os.getenv("GUILD_ID")
BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()

MAX_PLAYLIST_TRACKS = 200


def _env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str) -> int | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        logger.warning("%s must be an integer; ignoring it.", name)
        return None


AUTO_PLAY_LINKS = _env_flag("AUTO_PLAY_LINKS")
AUTO_PLAY_CHANNEL_ID = _env_int("AUTO_PLAY_CHANNEL_ID")

# This bot only uses slash/message commands. No privileged intents are needed
# unless AUTO_PLAY_LINKS is enabled, in which case the Message Content intent
# must also be enabled in the Discord Developer Portal.
intents = discord.Intents.default()
intents.voice_states = True
if AUTO_PLAY_LINKS:
    intents.message_content = True


# ---------------------------------------------------------------------------
# YouTube / YouTube Music link parsing
# ---------------------------------------------------------------------------

YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)
YOUTUBE_PLAYLIST_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?youtube\.com/playlist\?"
    r"(?:[^#\s]*&)?list=([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
YOUTUBE_VIDEO_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?youtube\.com/"
    r"(?:watch\?(?:[^#\s]*&)?v=|shorts/|embed/|live/|v/)"
    r"([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)
YOUTU_BE_RE = re.compile(
    r"(?:https?://)?youtu\.be/([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)
YOUTUBE_LIST_RE = re.compile(r"[?&]list=([A-Za-z0-9_-]+)", re.IGNORECASE)

UNAVAILABLE_TITLES = {
    "[Private video]",
    "[Deleted video]",
    "Private video",
    "Deleted video",
}


def parse_youtube_link(value: str) -> tuple[str, str] | None:
    """Return ("video", id) or ("playlist", id) when the text contains a
    YouTube / YouTube Music link, otherwise None."""
    if not YOUTUBE_URL_RE.search(value):
        return None

    match = YOUTUBE_PLAYLIST_RE.search(value)
    if match is not None:
        return "playlist", match.group(1)

    match = YOUTUBE_VIDEO_RE.search(value) or YOUTU_BE_RE.search(value)
    if match is not None:
        return "video", match.group(1)

    match = YOUTUBE_LIST_RE.search(value)
    if match is not None:
        return "playlist", match.group(1)

    return None


def video_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def playlist_url(playlist_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def format_duration(seconds: int) -> str:
    minutes, seconds = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


# ---------------------------------------------------------------------------
# yt-dlp metadata + audio stream resolution
# ---------------------------------------------------------------------------

FORWARD_HEADERS = {"User-Agent", "Accept", "Accept-Language", "Referer", "Origin"}


@dataclass(slots=True)
class Track:
    title: str
    artists: str
    duration: int
    url: str
    thumbnail: str | None = None
    requester: str | None = None


class YouTubeError(Exception):
    """Raised when metadata cannot be resolved from YouTube."""


class StreamResolutionError(Exception):
    """Raised when a playable audio stream cannot be found."""


def _pick_thumbnail(info: dict[str, Any]) -> str | None:
    thumbnails = info.get("thumbnails") or []
    if thumbnails:
        return thumbnails[-1].get("url")
    return info.get("thumbnail")


def _safe_duration(info: dict[str, Any]) -> int:
    try:
        return max(0, int(info.get("duration") or 0))
    except (TypeError, ValueError):
        return 0


def resolve_ffmpeg_executable() -> str | None:
    """Return a usable ffmpeg path from FFMPEG_PATH or PATH."""
    raw = (os.getenv("FFMPEG_PATH") or "ffmpeg").strip().strip('"') or "ffmpeg"

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute() and (os.sep in raw or (os.altsep and os.altsep in raw)):
        candidate = BASE_DIR / candidate

    if candidate.is_dir():
        candidate = candidate / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if candidate.is_file():
        return str(candidate)

    found = shutil.which(raw)
    if found is not None:
        return found

    # If FFMPEG_PATH is stale after an FFmpeg upgrade, still try PATH.
    if raw != "ffmpeg":
        return shutil.which("ffmpeg")
    return None


def build_ffmpeg_options(headers: dict[str, str]) -> dict[str, str]:
    before_options = "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    safe_headers = {
        key: value
        for key, value in headers.items()
        if key in FORWARD_HEADERS and value
    }
    if safe_headers:
        header_block = "".join(f"{key}: {value}\r\n" for key, value in safe_headers.items())
        escaped = header_block.replace("\\", "\\\\").replace('"', '\\"')
        before_options += f' -headers "{escaped}"'
    return {"before_options": before_options, "options": "-vn"}


class YouTubeResolver:
    def __init__(self) -> None:
        self._cookiefile = self._resolve_cookies()

    def _resolve_cookies(self) -> str | None:
        raw = (os.getenv("YTDLP_COOKIES_FILE") or "").strip().strip('"')
        if not raw:
            return None
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = BASE_DIR / path
        if path.is_file():
            return str(path)
        logger.warning("YTDLP_COOKIES_FILE does not exist: %s", path)
        return None

    def _options(self, **overrides: Any) -> dict[str, Any]:
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
        }
        if self._cookiefile:
            options["cookiefile"] = self._cookiefile
        options.update(overrides)
        return options

    def _extract(self, target: str, options: dict[str, Any]) -> dict[str, Any] | None:
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                return ydl.extract_info(target, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise YouTubeError(str(exc)) from exc

    @staticmethod
    def _first_entry(info: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(info, dict):
            return None
        entries = info.get("entries")
        if entries is not None:
            return next((entry for entry in entries if entry), None)
        return info

    def _track_from_info(
        self,
        info: dict[str, Any] | None,
        requester: str,
    ) -> Track | None:
        if not isinstance(info, dict):
            return None

        title = info.get("title")
        if not title or title in UNAVAILABLE_TITLES:
            return None

        video_id = info.get("id")
        url = video_url(video_id) if video_id else (info.get("webpage_url") or info.get("url"))
        if not url:
            return None

        return Track(
            title=title,
            artists=info.get("uploader") or info.get("channel") or "Unknown artist",
            duration=_safe_duration(info),
            url=url,
            thumbnail=_pick_thumbnail(info),
            requester=requester,
        )

    async def resolve(self, query: str, requester: str) -> list[Track]:
        """Resolve a YouTube link, playlist or search query into tracks."""
        return await asyncio.to_thread(self._resolve_sync, query, requester)

    def _resolve_sync(self, query: str, requester: str) -> list[Track]:
        parsed = parse_youtube_link(query)
        if parsed is not None:
            kind, youtube_id = parsed
            if kind == "playlist":
                return self._resolve_playlist(playlist_url(youtube_id), requester)
            return self._resolve_video(video_url(youtube_id), requester)

        info = self._extract(f"ytsearch1:{query}", self._options(default_search="ytsearch1"))
        track = self._track_from_info(self._first_entry(info), requester)
        if track is None:
            raise YouTubeError(f"No YouTube result for `{query}`.")
        return [track]

    def _resolve_video(self, url: str, requester: str) -> list[Track]:
        info = self._extract(url, self._options())
        track = self._track_from_info(info, requester)
        if track is None:
            raise YouTubeError("That video is unavailable.")
        return [track]

    def _resolve_playlist(self, url: str, requester: str) -> list[Track]:
        info = self._extract(
            url,
            self._options(extract_flat="in_playlist", noplaylist=False),
        )
        if not isinstance(info, dict):
            raise YouTubeError("That playlist could not be read.")

        tracks: list[Track] = []
        for entry in info.get("entries") or []:
            track = self._track_from_info(entry, requester)
            if track is None:
                continue
            tracks.append(track)
            if len(tracks) >= MAX_PLAYLIST_TRACKS:
                break
        return tracks

    async def resolve_stream(self, track: Track) -> tuple[str, dict[str, str]]:
        return await asyncio.to_thread(self._resolve_stream_sync, track)

    def _resolve_stream_sync(self, track: Track) -> tuple[str, dict[str, str]]:
        info = self._first_entry(
            self._extract(track.url, self._options(format="bestaudio/best"))
        )
        if not isinstance(info, dict):
            raise StreamResolutionError(f"No stream found for {track.title}.")

        stream_url = info.get("url")
        headers = info.get("http_headers") or {}

        if not stream_url:
            formats = info.get("formats") or []
            audio_formats = [
                fmt
                for fmt in formats
                if fmt.get("acodec") not in (None, "none")
                and fmt.get("vcodec") in (None, "none")
            ]
            if not audio_formats:
                audio_formats = [
                    fmt
                    for fmt in formats
                    if fmt.get("acodec") not in (None, "none")
                ]
            if not audio_formats:
                raise StreamResolutionError(f"No audio stream found for {track.title}.")

            best = max(
                audio_formats,
                key=lambda fmt: (fmt.get("abr") or 0, fmt.get("tbr") or 0),
            )
            stream_url = best.get("url")
            headers = best.get("http_headers") or headers

        if not stream_url:
            raise StreamResolutionError(f"No audio stream found for {track.title}.")

        return stream_url, headers


RESOLVER = YouTubeResolver()


# ---------------------------------------------------------------------------
# Discord bot and player
# ---------------------------------------------------------------------------


async def respond(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    ephemeral: bool = False,
) -> None:
    """Reply whether or not the interaction has already been deferred."""
    if interaction.response.is_done():
        await interaction.followup.send(content, embed=embed, view=view, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(
            content, embed=embed, view=view, ephemeral=ephemeral
        )


def track_link(track: Track) -> str:
    title = discord.utils.escape_markdown(track.title)
    return f"[{title}]({track.url})" if track.url else f"**{title}**"


def now_playing_embed(track: Track, queue_length: int) -> discord.Embed:
    embed = discord.Embed(
        title="Now playing",
        description=f"{track_link(track)}\nby **{discord.utils.escape_markdown(track.artists)}**",
        color=discord.Color.green(),
    )
    embed.add_field(name="Duration", value=format_duration(track.duration), inline=True)
    if track.requester:
        embed.add_field(
            name="Requested by",
            value=discord.utils.escape_markdown(track.requester),
            inline=True,
        )
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    if queue_length:
        embed.set_footer(text=f"{queue_length} track(s) in queue")
    return embed


def queue_embed(player: "GuildPlayer") -> discord.Embed:
    embed = discord.Embed(title="Music Queue", color=discord.Color.blue())

    if player.current is not None:
        embed.add_field(
            name="Now playing",
            value=f"{track_link(player.current)}\nby **{discord.utils.escape_markdown(player.current.artists)}**",
            inline=False,
        )

    upcoming = list(itertools.islice(player.queue, 10))
    if upcoming:
        lines = [
            f"{index}. {track_link(track)} — {discord.utils.escape_markdown(track.artists)}"
            for index, track in enumerate(upcoming, start=1)
        ]
        if len(player.queue) > len(upcoming):
            lines.append(f"...and {len(player.queue) - len(upcoming)} more")
        embed.add_field(
            name=f"Up next ({len(player.queue)} track(s))",
            value="\n".join(lines),
            inline=False,
        )
    else:
        embed.add_field(name="Up next", value="Queue is empty.", inline=False)

    return embed


class MusicBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=intents)
        self.resolver = RESOLVER


bot = MusicBot()
tree = app_commands.CommandTree(bot)
players: dict[int, "GuildPlayer"] = {}


async def connect_to_member_voice(
    guild: discord.Guild,
    member: discord.Member,
) -> tuple[discord.VoiceClient | None, str | None]:
    if (
        not isinstance(member, discord.Member)
        or member.voice is None
        or member.voice.channel is None
    ):
        return None, "You must be in a voice channel first."

    channel = member.voice.channel
    me = guild.me
    if me is None:
        return None, "I couldn't resolve my server member yet. Please try again."

    permissions = channel.permissions_for(me)
    if not permissions.connect:
        return None, f"I don't have permission to join {channel.mention}."
    if not permissions.speak:
        return None, f"I don't have permission to speak in {channel.mention}."

    voice_client = guild.voice_client

    # Recover from a stale voice connection instead of crashing.
    if voice_client is not None and not voice_client.is_connected():
        try:
            await voice_client.disconnect(force=True)
        except (discord.ClientException, discord.HTTPException):
            pass
        voice_client = None

    if voice_client is None:
        try:
            return await channel.connect(timeout=20.0, self_deaf=True), None
        except TimeoutError:
            return None, "Timed out while connecting to the voice channel."
        except (discord.ClientException, discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Could not connect to voice channel %s: %s", channel.id, exc)
            return None, f"Could not join {channel.mention}: {exc}"

    if voice_client.channel != channel:
        try:
            await voice_client.move_to(channel)
        except (discord.ClientException, discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Could not move to voice channel %s: %s", channel.id, exc)
            return None, f"Could not move to {channel.mention}: {exc}"

    return voice_client, None


async def ensure_voice_client(interaction: discord.Interaction) -> discord.VoiceClient | None:
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return None

    voice_client, error = await connect_to_member_voice(interaction.guild, interaction.user)
    if error is not None:
        await respond(interaction, error, ephemeral=True)
        return None
    return voice_client


class GuildPlayer:
    def __init__(
        self,
        bot: MusicBot,
        voice_client: discord.VoiceClient,
        text_channel: discord.abc.Messageable | None,
    ) -> None:
        self.bot = bot
        self.voice_client = voice_client
        self.text_channel = text_channel
        self.queue: collections.deque[Track] = collections.deque()
        self.history: collections.deque[Track] = collections.deque(maxlen=50)
        self.current: Track | None = None
        self.loop_playlist: list[Track] = []
        self.loop_mode = "off"  # "off" | "playlist" | "song"
        self._loop_ids: set[int] = set()
        self._lock = asyncio.Lock()
        self._stopped = False
        self._skip_notices = 0
        self._pending: Track | None = None
        self._force_advance = False

    @property
    def stopped(self) -> bool:
        return self._stopped

    def add(self, tracks: Iterable[Track]) -> None:
        self.queue.extend(tracks)

    async def start(self, *, announce: bool = False) -> Track | None:
        async with self._lock:
            if self._stopped or not self.voice_client.is_connected():
                return None
            if self.voice_client.is_playing() or self.voice_client.is_paused():
                return None
            return await self._play_next_locked(announce=announce)

    async def _play_next_locked(self, *, announce: bool) -> Track | None:
        while not self._stopped and self.voice_client.is_connected():
            if self._pending is not None:
                track = self._pending
                self._pending = None
                record_history = False
            elif self.queue:
                track = self.queue.popleft()
                record_history = True
            else:
                break

            try:
                stream_url, headers = await RESOLVER.resolve_stream(track)
            except Exception:
                logger.exception("Could not resolve a stream for %s", track.title)
                await self._notify_skip(
                    f"Could not find audio for **{discord.utils.escape_markdown(track.title)}**. Skipping."
                )
                continue

            # The user may have stopped the player or disconnected while the
            # stream was being resolved.
            if self._stopped or not self.voice_client.is_connected():
                return None

            ffmpeg_executable = resolve_ffmpeg_executable()
            if ffmpeg_executable is None:
                await self._notify(
                    "FFmpeg is not installed or not on PATH. Skipping playback."
                )
                self._stopped = True
                return None

            try:
                source = discord.FFmpegPCMAudio(
                    stream_url,
                    executable=ffmpeg_executable,
                    **build_ffmpeg_options(headers),
                )
                self.voice_client.play(source, after=self._after)
            except Exception as exc:
                logger.exception("Failed to start playback for %s", track.title)
                await self._notify_skip(
                    f"Failed to play **{discord.utils.escape_markdown(track.title)}**: {exc}"
                )
                continue

            if record_history and self.current is not None:
                self.history.append(self.current)
            if record_history and id(track) not in self._loop_ids:
                # Remember every queued track so "Loop: All" can replay the
                # whole playlist. Identity-based dedupe keeps repeated refills
                # from growing the pool while still allowing genuine duplicates.
                self._loop_ids.add(id(track))
                self.loop_playlist.append(track)

            self.current = track
            self._skip_notices = 0
            if announce:
                await self.announce(track)
            return track

        self.current = None
        return None

    def _after(self, error: Exception | None) -> None:
        if error is not None:
            logger.error("Audio playback error: %s", error)
        if self._stopped:
            return

        loop = self.bot.loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._on_finished(), loop)
        except RuntimeError:
            pass

    async def _on_finished(self) -> None:
        async with self._lock:
            if self._stopped or not self.voice_client.is_connected():
                self.current = None
                return
            if self.voice_client.is_playing() or self.voice_client.is_paused():
                return

            # A Previous press queued the track to play next.
            if self._pending is not None:
                await self._play_next_locked(announce=True)
                return

            # Loop the current song unless Next/Previous asked to move on.
            if (
                self.loop_mode == "song"
                and self.current is not None
                and not self._force_advance
            ):
                self._pending = self.current
                await self._play_next_locked(announce=True)
                return

            self._force_advance = False

            # Loop the whole playlist once the queue runs out.
            if (
                not self.queue
                and self.loop_mode == "playlist"
                and self.loop_playlist
            ):
                self.queue.extend(self.loop_playlist)

            await self._play_next_locked(announce=True)

    async def previous(self) -> bool:
        async with self._lock:
            if self._stopped or not self.voice_client.is_connected():
                return False
            if not self.history or self._pending is not None:
                return False

            previous_track = self.history.pop()
            if self.current is not None:
                # Keep the current track next in line so "Next" can return to it.
                self.queue.appendleft(self.current)

            self._pending = previous_track

            if self.voice_client.is_playing() or self.voice_client.is_paused():
                self.voice_client.stop()
            else:
                await self._play_next_locked(announce=True)
            return True

    def skip(self) -> bool:
        if not (self.voice_client.is_playing() or self.voice_client.is_paused()):
            return False
        # Next / Previous override "Loop: One" for this transition.
        self._force_advance = True
        self.voice_client.stop()
        return True

    def pause(self) -> bool:
        if not self.voice_client.is_playing():
            return False
        self.voice_client.pause()
        return True

    def resume(self) -> bool:
        if not self.voice_client.is_paused():
            return False
        self.voice_client.resume()
        return True

    def cycle_loop(self) -> str:
        """Advance the loop mode: off -> playlist -> song -> off."""
        self.loop_mode = {
            "off": "playlist",
            "playlist": "song",
            "song": "off",
        }[self.loop_mode]
        return self.loop_mode

    def stop(self) -> None:
        self._stopped = True
        self.queue.clear()
        self.history.clear()
        self.loop_playlist.clear()
        self._loop_ids.clear()
        self.loop_mode = "off"
        self._pending = None
        self._force_advance = False
        self.current = None
        try:
            if self.voice_client.is_playing() or self.voice_client.is_paused():
                self.voice_client.stop()
        except Exception:
            logger.debug("Error while stopping voice client", exc_info=True)

    async def announce(self, track: Track) -> None:
        if self.text_channel is None:
            return
        try:
            await self.text_channel.send(
                embed=now_playing_embed(track, len(self.queue)),
                view=PlayerControls(self),
            )
        except discord.HTTPException:
            logger.warning("Could not announce track in %s", self.text_channel)

    async def _notify(self, message: str) -> None:
        if self.text_channel is None:
            return
        try:
            await self.text_channel.send(message)
        except discord.HTTPException:
            logger.warning("Could not send player message in %s", self.text_channel)

    async def _notify_skip(self, message: str) -> None:
        # Avoid flooding a channel when a large playlist has many failures.
        if self._skip_notices >= 3:
            return
        self._skip_notices += 1
        await self._notify(message)


class PlayerControls(discord.ui.View):
    """Buttons attached to now-playing messages for quick playback control."""

    def __init__(self, player: GuildPlayer) -> None:
        # Long, non-persistent timeout: keeps controls usable for a whole
        # session without accumulating permanent views across restarts.
        super().__init__(timeout=86400)
        self.player = player
        self._sync_controls()

    def _sync_play_pause(self) -> None:
        paused = self.player.voice_client.is_paused()
        self.play_pause.label = "Resume" if paused else "Pause"
        self.play_pause.emoji = "\u25b6\ufe0f" if paused else "\u23f8\ufe0f"
        self.play_pause.style = (
            discord.ButtonStyle.success if paused else discord.ButtonStyle.primary
        )

    def _sync_controls(self) -> None:
        self._sync_play_pause()

        # Stop and Loop only make sense while a track is active. Paused counts
        # as active; a stopped player or an empty player does not.
        active = self.player.current is not None and not self.player.stopped
        self.stop_playback.disabled = not active
        self.toggle_loop.disabled = not active

        mode = self.player.loop_mode
        if mode == "playlist":
            self.toggle_loop.label = "Loop: All"
            self.toggle_loop.emoji = "\U0001f501"
            self.toggle_loop.style = discord.ButtonStyle.success
        elif mode == "song":
            self.toggle_loop.label = "Loop: One"
            self.toggle_loop.emoji = "\U0001f502"
            self.toggle_loop.style = discord.ButtonStyle.success
        else:
            self.toggle_loop.label = "Loop"
            self.toggle_loop.emoji = "\U0001f501"
            self.toggle_loop.style = discord.ButtonStyle.secondary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await interaction.response.send_message(
                "These controls only work in a server.", ephemeral=True
            )
            return False

        voice_client = interaction.guild.voice_client
        if voice_client is None or not voice_client.is_connected():
            await interaction.response.send_message(
                "I'm not connected to a voice channel.", ephemeral=True
            )
            return False

        if self.player.voice_client is not voice_client:
            await interaction.response.send_message(
                "These controls are stale. Use /play again.", ephemeral=True
            )
            return False

        member = interaction.user
        if (
            isinstance(member, discord.Member)
            and member.voice is not None
            and member.voice.channel is not None
            and member.voice.channel != voice_client.channel
        ):
            await interaction.response.send_message(
                f"Join {voice_client.channel.mention} to control playback.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Previous",
        emoji="\u23ee\ufe0f",
        style=discord.ButtonStyle.secondary,
        custom_id="venom:previous",
    )
    async def previous_track(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not await self.player.previous():
            await interaction.response.send_message(
                "There is no previous track.", ephemeral=True
            )
            return
        self._sync_controls()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Pause",
        emoji="\u23f8\ufe0f",
        style=discord.ButtonStyle.primary,
        custom_id="venom:play_pause",
    )
    async def play_pause(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.player.voice_client.is_paused():
            if not self.player.resume():
                await interaction.response.send_message(
                    "Nothing is playing right now.", ephemeral=True
                )
                return
        elif not self.player.pause():
            await interaction.response.send_message(
                "Nothing is playing right now.", ephemeral=True
            )
            return

        self._sync_controls()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Next",
        emoji="\u23ed\ufe0f",
        style=discord.ButtonStyle.secondary,
        custom_id="venom:next",
    )
    async def next_track(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not self.player.skip():
            await interaction.response.send_message(
                "Nothing is playing right now.", ephemeral=True
            )
            return
        self._sync_controls()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Stop",
        emoji="\u23f9\ufe0f",
        style=discord.ButtonStyle.danger,
        custom_id="venom:stop",
    )
    async def stop_playback(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.player.current is None or self.player.stopped:
            await interaction.response.send_message(
                "Nothing is playing right now.", ephemeral=True
            )
            return

        self.player.stop()
        # Nothing is playing anymore, so grey out the whole control row.
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Loop",
        emoji="\U0001f501",
        style=discord.ButtonStyle.secondary,
        custom_id="venom:loop",
    )
    async def toggle_loop(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.player.current is None or self.player.stopped:
            await interaction.response.send_message(
                "Nothing is playing right now.", ephemeral=True
            )
            return

        self.player.cycle_loop()
        self._sync_controls()
        await interaction.response.edit_message(view=self)


def get_or_create_player(
    guild: discord.Guild,
    voice_client: discord.VoiceClient,
    text_channel: discord.abc.Messageable | None,
) -> GuildPlayer:
    player = players.get(guild.id)
    if player is None or player.voice_client is not voice_client or player.stopped:
        player = GuildPlayer(bot, voice_client, text_channel)
        players[guild.id] = player
    else:
        player.text_channel = text_channel
    return player


def get_existing_player(guild: discord.Guild) -> GuildPlayer | None:
    player = players.get(guild.id)
    if player is None:
        return None
    if not player.voice_client.is_connected():
        player.stop()
        players.pop(guild.id, None)
        return None
    return player


async def resolve_and_queue(
    guild: discord.Guild,
    member: discord.Member,
    text_channel: discord.abc.Messageable | None,
    query: str,
    requester: str,
) -> tuple[GuildPlayer | None, list[Track] | None, Track | None, str | None]:
    if resolve_ffmpeg_executable() is None:
        return (
            None,
            None,
            None,
            (
                "FFmpeg is not installed or not on PATH. Install FFmpeg (or set "
                "FFMPEG_PATH in .env) and restart the bot."
            ),
        )

    try:
        tracks = await bot.resolver.resolve(query, requester)
    except YouTubeError as exc:
        return None, None, None, f"YouTube lookup failed: {exc}"
    except Exception:
        logger.exception("Unexpected error while resolving YouTube metadata")
        return None, None, None, "Unexpected error while contacting YouTube. Check the bot logs."

    if not tracks:
        return (
            None,
            None,
            None,
            "No playable tracks were found. The playlist may be empty, private, or deleted.",
        )

    voice_client, error = await connect_to_member_voice(guild, member)
    if error is not None:
        return None, None, None, error
    if voice_client is None:
        return None, None, None, "Could not connect to your voice channel."

    player = get_or_create_player(guild, voice_client, text_channel)
    player.add(tracks)
    started = await player.start(announce=False)

    if started is None and player.current is None and not player.queue:
        return (
            None,
            tracks,
            None,
            "Could not start playback. Check the bot logs for stream errors.",
        )

    return player, tracks, started, None


async def _handle_play(
    interaction: discord.Interaction,
    query: str,
    requester: str,
) -> None:
    query = query.strip()
    if not query:
        await respond(
            interaction,
            "Provide a YouTube / YouTube Music link or a song name.",
            ephemeral=True,
        )
        return

    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    if resolve_ffmpeg_executable() is None:
        await respond(
            interaction,
            "FFmpeg is not installed or not on PATH. Install FFmpeg (or set "
            "FFMPEG_PATH in .env) and restart the bot.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(thinking=True)

    player, tracks, started, error = await resolve_and_queue(
        interaction.guild,
        interaction.user,
        interaction.channel,
        query,
        requester,
    )
    if error is not None or player is None or tracks is None:
        await respond(interaction, error or "Could not queue that request.", ephemeral=True)
        return

    if started is not None:
        await respond(
            interaction,
            embed=now_playing_embed(started, len(player.queue)),
            view=PlayerControls(player),
        )
    else:
        await respond(
            interaction,
            f"Added **{len(tracks)}** track(s) to the queue. Use /queue to view it.",
        )


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------


@tree.command(name="ping", description="Displays bot's latency")
async def ping(interaction: discord.Interaction):
    embed = discord.Embed(
        title="pong!",
        description=f"{round(bot.latency * 1000)}ms",
        color=discord.Color.green(),
    )
    await respond(interaction, embed=embed)


@tree.command(name="join", description="Bot joins your current voice channel")
@app_commands.guild_only()
async def join(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    voice_client = await ensure_voice_client(interaction)
    if voice_client is None:
        return
    await respond(interaction, f"Joined {voice_client.channel.mention}")


@tree.command(name="play", description="Play a YouTube / YouTube Music link or search a song")
@app_commands.describe(query="YouTube / YouTube Music link, or a song name to search for")
@app_commands.guild_only()
async def play(interaction: discord.Interaction, query: str):
    await _handle_play(interaction, query, interaction.user.display_name)


@tree.context_menu(name="Play YouTube link")
@app_commands.guild_only()
async def play_from_message(interaction: discord.Interaction, message: discord.Message):
    if parse_youtube_link(message.content) is None:
        await respond(
            interaction,
            "That message doesn't contain a YouTube or YouTube Music link.",
            ephemeral=True,
        )
        return
    await _handle_play(interaction, message.content, message.author.display_name)


@tree.command(name="queue", description="Show the current queue")
@app_commands.guild_only()
async def queue_command(interaction: discord.Interaction):
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    player = get_existing_player(interaction.guild)
    if player is None or (player.current is None and not player.queue):
        await respond(interaction, "The queue is empty.", ephemeral=True)
        return

    await respond(interaction, embed=queue_embed(player), view=PlayerControls(player))


@tree.command(name="nowplaying", description="Show the currently playing track")
@app_commands.guild_only()
async def nowplaying(interaction: discord.Interaction):
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    player = get_existing_player(interaction.guild)
    if player is None or player.current is None:
        await respond(interaction, "Nothing is playing right now.", ephemeral=True)
        return

    await respond(
        interaction,
        embed=now_playing_embed(player.current, len(player.queue)),
        view=PlayerControls(player),
    )


@tree.command(name="pause", description="Pause the current track")
@app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    player = get_existing_player(interaction.guild)
    if player is None:
        await respond(interaction, "Nothing is playing right now.", ephemeral=True)
        return
    if player.voice_client.is_paused():
        await respond(interaction, "Playback is already paused.", ephemeral=True)
        return
    if not player.pause():
        await respond(interaction, "Nothing is playing right now.", ephemeral=True)
        return
    await respond(interaction, "Paused.")


@tree.command(name="resume", description="Resume the paused track")
@app_commands.guild_only()
async def resume(interaction: discord.Interaction):
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    player = get_existing_player(interaction.guild)
    if player is None:
        await respond(interaction, "Nothing is paused right now.", ephemeral=True)
        return
    if not player.resume():
        await respond(interaction, "Nothing is paused right now.", ephemeral=True)
        return
    await respond(interaction, "Resumed.")


@tree.command(name="skip", description="Skip the current track")
@app_commands.guild_only()
async def skip(interaction: discord.Interaction):
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    player = get_existing_player(interaction.guild)
    if player is None or player.current is None:
        await respond(interaction, "Nothing is playing right now.", ephemeral=True)
        return
    if not player.skip():
        await respond(interaction, "Nothing is playing right now.", ephemeral=True)
        return
    await respond(interaction, "Skipped.")


async def _disconnect(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await respond(interaction, "This command can only be used in a server.", ephemeral=True)
        return

    player = players.pop(interaction.guild.id, None)
    if player is not None:
        player.stop()

    voice_client = interaction.guild.voice_client
    if voice_client is None:
        await respond(
            interaction,
            "I'm not in a voice channel. Use /join or /play first.",
            ephemeral=True,
        )
        return

    try:
        await voice_client.disconnect(force=True)
    except (discord.ClientException, discord.HTTPException) as exc:
        logger.warning("Failed to disconnect: %s", exc)
        await respond(interaction, f"Failed to disconnect: {exc}", ephemeral=True)
        return

    await respond(interaction, "Stopped playback and disconnected.")


@tree.command(name="stop", description="Stop playback, clear the queue, and disconnect")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    await _disconnect(interaction)


@tree.command(name="disconnect", description="Disconnect the bot from its voice channel")
@app_commands.guild_only()
async def disconnect(interaction: discord.Interaction):
    await _disconnect(interaction)


@tree.command(name="help", description="List all available commands")
async def help_command(interaction: discord.Interaction):
    cmds = sorted(
        f"/{cmd.name}: {cmd.description}"
        for cmd in tree.get_commands()
        if isinstance(cmd, app_commands.Command)
    )
    message_commands = sorted(
        cmd.name
        for cmd in tree.get_commands()
        if isinstance(cmd, app_commands.ContextMenu)
    )
    if message_commands:
        cmds.append(
            "Message command: "
            + ", ".join(message_commands)
            + " (right-click a message → Apps)"
        )

    embed = discord.Embed(
        title="Available Commands",
        description="\n".join(cmds),
        color=discord.Color.blue(),
    )
    await respond(interaction, embed=embed, ephemeral=True)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@bot.event
async def on_message(message: discord.Message):
    if not AUTO_PLAY_LINKS:
        return
    if message.author.bot or message.guild is None:
        return
    if AUTO_PLAY_CHANNEL_ID is not None and message.channel.id != AUTO_PLAY_CHANNEL_ID:
        return

    if parse_youtube_link(message.content) is None:
        return

    member = message.author
    if not isinstance(member, discord.Member):
        return
    if member.voice is None or member.voice.channel is None:
        try:
            await message.reply(
                "Join a voice channel first and I'll play that link.",
                mention_author=False,
            )
        except discord.HTTPException:
            pass
        return

    try:
        player, tracks, started, error = await resolve_and_queue(
            message.guild,
            member,
            message.channel,
            message.content,
            member.display_name,
        )
    except Exception:
        logger.exception("Auto-play failed for %s", message.jump_url)
        return

    if error is not None:
        try:
            await message.reply(error, mention_author=False)
        except discord.HTTPException:
            pass
        return

    if player is not None and started is not None:
        await player.announce(started)
    elif tracks is not None:
        try:
            await message.reply(
                f"Queued **{len(tracks)}** track(s).",
                mention_author=False,
            )
        except discord.HTTPException:
            pass


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    if bot.user is None or member.id != bot.user.id:
        return
    if after.channel is None:
        player = players.pop(member.guild.id, None)
        if player is not None:
            player.stop()


@tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.CommandInvokeError):
        original = error.original
        logger.error(
            "Command %s failed",
            getattr(interaction.command, "name", "unknown"),
            exc_info=(type(original), original, original.__traceback__),
        )
        message = "Something went wrong while running that command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        message = f"I'm missing permissions: {', '.join(error.missing_permissions)}."
    elif isinstance(error, app_commands.MissingPermissions):
        message = f"You're missing permissions: {', '.join(error.missing_permissions)}."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = f"Slow down. Try again in {error.retry_after:.1f}s."
    elif isinstance(error, app_commands.NoPrivateMessage):
        message = "This command can only be used in a server."
    else:
        logger.error(
            "Unhandled app command error",
            exc_info=(type(error), error, error.__traceback__),
        )
        message = "Something went wrong while running that command."

    try:
        await respond(interaction, message, ephemeral=True)
    except discord.HTTPException:
        pass


@bot.event
async def on_ready():
    global _commands_synced

    if bot.user is None:
        return

    print(f"Logged in as: {bot.user} (ID: {bot.user.id})")

    if resolve_ffmpeg_executable() is None:
        print(
            "Warning: FFmpeg was not found on PATH. "
            "Playback will not work until FFmpeg is installed or FFMPEG_PATH is set."
        )
    if AUTO_PLAY_LINKS:
        print(
            "Auto-play from pasted YouTube links is enabled. "
            "The Message Content intent must be enabled in the Developer Portal."
        )

    if _commands_synced:
        return

    guild_id = None
    if GUILD_ID:
        try:
            guild_id = int(GUILD_ID.strip())
        except (TypeError, ValueError):
            print("Warning: GUILD_ID is not a valid integer. Falling back to global sync.")

    try:
        if guild_id is not None:
            guild = discord.Object(id=guild_id)
            tree.copy_global_to(guild=guild)
            synced = await tree.sync(guild=guild)
            print(f"Synced {len(synced)} command(s) to guild {guild_id}")
        else:
            synced = await tree.sync()
            print(f"Synced {len(synced)} global command(s)")
        _commands_synced = True
    except Exception:
        logger.exception("Failed to sync application commands")


_commands_synced = False


if __name__ == "__main__":
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing. Add it to your .env file.")
    bot.run(BOT_TOKEN, log_handler=None)
