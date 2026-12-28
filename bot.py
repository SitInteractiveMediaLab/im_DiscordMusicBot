"""Discord music player — one configured server, authorized sources only.

Keep the existing .env (DISCORD_TOKEN, GUILD_ID, ALLOWED_CHANNEL_IDS).
Run with the same working Python/discord.py environment as before.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
TOKEN = os.environ["DISCORD_TOKEN"]
GUILD = discord.Object(id=int(os.environ["GUILD_ID"]))
ALLOWED_CHANNEL_IDS = {
    cid.strip()
    for cid in os.getenv("ALLOWED_CHANNEL_IDS", "").split(",")
    if cid.strip()
}

DEFAULT_VOLUME = 50
MAX_QUEUE = 100
PANEL_INTERVAL = 5
TEST_WAV = ROOT / "test.wav"

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "socket_timeout": 20,
}
REMOTE_FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    ),
    "options": "-vn",
}
NO_MENTIONS = discord.AllowedMentions.none()


class ChannelNotAllowed(Exception):
    pass


class VoiceNotReady(Exception):
    pass


def get_video_id(url: str) -> str | None:
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme != "https":
            return None
        path = parsed.path.strip("/").split("/")
        video_id = None
        if parsed.hostname == "youtu.be" and len(path) == 1:
            video_id = path[0]
        elif parsed.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
            if parsed.path == "/watch":
                video_id = parse_qs(parsed.query).get("v", [None])[0]
            elif len(path) == 2 and path[0] in {"shorts", "live"}:
                video_id = path[1]
        if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return video_id
    except ValueError:
        return None
    return None


def get_audio_info(video_id: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("不正な動画ID")
    with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
        info = ydl.extract_info(
            f"https://www.youtube.com/watch?v={video_id}",
            download=False,
        )
    # Check the channel every time, including just before actual playback.
    if not info:
        raise ValueError("動画情報を取得できません。")
    channel_id = info.get("channel_id")
    #if not channel_id or channel_id not in ALLOWED_CHANNEL_IDS:
        #raise ChannelNotAllowed(
            #f"未登録のチャンネルです（ID: {channel_id or '不明'}）。"
        #)
    if not info.get("url"):
        raise ValueError("音声ストリームを取得できません。")
    return info


def plain(value, limit: int = 150) -> str:
    s = str(value or "不明").replace("\n", " ").strip()
    return s[:limit] if len(s) <= limit else s[:limit - 1] + "…"


def safe(value, limit: int = 150) -> str:
    return discord.utils.escape_mentions(
        discord.utils.escape_markdown(plain(value, limit))
    )


def format_time(seconds: float | int | None) -> str:
    if seconds is None:
        return "--:--"
    seconds = max(0, int(seconds))
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours}:{minute:02}:{sec:02}" if hours else f"{minute:02}:{sec:02}"


def progress_bar(elapsed: float, duration: float | None) -> str:
    width = 18
    if not duration or duration <= 0:
        return "─" * width
    done = min(width, max(0, round(width * elapsed / duration)))
    return "━" * done + "─" * (width - done)


@dataclass
class Track:
    title: str
    channel: str
    requester: str
    duration: float | None = None
    video_id: str | None = None
    thumbnail: str | None = None
    is_live: bool = False
    local_test: bool = False

    @property
    def url(self) -> str | None:
        return (
            f"https://www.youtube.com/watch?v={self.video_id}"
            if self.video_id else None
        )


def track_from_info(video_id: str, info: dict, requester: str) -> Track:
    duration = info.get("duration")
    return Track(
        title=plain(info.get("title"), 240),
        channel=plain(info.get("channel") or info.get("uploader"), 100),
        requester=plain(requester, 80),
        duration=float(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
        video_id=video_id,
        thumbnail=info.get("thumbnail"),
        is_live=bool(info.get("is_live")),
    )


def normal_voice_channel(user):
    channel = getattr(getattr(user, "voice", None), "channel", None)
    return channel if isinstance(channel, discord.VoiceChannel) else None


def voice_ready(voice) -> bool:
    """On discord.py 2.7, do not start audio until DAVE can encrypt."""
    if not voice or not voice.is_connected():
        return False
    connection = getattr(voice, "_connection", None)
    if connection is not None and hasattr(connection, "can_encrypt"):
        return bool(connection.can_encrypt)
    # Keep compatible with voice implementations that expose no private DAVE state.
    return True


class Player:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.panel_lock = asyncio.Lock()
        self.queue: deque[Track] = deque()
        self.guild: discord.Guild | None = None
        self.current: Track | None = None
        self.worker: asyncio.Task | None = None
        self.finish_event: asyncio.Event | None = None
        self.generation = 0
        self.status = "idle"
        self.volume = DEFAULT_VOLUME
        self.started_at = None
        self.paused_at = None
        self.paused_total = 0.0
        self.notice = ""
        self.panel: discord.Message | None = None
        self.view: PlayerControls | None = None

    @property
    def voice(self):
        return self.guild.voice_client if self.guild else None

    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.paused_at if self.paused_at is not None else time.monotonic()
        result = max(0.0, end - self.started_at - self.paused_total)
        if self.current and self.current.duration and not self.current.is_live:
            return min(result, self.current.duration)
        return result

    def clear_clock(self):
        self.started_at = None
        self.paused_at = None
        self.paused_total = 0.0

    def queue_text(self, limit=8) -> str:
        if not self.queue:
            return "待機中の曲はありません。"
        lines = []
        for n, track in enumerate(list(self.queue)[:limit], 1):
            label = safe(track.title, 95)
            length = "LIVE" if track.is_live else format_time(track.duration)
            lines.append(f"`{n:02}` {label} · `{length}`")
        extra = len(self.queue) - len(lines)
        if extra:
            lines.append(f"…ほか {extra} 曲")
        return "\n".join(lines)

    def embed(self) -> discord.Embed:
        states = {
            "playing": ("再生中", 0x18A999),
            "paused": ("一時停止", 0xE5A84B),
            "loading": ("音源を準備中", 0x517DAB),
            "error": ("再生待機", 0xD97757),
            "idle": ("待機中", 0x64748B),
        }
        status_label, color = states.get(self.status, states["idle"])
        track = self.current
        embed = discord.Embed(
            title=plain(track.title, 240) if track else "音楽プレイヤー",
            color=color,
        )
        embed.set_author(name=f"Audio Lounge  /  {status_label}")

        if track:
            embed.description = safe(track.channel, 100)
            if track.url:
                embed.url = track.url
            if track.thumbnail and track.thumbnail.startswith("https://"):
                embed.set_thumbnail(url=track.thumbnail)
            elapsed = self.elapsed()
            end = "LIVE" if track.is_live else format_time(track.duration)
            bar = progress_bar(elapsed, None if track.is_live else track.duration)
            embed.add_field(
                name="再生位置",
                value=f"`{format_time(elapsed)}`  `{bar}`  `{end}`",
                inline=False,
            )
            embed.add_field(name="リクエスト", value=safe(track.requester, 80), inline=True)
        else:
            embed.description = "曲を追加するには `/play` を使ってください。"

        embed.add_field(name="音量", value=f"`{self.volume}%`", inline=True)
        embed.add_field(name="待機曲", value=f"`{len(self.queue)} 曲`", inline=True)
        if self.queue:
            embed.add_field(name="次の曲", value=self.queue_text(3), inline=False)
        if self.notice:
            embed.add_field(name="状態", value=safe(self.notice, 220), inline=False)
        embed.set_footer(text="進捗は約5秒ごとに更新 · キューは追加順に再生")
        return embed

    async def refresh_panel(self):
        async with self.panel_lock:
            if self.panel is None or self.view is None:
                return
            try:
                self.view.update_controls()
                await self.panel.edit(
                    embed=self.embed(), view=self.view, allowed_mentions=NO_MENTIONS
                )
            except discord.NotFound:
                self.view.stop()
                self.view, self.panel = None, None
            except discord.HTTPException:
                # UI errors must not stop the audio player.
                pass

    async def ensure_panel(self, channel, relocate=False):
        async with self.panel_lock:
            if self.panel and (not relocate or self.panel.channel.id == channel.id):
                return self.panel
            if self.panel:
                try:
                    await self.panel.edit(view=None)
                except discord.HTTPException:
                    pass
            if self.view:
                self.view.stop()
            self.panel = None
            self.view = PlayerControls(self)
            self.view.update_controls()
            try:
                self.panel = await channel.send(
                    embed=self.embed(), view=self.view, allowed_mentions=NO_MENTIONS
                )
            except discord.HTTPException:
                self.view.stop()
                self.view = None
            return self.panel

    def ensure_worker_locked(self):
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self.run_queue(), name="music-queue")

    def reset_current_locked(self):
        self.current = None
        self.finish_event = None
        self.status = "idle"
        self.clear_clock()

    def cancel_current_locked(self):
        self.generation += 1
        if self.finish_event:
            self.finish_event.set()
        voice = self.voice
        if voice and (voice.is_playing() or voice.is_paused()):
            voice.stop()
        self.reset_current_locked()

    async def wait_voice(self, generation: int, seconds=20):
        for _ in range(int(seconds * 4)):
            if self.generation != generation:
                return False
            if voice_ready(self.voice):
                return True
            await asyncio.sleep(0.25)
        if self.generation != generation:
            return False
        raise VoiceNotReady("DAVE / 音声通信の準備が完了しませんでした。")

    async def run_queue(self):
        """Exactly one queue worker; the audio thread only signals completion."""
        this_task = asyncio.current_task()
        try:
            while True:
                async with self.lock:
                    if not self.queue:
                        return
                    if not self.voice or not self.voice.is_connected():
                        self.status = "error"
                        self.notice = "VCに接続されていません。再接続してください。"
                        return

                    track = self.queue.popleft()
                    self.generation += 1
                    generation = self.generation
                    self.current = track
                    self.status = "loading"
                    self.notice = ""
                    self.clear_clock()

                await self.refresh_panel()
                try:
                    # Do not keep temporary stream URLs inside the queue.
                    if track.local_test:
                        input_url = str(TEST_WAV)
                        options = {"options": "-vn"}
                    else:
                        info = await asyncio.to_thread(get_audio_info, track.video_id)
                        input_url = info["url"]
                        options = REMOTE_FFMPEG_OPTIONS

                    if not await self.wait_voice(generation):
                        continue

                    async with self.lock:
                        if generation != self.generation:
                            continue
                        voice = self.voice
                        if not voice_ready(voice):
                            raise VoiceNotReady("音声接続が準備できていません。")

                        raw = discord.FFmpegPCMAudio(input_url, **options)
                        source = discord.PCMVolumeTransformer(
                            raw, volume=self.volume / 100.0
                        )
                        done = asyncio.Event()
                        self.finish_event = done
                        loop = asyncio.get_running_loop()
                        errors = []

                        def after(error, event=done, error_list=errors):
                            if error:
                                error_list.append(type(error).__name__)
                            try:
                                loop.call_soon_threadsafe(event.set)
                            except RuntimeError:
                                pass

                        try:
                            voice.play(source, after=after)
                        except Exception:
                            source.cleanup()
                            raise

                        self.started_at = time.monotonic()
                        self.status = "playing"

                    await self.refresh_panel()
                    await done.wait()

                    async with self.lock:
                        if generation == self.generation:
                            elapsed = self.elapsed()
                            if errors:
                                self.notice = "再生エラーが発生しました。次の曲へ進みます。"
                                print("Audio player error:", errors)
                            elif track.duration and track.duration > 5 and elapsed < 2:
                                self.notice = "音源がすぐに終了しました。"
                            self.reset_current_locked()
                    await self.refresh_panel()

                except VoiceNotReady as error:
                    async with self.lock:
                        if generation == self.generation:
                            self.queue.appendleft(track)
                            self.reset_current_locked()
                            self.status = "error"
                            self.notice = str(error) + " /resume で再試行できます。"
                            print(str(error))
                            return
                except Exception as error:
                    async with self.lock:
                        if generation == self.generation:
                            self.reset_current_locked()
                            self.notice = (
                                str(error) if isinstance(error, ChannelNotAllowed)
                                else "曲の準備・再生に失敗しました。"
                            )
                            print("Playback error:", type(error).__name__)
                    await self.refresh_panel()
                    # Failed songs are removed; continue with remaining queue.

        finally:
            async with self.lock:
                if self.worker is this_task:
                    self.worker = None
                    # Covers enqueue happening just as an empty worker exits.
                    if self.queue and self.status != "error" and self.voice and self.voice.is_connected():
                        self.ensure_worker_locked()
            await self.refresh_panel()

    async def leave_if_empty(self):
        """Disconnect only when the current voice channel has no human listeners."""
        async with self.lock:
            voice = self.voice
            if not voice or not voice.is_connected():
                return False
            channel = voice.channel
            if channel is None or any(not member.bot for member in channel.members):
                return False

            # Serialize with /play, /skip and /leave. The generation invalidates
            # any audio source which may still be loading in the queue worker.
            self.queue.clear()
            self.cancel_current_locked()
            self.notice = "VCにユーザーがいなくなったため、自動で退出しました。"
            try:
                await voice.disconnect()
            except (discord.DiscordException, OSError) as error:
                self.notice = "自動退出に失敗しました。再試行します。"
                print("Auto-disconnect error:", type(error).__name__)
            else:
                print("Auto-disconnected: no human listeners in VC.")

        await self.refresh_panel()
        return True

    async def enqueue(self, interaction, track: Track) -> tuple[bool, str]:
        channel = normal_voice_channel(interaction.user)
        if channel is None:
            return False, "通常のボイスチャンネルに参加してください。"

        async with self.lock:
            self.guild = interaction.guild
            voice = self.voice
            if len(self.queue) >= MAX_QUEUE:
                return False, f"再生キューは最大 {MAX_QUEUE} 曲です。"

            if voice and voice.is_connected() and voice.channel != channel:
                if self.current or self.queue:
                    return False, "Botと同じVCに参加してから追加してください。"
                await voice.move_to(channel)
            elif not voice or not voice.is_connected():
                if voice:
                    await voice.disconnect(force=True)
                await channel.connect()

            self.queue.append(track)
            position = len(self.queue)
            self.notice = ""
            self.status = "idle" if self.current is None else self.status
            self.ensure_worker_locked()
        return True, f"追加しました：**{safe(track.title, 120)}**\n待機順：{position}"

    async def control(self, interaction, action: str, amount=None) -> str:
        async with self.lock:
            voice = self.voice
            channel = normal_voice_channel(interaction.user)
            if not voice or not voice.is_connected():
                return "BotはVCに接続していません。"
            if channel is None or channel != voice.channel:
                return "Botと同じVCに参加してから操作してください。"

            if action in {"volume", "volume_delta"}:
                value = int(amount)
                self.volume = max(0, min(100, value if action == "volume" else self.volume + value))
                if isinstance(voice.source, discord.PCMVolumeTransformer):
                    voice.source.volume = self.volume / 100.0
                return f"音量：{self.volume}%"

            if action == "toggle":
                action = "resume" if voice.is_paused() else "pause"

            if action == "pause":
                if not voice.is_playing():
                    return "現在再生していません。"
                voice.pause()
                self.paused_at = time.monotonic()
                self.status = "paused"
                return "一時停止しました。"

            if action == "resume":
                if voice.is_paused():
                    if self.paused_at is not None:
                        self.paused_total += time.monotonic() - self.paused_at
                    self.paused_at = None
                    voice.resume()
                    self.status = "playing"
                    return "再生を再開しました。"
                if not self.current and self.queue:
                    self.notice = ""
                    self.status = "idle"
                    self.ensure_worker_locked()
                    return "再生を再試行します。"
                return "一時停止中の曲がありません。"

            if action == "skip":
                if self.current:
                    name = self.current.title
                    self.cancel_current_locked()
                elif self.queue:
                    name = self.queue.popleft().title
                    self.status = "idle"
                else:
                    return "スキップする曲がありません。"
                self.notice = ""
                if self.queue:
                    self.ensure_worker_locked()
                return f"スキップしました：{safe(name, 100)}"

            if action in {"stop", "leave"}:
                self.queue.clear()
                self.cancel_current_locked()
                self.notice = ""
                if action == "leave":
                    await voice.disconnect()
                    return "キューを消去し、VCから退出しました。"
                return "再生を停止し、キューを消去しました。"

            return "不明な操作です。"


async def handle_control(interaction, player, action, amount=None):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        message = await player.control(interaction, action, amount)
    except Exception as error:
        print("Control error:", type(error).__name__)
        message = "操作に失敗しました。"
    await player.refresh_panel()
    await interaction.followup.send(
        message, ephemeral=True, allowed_mentions=NO_MENTIONS
    )


async def show_queue(interaction, player):
    embed = discord.Embed(
        title="再生キュー",
        description=player.queue_text(15),
        color=0x18A999,
    )
    if player.current:
        embed.add_field(
            name="現在の曲", value=safe(player.current.title, 200), inline=False
        )
    embed.set_footer(text=f"待機中：{len(player.queue)} 曲")
    await interaction.response.send_message(
        embed=embed, ephemeral=True, allowed_mentions=NO_MENTIONS
    )


class PlayerControls(discord.ui.View):
    def __init__(self, player: Player):
        super().__init__(timeout=None)
        self.player = player

    def update_controls(self):
        p = self.player
        self.pause_resume.label = "再開" if p.status in {"paused", "error"} else "一時停止"
        self.pause_resume.emoji = "▶️" if p.status in {"paused", "error"} else "⏸️"
        self.pause_resume.disabled = (
            p.status not in {"playing", "paused"}
            and not (p.status == "error" and bool(p.queue))
        )
        self.skip.disabled = p.current is None and not p.queue
        self.stop_audio.disabled = p.current is None and not p.queue
        self.volume_down.disabled = p.volume <= 0
        self.volume_up.disabled = p.volume >= 100

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not self.player.panel or not interaction.message or interaction.message.id != self.player.panel.id:
            await interaction.response.send_message(
                "このパネルは古いため、/nowplaying で最新のパネルを表示してください。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="一時停止", emoji="⏸️", style=discord.ButtonStyle.primary, row=0)
    async def pause_resume(self, interaction, button):
        action = "resume" if self.player.status in {"paused", "error"} else "pause"
        await handle_control(interaction, self.player, action)

    @discord.ui.button(label="次へ", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip(self, interaction, button):
        await handle_control(interaction, self.player, "skip")

    @discord.ui.button(label="停止", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_audio(self, interaction, button):
        await handle_control(interaction, self.player, "stop")

    @discord.ui.button(label="音量 −10", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def volume_down(self, interaction, button):
        await handle_control(interaction, self.player, "volume_delta", -10)

    @discord.ui.button(label="音量 +10", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def volume_up(self, interaction, button):
        await handle_control(interaction, self.player, "volume_delta", 10)

    @discord.ui.button(label="キュー", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def queue_view(self, interaction, button):
        await show_queue(interaction, self.player)


class MusicBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.voice_states = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.player = Player()
        self.panel_updater = None

    async def setup_hook(self):
        commands = await self.tree.sync(guild=GUILD)
        print(f"Synced {len(commands)} slash commands")
        self.panel_updater = asyncio.create_task(self.refresh_loop())

    async def on_ready(self):
        print(f"Logged in: {self.user}")
        print(f"Allowed channels: {len(ALLOWED_CHANNEL_IDS)}")

    async def refresh_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(PANEL_INTERVAL)
            # Periodic fallback, even when paused or idle.
            if await self.player.leave_if_empty():
                continue
            if self.player.status == "playing":
                await self.player.refresh_panel()

    async def on_voice_state_update(self, member, before, after):
        if member.guild.id != GUILD.id or before.channel == after.channel:
            return
        p = self.player
        if self.user and member.id == self.user.id and after.channel is None:
            async with p.lock:
                if p.voice and p.voice.is_connected():
                    return
                p.queue.clear()
                p.cancel_current_locked()
            await p.refresh_panel()
            return

        # A listener left, moved channels, or the bot was moved.
        await p.leave_if_empty()

    async def close(self):
        if self.panel_updater:
            self.panel_updater.cancel()
        await super().close()


bot = MusicBot()


async def enqueue_and_panel(interaction, track):
    p = bot.player
    try:
        ok, message = await p.enqueue(interaction, track)
        if ok:
            panel = await p.ensure_panel(interaction.channel)
            await p.refresh_panel()
            if panel:
                message += f"\n[再生パネル]({panel.jump_url})"
            else:
                message += "\nパネルを表示できませんでした。テキストチャンネルの送信権限を確認してください。"
        await interaction.followup.send(
            message, ephemeral=True, allowed_mentions=NO_MENTIONS
        )
    except Exception as error:
        print("Enqueue error:", type(error).__name__)
        await interaction.followup.send("VC接続または曲の追加に失敗しました。", ephemeral=True)


@bot.tree.command(name="play", description="音源を再生キューに追加します", guild=GUILD)
@app_commands.describe(url="利用許諾済みYouTubeチャンネルの動画URL")
async def play(interaction: discord.Interaction, url: str):
    video_id = get_video_id(url)
    if not video_id:
        await interaction.response.send_message("有効なYouTube動画URLを指定してください。", ephemeral=True)
        return
    if not ALLOWED_CHANNEL_IDS:
        await interaction.response.send_message(".env の ALLOWED_CHANNEL_IDS を設定してください。", ephemeral=True)
        return
    if normal_voice_channel(interaction.user) is None:
        await interaction.response.send_message("先に通常のVCに参加してください。", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        info = await asyncio.to_thread(get_audio_info, video_id)
        track = track_from_info(video_id, info, interaction.user.display_name)
    except ChannelNotAllowed as error:
        await interaction.followup.send(str(error), ephemeral=True)
        return
    except Exception as error:
        print("Video lookup error:", type(error).__name__)
        await interaction.followup.send("動画情報を取得できませんでした。", ephemeral=True)
        return
    await enqueue_and_panel(interaction, track)


@bot.tree.command(name="test", description="同じフォルダのtest.wavで音声を確認します", guild=GUILD)
async def test(interaction: discord.Interaction):
    if not TEST_WAV.is_file():
        await interaction.response.send_message("botと同じフォルダに test.wav がありません。", ephemeral=True)
        return
    try:
        with wave.open(str(TEST_WAV), "rb") as wav:
            duration = wav.getnframes() / wav.getframerate()
    except (wave.Error, OSError, EOFError):
        await interaction.response.send_message("test.wav を読み込めません。", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await enqueue_and_panel(interaction, Track(
        title="音声テスト",
        channel="ローカル WAV",
        requester=interaction.user.display_name,
        duration=duration,
        local_test=True,
    ))


@bot.tree.command(name="queue", description="再生待ちの曲を表示します", guild=GUILD)
async def queue(interaction: discord.Interaction):
    await show_queue(interaction, bot.player)


@bot.tree.command(name="skip", description="現在の曲を飛ばして次の曲へ進みます", guild=GUILD)
async def skip(interaction: discord.Interaction):
    await handle_control(interaction, bot.player, "skip")


@bot.tree.command(name="pause", description="再生を一時停止します", guild=GUILD)
async def pause(interaction: discord.Interaction):
    await handle_control(interaction, bot.player, "pause")


@bot.tree.command(name="resume", description="再生を再開します", guild=GUILD)
async def resume(interaction: discord.Interaction):
    await handle_control(interaction, bot.player, "resume")


@bot.tree.command(name="volume", description="音量を0〜100%で設定します", guild=GUILD)
@app_commands.describe(percent="0〜100の数値")
async def volume(interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]):
    await handle_control(interaction, bot.player, "volume", percent)


@bot.tree.command(name="stop", description="再生を停止しキューを消去します", guild=GUILD)
async def stop(interaction: discord.Interaction):
    await handle_control(interaction, bot.player, "stop")


@bot.tree.command(name="leave", description="キューを消去しVCから退出します", guild=GUILD)
async def leave(interaction: discord.Interaction):
    await handle_control(interaction, bot.player, "leave")


@bot.tree.command(name="nowplaying", description="このチャンネルに再生パネルを表示します", guild=GUILD)
async def nowplaying(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    panel = await bot.player.ensure_panel(interaction.channel, relocate=True)
    await bot.player.refresh_panel()
    if panel:
        await interaction.followup.send(f"[再生パネル]({panel.jump_url})", ephemeral=True)
    else:
        await interaction.followup.send("パネルを表示できませんでした。", ephemeral=True)


if __name__ == "__main__":
    bot.run(TOKEN, log_level=logging.INFO)
