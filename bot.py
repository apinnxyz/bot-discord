import asyncio
import collections
import html
import io
import os
import random
import re
import time
import urllib.request
from typing import Literal

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands
from gtts import gTTS

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=".", intents=intents, help_command=None)

WARNA = discord.Color.blurple()
MERAH = discord.Color.red()
HIJAU = discord.Color.green()

# ID voice channel yang selalu dijaga bot (opsional, isi di Variables Railway)
try:
    VOICE_ID = int(os.environ.get("VOICE_CHANNEL_ID") or 0)
except ValueError:
    VOICE_ID = 0

baca_channel = {}   # server id -> id channel teks yang dibacakan
antrian_tts = {}    # server id -> kunci supaya TTS bergiliran
antrian_lagu = {}   # server id -> daftar lagu yang menunggu
pemutar_aktif = {}  # server id -> tugas yang sedang memutar antrian
sekarang = {}       # server id -> info lagu yang sedang diputar
efek_server = {}    # server id -> nama efek suara
ulang_server = set()    # server yang mengulang lagu
sapa_server = set()     # server yang menyapa orang masuk/keluar voice
dilewati = set()        # server yang baru saja menekan skip
jaga_nonaktif = set()   # server yang sengaja disuruh keluar dari voice
tidur_server = {}       # server id -> timer tidur

# efek suara: nama -> (filter ffmpeg, penjelasan)
EFEK = {
    "normal": ("", "Suara asli"),
    "nightcore": ("aresample=48000,asetrate=60000,aresample=48000",
                  "Lebih cepat dan nada tinggi"),
    "slowed": ("aresample=48000,asetrate=40800,aresample=48000,aecho=0.8:0.88:60:0.4",
               "Pelan, dalam, dan bergema"),
    "bassboost": ("bass=g=10", "Bass tebal"),
    "8d": ("apulsator=hz=0.125", "Suara berputar mengelilingi kepala (pakai earphone)"),
    "echo": ("aecho=0.8:0.9:500|1000:0.3|0.2", "Gema seperti ruangan besar"),
}


# ---------------------------------------------------------------- tampilan

def kotak(judul, isi="", warna=None):
    """Bikin kotak (embed) untuk balasan bot."""
    return discord.Embed(title=judul[:256], description=(isi[:4000] or None),
                         color=warna or WARNA)


def fmt_durasi(d):
    if not d:
        return "Live / tidak diketahui"
    j, sisa = divmod(int(d), 3600)
    m, dt = divmod(sisa, 60)
    return f"{j}:{m:02d}:{dt:02d}" if j else f"{m}:{dt:02d}"


def kotak_putar(info, peminta):
    link = info.get("webpage_url") or ""
    e = discord.Embed(title=(info.get("title") or "Audio")[:256],
                      url=link if link.startswith(("http://", "https://")) else None,
                      color=WARNA)
    e.set_author(name="Sedang memutar")
    thumb = info.get("thumbnail") or ""
    if thumb.startswith(("http://", "https://")):
        e.set_thumbnail(url=thumb)
    e.add_field(name="Durasi", value=fmt_durasi(info.get("duration")))
    e.add_field(name="Diminta oleh", value=peminta)
    return e


def detik_berjalan(s):
    akhir = s["jeda_mulai"] or time.monotonic()
    return max(0.0, akhir - s["mulai"] - s["jeda_total"])


def bar_progres(detik, total, panjang=16):
    if not total:
        return ""
    n = min(panjang - 1, int(detik / total * panjang))
    return "\u25ac" * n + "\U0001f518" + "\u25ac" * (panjang - 1 - n)


