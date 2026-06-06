"""Аудіо-обробка для MP3 toolBot.

Усі ефекти застосовуються через ffmpeg (subprocess), щоб працювало
без важких залежностей — підходить навіть для Termux на телефоні.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Налаштування ефектів
# ---------------------------------------------------------------------------

# Підсилення басу (дБ) для кожного режиму
BASS_GAINS = {
    "light": 5,    # 🟢 Легкий
    "mid": 10,     # 🟡 Середній
    "normal": 15,  # 🟠 Нормальний
    "strong": 20,  # 🔴 Потужний
}

BASS_LABELS = {
    "off": "без змін",
    "light": "Легкий 🟢",
    "mid": "Середній 🟡",
    "normal": "Нормальний 🟠",
    "strong": "Потужний 🔴",
}

# Доступні значення швидкості (0.5x .. 2.0x)
SPEED_VALUES = [round(0.5 + 0.1 * i, 1) for i in range(16)]  # 0.5 .. 2.0

# Доступні значення висоти тону (півтони)
PITCH_VALUES = [-6, -4, -2, 2, 4, 6]


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


# ---------------------------------------------------------------------------
# Читання тегів та обкладинки (mutagen)
# ---------------------------------------------------------------------------

def read_metadata(path: str) -> dict:
    """Повертає {'title','artist','album','duration'} з mp3."""
    from mutagen.mp3 import MP3
    from mutagen.id3 import ID3NoHeaderError

    title = artist = album = ""
    duration = 0.0
    try:
        meta = MP3(path)
        duration = float(meta.info.length or 0.0)
        tags = meta.tags
        if tags:
            def _get(key: str) -> str:
                frame = tags.get(key)
                if frame is None:
                    return ""
                text = getattr(frame, "text", None)
                if text:
                    return str(text[0])
                return str(frame)

            title = _get("TIT2")
            artist = _get("TPE1")
            album = _get("TALB")
    except ID3NoHeaderError:
        duration = probe_duration(path)
    except Exception:
        duration = probe_duration(path)

    if not duration:
        duration = probe_duration(path)

    # запасний варіант: ім'я файлу як назва
    if not title:
        title = os.path.splitext(os.path.basename(path))[0]

    return {"title": title, "artist": artist, "album": album, "duration": duration}


def extract_cover(path: str, out_path: str) -> Optional[str]:
    """Витягує вшиту обкладинку у out_path. Повертає шлях або None."""
    from mutagen.mp3 import MP3
    try:
        meta = MP3(path)
        tags = meta.tags
        if not tags:
            return None
        for key in tags.keys():
            if key.startswith("APIC"):
                apic = tags[key]
                with open(out_path, "wb") as f:
                    f.write(apic.data)
                return out_path
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# ffprobe helpers
# ---------------------------------------------------------------------------

def probe_sample_rate(path: str) -> int:
    """Повертає частоту дискретизації аудіо (Гц). За замовчуванням 44100."""
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=sample_rate",
                "-of", "json", path,
            ],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(out.stdout)
        return int(data["streams"][0]["sample_rate"])
    except Exception:
        return 44100


def probe_duration(path: str) -> float:
    """Повертає тривалість у секундах."""
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "json", path,
            ],
            capture_output=True, text=True, check=True,
        )
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Стан редагування одного треку
# ---------------------------------------------------------------------------

@dataclass
class TrackState:
    src_path: str                       # шлях до завантаженого оригіналу
    cover_path: Optional[str] = None    # шлях до обкладинки (jpg/png)
    title: str = ""
    artist: str = ""
    album: str = ""
    duration: float = 0.0               # секунди (оригінал)

    speed: float = 1.0                  # 0.5 .. 2.0
    bass: Optional[str] = None          # ключ BASS_GAINS або None
    pitch: Optional[int] = None         # півтони або None
    trim_start: Optional[float] = None  # секунди
    trim_end: Optional[float] = None    # секунди
    voice: bool = False                 # надсилати як голосове

    info_chat_id: Optional[int] = None
    info_message_id: Optional[int] = None
    awaiting: Optional[str] = None      # 'photo' | 'tags' | 'trim' | None
    work_files: list = field(default_factory=list)

    # --- зручні властивості для відображення ---
    @property
    def bass_label(self) -> str:
        return BASS_LABELS.get(self.bass or "off", "без змін")

    @property
    def pitch_label(self) -> str:
        if self.pitch is None or self.pitch == 0:
            return "без змін"
        return f"{self.pitch:+d}"

    @property
    def speed_label(self) -> str:
        return f"{self.speed:g}х"

    @property
    def effective_duration(self) -> float:
        """Тривалість з урахуванням обрізки та швидкості."""
        if self.trim_start is not None and self.trim_end is not None:
            base = max(0.0, self.trim_end - self.trim_start)
        else:
            base = self.duration
        if self.speed and self.speed > 0:
            base = base / self.speed
        return base

    def cleanup(self) -> None:
        for p in [self.src_path, self.cover_path, *self.work_files]:
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Побудова ланцюга аудіо-фільтрів
# ---------------------------------------------------------------------------

def _atempo_chain(factor: float) -> list[str]:
    """atempo підтримує лише 0.5..2.0, тож великі коефіцієнти розбиваємо."""
    if factor <= 0:
        return []
    parts: list[str] = []
    while factor < 0.5:
        parts.append("atempo=0.5")
        factor /= 0.5
    while factor > 2.0:
        parts.append("atempo=2.0")
        factor /= 2.0
    if abs(factor - 1.0) > 1e-3:
        parts.append(f"atempo={factor:g}")
    return parts


def build_filter(state: TrackState, sample_rate: int) -> str:
    """Збирає рядок -af з усіх увімкнених ефектів."""
    chain: list[str] = []

    # 1) Висота тону (зсув півтонів зі збереженням темпу)
    if state.pitch:
        factor = 2 ** (state.pitch / 12.0)
        new_rate = int(round(sample_rate * factor))
        chain.append(f"asetrate={new_rate}")
        chain.append(f"aresample={sample_rate}")
        # компенсуємо темп, щоб тривалість не змінилась від зсуву тону
        chain.extend(_atempo_chain(1.0 / factor))

    # 2) Швидкість
    if abs(state.speed - 1.0) > 1e-3:
        chain.extend(_atempo_chain(state.speed))

    # 3) Бас
    if state.bass and state.bass in BASS_GAINS:
        chain.append(f"bass=g={BASS_GAINS[state.bass]}")

    return ",".join(chain)


# ---------------------------------------------------------------------------
# Рендер фінального файлу
# ---------------------------------------------------------------------------

async def _run(cmd: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg помилка (код {proc.returncode}):\n"
            f"{stderr.decode('utf-8', 'ignore')[-1500:]}"
        )


async def render(state: TrackState, out_dir: str) -> str:
    """Застосовує всі ефекти й повертає шлях до готового файлу.

    Якщо state.voice=True — повертає .ogg (opus) для голосового,
    інакше .mp3 з тегами та вшитою обкладинкою.
    """
    sample_rate = probe_sample_rate(state.src_path)
    af = build_filter(state, sample_rate)

    suffix = "ogg" if state.voice else "mp3"
    out_path = os.path.join(out_dir, f"result_{os.getpid()}_{id(state)}.{suffix}")

    cmd: list[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]

    # Обрізка задається ДО -i (вхідні опції), щоб вона стосувалась оригіналу,
    # а вже потім накладались інші ефекти (швидкість/тон/бас).
    if state.trim_start is not None:
        cmd += ["-ss", f"{state.trim_start}"]
    if state.trim_end is not None and state.trim_start is not None:
        cmd += ["-t", f"{max(0.0, state.trim_end - state.trim_start)}"]
    elif state.trim_end is not None:
        cmd += ["-t", f"{state.trim_end}"]

    cmd += ["-i", state.src_path]
    has_cover = bool(state.cover_path and os.path.exists(state.cover_path))
    if has_cover and not state.voice:
        cmd += ["-i", state.cover_path]

    if af:
        cmd += ["-af", af]

    if state.voice:
        # Голосове повідомлення: ogg/opus
        cmd += ["-map", "0:a", "-c:a", "libopus", "-b:a", "64k", "-vbr", "on", out_path]
    else:
        # Звичайний mp3 з обкладинкою та тегами
        if has_cover:
            cmd += ["-map", "0:a", "-map", "1:v", "-c:v", "mjpeg",
                    "-disposition:v", "attached_pic"]
        else:
            cmd += ["-map", "0:a"]
        cmd += ["-c:a", "libmp3lame", "-q:a", "2", "-id3v2_version", "3"]
        cmd += ["-metadata", f"title={state.title}"]
        cmd += ["-metadata", f"artist={state.artist}"]
        cmd += ["-metadata", f"album={state.album}"]
        cmd += [out_path]

    await _run(cmd)
    state.work_files.append(out_path)
    return out_path
