# anime-remux

Interactive batch MKV remuxer for anime archives built with Python and FFmpeg.

Combines video, audio, subtitles, and embedded font attachments from two or more release folders into clean `.mkv` files — **with zero re-encoding** (`-c copy`) and zero third-party Python dependencies.

## Features

- **Automatic episode matching** across 2+ folders using filename patterns (`S01E05`, `EP05`, `[01]`, ` - 12 `, etc.).
- **Template-based selection:** inspects the first common episode with `ffprobe` and lets you choose 1 video track, any number of audio/subtitle tracks, default flags, and font attachment folders (`-map X:t?`).
- **Player compatibility:** automatically moves your chosen default audio track to stream #1 (`a:0`).
- **Batch verification before muxing:** checks every episode against the template for stream count changes (`v`/`a`/`s`), codec/language mismatches, and duration differences over `1.0s` (potential desync). Font count differences are ignored.
- **Safer multi-input MKV muxing:** uses `-fflags +genpts` and `-max_interleave_delta 0` and surfaces FFmpeg warnings.
- **Optional spec-based naming:** e.g. `Ai_Monogatari_9_Love_Stories_[01]_(H264_704x528_MP3+AAC_jpn+ukr+rus).mkv`.

## Requirements

- `ffmpeg` and `ffprobe` installed and available in your system `PATH` (on Windows: `winget install Gyan.FFmpeg`)
- Python 3.8+ (only needed if running from source instead of the `.exe`)

## Download (Windows)

Grab the latest standalone `anime_remux.exe` from the **Releases** page on the right side of this repository.

> **Note:** Since the executable is not code-signed, Windows Defender or SmartScreen may show a warning on first run. If you prefer, you can inspect and run `anime_remux.py` directly with Python.

## Usage

Run `anime_remux.exe` (double-click it) or run the script from a terminal:

```bash
python anime_remux.py
```

You can also pass 2 or more folder paths directly as arguments:

```bash
python anime_remux.py "path/to/folder1" "path/to/folder2"
```

Follow the interactive prompts to pick your video, audio, subtitles, default tracks, font attachments, and output naming format. Output files are saved to a `remuxed_mkv` folder (or any custom directory you choose).

## License

MIT
