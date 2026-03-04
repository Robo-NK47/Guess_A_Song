"""
FunTunes — Single-file runnable application.
Run: python main.py

Stems, downloads, metadata_cache.json, and guessed_songs.json are stored in dist/stems.
"""
import json
import os
import random
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request

# Must run before pygame import when frozen (headless web mode)
if getattr(sys, "frozen", False):
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import flet as ft
import pygame
import yt_dlp
from pydub import AudioSegment

# Fix for frozen exe (PyInstaller with console=False)
if getattr(sys, "frozen", False):
    # Explicit path for flet_web static files (avoids __file__ resolution issues)
    if hasattr(sys, "_MEIPASS"):
        os.environ["FLET_WEB_PATH"] = os.path.join(sys._MEIPASS, "flet_web", "web")
    import builtins
    if not hasattr(builtins, "exit"):
        builtins.exit = lambda code=0: sys.exit(code)
    # Fix for uvicorn logging: stdout/stderr are None when console=False
    _exe_dir = os.path.dirname(sys.executable)
    _log_path = os.path.join(_exe_dir, "guess_a_song_error.log")
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(_log_path, "w", encoding="utf-8")

# ─── Paths & Constants ───
# Use exe directory when frozen (PyInstaller), else script directory
if getattr(sys, "frozen", False):
    PROJECT_ROOT = os.path.dirname(sys.executable)
    STEMS_DIR = os.path.join(PROJECT_ROOT, "stems")
else:
    PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
    STEMS_DIR = os.path.join(PROJECT_ROOT, "dist", "stems")
DOWNLOADS_DIR = os.path.join(PROJECT_ROOT, "downloads")
GUESSED_JSON_PATH = os.path.join(STEMS_DIR, "guessed_songs.json")
METADATA_CACHE_PATH = os.path.join(STEMS_DIR, "metadata_cache.json")

STEM_NAMES = ["vocals", "drums", "bass", "other"]
NUM_STEMS = len(STEM_NAMES)
REVEAL_ORDER = [1, 2, 3, 0]  # drums -> bass -> other -> vocals
SAMPLE_RATE = 44100


# ─── Processor: FFmpeg, Download, Split ───
def _win32_ffmpeg_candidates() -> list:
    yield os.path.join("C:", os.sep, "ffmpeg", "bin")
    local = os.environ.get("LOCALAPPDATA", "")
    base = os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe")
    if os.path.isdir(base):
        for name in os.listdir(base):
            bin_dir = os.path.join(base, name, "bin")
            if os.path.isfile(os.path.join(bin_dir, "ffmpeg.exe")):
                yield bin_dir


def get_ffmpeg_location() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return os.path.dirname(exe)
    if sys.platform == "win32":
        for dir_path in _win32_ffmpeg_candidates():
            if dir_path and os.path.isfile(os.path.join(dir_path, "ffmpeg.exe")):
                return dir_path
    return None


def ensure_ffmpeg_on_path() -> bool:
    loc = get_ffmpeg_location()
    if loc is None:
        return False
    path = os.environ.get("PATH", "")
    if loc not in path.split(os.pathsep):
        os.environ["PATH"] = loc + (os.pathsep + path if path else "")
    return True


def _sanitize_title(title: str) -> str:
    sanitized = re.sub(r'[<>:"/\\|?*]', "", title)
    sanitized = sanitized.strip(". ")
    return sanitized[:120] if sanitized else "unknown"


def folder_has_stems(folder_path: str) -> bool:
    if not os.path.isdir(folder_path):
        return False
    return all(os.path.isfile(os.path.join(folder_path, f"{s}.mp3")) for s in STEM_NAMES)


def stems_exist(song_name: str, stems_dir: str = STEMS_DIR) -> bool:
    folder = os.path.join(stems_dir, song_name)
    if not os.path.isdir(folder):
        return False
    return folder_has_stems(folder)


def _title_matches_search(title: str, search_query: str) -> bool:
    """Check if result title is relevant to search (prevents cross-song metadata mix-up)."""
    if not search_query:
        return True
    if not (title or "").strip():
        return False
    title_lower = (title or "").lower()
    words = [w for w in search_query.lower().split() if len(w) >= 3]
    if not words:
        return True
    return any(w in title_lower for w in words)


def _get_year_from_discogs(song_name: str) -> int | None:
    try:
        url = "https://api.discogs.com/database/search?" + urllib.parse.urlencode({"q": song_name, "type": "release"})
        req = urllib.request.Request(url, headers={"User-Agent": "FunTunes/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        fallback_year = None
        for r in (data.get("results") or []):
            y = r.get("year")
            if y is not None:
                try:
                    year_int = int(y)
                    if fallback_year is None:
                        fallback_year = year_int
                    release_title = (r.get("title") or "").strip()
                    if _title_matches_search(release_title, song_name):
                        return year_int
                except (ValueError, TypeError):
                    continue
        return fallback_year
    except Exception:
        return None


def get_song_metadata(song_name: str) -> tuple[int | None, int | None]:
    year = _get_year_from_discogs(song_name)
    view_count = None
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": False}) as ydl:
            search_info = ydl.extract_info(f"ytsearch10:{song_name}", download=False)
            entries = [e for e in (search_info.get("entries") or []) if e]
            if entries:
                matching = [e for e in entries if _title_matches_search(e.get("title") or "", song_name)]
                candidates = matching if matching else entries
                best = max(candidates, key=lambda e: e.get("view_count") or 0)
                view_count = best.get("view_count")
    except Exception:
        pass
    return (year, view_count)


def _get_lyrics_from_shironet(song_name: str, artist_name: str | None = None) -> str | None:
    """Fetch lyrics from Shironet (shironet.mako.co.il) for Hebrew songs. Returns plain text or simple LRC."""
    query = f"{artist_name} {song_name}".strip() if artist_name else song_name
    if not query.strip():
        return None
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "he,en;q=0.9",
        }
        encoded = urllib.parse.quote(query.encode("utf-8"), safe="")
        search_urls = [
            f"https://shironet.mako.co.il/page?lang=1&type=search&search_text={encoded}",
            f"https://shironet.mako.co.il/?lang=1&search={encoded}",
        ]
        html = None
        for url in search_urls:
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=12) as resp:
                    html = resp.read().decode("utf-8", errors="replace")
                if html and "prfid" in html and "wrkid" in html:
                    break
            except Exception:
                continue
        if not html:
            return None
        match = re.search(r"prfid=(\d+).*?wrkid=(\d+)|wrkid=(\d+).*?prfid=(\d+)", html, re.DOTALL)
        if not match:
            return None
        g = match.groups()
        prfid, wrkid = (g[0], g[1]) if g[0] else (g[3], g[2])
        lyrics_url = f"https://shironet.mako.co.il/artist?lang=1&prfid={prfid}&type=lyrics&wrkid={wrkid}"
        req = urllib.request.Request(lyrics_url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            page = resp.read().decode("utf-8", errors="replace")
        lyrics_div = (
            re.search(r'class="[^"]*song_lyrics[^"]*"[^>]*>(.*?)</(?:div|span)>', page, re.DOTALL | re.IGNORECASE)
            or re.search(r'id="[^"]*lyrics[^"]*"[^>]*>(.*?)</(?:div|span)>', page, re.DOTALL | re.IGNORECASE)
            or re.search(r'class="[^"]*lyrics[^"]*"[^>]*>(.*?)</div>', page, re.DOTALL | re.IGNORECASE)
            or re.search(r'<pre[^>]*>(.*?)</pre>', page, re.DOTALL | re.IGNORECASE)
        )
        if not lyrics_div:
            return None
        raw = lyrics_div.group(1)
        raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
        raw = re.sub(r"</p>\s*<p[^>]*>", "\n", raw, flags=re.IGNORECASE)
        raw = re.sub(r"<[^>]+>", "", raw)
        raw = urllib.parse.unquote(raw)
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not lines:
            return None
        return "\n".join(f"[00:00.00] {ln}" for ln in lines)
    except Exception:
        return None


def get_lyrics(song_name: str, artist_name: str | None = None) -> str | None:
    """Fetch lyrics (LRC format). Tries LRCLIB first, then Shironet (shironet.mako.co.il) for Hebrew/Israeli songs."""
    try:
        from lrcup import LRCLib
        lrclib = LRCLib()
        if artist_name:
            results = lrclib.search(track=song_name, artist=artist_name)
        else:
            results = lrclib.search(track=song_name, artist="")
        if results and hasattr(results[0], "syncedLyrics") and results[0].syncedLyrics:
            return results[0].syncedLyrics
    except Exception:
        pass
    return _get_lyrics_from_shironet(song_name, artist_name)


def download_song(query: str, output_dir: str = DOWNLOADS_DIR) -> tuple[str, str]:
    os.makedirs(output_dir, exist_ok=True)
    ffmpeg_dir = get_ffmpeg_location()
    if not ffmpeg_dir:
        raise RuntimeError("FFmpeg not found. Install from https://www.gyan.dev/ffmpeg/builds/")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(output_dir, "%(title)s.%(ext)s"),
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "wav", "preferredquality": "0"}],
        "quiet": True, "no_warnings": True, "ffmpeg_location": ffmpeg_dir,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        search_info = ydl.extract_info(f"ytsearch10:{query}", download=False)
        entries = [e for e in (search_info.get("entries") or []) if e]
        if not entries:
            raise RuntimeError(f"No results found for: {query}")
        best = max(entries, key=lambda e: e.get("view_count") or 0)
        info = ydl.extract_info(best["id"], download=True)
        sanitized = _sanitize_title(info.get("title", "unknown"))
        ext = "wav"
        file_path = os.path.join(output_dir, f"{_sanitize_title(info['title'])}.{ext}")
        if not os.path.isfile(file_path):
            for f in os.listdir(output_dir):
                if f.endswith(f".{ext}"):
                    file_path = os.path.join(output_dir, f)
                    break
    return file_path, sanitized