class Kontrol(discord.ui.View):
    """Tombol Jeda, Skip, dan Stop di bawah kotak 'Sedang memutar'."""

    def __init__(self):
        super().__init__(timeout=None)

    async def cek(self, i):
        vc = i.guild.voice_client if i.guild else None
        if (not vc or not getattr(i.user, "voice", None)
                or i.user.voice.channel != vc.channel):
            await i.response.send_message(
                embed=kotak("Masuk voice channel yang sama dengan bot dulu ya", warna=MERAH),
                ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Jeda/Lanjut", emoji="\u23ef\ufe0f",
                       style=discord.ButtonStyle.secondary)
    async def tombol_jeda(self, i, button):
        if not await self.cek(i):
            return
        vc, s = i.guild.voice_client, sekarang.get(i.guild.id)
        if vc.is_playing() and s:
            jeda(i.guild)
            await i.response.send_message(embed=kotak("Dijeda", f"Oleh {i.user.display_name}"))
        elif vc.is_paused() and s:
            lanjutkan(i.guild)
            await i.response.send_message(
                embed=kotak("Dilanjutkan", f"Oleh {i.user.display_name}", HIJAU))
        else:
            await i.response.send_message(
                embed=kotak("Tidak ada lagu yang diputar", warna=MERAH), ephemeral=True)

    @discord.ui.button(label="Skip", emoji="\u23ed\ufe0f", style=discord.ButtonStyle.primary)
    async def tombol_skip(self, i, button):
        if await self.cek(i):
            lewati(i.guild)
            await i.response.send_message(embed=kotak("Dilewati", f"Oleh {i.user.display_name}"))

    @discord.ui.button(label="Stop", emoji="\u23f9\ufe0f", style=discord.ButtonStyle.danger)
    async def tombol_stop(self, i, button):
        if await self.cek(i):
            hentikan_musik(i.guild)
            await i.response.send_message(
                embed=kotak("Dihentikan", f"Oleh {i.user.display_name}", MERAH))


# ---------------------------------------------------------------- voice

async def masuk_voice(channel):
    """Masuk voice dengan mic ON dan headphone ON (tidak mute, tidak deafen)."""
    vc = await channel.connect(reconnect=True, self_mute=False, self_deaf=False)
    # paksa ulang status setelah masuk supaya ikon mute/deafen pasti hilang
    await channel.guild.change_voice_state(channel=channel, self_mute=False, self_deaf=False)
    return vc


async def pastikan_vc(guild, member):
    """Kembalikan voice client; kalau belum ada, masuk ke channel si pemanggil."""
    vc = guild.voice_client
    if vc:
        return vc
    if not getattr(member, "voice", None):
        return None
    jaga_nonaktif.discard(guild.id)
    # reconnect=True: nyambung lagi sendiri kalau putus
    return await masuk_voice(member.voice.channel)


async def sambung(ctx):
    """Pastikan bot ada di voice channel. Kembalikan None kalau gagal."""
    vc = await pastikan_vc(ctx.guild, ctx.author)
    if not vc:
        await ctx.send(embed=kotak("Masuk voice channel dulu ya", warna=MERAH))
    return vc


async def keluar_voice(guild):
    baca_channel.pop(guild.id, None)
    hentikan_musik(guild)
    jaga_nonaktif.add(guild.id)
    if guild.voice_client:
        await guild.voice_client.disconnect()


