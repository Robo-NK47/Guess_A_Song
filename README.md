# FunTunes (Guess a Song!)

**Turn any song into a playable multi-track mixer** — a guessing game where you reveal stems (vocals, drums, bass, other) to identify the song.

## Features

- **Play**: Load songs and mix stems with sliders. Mute/unmute individual tracks.
- **Guess the Song**: Game mode — reveal stems gradually and type your guess.
- **Karaoke**: Sing along with synced lyrics (vocals muted, instrumental backing).
- **Song List**: Browse, sort, filter, and manage your library with metadata (year, views, lyrics).
- **Setup**: Download from YouTube, split into stems (Demucs), fetch metadata (year, views, lyrics from LRCLIB and Shironet for Hebrew songs).

## Stems Library

Pre-processed stems are available on Google Drive:

**[Download stems (dist folder)](https://drive.google.com/drive/folders/1MBll_O9344ajL45rgItSc_3z6flhyGR2?usp=drive_link)**

Download and extract to your project folder, or point the app's "Play from folder" / "Stems folder" to the extracted location.

## Prerequisites

- **Python 3.10+**
- **FFmpeg** — [Download](https://ffmpeg.org/download.html) or `brew install ffmpeg` (Mac)
- **PyTorch** (installed via `demucs`)

## Quick Start

```bash
pip install -r requirements.txt
python main.py
```

## Building

See [BUILD.md](BUILD.md) for Windows (.exe) and macOS build instructions.

## License

MIT
