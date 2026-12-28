import os
import asyncio
import disnake

from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]

# テストするボイスチャンネルのID
VOICE_CHANNEL_ID = int(os.environ["TEST_VC_ID"])

client = disnake.Client(
    intents=disnake.Intents.default()
)

started = False


@client.event
async def on_ready():

    global started

    if started:
        return

    started = True

    print(f"Logged in: {client.user}")

    voice = None

    try:
        channel = await client.fetch_channel(
            VOICE_CHANNEL_ID
        )

        if not isinstance(channel, disnake.VoiceChannel):
            raise ValueError("VCのIDを指定してください")

        voice = await channel.connect()

        print("Voice connected")

        await asyncio.sleep(5)

        source = disnake.FFmpegOpusAudio(
            str(Path(__file__).with_name("test.wav"))
        )

        voice.play(
            source,
            after=lambda e: print(f"Finished: {e}")
        )

        print("Playing test sound")

        while voice.is_playing():
            await asyncio.sleep(0.5)

    finally:
        if voice and voice.is_connected():
            await voice.disconnect()

        await client.close()


client.run(TOKEN)