async def jaga_voice():
    """Kalau VOICE_CHANNEL_ID diisi, bot otomatis masuk lagi bila terputus/restart."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            ch = bot.get_channel(VOICE_ID)
            if (isinstance(ch, discord.VoiceChannel)
                    and not ch.guild.voice_client
                    and ch.guild.id not in jaga_nonaktif):
                await masuk_voice(ch)
                print(f"Masuk lagi ke voice {ch.name}")
        except Exception as e:
            print(f"Gagal masuk voice otomatis: {e}")
        await asyncio.sleep(30)


@bot.event
async def setup_hook():
    # daftarkan perintah slash (/) supaya muncul menunya di Discord
    try:
        daftar = await bot.tree.sync()
        print(f"{len(daftar)} perintah slash terdaftar")
    except Exception as e:
        print(f"Gagal mendaftarkan perintah slash: {e}")
    if VOICE_ID:
        asyncio.create_task(jaga_voice())


@bot.event
async def on_ready():
    print(f"Online sebagai {bot.user} (versi: mic ON, headphone ON)")


# ---------------------------------------------------------------- musik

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
    penyanyi = meta("description").split(" \u00b7 ")[0]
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


def cari_banyak(minta):
    """Cari 5 hasil YouTube untuk dipilih lewat dropdown."""
    opsi = {"quiet": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opsi) as ydl:
        info = ydl.extract_info(f"ytsearch5:{minta}", download=False)
    hasil = []
    for e in info.get("entries") or []:
        if e and e.get("id"):
            hasil.append({
                "judul": e.get("title") or "Tanpa judul",
                "url": e.get("url") or f"https://www.youtube.com/watch?v={e['id']}",
                "durasi": e.get("duration"),
                "channel": e.get("channel") or e.get("uploader") or "",
            })
    return hasil


def opsi_ffmpeg(gid):
    filtr = EFEK[efek_server.get(gid, "normal")][0]
    return "-vn" + (f' -af "{filtr}"' if filtr else "")


async def pemutar(guild, kanal):
    """Putar lagu di antrian satu per satu."""
    gid = guild.id
    loop = asyncio.get_running_loop()
    pesan_ulang = None
    try:
        while antrian_lagu.get(gid):
            minta, sumber, peminta = antrian_lagu[gid].popleft()
            pesan, pesan_ulang = pesan_ulang, None
            ulang = False
            try:
                info = await asyncio.to_thread(cari_lagu, minta, sumber)
                vc = guild.voice_client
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
                    options=opsi_ffmpeg(gid),
                )
                selesai = asyncio.Event()
                dilewati.discard(gid)
                vc.play(audio, after=lambda e: loop.call_soon_threadsafe(selesai.set))
                sekarang[gid] = {"info": info, "peminta": peminta,
                                 "mulai": time.monotonic(),
                                 "jeda_total": 0.0, "jeda_mulai": None}
                if pesan is None:  # kalau diulang, pakai kotak yang sama
                    pesan = await kanal.send(embed=kotak_putar(info, peminta),
                                             view=Kontrol())
                await selesai.wait()
                lewat = gid in dilewati
                dilewati.discard(gid)
                if gid in ulang_server and not lewat:
                    antrian_lagu.setdefault(gid, collections.deque()).appendleft(
                        (minta, sumber, peminta))
                    pesan_ulang, ulang = pesan, True
            except Exception as e:
                print(f"Gagal memutar {minta}: {e}")
                await kanal.send(embed=kotak(
                    "Gagal memutar lagu itu", "Coba judul lain, atau pakai `sc`.", MERAH))
            finally:
                sekarang.pop(gid, None)
                if pesan and not ulang:  # hapus tombol setelah lagu selesai
                    try:
                        await pesan.edit(view=None)
                    except Exception:
                        pass
    finally:
        if pemutar_aktif.get(gid) is asyncio.current_task():
            del pemutar_aktif[gid]


def antri(guild, kanal, member, minta, sumber):
    """Masukkan lagu ke antrian. True kalau harus menunggu lagu lain."""
    gid = guild.id
    antrian_lagu.setdefault(gid, collections.deque()).append(
        (minta, sumber, member.display_name))
    if gid in pemutar_aktif:
        return True
    pemutar_aktif[gid] = asyncio.create_task(pemutar(guild, kanal))
    return False


async def tambah(ctx, minta, sumber):
    await ctx.defer()
    if not await sambung(ctx):
        return
    menunggu = antri(ctx.guild, ctx.channel, ctx.author, minta, sumber)
    await ctx.send(embed=kotak("Masuk antrian" if menunggu else "Mencari lagu...",
                               minta[:200]))


def hentikan_musik(guild):
    antrian_lagu.pop(guild.id, None)
    dilewati.discard(guild.id)
    sekarang.pop(guild.id, None)
    tugas = pemutar_aktif.pop(guild.id, None)
    if tugas:
        tugas.cancel()
    if guild.voice_client:
        guild.voice_client.stop()


def lewati(guild):
    dilewati.add(guild.id)
    guild.voice_client.stop()


def jeda(guild):
    guild.voice_client.pause()
    sekarang[guild.id]["jeda_mulai"] = time.monotonic()


def lanjutkan(guild):
    s = sekarang[guild.id]
    guild.voice_client.resume()
    if s["jeda_mulai"]:
        s["jeda_total"] += time.monotonic() - s["jeda_mulai"]
        s["jeda_mulai"] = None


class PilihLagu(discord.ui.View):
    """Dropdown hasil pencarian."""

    def __init__(self, hasil, penanya):
        super().__init__(timeout=60)
        self.hasil, self.penanya, self.pesan = hasil, penanya, None
        menu = discord.ui.Select(placeholder="Pilih lagu...", options=[
            discord.SelectOption(
                label=h["judul"][:100],
                description=f'{fmt_durasi(h["durasi"])} - {h["channel"]}'[:100],
                value=str(n))
            for n, h in enumerate(hasil)])
        menu.callback = self.dipilih
        self.add_item(menu)

    async def dipilih(self, i):
        if i.user.id != self.penanya.id:
            await i.response.send_message(
                embed=kotak("Ini pencarian orang lain", warna=MERAH), ephemeral=True)
            return
        await i.response.defer()
        h = self.hasil[int(i.data["values"][0])]
        vc = await pastikan_vc(i.guild, i.user)
        if not vc:
            await i.followup.send(
                embed=kotak("Masuk voice channel dulu ya", warna=MERAH), ephemeral=True)
            return
        menunggu = antri(i.guild, i.channel, i.user, h["url"], "ytsearch")
        self.stop()
        await i.edit_original_response(view=None)
        await i.followup.send(embed=kotak(
            "Masuk antrian" if menunggu else "Mencari lagu...", h["judul"][:200]))

    async def on_timeout(self):
        if self.pesan:
            try:
                await self.pesan.edit(view=None)
            except Exception:
                pass


@bot.hybrid_command(name="join", description="Bot masuk ke voice channel kamu dan nongkrong")
@commands.guild_only()
async def join(ctx):
    await ctx.defer()
    vc = await sambung(ctx)
    if vc:
        await ctx.send(embed=kotak("Nongkrong di voice", f"Masuk ke **{vc.channel.name}**", HIJAU))


@bot.hybrid_command(name="putar",
                    description="Putar lagu dari judul, link YouTube, Spotify, radio, atau mp3")
@app_commands.describe(minta="Judul lagu atau link")
@commands.guild_only()
async def putar(ctx, *, minta: str):
    await tambah(ctx, minta, "ytsearch")


@bot.hybrid_command(name="sc", description="Cari dan putar lagu dari SoundCloud")
@app_commands.describe(minta="Judul lagu")
@commands.guild_only()
async def sc(ctx, *, minta: str):
    await tambah(ctx, minta, "scsearch")


@bot.hybrid_command(name="cari", description="Cari lagu di YouTube lalu pilih dari dropdown")
@app_commands.describe(minta="Judul lagu")
@commands.guild_only()
async def cari(ctx, *, minta: str):
    await ctx.defer()
    try:
        hasil = await asyncio.to_thread(cari_banyak, minta)
    except Exception as e:
        print(f"Gagal mencari {minta}: {e}")
        hasil = []
    if not hasil:
        await ctx.send(embed=kotak("Lagu tidak ditemukan", warna=MERAH))
        return
    teks = "\n".join(f"**{n}.** {h['judul'][:80]} `{fmt_durasi(h['durasi'])}`"
                     for n, h in enumerate(hasil, 1))
    view = PilihLagu(hasil, ctx.author)
    view.pesan = await ctx.send(embed=kotak("Hasil pencarian", teks), view=view)


@bot.hybrid_command(name="skip", description="Lewati lagu yang sedang diputar")
@commands.guild_only()
async def skip(ctx):
    vc = ctx.guild.voice_client
    if vc and (vc.is_playing() or vc.is_paused()) and ctx.guild.id in pemutar_aktif:
        lewati(ctx.guild)
        await ctx.send(embed=kotak("Dilewati", f"Oleh {ctx.author.display_name}"))
    else:
        await ctx.send(embed=kotak("Tidak ada lagu yang diputar", warna=MERAH))


@bot.hybrid_command(name="jeda", description="Jeda lagu yang sedang diputar")
@commands.guild_only()
async def jeda_cmd(ctx):
    vc = ctx.guild.voice_client
    if vc and vc.is_playing() and ctx.guild.id in sekarang:
        jeda(ctx.guild)
        await ctx.send(embed=kotak("Dijeda", "Pakai `lanjut` untuk memutar lagi."))
    else:
        await ctx.send(embed=kotak("Tidak ada lagu yang diputar", warna=MERAH))


@bot.hybrid_command(name="lanjut", description="Lanjutkan lagu yang dijeda")
@commands.guild_only()
async def lanjut(ctx):
    vc = ctx.guild.voice_client
    if vc and vc.is_paused() and ctx.guild.id in sekarang:
        lanjutkan(ctx.guild)
        await ctx.send(embed=kotak("Dilanjutkan", warna=HIJAU))
    else:
        await ctx.send(embed=kotak("Tidak ada lagu yang dijeda", warna=MERAH))


@bot.hybrid_command(name="sekarang", description="Lihat lagu yang sedang diputar beserta progresnya")
@commands.guild_only()
async def sekarang_cmd(ctx):
    s = sekarang.get(ctx.guild.id)
    if not s:
        await ctx.send(embed=kotak("Tidak ada lagu yang diputar", warna=MERAH))
        return
    total = s["info"].get("duration")
    detik = detik_berjalan(s)
    e = kotak_putar(s["info"], s["peminta"])
    e.set_author(name="Dijeda" if s["jeda_mulai"] else "Sedang memutar")
    e.description = (f"{bar_progres(detik, total)}\n"
                     f"`{fmt_durasi(detik)} / {fmt_durasi(total)}`" if total
                     else f"`{fmt_durasi(detik)}`")
    e.add_field(name="Efek", value=efek_server.get(ctx.guild.id, "normal"))
    e.add_field(name="Ulang", value="Nyala" if ctx.guild.id in ulang_server else "Mati")
    await ctx.send(embed=e)


@bot.hybrid_command(name="antrian", description="Lihat lagu yang sedang menunggu")
@commands.guild_only()
async def antrian(ctx):
    daftar = list(antrian_lagu.get(ctx.guild.id, []))[:10]
    teks = "\n".join(f"**{i}.** {m[:100]}" for i, (m, _, _) in enumerate(daftar, 1))
    await ctx.send(embed=kotak("Antrian lagu", teks or "Antrian kosong."))


@bot.hybrid_command(name="acak", description="Acak urutan lagu di antrian")
@commands.guild_only()
async def acak(ctx):
    d = antrian_lagu.get(ctx.guild.id)
    if not d or len(d) < 2:
        await ctx.send(embed=kotak("Antrian terlalu sedikit untuk diacak", warna=MERAH))
        return
    isi = list(d)
    random.shuffle(isi)
    d.clear()
    d.extend(isi)
    await ctx.send(embed=kotak("Antrian diacak", f"{len(isi)} lagu diacak urutannya.", HIJAU))


@bot.hybrid_command(name="ulang", description="Ulangi lagu yang sedang diputar (nyala/mati)")
@commands.guild_only()
async def ulang(ctx):
    gid = ctx.guild.id
    if gid in ulang_server:
        ulang_server.discard(gid)
        await ctx.send(embed=kotak("Ulang dimatikan", warna=MERAH))
    else:
        ulang_server.add(gid)
        await ctx.send(embed=kotak(
            "Ulang dinyalakan", "Lagu akan diulang terus sampai kamu skip atau matikan.", HIJAU))


@bot.hybrid_command(name="efek",
                    description="Ubah efek suara: 8D, nightcore, slowed, bassboost, echo")
@app_commands.describe(jenis="Pilih efek suara")
@commands.guild_only()
async def efek(ctx, jenis: Literal["normal", "nightcore", "slowed", "bassboost", "8d", "echo"]):
    efek_server[ctx.guild.id] = jenis
    catatan = "Berlaku mulai lagu berikutnya." if ctx.guild.id in sekarang else ""
    await ctx.send(embed=kotak(f"Efek: {jenis}", f"{EFEK[jenis][1]}\n{catatan}".strip(), HIJAU))


@bot.hybrid_command(name="tidur",
                    description="Timer tidur: bot berhenti dan keluar dari voice setelah beberapa menit")
@app_commands.describe(menit="Berapa menit lagi (0 untuk membatalkan)")
@commands.guild_only()
async def tidur(ctx, menit: commands.Range[int, 0, 720]):
    gid = ctx.guild.id
    lama = tidur_server.pop(gid, None)
    if lama:
        lama.cancel()
    if menit == 0:
        await ctx.send(embed=kotak("Timer tidur dibatalkan", warna=MERAH))
        return
    kanal = ctx.channel

    async def hitung_mundur():
        await asyncio.sleep(menit * 60)
        tidur_server.pop(gid, None)
        await keluar_voice(ctx.guild)
        await kanal.send(embed=kotak("Selamat tidur", "Timer habis, bot keluar dari voice."))

    tidur_server[gid] = asyncio.create_task(hitung_mundur())
    await ctx.send(embed=kotak(
        "Timer tidur dinyalakan",
        f"Bot berhenti dan keluar dari voice dalam **{menit} menit**.", HIJAU))


@bot.hybrid_command(name="stop", description="Hentikan lagu dan kosongkan antrian")
@commands.guild_only()
async def stop(ctx):
    hentikan_musik(ctx.guild)
    await ctx.send(embed=kotak("Dihentikan", "Antrian dikosongkan.", MERAH))


# ---------------------------------------------------------------- suara (TTS)

def buat_suara(teks):
    buf = io.BytesIO()
    gTTS(teks, lang="id").write_to_fp(buf)
    buf.seek(0)
    return buf


async def ngomong(guild, teks):
    async with antrian_tts.setdefault(guild.id, asyncio.Lock()):
        vc = guild.voice_client
        # kalau lagi ada musik, suara TTS dilewati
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


@bot.hybrid_command(name="baca", description="Nyalakan/matikan pembacaan chat di channel ini")
@commands.guild_only()
async def baca(ctx):
    await ctx.defer()
    gid = ctx.guild.id
    if baca_channel.get(gid) == ctx.channel.id:
        del baca_channel[gid]
        await ctx.send(embed=kotak("Baca chat dimatikan", warna=MERAH))
    elif await sambung(ctx):
        baca_channel[gid] = ctx.channel.id
        await ctx.send(embed=kotak(
            "Baca chat dinyalakan",
            "Chat di channel ini akan dibacakan. Pakai `baca` lagi untuk mematikan.", HIJAU))


@bot.hybrid_command(name="ngomong", description="Suruh bot mengucapkan teks di voice")
@app_commands.describe(teks="Kalimat yang diucapkan bot")
@commands.guild_only()
async def bicara(ctx, *, teks: str):
    await ctx.defer()
    teks = re.sub(r"<[^>]*>", "", teks).strip()[:200]
    if not teks:
        await ctx.send(embed=kotak("Tulis kalimat yang mau diucapkan", warna=MERAH))
        return
    if ctx.guild.id in pemutar_aktif:
        await ctx.send(embed=kotak("Lagi ada musik", "Coba lagi setelah musik selesai.", MERAH))
        return
    if not await sambung(ctx):
        return
    await ctx.send(embed=kotak("Bot berbicara", teks))
    await ngomong(ctx.guild, teks)


@bot.hybrid_command(name="sapa",
                    description="Bot menyapa lewat suara saat ada yang masuk/keluar voice (nyala/mati)")
@commands.guild_only()
async def sapa(ctx):
    gid = ctx.guild.id
    if gid in sapa_server:
        sapa_server.discard(gid)
        await ctx.send(embed=kotak("Sapaan dimatikan", warna=MERAH))
    else:
        sapa_server.add(gid)
        await ctx.send(embed=kotak(
            "Sapaan dinyalakan",
            "Bot akan bilang \"nama masuk\" atau \"nama keluar\" saat ada yang "
            "bergabung atau pergi dari voice channel bot (tidak saat musik diputar).", HIJAU))


@bot.event
async def on_voice_state_update(member, before, after):
    guild = member.guild
    vc = guild.voice_client
    if (member.bot or guild.id not in sapa_server or not vc
            or not vc.is_connected() or before.channel == after.channel):
        return
    nama = member.display_name[:40]
    if after.channel == vc.channel:
        await ngomong(guild, f"{nama} masuk")
    elif before.channel == vc.channel:
        await ngomong(guild, f"{nama} keluar")


@bot.hybrid_command(name="keluar", description="Bot keluar dari voice channel")
@commands.guild_only()
async def keluar(ctx):
    await ctx.defer()
    t = tidur_server.pop(ctx.guild.id, None)
    if t:
        t.cancel()
    ada = bool(ctx.guild.voice_client)
    await keluar_voice(ctx.guild)
    if ada:
        await ctx.send(embed=kotak("Keluar dari voice", warna=MERAH))
    else:
        await ctx.send(embed=kotak("Bot tidak sedang di voice channel", warna=MERAH))


@bot.hybrid_command(name="help", description="Lihat daftar semua perintah bot")
async def bantuan(ctx):
    e = kotak("Daftar perintah", "Bisa pakai titik `.` di depan, atau `/` (muncul menu).")
    e.add_field(name="Voice", inline=False, value=(
        "`join` - bot masuk voice dan nongkrong\n"
        "`keluar` - bot keluar dari voice\n"
        "`tidur <menit>` - timer tidur, bot keluar sendiri (0 = batal)"))
    e.add_field(name="Musik", inline=False, value=(
        "`putar <judul atau link>` - YouTube, Spotify, radio, mp3\n"
        "`cari <judul>` - cari 5 hasil lalu pilih dari dropdown\n"
        "`sc <judul>` - cari di SoundCloud\n"
        "`sekarang` - lagu yang diputar + progresnya\n"
        "`jeda` / `lanjut` / `skip` / `stop`\n"
        "`antrian` / `acak` / `ulang`"))
    e.add_field(name="Efek suara", inline=False, value=(
        "`efek <jenis>` - normal, nightcore, slowed, bassboost, 8d, echo"))
    e.add_field(name="Suara bot", inline=False, value=(
        "`baca` - bacakan chat di channel ini\n"
        "`ngomong <teks>` - bot mengucapkan teks\n"
        "`sapa` - bot menyapa saat ada yang masuk/keluar voice"))
    await ctx.send(embed=e)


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