def _split_audio_inprocess(file_path: str, dest_folder: str) -> None:
    try:
        import numpy as np
        from scipy.io import wavfile
        from demucs.pretrained import get_model
        from demucs.apply import apply_model
        from demucs.audio import AudioFile, prevent_clip
        from pathlib import Path
    except OSError as e:
        if getattr(e, "winerror", None) == 1114:
            raise RuntimeError(
                "PyTorch DLL failed to load (WinError 1114). "
                "Install VC++ Redist: https://aka.ms/vs/17/release/vc_redist.x64.exe"
            ) from e
        raise
    model = get_model("htdemucs")
    model.cpu()
    model.eval()
    wav = AudioFile(Path(file_path)).read(streams=0, samplerate=model.samplerate, channels=model.audio_channels)
    ref = wav.mean(0)
    wav = wav - ref.mean()
    wav = wav / (ref.std() + 1e-8)
    sources = apply_model(model, wav[None], device="cpu", shifts=1, split=True, overlap=0.25, progress=True, num_workers=0, segment=None)[0]
    sources = sources * ref.std() + ref.mean()
    for source, name in zip(sources, model.sources):
        if name not in STEM_NAMES:
            continue
        wav_path = os.path.join(dest_folder, f"{name}.wav")
        clipped = prevent_clip(source, mode="rescale")
        data = (clipped.clamp(-1, 1).numpy() * 32767).astype(np.int16)
        wavfile.write(wav_path, model.samplerate, data.T)


def split_audio(file_path: str, song_name: str, stems_dir: str = STEMS_DIR, on_progress=None) -> str:
    dest_folder = os.path.join(stems_dir, song_name)
    os.makedirs(dest_folder, exist_ok=True)
    if on_progress:
        on_progress("Separating stems with AI (this may take a while)...")
    _split_audio_inprocess(file_path, dest_folder)
    for stem in STEM_NAMES:
        src = os.path.join(dest_folder, f"{stem}.wav")
        dst = os.path.join(dest_folder, f"{stem}.mp3")
        if os.path.isfile(src):
            AudioSegment.from_wav(src).export(dst, format="mp3", bitrate="192k")
            os.remove(src)
    if os.path.isfile(file_path):
        os.remove(file_path)
    return dest_folder


# ─── Audio Engine: StemPlayer ───
class StemPlayer:
    def __init__(self):
        pygame.mixer.init(frequency=SAMPLE_RATE, size=-16, channels=2, buffer=2048)
        pygame.mixer.set_num_channels(NUM_STEMS)
        self.sounds: list = [None] * NUM_STEMS
        self.segments: list = [None] * NUM_STEMS
        self.channels = [pygame.mixer.Channel(i) for i in range(NUM_STEMS)]
        self.volumes = [1.0] * NUM_STEMS
        self.muted = [False] * NUM_STEMS
        self._playing = False
        self._paused = False
        self._seek_offset_ms = 0
        self._play_start_time = 0.0
        self._pause_elapsed_ms = 0
        self._duration_ms = 0
        self._loaded = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def playing(self) -> bool:
        return self._playing and not self._paused

    @property
    def paused(self) -> bool:
        return self._paused

    def _segment_to_sound(self, segment) -> pygame.mixer.Sound:
        seg = segment.set_frame_rate(SAMPLE_RATE).set_channels(2).set_sample_width(2)
        return pygame.mixer.Sound(buffer=seg.raw_data)

    def load_stems(self, folder: str):
        self.stop()
        self._loaded = False
        for i, name in enumerate(STEM_NAMES):
            path = os.path.join(folder, f"{name}.mp3")
            if not os.path.isfile(path):
                raise FileNotFoundError(f"Missing stem: {path}")
            self.segments[i] = AudioSegment.from_file(path)
            self.sounds[i] = self._segment_to_sound(self.segments[i])
        durations = [len(seg) for seg in self.segments if seg]
        self._duration_ms = max(durations) if durations else 0
        self._loaded = True

    def _start_all_channels(self):
        for i in range(NUM_STEMS):
            if self.sounds[i]:
                vol = 0.0 if self.muted[i] else self.volumes[i]
                self.channels[i].set_volume(vol)
                self.channels[i].play(self.sounds[i])

    def play(self):
        if not self._loaded:
            return
        if self._paused:
            self.unpause()
            return
        self._start_all_channels()
        self._playing = True
        self._paused = False
        self._play_start_time = time.time()

    def pause(self):
        if not self._playing or self._paused:
            return
        self._pause_elapsed_ms = self.get_position()
        for ch in self.channels:
            ch.pause()
        self._paused = True

    def unpause(self):
        if not self._paused:
            return
        for ch in self.channels:
            ch.unpause()
        self._play_start_time = time.time()
        self._seek_offset_ms = self._pause_elapsed_ms
        self._paused = False

    def stop(self):
        for ch in self.channels:
            ch.stop()
        self._playing = False
        self._paused = False
        self._seek_offset_ms = 0
        self._pause_elapsed_ms = 0

    def set_volume(self, stem_index: int, volume: float):
        volume = max(0.0, min(1.0, volume))
        self.volumes[stem_index] = volume
        if not self.muted[stem_index]:
            self.channels[stem_index].set_volume(volume)

    def toggle_mute(self, stem_index: int):
        if self.muted[stem_index]:
            self.muted[stem_index] = False
            self.channels[stem_index].set_volume(self.volumes[stem_index])
        else:
            self.muted[stem_index] = True
            self.channels[stem_index].set_volume(0.0)

    def set_reveal_level(self, level: int):
        level = max(0, min(3, level))
        revealed = set(REVEAL_ORDER[: level + 1])
        for i in range(NUM_STEMS):
            self.muted[i] = i not in revealed
            vol = 0.0 if self.muted[i] else self.volumes[i]
            self.channels[i].set_volume(vol)

    def seek(self, position_ms: int):
        if not self._loaded:
            return
        position_ms = max(0, min(position_ms, self._duration_ms))
        was_playing = self._playing and not self._paused
        for ch in self.channels:
            ch.stop()
        for i in range(NUM_STEMS):
            if self.segments[i]:
                sliced = self.segments[i][position_ms:]
                self.sounds[i] = self._segment_to_sound(sliced)
        self._seek_offset_ms = position_ms
        if was_playing:
            self._start_all_channels()
            self._play_start_time = time.time()
            self._playing = True
            self._paused = False
        else:
            self._playing = False
            self._paused = False
            self._pause_elapsed_ms = position_ms

    def get_position(self) -> int:
        if not self._playing or self._paused:
            return self._pause_elapsed_ms
        elapsed = (time.time() - self._play_start_time) * 1000
        return min(int(self._seek_offset_ms + elapsed), self._duration_ms)

    def get_duration(self) -> int:
        return self._duration_ms


# ─── App Helpers (JSON, metadata, etc.) ───


def _merge_jsons_into_stems() -> None:
    """Merge guessed_songs.json and metadata_cache.json from project root, dist/, and dist/stems into dist/stems."""
    os.makedirs(STEMS_DIR, exist_ok=True)
    root_guessed = os.path.join(PROJECT_ROOT, "guessed_songs.json")
    root_metadata = os.path.join(PROJECT_ROOT, "metadata_cache.json")
    dist_dir = os.path.join(PROJECT_ROOT, "dist")
    dist_guessed = os.path.join(dist_dir, "guessed_songs.json")
    dist_metadata = os.path.join(dist_dir, "metadata_cache.json")
    stems_guessed = os.path.join(STEMS_DIR, "guessed_songs.json")
    stems_metadata = os.path.join(STEMS_DIR, "metadata_cache.json")

    guessed = set()
    for p in (root_guessed, dist_guessed, stems_guessed):
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                guessed.update(k for k, v in (data.items() if isinstance(data, dict) else []) if v)
            except (json.JSONDecodeError, OSError):
                pass
    if guessed:
        save_guessed(guessed, stems_guessed)

    cache = {}
    for p in (root_metadata, dist_metadata, stems_metadata):
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cache.update(data)
            except (json.JSONDecodeError, OSError):
                pass
    if cache:
        save_metadata_cache(cache, stems_metadata)


def load_guessed(json_path: str = GUESSED_JSON_PATH) -> set[str]:
    """Load set of guessed song folder paths from JSON."""
    if not os.path.isfile(json_path):
        return set()
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        return set(k for k, v in data.items() if v)
    except (json.JSONDecodeError, OSError):
        return set()


def save_guessed(guessed: set[str], json_path: str = GUESSED_JSON_PATH) -> None:
    """Save guessed song folder paths to JSON."""
    data = {path: True for path in sorted(guessed)}
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def mark_song_guessed(song_folder_path: str) -> None:
    """Mark a song as guessed and persist to JSON."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    guessed = load_guessed()
    guessed.add(key)
    save_guessed(guessed)


def is_song_guessed(song_folder_path: str) -> bool:
    """Check if a song has been guessed."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    return key in load_guessed()


def format_view_count(count: int | None) -> str:
    """Format view count: 1234567 -> 1.2M, 1234567890 -> 1.2B."""
    if count is None:
        return "?"
    if count >= 1_000_000_000:
        return f"{count / 1_000_000_000:.1f}B"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def parse_lrc(lrc_text: str) -> list[tuple[int, str]]:
    """
    Parse LRC text to list of (timestamp_ms, line_text).
    Handles [mm:ss.xx] and [mm:ss] formats. Skips metadata tags [ti:], [ar:], etc.
    """
    result: list[tuple[int, str]] = []
    for line in (lrc_text or "").strip().splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"\[(\d{1,3}):(\d{2})(?:\.(\d{2,3}))?\]\s*(.*)", line)
        if not m:
            continue
        minutes, seconds, frac, text = m.groups()
        text = (text or "").strip()
        if not text:
            continue
        ms = int(minutes) * 60000 + int(seconds) * 1000
        if frac:
            f = int(frac)
            ms += f * 10 if len(frac) == 2 else min(f, 999)
        result.append((ms, text))
    result.sort(key=lambda x: x[0])
    return result


def _fetch_missing_metadata(song_path: str, entry: dict, song_name: str) -> None:
    """Fetch only missing metadata fields (year, view_count, lyrics) for a song."""
    need_year = entry.get("year") is None
    need_view = entry.get("view_count") is None
    need_lyrics = not entry.get("lyrics")

    if need_year or need_view:
        year_new, view_count_new = get_song_metadata(song_name)
        updates = {}
        if need_year:
            updates["year"] = year_new
        if need_view:
            updates["view_count"] = view_count_new
        if updates:
            update_cached_metadata(song_path, **updates)
        entry = {**entry, **updates}

    if need_lyrics:
        artist = (entry.get("artist_name") or "").strip()
        display = (entry.get("display_name") or "").strip() or song_name
        if " - " in song_name and not artist:
            parts = song_name.split(" - ", 1)
            if len(parts) == 2:
                artist, display = parts[0].strip(), parts[1].strip()
        lyrics = get_lyrics(display, artist or None)
        if lyrics:
            update_cached_metadata(song_path, lyrics=lyrics)


def fetch_metadata_for_song(song_path: str) -> None:
    """Fetch and cache year, view_count, and lyrics for a single song folder. Only fetches missing fields."""
    if not os.path.isdir(song_path) or not folder_has_stems(song_path):
        return
    song_name = os.path.basename(os.path.normpath(song_path))
    entry = get_cached_entry(song_path) or {}
    _fetch_missing_metadata(song_path, entry, song_name)


