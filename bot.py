import asyncio
import collections
import html
import io
import os
import re
import urllib.request

import discord
import yt_dlp
from discord.ext import commands
from gtts import gTTS

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=".", intents=intents)

baca_channel = {}  # server id -> id channel teks yang dibacakan
antrian_tts = {}   # server id -> kunci supaya TTS bergiliran
antrian_lagu = {}  # server id -> daftar lagu yang menunggu
pemutar_aktif = {} # server id -> tugas yang sedang memutar antrian


async def sambung(ctx):
    """Pastikan bot ada di voice channel. Kembalikan None kalau gagal."""
    vc = ctx.guild.voice_client
    if vc:
        return vc
    if not ctx.author.voice:
        await ctx.send("Masuk voice channel dulu ya.")
        return None
    # reconnect=True: nyambung lagi sendiri kalau putus
    return await ctx.author.voice.channel.connect(reconnect=True, self_deaf=True)


@bot.event
async def on_ready():
    print(f"Online sebagai {bot.user}")


@bot.command()
@commands.guild_only()
async def join(ctx):
    """Masuk voice channel dan nongkrong di sana."""
    vc = await sambung(ctx)
    if vc:
        await ctx.send(f"Nongkrong di {vc.channel.name}.")


def judul_spotify(link):
    """Spotify tidak bisa diputar langsung, jadi ambil judul + penyanyinya saja."""
    req = urllib.request.Request(
        link, headers={"User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        halaman = r.read().decode("utf-8", "replace")

    def meta(nama):
        m = re.search(f'property="og:{nama}" content="([^"]*)"', halaman)
        return html.unescape(m.group(1)) if m else ""

    judul = meta("title")
    if not judul:
        raise ValueError("Judul lagu Spotify tidak terbaca")
    penyanyi = meta("description").split(" · ")[0]
    return f"{judul} {penyanyi}".strip()


def cari_lagu(minta, sumber):
    """Ubah judul atau link menjadi alamat audio yang bisa diputar."""
    if re.match(r"https?://open\.spotify\.com/(intl-[\w-]+/)?track/", minta):
        minta = judul_spotify(minta)
    if not minta.startswith(("http://", "https://")):
        minta = f"{sumber}1:{minta}"
    opsi = {"format": "bestaudio/best", "noplaylist": True,
            "playlist_items": "1", "quiet": True}
    with yt_dlp.YoutubeDL(opsi) as ydl:
        info = ydl.extract_info(minta, download=False)
    if "entries" in info:
        if not info["entries"]:
            raise ValueError("Lagu tidak ditemukan")
        info = info["entries"][0]
    return info


async def pemutar(ctx):
    """Putar lagu di antrian satu per satu."""
    gid = ctx.guild.id
    loop = asyncio.get_running_loop()
    try:
        while antrian_lagu.get(gid):
            minta, sumber = antrian_lagu[gid].popleft()
            try:
                info = await asyncio.to_thread(cari_lagu, minta, sumber)
                vc = ctx.guild.voice_client
                if not vc:
                    break
                while vc.is_playing():  # tunggu TTS selesai
                    await asyncio.sleep(0.5)
                header = "".join(f"{k}: {v}\r\n"
                                 for k, v in info.get("http_headers", {}).items())
                audio = discord.FFmpegPCMAudio(
                    info["url"],
                    before_options="-reconnect 1 -reconnect_streamed 1"
                                   " -reconnect_delay_max 5"
                                   " -protocol_whitelist http,https,tcp,tls,crypto"
                                   + (f' -headers "{header}"' if header else ""),
                    options="-vn",
                )
                selesai = asyncio.Event()
                vc.play(audio, after=lambda e: loop.call_soon_threadsafe(selesai.set))
                await ctx.send(f"Memutar: {info.get('title', 'audio')}"[:2000])
                await selesai.wait()
            except Exception as e:
                print(f"Gagal memutar {minta}: {e}")
                await ctx.send("Gagal memutar lagu itu. Coba judul lain, atau pakai .sc.")
    finally:
        if pemutar_aktif.get(gid) is asyncio.current_task():
            del pemutar_aktif[gid]


async def tambah(ctx, minta, sumber):
    if not await sambung(ctx):
        return
    gid = ctx.guild.id
    antrian_lagu.setdefault(gid, collections.deque()).append((minta, sumber))
    if gid in pemutar_aktif:
        await ctx.send("Masuk antrian.")
    else:
        pemutar_aktif[gid] = asyncio.create_task(pemutar(ctx))


def hentikan_musik(guild):
    antrian_lagu.pop(guild.id, None)
    tugas = pemutar_aktif.pop(guild.id, None)
    if tugas:
        tugas.cancel()
    if guild.voice_client:
        guild.voice_client.stop()


@bot.command()
@commands.guild_only()
async def putar(ctx, *, minta: str):
    """Putar dari judul, link YouTube, link lagu Spotify, atau link radio/mp3."""
    await tambah(ctx, minta, "ytsearch")


@bot.command()
@commands.guild_only()
async def sc(ctx, *, minta: str):
    """Cari dan putar dari SoundCloud."""
    await tambah(ctx, minta, "scsearch")


@bot.command()
@commands.guild_only()
async def skip(ctx):
    """Lewati lagu yang sedang diputar."""
    if ctx.guild.voice_client:
        ctx.guild.voice_client.stop()


@bot.command()
@commands.guild_only()
async def antrian(ctx):
    """Lihat lagu yang menunggu."""
    daftar = list(antrian_lagu.get(ctx.guild.id, []))[:10]
    teks = "\n".join(f"{i}. {m}" for i, (m, _) in enumerate(daftar, 1))
    await ctx.send((teks or "Antrian kosong.")[:2000],
                   allowed_mentions=discord.AllowedMentions.none())


@bot.command()
@commands.guild_only()
async def stop(ctx):
    """Hentikan lagu dan kosongkan antrian."""
    hentikan_musik(ctx.guild)


@bot.command()
@commands.guild_only()
async def baca(ctx):
    """Nyalakan/matikan pembacaan chat di channel ini."""
    gid = ctx.guild.id
    if baca_channel.get(gid) == ctx.channel.id:
        del baca_channel[gid]
        await ctx.send("Baca chat dimatikan.")
    elif await sambung(ctx):
        baca_channel[gid] = ctx.channel.id
        await ctx.send("Chat di channel ini akan dibacakan. Ketik .baca lagi untuk mematikan.")


@bot.command()
@commands.guild_only()
async def keluar(ctx):
    """Keluar dari voice channel."""
    baca_channel.pop(ctx.guild.id, None)
    hentikan_musik(ctx.guild)
    if ctx.guild.voice_client:
        await ctx.guild.voice_client.disconnect()


def buat_suara(teks):
    buf = io.BytesIO()
    gTTS(teks, lang="id").write_to_fp(buf)
    buf.seek(0)
    return buf


async def ngomong(guild, teks):
    async with antrian_tts.setdefault(guild.id, asyncio.Lock()):
        vc = guild.voice_client
        # kalau lagi ada musik, chat dilewati
        if (not vc or not vc.is_connected() or vc.is_playing()
                or guild.id in pemutar_aktif):
            return
        buf = await asyncio.to_thread(buat_suara, teks)
        if (vc.is_playing() or not vc.is_connected()
                or guild.id in pemutar_aktif):
            return
        selesai = asyncio.Event()
        loop = asyncio.get_running_loop()
        vc.play(discord.FFmpegPCMAudio(buf, pipe=True),
                after=lambda e: loop.call_soon_threadsafe(selesai.set))
        await selesai.wait()


@bot.event
async def on_message(msg):
    if msg.author.bot:
        return
    await bot.process_commands(msg)
    if (msg.guild and not msg.content.startswith(".")
            and baca_channel.get(msg.guild.id) == msg.channel.id
            and msg.clean_content.strip()):
        teks = f"{msg.author.display_name} bilang {msg.clean_content[:200]}"
        await ngomong(msg.guild, teks)


bot.run(os.environ["DISCORD_TOKEN"])
