import logging
import sys
import asyncio
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

TOKEN = os.environ["DISCORD_TOKEN"]
GUILD = discord.Object(id=int(os.environ["GUILD_ID"]))

# Register only channels whose content is authorized for this use.
ALLOWED_CHANNEL_IDS = {
    cid.strip()
    for cid in os.getenv("ALLOWED_CHANNEL_IDS", "").split(",")
    if cid.strip()
}

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "socket_timeout": 20,
}

FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 "
        "-reconnect_delay_max 5"
    ),
    "options": "-vn -loglevel info",
}


class ChannelNotAllowed(Exception):
    pass


def get_video_id(url):
    """Accept individual HTTPS YouTube video links only."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        return None

    path = parsed.path.strip("/").split("/")
    video_id = None

    if parsed.hostname == "youtu.be" and len(path) == 1:
        video_id = path[0]
    elif parsed.hostname in {
        "youtube.com", "www.youtube.com", "m.youtube.com"
    }:
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [None])[0]
        elif len(path) == 2 and path[0] in {"shorts", "live"}:
            video_id = path[1]

    if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return video_id
    return None


def require_allowed_channel(info):
    channel_id = info.get("channel_id")
    if not channel_id or channel_id not in ALLOWED_CHANNEL_IDS:
        raise ChannelNotAllowed(
            f"未登録のチャンネルです（ID: {channel_id or '不明'}）。"
        )


def get_audio_info(video_id):
    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
        # Only metadata/stream information is obtained by yt-dlp here.
        info = ydl.extract_info(url, download=False)

    # Never pass the audio URL to FFmpeg before checking channel authorization.
    require_allowed_channel(info)

    if not info.get("url"):
        raise ValueError("音声ストリームを取得できません。")

    return info


class MusicBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.voice_lock = asyncio.Lock()

    async def setup_hook(self):
        commands = await self.tree.sync(guild=GUILD)
        print(f"Synced {len(commands)} slash commands")

    async def on_ready(self):
        print(f"Logged in: {self.user}")
        print(f"Allowed channels: {len(ALLOWED_CHANNEL_IDS)}")


bot = MusicBot()


@bot.tree.command(
    name="play", description="許可済みチャンネルの音声を再生します", guild=GUILD
)
@app_commands.describe(url="YouTubeの動画URL")
async def play(interaction: discord.Interaction, url: str):
    video_id = get_video_id(url)

    if not video_id:
        await interaction.response.send_message(
            "有効なYouTube動画URLを指定してください。", ephemeral=True
        )
        return

    if not ALLOWED_CHANNEL_IDS:
        await interaction.response.send_message(
            ".env に ALLOWED_CHANNEL_IDS を設定してください。", ephemeral=True
        )
        return

    voice_state = getattr(interaction.user, "voice", None)
    if not voice_state or not voice_state.channel:
        await interaction.response.send_message(
            "先にボイスチャンネルに参加してください。", ephemeral=True
        )
        return

    if not isinstance(voice_state.channel, discord.VoiceChannel):
        await interaction.response.send_message(
            "通常のボイスチャンネルで使用してください。", ephemeral=True
        )
        return

    await interaction.response.defer(thinking=True)

    try:
        async with bot.voice_lock:
            # Keep the Discord event loop responsive while fetching metadata.
            info = await asyncio.to_thread(get_audio_info, video_id)

            # Recheck VC in case the user moved or left during extraction.
            voice_state = getattr(interaction.user, "voice", None)
            channel = getattr(voice_state, "channel", None)
            if not isinstance(channel, discord.VoiceChannel):
                await interaction.followup.send(
                    "ボイスチャンネルに参加し直してください。", ephemeral=True
                )
                return

            voice = interaction.guild.voice_client

            if voice is None:
                voice = await channel.connect()
            elif voice.channel != channel:
                await voice.move_to(channel)

            if voice.is_playing() or voice.is_paused():
                voice.stop()

            # Only the URL of an approved channel reaches FFmpeg.
            source = discord.FFmpegOpusAudio(info["url"],stderr=sys.stderr, **FFMPEG_OPTIONS)
            try:
                voice.play(
                    source,
                    after=lambda error: print(f"Audio error: {error}")
                    if error else None,
                )
            except Exception:
                source.cleanup()
                raise

        title = info.get("title") or "Unknown"
        channel_name = info.get("channel") or info.get("uploader") or "Unknown"
        await interaction.followup.send(
            f"🎵 再生中: **{title}**\nチャンネル: {channel_name}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    except ChannelNotAllowed as error:
        await interaction.followup.send(str(error), ephemeral=True)
    except Exception as error:
        print(f"Playback error: {type(error).__name__}: {error}")
        await interaction.followup.send(
            "再生に失敗しました。Botの起動コンソールを確認してください。"
        )


@bot.tree.command(
    name="stop", description="音声の再生を停止します", guild=GUILD
)
async def stop(interaction: discord.Interaction):
    await interaction.response.defer()
    async with bot.voice_lock:
        voice = interaction.guild.voice_client
        if voice and (voice.is_playing() or voice.is_paused()):
            voice.stop()
            message = "⏹️ 再生停止"
        else:
            message = "現在再生していません。"
    await interaction.followup.send(message)


@bot.tree.command(
    name="leave", description="ボイスチャンネルから退出します", guild=GUILD
)
async def leave(interaction: discord.Interaction):
    await interaction.response.defer()
    async with bot.voice_lock:
        voice = interaction.guild.voice_client
        if voice:
            await voice.disconnect()
            message = "👋 退出しました"
        else:
            message = "ボイスチャンネルに接続していません。"
    await interaction.followup.send(message)

@bot.tree.command(
    name="test",
    description="音声再生テスト",
    guild=GUILD
)
async def test(interaction: discord.Interaction):

    if not interaction.user.voice:
        await interaction.response.send_message(
            "先にVCに参加してください。"
        )
        return

    await interaction.response.defer()

    channel = interaction.user.voice.channel
    voice = interaction.guild.voice_client

    if voice is None:
        voice = await channel.connect()

    elif voice.channel != channel:
        await voice.move_to(channel)

    if voice.is_playing() or voice.is_paused():
        voice.stop()

    print("Waiting for DAVE...")

    for i in range(20):

        ready = voice._connection.can_encrypt

        print(f"DAVE [{i + 1}/20]: {ready}")

        if ready:
            print("DAVE encryption is ready!")
            break

        await asyncio.sleep(1)

    else:
        print("DAVE initialization timeout")

        await interaction.followup.send(
            "DAVE暗号化の準備が完了しませんでした。"
        )
        return

    source = discord.FFmpegPCMAudio(
        str(Path(__file__).with_name("test.wav"))
    )

    member = interaction.guild.me
    permissions = voice.channel.permissions_for(member)
    state = member.voice

    print("=== Voice Debug ===")
    print("Connected:", voice.is_connected())
    print("Connect permission:", permissions.connect)
    print("Speak permission:", permissions.speak)

    if state:
        print("Server mute:", state.mute)
        print("Self mute:", state.self_mute)
        print("Suppress:", state.suppress)

    connection = voice._connection

    print("=== DAVE Debug ===")
    print("Voice latency:", voice.latency)
    print("DAVE protocol version:",
          getattr(connection, "dave_protocol_version", None))
    print("DAVE session exists:",
          getattr(connection, "dave_session", None) is not None)
    print("DAVE encryption ready:",
          getattr(connection, "can_encrypt", None))

    seq_before = voice.sequence

    voice.play(
        source,
        after=lambda e: print(f"Test finished: {e}")
    )

    await asyncio.sleep(3)

    seq_after = voice.sequence

    print("=== Packet Debug ===")
    print("Sequence before:", seq_before)
    print("Sequence after:", seq_after)
    print("Packet count:",
          (seq_after - seq_before) % 65536)
    print("Playing:", voice.is_playing())
    print("DAVE ready:", voice._connection.can_encrypt)
    await asyncio.sleep(1)

    print("Playing:", voice.is_playing())
    print("Voice latency:", voice.latency)

    await interaction.followup.send("テスト音声を再生します")

if __name__ == "__main__":
    bot.run(TOKEN)