def scan_stems_folder(parent_path: str) -> list[str]:
    """Return list of full paths to subfolders that contain valid stems."""
    if not os.path.isdir(parent_path):
        return []
    result = []
    for name in os.listdir(parent_path):
        subpath = os.path.join(parent_path, name)
        if os.path.isdir(subpath) and folder_has_stems(subpath):
            result.append(subpath)
    return result


def load_metadata_cache(json_path: str = METADATA_CACHE_PATH) -> dict:
    """Load metadata cache: {path: {"year": int|null, "view_count": int|null}}."""
    if not os.path.isfile(json_path):
        return {}
    try:
        with open(json_path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_metadata_cache(cache: dict, json_path: str = METADATA_CACHE_PATH) -> None:
    """Save metadata cache to JSON."""
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2)


def get_cached_metadata(song_folder_path: str) -> tuple[int | None, int | None] | None:
    """Return (year, view_count) if cached, else None."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    cache = load_metadata_cache()
    entry = cache.get(key)
    if entry is None:
        return None
    return (entry.get("year"), entry.get("view_count"))


def get_cached_entry(song_folder_path: str) -> dict | None:
    """Return full cache entry dict, or None."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    return load_metadata_cache().get(key)


def _has_complete_metadata(song_folder_path: str) -> bool:
    """Return True if song has both year and view_count in cache."""
    cached = get_cached_metadata(song_folder_path)
    if cached is None:
        return False
    year, view_count = cached
    return year is not None and view_count is not None


def set_cached_metadata(
    song_folder_path: str,
    year: int | None = None,
    view_count: int | None = None,
    display_name: str | None = None,
    artist_name: str | None = None,
    lyrics: str | None = None,
) -> None:
    """Store metadata in cache. Pass None for optional fields to leave unchanged."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    cache = load_metadata_cache()
    entry = cache.get(key) or {}
    if year is not None:
        entry["year"] = year
    if view_count is not None:
        entry["view_count"] = view_count
    if display_name is not None:
        entry["display_name"] = display_name
    if artist_name is not None:
        entry["artist_name"] = artist_name
    if lyrics is not None:
        entry["lyrics"] = lyrics
    cache[key] = entry
    save_metadata_cache(cache)


def update_cached_metadata(song_folder_path: str, **kwargs) -> None:
    """Update specific metadata fields. Keys: year, view_count, display_name, artist_name, lyrics."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    cache = load_metadata_cache()
    entry = cache.get(key) or {}
    for k, v in kwargs.items():
        if k in ("year", "view_count", "display_name", "artist_name", "lyrics"):
            entry[k] = v
    cache[key] = entry
    save_metadata_cache(cache)


