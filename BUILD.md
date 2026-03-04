# Building FunTunes

## Windows (.exe)

```bash
pip install -r requirements.txt
pyinstaller -y guess_a_song.spec
```

Output: `dist/Guess a SONG!.exe`

## macOS

**You must build on a Mac** — PyInstaller cannot cross-compile from Windows to macOS.

1. Install prerequisites:
   ```bash
   brew install ffmpeg python@3.12
   ```

2. Run the build script:
   ```bash
   chmod +x build_mac.sh
   ./build_mac.sh
   ```

3. Output: `dist/Guess a SONG!` (Unix executable, no `.exe` extension)

4. Run: `./dist/Guess\ a\ SONG!`

## Notes

- FFmpeg must be installed on the target machine (or in PATH) for audio processing.
- The same `guess_a_song.spec` works on both platforms.
