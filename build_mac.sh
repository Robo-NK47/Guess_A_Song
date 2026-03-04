#!/bin/bash
# Build FunTunes for macOS. Run this script ON A MAC.
# Prerequisites: Python 3.10+, ffmpeg (brew install ffmpeg)

set -e
cd "$(dirname "$0")"

echo "Building FunTunes for macOS..."

# Create venv if needed
if [ ! -d ".venv312" ]; then
    echo "Creating virtual environment..."
    python3 -m venv .venv312
fi

# Activate and install
source .venv312/bin/activate
pip install -q -r requirements.txt

# Build with PyInstaller (same spec works on Mac)
pyinstaller -y guess_a_song.spec

echo ""
echo "Done! Output: dist/Guess a SONG!"
echo "On macOS this is a Unix executable (no .exe extension)."
echo "Run with: ./dist/Guess\\ a\\ SONG!"
echo ""
echo "Note: You cannot build a Mac app from Windows — you must run this on a Mac."