def unmark_song_guessed(song_folder_path: str) -> None:
    """Remove song from guessed list."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    guessed = load_guessed()
    guessed.discard(key)
    save_guessed(guessed)


def remove_song_from_db(song_folder_path: str) -> None:
    """Remove song from metadata cache and guessed list."""
    key = os.path.normpath(os.path.abspath(song_folder_path))
    cache = load_metadata_cache()
    cache.pop(key, None)
    save_metadata_cache(cache)
    guessed = load_guessed()
    guessed.discard(key)
    save_guessed(guessed)


def clear_cached_metadata_for_paths(paths: list[str]) -> None:
    """Remove cached metadata for given folder paths (e.g. to force re-fetch)."""
    cache = load_metadata_cache()
    for p in paths:
        key = os.path.normpath(os.path.abspath(p))
        cache.pop(key, None)
    save_metadata_cache(cache)


def main(page: ft.Page):
    page.title = "FunTunes — Play"
    page.theme_mode = ft.ThemeMode.DARK
    page.padding = 30
    page.window.width = 700
    page.window.height = 750

    _merge_jsons_into_stems()
    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
    os.makedirs(STEMS_DIR, exist_ok=True)

    # So yt-dlp and pydub can find ffmpeg (e.g. when installed at C:\ffmpeg\bin)
    ffmpeg_available = ensure_ffmpeg_on_path()

    player = StemPlayer()
    position_timer: threading.Timer | None = None
    current_song_name: str | None = None
    current_stems_folder: str | None = None
    folder_game_mode = False
    game_mode = False
    reveal_level = 0

    # ── Snackbar ──
    snack = ft.SnackBar(content=ft.Text(""))
    page.overlay.append(snack)



    def show_error(msg: str):
        print("FunTunes ERROR:", msg, file=sys.stderr)
        snack.content = ft.Text(msg)
        snack.open = True
        page.run_task(_safe_page_update)

    # ── Search Section ──
    search_field = ft.TextField(
        label="Search for a song",
        hint_text='e.g. "Queen - Another One Bites The Dust"',
        expand=True,
        border_radius=12,
    )
    progress_ring = ft.ProgressRing(width=24, height=24, visible=False)
    progress_bar = ft.ProgressBar(value=None, visible=False, expand=True)
    status_text = ft.Text(
        "Ready" if ffmpeg_available else "FFmpeg not found — add C:\\ffmpeg\\bin to PATH to process songs",
        size=13,
        italic=True,
        color=ft.Colors.GREY_400 if ffmpeg_available else ft.Colors.AMBER_400,
    )

    process_btn = ft.Button(
        "Process",
        icon=ft.Icons.AUTO_AWESOME,
    )

    upload_list_btn = ft.OutlinedButton(
        "Upload song list (.txt)",
        icon=ft.Icons.UPLOAD_FILE,
    )

    # ── Mixing Desk ──
    stem_labels = ["Vocals", "Drums", "Bass", "Other"]
    stem_icons = [ft.Icons.MIC, ft.Icons.MUSIC_NOTE, ft.Icons.GRAPHIC_EQ, ft.Icons.PIANO]

    sliders: list[ft.Slider] = []
    mute_buttons: list[ft.IconButton] = []

    def on_volume_change(e):
        idx = int(e.control.data)
        player.set_volume(idx, e.control.value / 100)

    def on_mute_toggle(e):
        idx = int(e.control.data)
        player.toggle_mute(idx)
        if player.muted[idx]:
            mute_buttons[idx].icon = ft.Icons.VOLUME_OFF
        else:
            mute_buttons[idx].icon = ft.Icons.VOLUME_UP
        page.update()

    stem_rows = []
    for i, (label, icon) in enumerate(zip(stem_labels, stem_icons)):
        slider = ft.Slider(
            min=0, max=100, value=100, divisions=100,
            label="{value}%", expand=True, data=str(i),
            on_change=on_volume_change,
        )
        sliders.append(slider)

        mute_btn = ft.IconButton(
            icon=ft.Icons.VOLUME_UP,
            tooltip=f"Mute {label}",
            data=str(i),
            on_click=on_mute_toggle,
        )
        mute_buttons.append(mute_btn)

        row = ft.Row(
            controls=[
                ft.Icon(icon, size=20),
                ft.Text(label, width=60, weight=ft.FontWeight.W_500),
                slider,
                mute_btn,
            ],
            alignment=ft.MainAxisAlignment.CENTER,
        )
        stem_rows.append(row)

    mixing_desk = ft.Container(
        content=ft.Column(stem_rows, spacing=4),
        padding=ft.Padding.symmetric(horizontal=10, vertical=15),
        border_radius=16,
        border=ft.Border.all(1, ft.Colors.GREY_800),
        visible=False,
    )

    song_title_text = ft.Text("", size=18, weight=ft.FontWeight.W_500)
    metadata_text = ft.Text("", size=13, color=ft.Colors.GREY_400, visible=False)

    # ── Transport Bar ──
    play_btn = ft.IconButton(
        icon=ft.Icons.PLAY_ARROW_ROUNDED,
        icon_size=40,
        on_click=lambda _: toggle_play(),
    )

    seeking_flag = [False]

    seek_slider = ft.Slider(
        min=0, max=100, value=0, expand=True,
        on_change_start=lambda _: seeking_flag.__setitem__(0, True),
    )
    time_label = ft.Text("0:00 / 0:00", size=12, color=ft.Colors.GREY_400)

    transport_bar = ft.Container(
        content=ft.Row(
            controls=[play_btn, seek_slider, time_label],
            alignment=ft.MainAxisAlignment.CENTER,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(horizontal=10, vertical=5),
        border_radius=16,
        border=ft.Border.all(1, ft.Colors.GREY_800),
        visible=False,
    )

    # ── Karaoke tab controls (shared player) ──
    karaoke_sliders: list[ft.Slider] = []
    karaoke_mute_buttons: list[ft.IconButton] = []
    karaoke_seek_slider = ft.Slider(min=0, max=100, value=0, expand=True, on_change_start=lambda _: seeking_flag.__setitem__(0, True))
    karaoke_time_label = ft.Text("0:00 / 0:00", size=12, color=ft.Colors.GREY_400)
    karaoke_play_btn = ft.IconButton(icon=ft.Icons.PLAY_ARROW_ROUNDED, icon_size=40)

    def on_karaoke_volume_change(e):
        idx = int(e.control.data)
        player.set_volume(idx, e.control.value / 100)
        page.update()

    def on_karaoke_mute_toggle(e):
        idx = int(e.control.data)
        player.toggle_mute(idx)
        if player.muted[idx]:
            karaoke_mute_buttons[idx].icon = ft.Icons.VOLUME_OFF
        else:
            karaoke_mute_buttons[idx].icon = ft.Icons.VOLUME_UP
        page.update()

    for i, (label, icon) in enumerate(zip(stem_labels, stem_icons)):
        default_val = 0 if i == 0 else 100
        slider = ft.Slider(
            min=0, max=100, value=default_val, divisions=100,
            label="{value}%", expand=True, data=str(i),
            on_change=on_karaoke_volume_change,
        )
        karaoke_sliders.append(slider)
        mute_btn = ft.IconButton(
            icon=ft.Icons.VOLUME_OFF if i == 0 else ft.Icons.VOLUME_UP,
            tooltip=f"Mute {label}",
            data=str(i),
            on_click=on_karaoke_mute_toggle,
        )
        karaoke_mute_buttons.append(mute_btn)

    karaoke_stem_rows = [
        ft.Row(
            controls=[
                ft.Icon(icon, size=20),
                ft.Text(label, width=60, weight=ft.FontWeight.W_500),
                karaoke_sliders[i],
                karaoke_mute_buttons[i],
            ],
            alignment=ft.MainAxisAlignment.CENTER,
        )
        for i, (label, icon) in enumerate(zip(stem_labels, stem_icons))
    ]

    karaoke_lyrics_state: dict = {
        "parsed": None,
        "lines": [],
        "last_idx": -1,
        "font_size": 16,
        "offset_ms": 0,
    }

    # ── Play Tab (rewritten layout) ──
    GAME_STEM_INFO = {
        0: ("Vocals", ft.Icons.MIC),
        1: ("Drums", ft.Icons.MUSIC_NOTE),
        2: ("Bass", ft.Icons.GRAPHIC_EQ),
        3: ("Other", ft.Icons.PIANO),
    }

    def _build_stems_indicator(level: int) -> ft.Control:
        """Build a row of chips showing which stems are playing at this reveal level."""
        revealed = REVEAL_ORDER[: level + 1]
        chips = []
        for idx in revealed:
            name, icon = GAME_STEM_INFO[idx]
            chips.append(
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Icon(icon, size=18, color=ft.Colors.GREEN_400),
                            ft.Text(name, size=12, weight=ft.FontWeight.W_500),
                        ],
                        spacing=6,
                        tight=True,
                    ),
                    padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                    border_radius=20,
                    bgcolor=ft.Colors.GREEN_900,
                    border=ft.Border.all(1, ft.Colors.GREEN_700),
                )
            )
        return ft.Row(
            controls=[
                ft.Icon(ft.Icons.PLAY_CIRCLE, size=20, color=ft.Colors.GREY_400),
                ft.Text("Now playing:", size=13, color=ft.Colors.GREY_400),
                ft.Row(controls=chips, spacing=8, wrap=True),
            ],
            spacing=8,
            alignment=ft.MainAxisAlignment.CENTER,
            wrap=True,
        )

    game_stems_indicator = ft.Container(
        content=_build_stems_indicator(0),
        padding=ft.Padding.symmetric(vertical=4),
    )

    guess_field = ft.TextField(
        label="Your guess",
        hint_text="Type song name or artist to see their songs",
        width=280,
        border_radius=8,
    )
    guess_btn = ft.Button("Guess", icon=ft.Icons.CHECK_CIRCLE)
    add_stems_btn = ft.OutlinedButton(
        "Add more stems",
        icon=ft.Icons.ADD_CIRCLE_OUTLINE,
    )
    skip_song_btn = ft.OutlinedButton(
        "Skip song",
        icon=ft.Icons.SKIP_NEXT,
    )

    game_mode_row = ft.Row(
        controls=[guess_field, guess_btn, add_stems_btn],
        alignment=ft.MainAxisAlignment.CENTER,
        wrap=True,
        visible=False,
    )

    skip_song_row = ft.Row(
        controls=[skip_song_btn],
        alignment=ft.MainAxisAlignment.CENTER,
        visible=False,
    )

    game_artist_songs_container = ft.Container(
        content=ft.Column(controls=[], scroll=ft.ScrollMode.AUTO),
        visible=False,
        padding=ft.Padding.only(top=8),
    )

    game_mode_card = ft.Container(
        content=ft.Column(
            controls=[
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Icon(ft.Icons.CASINO, size=22, color=ft.Colors.AMBER_400),
                            ft.Text("Guess the song!", size=15, weight=ft.FontWeight.W_600),
                        ],
                        spacing=8,
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                    padding=ft.Padding.only(bottom=8),
                ),
                game_stems_indicator,
                ft.Container(
                    content=game_mode_row,
                    padding=ft.Padding.only(top=4),
                ),
                game_artist_songs_container,
            ],
            spacing=0,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            tight=True,
        ),
        padding=ft.Padding.symmetric(horizontal=16, vertical=14),
        border_radius=12,
        border=ft.Border.all(1, ft.Colors.GREY_700),
        bgcolor=ft.Colors.SURFACE_CONTAINER,
        visible=False,
    )

    song_header = ft.Container(
        content=ft.Row(
            controls=[song_title_text, metadata_text],
            spacing=12,
            wrap=True,
            alignment=ft.MainAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(vertical=8),
    )

    play_tab_no_song = ft.Container(
        content=ft.Column(
            controls=[
                ft.Icon(ft.Icons.MUSIC_NOTE, size=64, color=ft.Colors.GREY_500),
                ft.Text("No song loaded", size=20, weight=ft.FontWeight.W_600),
                ft.Text(
                    "Pick a random song from the Setup tab, or load stems from a folder.",
                    size=14,
                    color=ft.Colors.GREY_400,
                    text_align=ft.TextAlign.CENTER,
                ),
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            alignment=ft.MainAxisAlignment.CENTER,
            spacing=16,
            tight=True,
        ),
        padding=40,
    )

    play_tab_game_content = ft.Column(
        controls=[
            transport_bar,
            ft.Divider(height=8, color=ft.Colors.TRANSPARENT),
            song_header,
            game_mode_card,
            skip_song_row,
            mixing_desk,
            ft.Divider(height=8, color=ft.Colors.TRANSPARENT),
        ],
        tight=True,
        spacing=8,
    )
    play_tab_game_content.visible = False

    # ── Helpers ──
    update_lock = threading.Lock()

    def _format_duration(seconds: float) -> str:
        if seconds < 60:
            return f"{int(seconds)}s"
        m, s = int(seconds) // 60, int(seconds) % 60
        return f"{m}m {s}s" if s > 0 else f"{m}m"

    def _progress_status(
        current: int, total: int, start_time: float, label: str = "Processing"
    ) -> str:
        pct = int(100 * current / total) if total > 0 else 0
        elapsed = time.time() - start_time
        return f"{label}... {pct}% — {_format_duration(elapsed)} elapsed"

    def format_time(ms: int) -> str:
        s = ms // 1000
        return f"{s // 60}:{s % 60:02d}"

    def _cancel_seek_timer():
        nonlocal position_timer
        if position_timer is not None:
            try:
                position_timer.cancel()
            except Exception:
                pass
            position_timer = None

    async def _safe_page_update():
        with update_lock:
            try:
                page.update()
            except RuntimeError:
                pass  # Session destroyed

    def update_seek_bar():
        if not player.loaded:
            return
        try:
            pos = player.get_position()
            dur = player.get_duration()
            if dur > 0:
                seek_slider.max = dur
                karaoke_seek_slider.max = dur
                if not seeking_flag[0]:
                    seek_slider.value = pos
                    time_label.value = f"{format_time(pos)} / {format_time(dur)}"
                    karaoke_seek_slider.value = pos
                    karaoke_time_label.value = f"{format_time(pos)} / {format_time(dur)}"

                parsed = karaoke_lyrics_state.get("parsed")
                lines = karaoke_lyrics_state.get("lines") or []
                if parsed and lines:
                    offset_ms = karaoke_lyrics_state.get("offset_ms", 0)
                    adj_pos = pos - offset_ms
                    current_idx = -1
                    for i, (ts, _) in enumerate(parsed):
                        if ts <= adj_pos:
                            current_idx = i
                    if current_idx != karaoke_lyrics_state.get("last_idx", -1):
                        karaoke_lyrics_state["last_idx"] = current_idx
                        for i, txt in enumerate(lines):
                            if i == current_idx:
                                txt.color = ft.Colors.AMBER_400
                                txt.weight = ft.FontWeight.BOLD
                            else:
                                txt.color = ft.Colors.GREY_400
                                txt.weight = ft.FontWeight.NORMAL

                page.run_task(_safe_page_update)

            if player.playing:
                nonlocal position_timer
                _cancel_seek_timer()
                position_timer = threading.Timer(0.25, update_seek_bar)
                position_timer.daemon = True
                position_timer.start()
            else:
                _cancel_seek_timer()
        except RuntimeError:
            pass  # Session destroyed

    def on_seek(e):
        seeking_flag[0] = False
        player.seek(int(e.control.value))
        update_seek_bar()

    seek_slider.on_change_end = on_seek
    karaoke_seek_slider.on_change_end = on_seek

    def toggle_play():
        if not player.loaded:
            return
        if player.playing:
            player.pause()
            play_btn.icon = ft.Icons.PLAY_ARROW_ROUNDED
            karaoke_play_btn.icon = ft.Icons.PLAY_ARROW_ROUNDED
            _cancel_seek_timer()
        else:
            player.play()
            play_btn.icon = ft.Icons.PAUSE_ROUNDED
            karaoke_play_btn.icon = ft.Icons.PAUSE_ROUNDED
            update_seek_bar()
        page.update()

    karaoke_play_btn.on_click = lambda _: toggle_play()

    def karaoke_stop_click(_):
        if not player.loaded:
            return
        player.stop()
        player.seek(0)
        play_btn.icon = ft.Icons.PLAY_ARROW_ROUNDED
        karaoke_play_btn.icon = ft.Icons.PLAY_ARROW_ROUNDED
        seek_slider.value = 0
        karaoke_seek_slider.value = 0
        dur = player.get_duration()
        time_label.value = f"0:00 / {format_time(dur)}"
        karaoke_time_label.value = f"0:00 / {format_time(dur)}"
        _cancel_seek_timer()
        page.update()

    def _normalize(s: str) -> str:
        return "".join(c for c in s.lower() if c.isalnum() or c.isspace()).strip()

    def _guess_matches(guess: str, actual: str) -> bool:
        g, a = _normalize(guess), _normalize(actual)
        return g in a or a in g or g == a

    def _songs_by_artist(query: str) -> list[tuple[str, str]]:
        """Return [(display_name, artist)] for songs where artist matches query. Empty if no match."""
        path = (parent_folder_field.value or "").strip()
        if not path or not os.path.isdir(path) or len((query or "").strip()) < 2:
            return []
        q = _normalize((query or "").strip())
        if not q:
            return []
        result = []
        for sp in scan_stems_folder(path):
            entry = get_cached_entry(sp) or {}
            artist = (entry.get("artist_name") or "").strip()
            display = (entry.get("display_name") or "").strip() or os.path.basename(os.path.normpath(sp))
            if not artist and " - " in display:
                parts = display.split(" - ", 1)
                if len(parts) == 2:
                    artist = parts[0].strip()
            if artist and q in _normalize(artist):
                result.append((display, artist))
        return result

    def on_guess_change(_):
        query = (guess_field.value or "").strip()
        matches = _songs_by_artist(query)
        col = game_artist_songs_container.content
        col.controls.clear()
        if matches:
            col.controls.append(
                ft.Text(f"Songs by artist matching \"{query}\":", size=12, color=ft.Colors.GREY_400)
            )
            for display, _ in matches[:15]:
                def make_click_handler(song_name: str):
                    def handler(_):
                        guess_field.value = song_name
                        page.update()
                    return handler
                col.controls.append(
                    ft.GestureDetector(
                        content=ft.Text(f"  • {display}", size=13, color=ft.Colors.GREY_300),
                        on_tap=make_click_handler(display),
                        mouse_cursor=ft.MouseCursor.CLICK,
                    )
                )
            if len(matches) > 15:
                col.controls.append(
                    ft.Text(f"  ... and {len(matches) - 15} more", size=12, color=ft.Colors.GREY_500)
                )
            game_artist_songs_container.visible = True
        else:
            game_artist_songs_container.visible = False
        page.update()

    def _end_game_mode():
        nonlocal game_mode
        game_mode = False
        song_title_text.value = current_song_name or "???"
        metadata_text.visible = False
        game_mode_card.visible = False
        mixing_desk.visible = True
        player.set_reveal_level(3)
        for i in range(len(STEM_NAMES)):
            sliders[i].value = 100
            mute_buttons[i].icon = ft.Icons.VOLUME_UP
            player.muted[i] = False
            player.set_volume(i, 1.0)
        page.update()

    def on_guess_click(_):
        if not game_mode or not current_song_name:
            return
        guess = (guess_field.value or "").strip()
        if not guess:
            show_error("Enter your guess.")
            return
        if _guess_matches(guess, current_song_name):
            if folder_game_mode and current_stems_folder:
                mark_song_guessed(current_stems_folder)
            snack.content = ft.Text("Correct!")
            snack.open = True
            _end_game_mode()
        else:
            show_error("Wrong. Try again or reveal more stems.")

    def on_add_stems_click(_):
        nonlocal reveal_level
        if not game_mode:
            return
        reveal_level = min(3, reveal_level + 1)
        player.set_reveal_level(reveal_level)
        game_stems_indicator.content = _build_stems_indicator(reveal_level)
        if reveal_level >= 3:
            _end_game_mode()
        page.update()

    def _pick_and_load_next_song() -> tuple[bool, str | None]:
        """Pick a random unguessed song from parent folder and load it. Returns (success, error_msg)."""
        path = (parent_folder_field.value or "").strip()
        if not path or not os.path.isdir(path):
            return False, "Enter the path to a folder containing song subfolders."
        songs = scan_stems_folder(path)
        if not songs:
            return False, "No valid song subfolders found (each must have vocals.mp3, drums.mp3, bass.mp3, other.mp3)."
        guessed = load_guessed()
        unguessed = [s for s in songs if os.path.normpath(os.path.abspath(s)) not in guessed]
        playable = [s for s in unguessed if _has_complete_metadata(s)]
        if not playable:
            if not unguessed:
                return False, "All songs in this folder have been guessed!"
            return False, "No playable songs. Run 'Fetch metadata' first. Songs need both year and view count."
        chosen = random.choice(playable)
        entry = get_cached_entry(chosen)
        folder_name = os.path.basename(os.path.normpath(chosen))
        song_name = (entry.get("display_name") or "").strip() or folder_name
        year, view_count = get_cached_metadata(chosen) or (None, None)
        load_and_show(chosen, song_name, year=year, view_count=view_count, from_folder_game=True)
        return True, None

    def on_skip_song_click(_):
        if not folder_game_mode:
            show_error("Skip song only works when playing from a folder. Use 'Play from folder' first.")
            return
        progress_ring.visible = True
        skip_song_btn.disabled = True
        page.update()

        def run():
            try:
                ok, err = _pick_and_load_next_song()
                if ok:
                    status_text.value = "Listen and guess — or reveal more stems!"
                else:
                    show_error(err or "No more songs to skip to.")
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                show_error(f"Error: {exc}")
            finally:
                progress_ring.visible = False
                skip_song_btn.disabled = False
                page.run_task(_safe_page_update)

        threading.Thread(target=run, daemon=True).start()

    def load_and_show(
        stems_folder: str,
        song_name: str | None = None,
        year: int | None = None,
        view_count: int | None = None,
        from_folder_game: bool = False,
    ):
        nonlocal current_song_name, current_stems_folder, folder_game_mode, game_mode, reveal_level
        _cancel_seek_timer()
        try:
            player.load_stems(stems_folder)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            show_error(f"Failed to load stems: {exc}")
            return

        current_song_name = song_name or os.path.basename(os.path.normpath(stems_folder))
        current_stems_folder = stems_folder if from_folder_game else None
        folder_game_mode = from_folder_game
        game_mode = True
        reveal_level = 0
        for i in range(len(STEM_NAMES)):
            sliders[i].value = 100
            player.set_volume(i, 1.0)
        player.set_reveal_level(0)

        song_title_text.value = "??? — Guess the song!"
        if from_folder_game:
            year_str = str(year) if year is not None else "?"
            views_str = format_view_count(view_count)
            metadata_text.value = f"Year: {year_str} | Views: {views_str}"
            metadata_text.visible = True
        else:
            metadata_text.visible = False
        play_tab_no_song.visible = False
        play_tab_game_content.visible = True
        mixing_desk.visible = False
        game_mode_card.visible = True
        game_mode_row.visible = True
        skip_song_row.visible = from_folder_game
        game_stems_indicator.content = _build_stems_indicator(0)
        guess_field.value = ""
        game_artist_songs_container.content.controls.clear()
        game_artist_songs_container.visible = False
        transport_bar.visible = True
        play_btn.icon = ft.Icons.PLAY_ARROW_ROUNDED
        seek_slider.value = 0
        time_label.value = f"0:00 / {format_time(player.get_duration())}"
        seek_slider.max = player.get_duration()
        status_text.value = "Listen and guess — or reveal more stems!"
        page.update()

    guess_btn.on_click = on_guess_click
    add_stems_btn.on_click = on_add_stems_click
    skip_song_btn.on_click = on_skip_song_click
    guess_field.on_submit = lambda _: on_guess_click(None)
    guess_field.on_change = on_guess_change

    stems_folder_field = ft.TextField(
        label="Or paste path to folder with stems",
        hint_text="e.g. C:\\stems\\MySong or path with vocals.mp3, drums.mp3, bass.mp3, other.mp3",
        expand=True,
        border_radius=8,
    )

    def load_stems_from_path(_):
        path = (stems_folder_field.value or "").strip()
        if not path:
            show_error("Enter the full path to a folder containing the 4 stem MP3 files.")
            return
        if not os.path.isdir(path):
            show_error(f"Not a folder or not found: {path}")
            return
        if not all(os.path.isfile(os.path.join(path, f"{s}.mp3")) for s in STEM_NAMES):
            show_error("Folder must contain vocals.mp3, drums.mp3, bass.mp3, other.mp3")
            return
        load_and_show(path)

    load_stems_btn = ft.OutlinedButton(
        "Load stems",
        icon=ft.Icons.FOLDER_OPEN,
        on_click=load_stems_from_path,
    )

    def _tk_file_dialog(mode: str, on_result, **kwargs):
        """Run tkinter file/folder dialog in thread; call on_result(path) when done."""

        def _run():
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", -10000)
            if mode == "file":
                path = filedialog.askopenfilename(**kwargs)
            else:
                path = filedialog.askdirectory(**kwargs)
            root.destroy()
            if path:
                on_result(path)

        threading.Thread(target=_run, daemon=True).start()

    def browse_stems_folder(_):
        def on_path(path: str):
            stems_folder_field.value = path
            load_stems_from_path(None)
            page.update()

        _tk_file_dialog("dir", on_path, title="Select folder with stems")

    browse_stems_btn = ft.OutlinedButton(
        "Browse...",
        icon=ft.Icons.FOLDER_OPEN,
        on_click=browse_stems_folder,
    )

    # ── Play from Folder (game mode) ──
    parent_folder_field = ft.TextField(
        label="Play from folder",
        hint_text="e.g. C:\\stems (folder with song subfolders)",
        value=STEMS_DIR,
        expand=True,
        border_radius=8,
    )
    play_folder_field = ft.TextField(
        label="Play from folder",
        hint_text="e.g. C:\\stems (folder with song subfolders)",
        value=STEMS_DIR,
        expand=True,
        border_radius=8,
    )

    def _sync_folder_to_play(_=None):
        pv = (parent_folder_field.value or "").strip()
        if (play_folder_field.value or "").strip() != pv:
            play_folder_field.value = pv
            page.update()

    def _sync_folder_to_parent(_=None):
        pv = (play_folder_field.value or "").strip()
        if (parent_folder_field.value or "").strip() != pv:
            parent_folder_field.value = pv
            page.update()

    parent_folder_field.on_change = lambda _: _sync_folder_to_play()
    play_folder_field.on_change = lambda _: _sync_folder_to_parent()

    def pick_random_click(_):
        parent_folder_field.value = (play_folder_field.value or "").strip() or parent_folder_field.value

        def run():
            progress_ring.visible = True
            pick_random_btn.disabled = True
            page.run_task(_safe_page_update)
            try:
                ok, err = _pick_and_load_next_song()
                if ok:
                    status_text.value = "Listen and guess — or reveal more stems!"
                else:
                    show_error(err or "Could not pick a song.")
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                show_error(f"Error: {exc}")
            finally:
                progress_ring.visible = False
                progress_bar.visible = False
                pick_random_btn.disabled = False
                page.run_task(_safe_page_update)

        threading.Thread(target=run, daemon=True).start()

    def browse_parent_folder(_):
        def on_path(p: str):
            if p:
                parent_folder_field.value = p
                play_folder_field.value = p
                page.update()

        _tk_file_dialog("dir", on_path, title="Select folder with song subfolders")

    def _run_fetch_metadata(force_refresh: bool = False):
        path = (parent_folder_field.value or "").strip()
        if not path:
            show_error("Enter the path to a folder containing song subfolders.")
            return
        if not os.path.isdir(path):
            show_error(f"Not a folder or not found: {path}")
            return

        def run():
            progress_ring.visible = True
            fetch_metadata_btn.disabled = True
            force_refresh_btn.disabled = True
            pick_random_btn.disabled = True
            page.run_task(_safe_page_update)
            try:
                songs = scan_stems_folder(path)
                if not songs:
                    show_error("No valid song subfolders found.")
                    return
                if force_refresh:
                    clear_cached_metadata_for_paths(songs)
                total = len(songs)
                progress_bar.visible = True
                start_time = time.time()
                for i, song_path in enumerate(songs):
                    progress_bar.value = (i + 1) / total if total > 0 else 0
                    status_text.value = _progress_status(
                        i + 1, total, start_time, "Fetching metadata"
                    )
                    page.run_task(_safe_page_update)
                    song_name = os.path.basename(os.path.normpath(song_path))
                    entry = get_cached_entry(song_path) or {}
                    _fetch_missing_metadata(song_path, entry, song_name)
                status_text.value = "Done."
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                show_error(f"Error: {exc}")
            finally:
                progress_ring.visible = False
                progress_bar.visible = False
                fetch_metadata_btn.disabled = False
                force_refresh_btn.disabled = False
                pick_random_btn.disabled = False
                page.run_task(_safe_page_update)

        threading.Thread(target=run, daemon=True).start()

    def fetch_all_metadata_click(_):
        _run_fetch_metadata(force_refresh=False)

    def force_refresh_metadata_click(_):
        _run_fetch_metadata(force_refresh=True)

    fetch_metadata_btn = ft.OutlinedButton(
        "Fetch metadata",
        icon=ft.Icons.CLOUD_DOWNLOAD,
        on_click=fetch_all_metadata_click,
    )
    force_refresh_btn = ft.OutlinedButton(
        "Force re-fetch",
        icon=ft.Icons.REFRESH,
        tooltip="Clear cached metadata and re-fetch (fixes wrong metadata from previous fetches)",
        on_click=force_refresh_metadata_click,
    )

    pick_random_btn = ft.Button(
        "Pick Random Song",
        icon=ft.Icons.CASINO,
        on_click=pick_random_click,
    )

    browse_parent_btn = ft.OutlinedButton(
        "Browse...",
        icon=ft.Icons.FOLDER_OPEN,
        on_click=browse_parent_folder,
    )

    def upload_song_list_click(_):
        if not ffmpeg_available:
            show_error("FFmpeg not found. Install FFmpeg first.")
            return

        def on_path(path: str):
            if not path or not os.path.isfile(path):
                return
            with open(path, encoding="utf-8", errors="ignore") as f:
                queries = [line.strip() for line in f if line.strip()]
            if not queries:
                show_error("File is empty or has no valid lines.")
                return

            def run_batch():
                progress_ring.visible = True
                process_btn.disabled = True
                upload_list_btn.disabled = True
                page.run_task(_safe_page_update)

                total = len(queries)
                progress_bar.visible = True
                start_time = time.time()
                for i, query in enumerate(queries):
                    progress_bar.value = (i + 1) / total if total > 0 else 0
                    status_text.value = _progress_status(i + 1, total, start_time)
                    page.run_task(_safe_page_update)
                    try:
                        song_name = None
                        for name in os.listdir(STEMS_DIR):
                            if query.lower().replace(" ", "") in name.lower().replace(" ", ""):
                                if stems_exist(name):
                                    song_name = name
                                    break
                        if song_name and stems_exist(song_name):
                            continue
                        file_path, song_name = download_song(query)
                        if not stems_exist(song_name):
                            split_audio(file_path, song_name)
                        stems_folder = os.path.join(STEMS_DIR, song_name)
                        fetch_metadata_for_song(stems_folder)
                    except Exception as exc:
                        traceback.print_exc(file=sys.stderr)
                        show_error(f"Error on '{query[:30]}...': {exc}")
                        page.run_task(_safe_page_update)

                status_text.value = "Done."
                progress_ring.visible = False
                progress_bar.visible = False
                process_btn.disabled = False
                upload_list_btn.disabled = False
                page.run_task(_safe_page_update)

            threading.Thread(target=run_batch, daemon=True).start()

        _tk_file_dialog("file", on_path, filetypes=[("Text files", "*.txt")])

    upload_list_btn.on_click = upload_song_list_click

    # ── Process Pipeline ──
    def process_click(_e):
        query = search_field.value.strip()
        if not query:
            show_error("Please enter a song name.")
            return
        if not ffmpeg_available:
            show_error(
                "FFmpeg not found. Install from https://www.gyan.dev/ffmpeg/builds/ "
                "(Essentials), extract to C:\\ffmpeg, and add C:\\ffmpeg\\bin to PATH."
            )
            return

        def run():
            progress_ring.visible = True
            process_btn.disabled = True
            page.run_task(_safe_page_update)

            try:
                progress_bar.visible = True
                progress_bar.value = None
                start_time = time.time()

                def _elapsed():
                    return _format_duration(time.time() - start_time)

                status_text.value = f"Processing... ({_elapsed()})"
                page.run_task(_safe_page_update)

                song_name = None
                for name in os.listdir(STEMS_DIR):
                    if query.lower().replace(" ", "") in name.lower().replace(" ", ""):
                        if stems_exist(name):
                            song_name = name
                            break

                if song_name and stems_exist(song_name):
                    stems_folder = os.path.join(STEMS_DIR, song_name)
                else:
                    status_text.value = f"Downloading... ({_elapsed()})"
                    page.run_task(_safe_page_update)
                    file_path, song_name = download_song(query)

                    if stems_exist(song_name):
                        stems_folder = os.path.join(STEMS_DIR, song_name)
                    else:
                        status_text.value = f"Splitting stems... ({_elapsed()})"
                        page.run_task(_safe_page_update)
                        stems_folder = split_audio(file_path, song_name)

                status_text.value = f"Fetching metadata... ({_elapsed()})"
                page.run_task(_safe_page_update)
                fetch_metadata_for_song(stems_folder)

                load_and_show(stems_folder, song_name)

            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                show_error(f"Error: {exc}")
                status_text.value = "Failed"
                page.run_task(_safe_page_update)
            finally:
                progress_ring.visible = False
                progress_bar.visible = False
                process_btn.disabled = False
                page.run_task(_safe_page_update)

        threading.Thread(target=run, daemon=True).start()

    # ── Wire up callbacks (defined after all handlers exist) ──
    search_field.on_submit = lambda _: process_click(None)
    process_btn.on_click = lambda _: process_click(None)

    # ── Tab instructions (shown on info icon hover) ──
    setup_instructions = (
        "Setup tab — How to use:\n"
        "• Search: Paste a YouTube URL or search for a song.\n"
        "• Process: Downloads, splits into stems, and fetches metadata (year, views, lyrics) in one go.\n"
        "• Upload list: Batch process multiple URLs from a text file (downloads, splits, fetches metadata).\n"
        "• Stems folder: Path where processed stems are saved. Click 'Load stems' to load a song.\n"
        "• Parent folder: For 'Play from folder' mode. Set path to a folder containing stem subfolders.\n"
        "• Fetch metadata: Fetches only missing details (year, view count, lyrics) per song. Skips fields already present.\n"
        "• Force refresh: Clears cached metadata and re-fetches everything for all songs."
    )
    play_instructions = (
        "Play tab — How to use:\n"
        "• Pick random: Loads a random unguessed song from the folder (or use Load stems in Setup for a specific song).\n"
        "• Mixer: Use sliders to reveal or hide each stem. Mute buttons toggle individual stems.\n"
        "• Guess the song!: Start the guessing game. Type your guess and click Guess to submit.\n"
        "• Reveal levels: Quickly set how many stems are audible (0–3).\n"
        "• Skip song: Skip to another random song (only when playing from folder).\n"
        "• Play/Pause and seek bar: Control playback and scrub through the song.\n"
        "• Songs need year and view count to be playable. Run Fetch metadata in Setup if needed."
    )

    setup_info_icon = ft.Icon(
        ft.Icons.INFO_OUTLINE,
        size=20,
        color=ft.Colors.GREY_500,
        tooltip=setup_instructions,
    )
    play_info_icon = ft.Icon(
        ft.Icons.INFO_OUTLINE,
        size=20,
        color=ft.Colors.GREY_500,
        tooltip=play_instructions,
    )

    song_list_instructions = (
        "Song List — How to use:\n"
        "• Set folder path (or click Sync from Setup) and click Refresh.\n"
        "• Run Fetch metadata in Setup tab first if year, views, or lyrics show as placeholders.\n"
        "• Click column headers to sort. Use filter fields to search by song, artist, year, or views.\n"
        "• Edit song name, artist, year, view count — click Apply to save.\n"
        "• Toggle 'Was guessed?' to mark/unmark a song as guessed.\n"
        "• Remove: deletes the song from the database (metadata + guessed). Does not delete files."
    )
    song_list_info_icon = ft.Icon(
        ft.Icons.INFO_OUTLINE,
        size=20,
        color=ft.Colors.GREY_500,
        tooltip=song_list_instructions,
    )

    # ── Song List tab ──
    song_list_folder_field = ft.TextField(
        label="Folder path",
        hint_text="Same as Setup's 'Play from folder'",
        value=(parent_folder_field.value or "").strip() or STEMS_DIR,
        expand=True,
        border_radius=8,
    )
    song_list_data: list[dict] = []
    song_list_sort_col = "display_name"
    song_list_sort_asc = True
    def _on_filter_change(_):
        _build_song_list()
        page.update()

    song_list_filter_song = ft.TextField(hint_text="Filter song", width=160, border_radius=6, dense=True, on_change=_on_filter_change)
    song_list_filter_artist = ft.TextField(hint_text="Filter artist", width=120, border_radius=6, dense=True, on_change=_on_filter_change)
    song_list_filter_year = ft.TextField(hint_text="Filter year", width=60, border_radius=6, dense=True, on_change=_on_filter_change)
    song_list_filter_views = ft.TextField(hint_text="Filter views", width=80, border_radius=6, dense=True, on_change=_on_filter_change)

    def _song_matches_filters(row: dict) -> bool:
        qs = (song_list_filter_song.value or "").strip().lower()
        qa = (song_list_filter_artist.value or "").strip().lower()
        qy = (song_list_filter_year.value or "").strip().lower()
        qv = (song_list_filter_views.value or "").strip().lower()
        if qs and qs not in (row.get("display_name") or "").lower():
            return False
        if qa and qa not in (row.get("artist_name") or "").lower():
            return False
        if qy and qy not in str(row.get("year") or ""):
            return False
        if qv and qv not in str(row.get("view_count") or ""):
            return False
        return True

    def _sort_song_list(rows: list[dict]) -> list[dict]:
        col = song_list_sort_col
        asc = song_list_sort_asc
        guessed_set = load_guessed()

        def key(r):
            if col == "is_guessed":
                k = os.path.normpath(os.path.abspath(r["song_path"]))
                return 1 if k in guessed_set else 0
            v = r.get(col)
            if v is None:
                return "" if col in ("display_name", "artist_name") else 0
            return (v or "").lower() if isinstance(v, str) else (v or 0)

        return sorted(rows, key=key, reverse=not asc)

    def _on_song_list_header_click(col: str):
        nonlocal song_list_sort_col, song_list_sort_asc
        if song_list_sort_col == col:
            song_list_sort_asc = not song_list_sort_asc
        else:
            song_list_sort_col = col
            song_list_sort_asc = True
        _build_song_list()
        page.update()

    def _header_cell(label: str, col: str, width: int) -> ft.Control:
        arrow = " ▲" if song_list_sort_col == col and song_list_sort_asc else " ▼" if song_list_sort_col == col else ""
        return ft.GestureDetector(
            content=ft.Text(label + arrow, size=12, color=ft.Colors.GREY_400, weight=ft.FontWeight.W_500),
            on_tap=lambda _, c=col: _on_song_list_header_click(c),
            mouse_cursor=ft.MouseCursor.CLICK,
        )

    song_list_header_container = ft.Container(
        content=ft.Row(controls=[], spacing=8),
        padding=ft.Padding.symmetric(vertical=6, horizontal=8),
        border=ft.Border(bottom=ft.BorderSide(1, ft.Colors.GREY_700)),
    )

    song_list_filter_row = ft.Container(
        content=ft.Row(
            controls=[
                ft.Container(width=28),
                song_list_filter_song,
                song_list_filter_artist,
                song_list_filter_year,
                song_list_filter_views,
                ft.Container(width=24),
                ft.Container(width=70),
            ],
            spacing=8,
        ),
        padding=ft.Padding.symmetric(vertical=4, horizontal=8),
        border=ft.Border(bottom=ft.BorderSide(1, ft.Colors.GREY_800)),
    )

    song_list_container = ft.Column(controls=[], scroll=ft.ScrollMode.AUTO, expand=True)

    def _build_song_list():
        """Populate song_list_container from song_list_data (filtered and sorted)."""
        song_list_header_container.content = ft.Row(
            controls=[
                ft.Text("#", size=12, color=ft.Colors.GREY_500, width=28),
                ft.Container(content=_header_cell("Song", "display_name", 180), width=180),
                ft.Container(content=_header_cell("Artist", "artist_name", 140), width=140),
                ft.Container(content=_header_cell("Year", "year", 70), width=70),
                ft.Container(content=_header_cell("Views", "view_count", 90), width=90),
                ft.Text("Lrc", size=12, color=ft.Colors.GREY_500, width=24),
                ft.Container(content=_header_cell("Guessed", "is_guessed", 70), width=70),
                ft.Text("Actions", size=12, color=ft.Colors.GREY_500),
            ],
            spacing=8,
        )
        song_list_container.controls.clear()
        if not song_list_data:
            song_list_container.controls.append(
                ft.Text("Set the folder path and click Refresh to load songs.", color=ft.Colors.GREY_400)
            )
            return
        filtered = [r for r in song_list_data if _song_matches_filters(r)]
        sorted_rows = _sort_song_list(filtered)
        guessed_set = load_guessed()
        for idx, row in enumerate(sorted_rows, 1):
            song_path = row["song_path"]
            key = os.path.normpath(os.path.abspath(song_path))
            display_name = row.get("display_name", "")
            artist_name = row.get("artist_name", "")
            has_lyrics = row.get("has_lyrics", False)
            year_val = row.get("year")
            view_count_val = row.get("view_count")
            is_guessed = key in guessed_set

            song_name_field = ft.TextField(
                value=display_name,
                label="Song",
                width=180,
                border_radius=6,
                dense=True,
            )
            artist_field = ft.TextField(
                value=artist_name,
                label="Artist",
                width=140,
                border_radius=6,
                dense=True,
            )
            year_field = ft.TextField(
                value=str(year_val) if year_val is not None else "",
                label="Year",
                width=70,
                border_radius=6,
                dense=True,
            )
            views_field = ft.TextField(
                value=str(view_count_val) if view_count_val is not None else "",
                label="Views",
                width=90,
                border_radius=6,
                dense=True,
            )
            guessed_switch = ft.Switch(
                value=is_guessed,
                label="Guessed",
            )
            lyrics_indicator = ft.Text(
                "✓" if has_lyrics else "—",
                size=14,
                color=ft.Colors.GREEN_400 if has_lyrics else ft.Colors.GREY_500,
                width=24,
                tooltip="Has lyrics" if has_lyrics else "No lyrics",
            )

            def _make_apply_handler(sp, snf, af, yf, vf):
                def handler(_):
                    try:
                        year = int(yf.value) if (yf.value or "").strip() else None
                    except ValueError:
                        year = None
                    try:
                        views = int(vf.value) if (vf.value or "").strip() else None
                    except ValueError:
                        views = None
                    update_cached_metadata(
                        sp,
                        display_name=(snf.value or "").strip() or None,
                        artist_name=(af.value or "").strip() or None,
                        year=year,
                        view_count=views,
                    )
                    snack.content = ft.Text("Saved.")
                    snack.open = True
                    page.update()

                return handler

            def _make_guessed_handler(sp, sw):
                def handler(_):
                    if sw.value:
                        mark_song_guessed(sp)
                    else:
                        unmark_song_guessed(sp)
                    snack.content = ft.Text("Guessed status updated.")
                    snack.open = True
                    page.update()

                return handler

            def _make_remove_handler(sp, card):
                def handler(_):
                    remove_song_from_db(sp)
                    song_list_data[:] = [r for r in song_list_data if r["song_path"] != sp]
                    _build_song_list()
                    snack.content = ft.Text("Song removed from database.")
                    snack.open = True
                    page.update()

                return handler

            apply_btn = ft.IconButton(
                icon=ft.Icons.CHECK,
                icon_color=ft.Colors.GREEN_400,
                tooltip="Apply changes",
                on_click=_make_apply_handler(song_path, song_name_field, artist_field, year_field, views_field),
            )
            guessed_switch.on_change = _make_guessed_handler(song_path, guessed_switch)
            remove_btn = ft.IconButton(
                icon=ft.Icons.DELETE_FOREVER,
                icon_color=ft.Colors.ERROR,
                tooltip="Remove from database (keeps files)",
            )

            row = ft.Container(
                content=ft.Row(
                    controls=[
                        ft.Text(str(idx), size=14, color=ft.Colors.GREY_500, width=28),
                        song_name_field,
                        artist_field,
                        year_field,
                        views_field,
                        lyrics_indicator,
                        guessed_switch,
                        apply_btn,
                        remove_btn,
                    ],
                    spacing=8,
                    wrap=True,
                    alignment=ft.MainAxisAlignment.START,
                ),
                padding=ft.Padding.symmetric(vertical=6, horizontal=8),
                border=ft.Border.all(1, ft.Colors.GREY_800),
                border_radius=8,
            )
            remove_btn.on_click = _make_remove_handler(song_path, row)
            song_list_container.controls.append(row)

    def song_list_sync_click(_):
        song_list_folder_field.value = parent_folder_field.value or ""
        page.update()

    def _load_song_list_data():
        """Load song_list_data from folder. Call before _build_song_list."""
        nonlocal song_list_data
        path = (song_list_folder_field.value or "").strip()
        song_list_data = []
        if not path or not os.path.isdir(path):
            return
        songs = scan_stems_folder(path)
        guessed_set = load_guessed()
        for song_path in sorted(songs):
            key = os.path.normpath(os.path.abspath(song_path))
            folder_name = os.path.basename(os.path.normpath(song_path))
            entry = get_cached_entry(song_path) or {}
            display_name = (entry.get("display_name") or "").strip() or folder_name
            artist_name = (entry.get("artist_name") or "").strip()
            if not artist_name and " - " in display_name:
                parts = display_name.split(" - ", 1)
                if len(parts) == 2:
                    artist_name, display_name = parts[0].strip(), parts[1].strip()
            song_list_data.append({
                "song_path": song_path,
                "display_name": display_name,
                "artist_name": artist_name,
                "year": entry.get("year"),
                "view_count": entry.get("view_count"),
                "has_lyrics": bool((entry.get("lyrics") or "").strip()),
                "is_guessed": key in guessed_set,
            })

    def song_list_refresh_click(_):
        _load_song_list_data()
        _build_song_list()
        page.update()

    _build_song_list()

    song_list_tab_content = ft.Column(
        controls=[
            ft.Row(
                controls=[song_list_info_icon],
                alignment=ft.MainAxisAlignment.START,
            ),
            ft.Row(
                controls=[
                    song_list_folder_field,
                    ft.OutlinedButton("Sync from Setup", icon=ft.Icons.SYNC, on_click=song_list_sync_click),
                    ft.OutlinedButton("Refresh", icon=ft.Icons.REFRESH, on_click=song_list_refresh_click),
                ],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Divider(height=8, color=ft.Colors.TRANSPARENT),
            song_list_header_container,
            song_list_filter_row,
            song_list_container,
        ],
        expand=True,
        scroll=ft.ScrollMode.AUTO,
    )

    # ── Karaoke tab ──
    karaoke_instructions = (
        "Karaoke — How to use:\n"
        "• Set folder path (or click Sync from Setup) and click Refresh. Only songs with lyrics are shown.\n"
        "• Run Fetch metadata in Setup tab if the list is empty or songs lack lyrics (fetches only missing details).\n"
        "• Select a song and click Load to play it.\n"
        "• Default: vocals muted, other stems at full volume (instrumental backing).\n"
        "• Sync offset (−0.5s / +0.5s): Adjust if lyrics are ahead or behind the music.\n"
        "• Adjust stem sliders to mix your karaoke experience."
    )
    karaoke_info_icon = ft.Icon(
        ft.Icons.INFO_OUTLINE,
        size=20,
        color=ft.Colors.GREY_500,
        tooltip=karaoke_instructions,
    )

    karaoke_folder_field = ft.TextField(
        label="Folder path",
        hint_text="Same as Setup's 'Play from folder'",
        value=(parent_folder_field.value or "").strip() or STEMS_DIR,
        expand=True,
        border_radius=8,
    )
    karaoke_song_dropdown = ft.Dropdown(
        label="Choose song",
        hint_text="Refresh to load songs",
        width=280,
        border_radius=8,
    )
    karaoke_songs: list[str] = []

    def karaoke_refresh_click(_):
        path = (karaoke_folder_field.value or "").strip()
        karaoke_songs.clear()
        karaoke_song_dropdown.options = []
        if path and os.path.isdir(path):
            songs = scan_stems_folder(path)
            for sp in sorted(songs):
                entry = get_cached_entry(sp) or {}
                if not (entry.get("lyrics") or "").strip():
                    continue
                karaoke_songs.append(sp)
                name = os.path.basename(os.path.normpath(sp))
                display = (entry.get("display_name") or "").strip() or name
                karaoke_song_dropdown.options.append(ft.dropdown.Option(key=sp, text=display))
        karaoke_song_dropdown.value = None
        if path and os.path.isdir(path) and not karaoke_songs:
            snack.content = ft.Text("No songs with lyrics. Run Fetch metadata in Setup tab first.")
            snack.open = True
        page.update()

    def karaoke_load_click(_):
        sel = karaoke_song_dropdown.value
        if not sel or sel not in karaoke_songs:
            show_error("Select a song first.")
            return
        try:
            _cancel_seek_timer()
            player.load_stems(sel)
            player.set_reveal_level(3)
            player.set_volume(0, 0.0)
            player.set_volume(1, 1.0)
            player.set_volume(2, 1.0)
            player.set_volume(3, 1.0)
            player.muted[0] = True
            player.muted[1] = False
            player.muted[2] = False
            player.muted[3] = False
            for i in range(4):
                karaoke_sliders[i].value = 0 if i == 0 else 100
                karaoke_mute_buttons[i].icon = ft.Icons.VOLUME_OFF if i == 0 else ft.Icons.VOLUME_UP
            karaoke_seek_slider.value = 0
            karaoke_seek_slider.max = player.get_duration()
            karaoke_time_label.value = f"0:00 / {format_time(player.get_duration())}"
            karaoke_play_btn.icon = ft.Icons.PLAY_ARROW_ROUNDED

            entry = get_cached_entry(sel) or {}
            lyrics_raw = entry.get("lyrics")
            karaoke_lyrics_state["last_idx"] = -1
            if lyrics_raw:
                parsed = parse_lrc(lyrics_raw)
                karaoke_lyrics_state["parsed"] = parsed
                font_sz = karaoke_lyrics_state.get("font_size", 16)
                lines = []
                for _, text in parsed:
                    lines.append(ft.Text(text, size=font_sz))
                karaoke_lyrics_state["lines"] = lines
                karaoke_lyrics_font_label.value = str(font_sz)
                karaoke_lyrics_container.content = ft.Column(
                    controls=lines,
                    scroll=ft.ScrollMode.AUTO,
                    expand=True,
                )
            else:
                karaoke_lyrics_state["parsed"] = None
                karaoke_lyrics_state["lines"] = []
                karaoke_lyrics_container.content = ft.Column(
                    controls=[ft.Text("No lyrics available. Run Fetch metadata to try fetching lyrics.", color=ft.Colors.GREY_500)],
                    scroll=ft.ScrollMode.AUTO,
                    expand=True,
                )
            page.update()
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            show_error(f"Failed to load: {exc}")

    def karaoke_sync_click(_):
        karaoke_folder_field.value = parent_folder_field.value or ""
        page.update()

    def karaoke_lyrics_font_change(delta: int):
        state = karaoke_lyrics_state
        state["font_size"] = max(10, min(36, state.get("font_size", 16) + delta))
        for txt in (state.get("lines") or []):
            txt.size = state["font_size"]
        karaoke_lyrics_font_label.value = str(state["font_size"])
        page.update()

    karaoke_lyrics_font_label = ft.Text("16", size=14, color=ft.Colors.GREY_400)
    karaoke_lyrics_offset_label = ft.Text("0.0s", size=14, color=ft.Colors.GREY_400)

    def karaoke_lyrics_offset_change(delta_ms: int):
        state = karaoke_lyrics_state
        state["offset_ms"] = max(-10000, min(10000, state.get("offset_ms", 0) + delta_ms))
        sec = state["offset_ms"] / 1000
        karaoke_lyrics_offset_label.value = f"{sec:+.1f}s"
        state["last_idx"] = -1
        update_seek_bar()
        page.update()

    karaoke_lyrics_font_row = ft.Row(
        controls=[
            ft.Text("Font:", size=14, color=ft.Colors.GREY_400),
            ft.IconButton(ft.Icons.REMOVE, icon_size=20, on_click=lambda _: karaoke_lyrics_font_change(-2)),
            karaoke_lyrics_font_label,
            ft.IconButton(ft.Icons.ADD, icon_size=20, on_click=lambda _: karaoke_lyrics_font_change(2)),
        ],
        alignment=ft.MainAxisAlignment.START,
        spacing=4,
    )

    karaoke_lyrics_offset_row = ft.Row(
        controls=[
            ft.Text("Sync offset:", size=14, color=ft.Colors.GREY_400, tooltip="Lyrics ahead of music? Click −. Behind? Click +."),
            ft.OutlinedButton("−0.5s", on_click=lambda _: karaoke_lyrics_offset_change(-500), tooltip="Lyrics appear 0.5s earlier"),
            karaoke_lyrics_offset_label,
            ft.OutlinedButton("+0.5s", on_click=lambda _: karaoke_lyrics_offset_change(500), tooltip="Lyrics appear 0.5s later"),
        ],
        alignment=ft.MainAxisAlignment.START,
        spacing=8,
    )

    karaoke_stop_btn = ft.IconButton(
        icon=ft.Icons.STOP_ROUNDED,
        icon_size=36,
        tooltip="Stop",
        on_click=karaoke_stop_click,
    )
    karaoke_transport_bar = ft.Container(
        content=ft.Row(
            controls=[karaoke_play_btn, karaoke_stop_btn, karaoke_seek_slider, karaoke_time_label],
            alignment=ft.MainAxisAlignment.CENTER,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(horizontal=10, vertical=5),
        border_radius=16,
        border=ft.Border.all(1, ft.Colors.GREY_800),
    )

    karaoke_mixing_desk = ft.Container(
        content=ft.Column(karaoke_stem_rows, spacing=4),
        padding=ft.Padding.symmetric(horizontal=10, vertical=15),
        border_radius=16,
        border=ft.Border.all(1, ft.Colors.GREY_800),
    )

    karaoke_lyrics_container = ft.Container(
        content=ft.Column(
            controls=[ft.Text("No lyrics available. Run Fetch metadata to try fetching lyrics.", color=ft.Colors.GREY_500)],
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        ),
        height=200,
        padding=ft.Padding.symmetric(horizontal=10, vertical=8),
        border_radius=12,
        border=ft.Border.all(1, ft.Colors.GREY_800),
    )

    karaoke_tab_content = ft.Column(
        controls=[
            ft.Row(controls=[karaoke_info_icon], alignment=ft.MainAxisAlignment.START),
            ft.Row(
                controls=[
                    karaoke_folder_field,
                    ft.OutlinedButton("Sync from Setup", icon=ft.Icons.SYNC, on_click=karaoke_sync_click),
                    ft.OutlinedButton("Refresh", icon=ft.Icons.REFRESH, on_click=karaoke_refresh_click),
                ],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Row(
                controls=[
                    karaoke_song_dropdown,
                    ft.Button("Load", icon=ft.Icons.PLAY_CIRCLE, on_click=karaoke_load_click),
                ],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Divider(height=12, color=ft.Colors.TRANSPARENT),
            karaoke_lyrics_font_row,
            karaoke_lyrics_offset_row,
            karaoke_lyrics_container,
            ft.Divider(height=8, color=ft.Colors.TRANSPARENT),
            karaoke_transport_bar,
            ft.Divider(height=8, color=ft.Colors.TRANSPARENT),
            karaoke_mixing_desk,
        ],
        expand=True,
        scroll=ft.ScrollMode.AUTO,
        alignment=ft.MainAxisAlignment.START,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
    )

    # ── Layout ──
    setup_tab_content = ft.Column(
        controls=[
            ft.Row(
                controls=[setup_info_icon],
                alignment=ft.MainAxisAlignment.START,
            ),
            ft.Row(
                controls=[search_field, process_btn, upload_list_btn, progress_ring],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            status_text,
            progress_bar,
            ft.Row(
                controls=[stems_folder_field, load_stems_btn, browse_stems_btn],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Divider(height=10, color=ft.Colors.TRANSPARENT),
            ft.Row(
                controls=[parent_folder_field, fetch_metadata_btn, force_refresh_btn, browse_parent_btn],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
        ],
        scroll=ft.ScrollMode.AUTO,
    )
    play_tab_content = ft.Column(
        controls=[
            ft.Row(
                controls=[play_info_icon],
                alignment=ft.MainAxisAlignment.START,
            ),
            ft.Row(
                controls=[
                    play_folder_field,
                    ft.OutlinedButton("Browse...", icon=ft.Icons.FOLDER_OPEN, on_click=browse_parent_folder),
                    pick_random_btn,
                ],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            ft.Divider(height=8, color=ft.Colors.TRANSPARENT),
            play_tab_no_song,
            play_tab_game_content,
        ],
        tight=True,
        scroll=ft.ScrollMode.AUTO,
    )

    def _on_tab_change(e):
        idx = e.control.selected_index if hasattr(e.control, "selected_index") else 1
        page.title = f"FunTunes — {['Setup', 'Play', 'Karaoke', 'Song List'][idx]}"

        def _auto_load_for_tab():
            try:
                if idx == 1:
                    if not player.loaded:
                        ok, _ = _pick_and_load_next_song()
                        if ok:
                            page.run_task(_safe_page_update)
                elif idx == 2:
                    karaoke_refresh_click(None)
                    page.run_task(_safe_page_update)
                elif idx == 3:
                    song_list_refresh_click(None)
                    page.run_task(_safe_page_update)
            except Exception:
                pass

        threading.Thread(target=_auto_load_for_tab, daemon=True).start()

    page.add(
        ft.Text("FunTunes", size=32, weight=ft.FontWeight.BOLD),
        ft.Text(
            "Turn any song into a playable multi-track mixer",
            size=14, color=ft.Colors.GREY_400,
        ),
        ft.Divider(height=20, color=ft.Colors.TRANSPARENT),
        ft.Tabs(
            selected_index=1,
            length=4,
            expand=True,
            on_change=lambda e: (_on_tab_change(e), page.update()),
            content=ft.Column(
                expand=True,
                controls=[
                    ft.TabBar(
                        tabs=[
                            ft.Tab(label="Setup", icon=ft.Icons.SETTINGS),
                            ft.Tab(label="Play", icon=ft.Icons.PLAY_CIRCLE),
                            ft.Tab(label="Karaoke", icon=ft.Icons.MIC),
                            ft.Tab(label="Song List", icon=ft.Icons.LIST),
                        ]
                    ),
                    ft.TabBarView(
                        expand=True,
                        controls=[setup_tab_content, play_tab_content, karaoke_tab_content, song_list_tab_content],
                    ),
                ],
            ),
        ),
    )

    def _auto_load_song():
        time.sleep(0.2)
        try:
            ok, _ = _pick_and_load_next_song()
            if ok:
                page.update()
        except Exception:
            pass

    threading.Thread(target=_auto_load_song, daemon=True).start()


# When packaged (PyInstaller), use web browser view to avoid flet_desktop executable
# which is not bundled. Use flet build windows for native desktop packaging.
_view = ft.AppView.WEB_BROWSER if getattr(sys, "frozen", False) else ft.AppView.FLET_APP
ft.run(main, view=_view)
