#!/usr/bin/env python3
"""
anime_remux.py — Interactive batch MKV remuxer for anime archives.

Zero external Python dependencies (standard library only). Uses `ffprobe` to
inspect streams and `ffmpeg` with `-c copy` (lossless remuxing, no
re-encoding) to combine video, audio, subtitles, and embedded fonts across
two or more release folders into clean `.mkv` files.

Features:
    - Matches episodes across 2+ folders by episode number extracted from
      filenames (supports `S01E05`, `EP05`, `[01]`, ` - 12 `, etc.).
    - Uses the first common episode as a template to display all video (v),
      audio (a), subtitle (s), and attachment/font (t) streams.
    - Interactive selection of 1 video stream, any number of audio/subtitle
      streams, default flags, and font attachment folders (`-map X:t?`).
    - Automatically moves the chosen default audio stream to track #1 (`a:0`)
      for compatibility with players that ignore the MKV default flag.
    - Verifies every matched episode against the template (stream counts for
      v/a/s, selected codec/language signatures, and duration delta > 1.0s
      to flag potential audio desync). Font count differences are ignored.
    - Uses `-fflags +genpts` and `-max_interleave_delta 0` to prevent FFmpeg
      from dropping secondary audio tracks during multi-input MKV muxing.
    - Optional spec-based output naming, e.g.:
      `Title_[01]_(H264_704x528_MP3+AAC_jpn+ukr+rus).mkv`

Requirements:
    - Python 3.8+
    - FFmpeg and ffprobe available in your system PATH

Usage:
    python anime_remux.py "path/to/folder1" "path/to/folder2"
    python anime_remux.py   # prompts interactively for folder paths

License: MIT
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

VIDEO_EXTS = {".mkv", ".mp4"}
DURATION_TOLERANCE_SEC = 1.0


@dataclass
class StreamInfo:
    folder_idx: int
    stream_type: str  # "v", "a", "s", "t"
    rel_idx: int      # 0-based index within its stream type
    codec: str
    lang: str
    title: str
    extra: str
    is_attached_pic: bool = False

    def signature(self) -> Tuple[str, str]:
        """Minimal identity tuple used to compare episodes against the template."""
        return (self.codec, self.lang)

    def label(self, folder_name: str) -> str:
        parts = [f"codec={self.codec or '?'}"]
        if self.lang:
            parts.append(f"lang={self.lang}")
        if self.title:
            parts.append(f'"{self.title}"')
        if self.extra:
            parts.append(self.extra)
        if self.is_attached_pic:
            parts.append("[cover]")
        return f"[{folder_name}] {self.stream_type}:{self.rel_idx} | " + " | ".join(parts)


@dataclass
class MediaInfo:
    path: Path
    duration: float
    streams_by_type: Dict[str, List[StreamInfo]]

    def get_stream(self, stream_type: str, rel_idx: int) -> Optional[StreamInfo]:
        lst = self.streams_by_type.get(stream_type, [])
        if 0 <= rel_idx < len(lst):
            return lst[rel_idx]
        return None


def check_dependencies() -> None:
    """Verify that both `ffmpeg` and `ffprobe` are available in PATH."""
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        print(f"Error: missing required tool(s) in PATH: {', '.join(missing)}.")
        print("Install FFmpeg (which includes ffprobe) and try again.")
        sys.exit(1)


def clean_path(raw: str) -> Path:
    """Strip surrounding quotes and resolve a user-supplied filesystem path."""
    return Path(raw.strip().strip('"').strip("'")).expanduser().resolve()


def ask_folders() -> Tuple[List[Path], Path]:
    """Read 2+ source folders from CLI arguments or interactively, plus output path."""
    if len(sys.argv) >= 3:
        folders = [clean_path(arg) for arg in sys.argv[1:]]
    else:
        print("Enter paths to 2 or more episode folders (press Enter on a blank line to finish):")
        folders = []
        while True:
            raw = input(f"  Folder {len(folders) + 1}: ").strip()
            if not raw:
                if len(folders) >= 2:
                    break
                print("  Please provide at least 2 folders.")
                continue
            p = clean_path(raw)
            if not p.is_dir():
                print(f"  Directory not found: {p}")
                continue
            folders.append(p)

    for p in folders:
        if not p.is_dir():
            print(f"Error: path is not a directory: {p}")
            sys.exit(1)

    default_out = folders[0].parent / "remuxed_mkv"
    raw_out = input(f"Output folder for remuxed .mkv files [{default_out}]: ").strip()
    out_dir = clean_path(raw_out) if raw_out else default_out
    return folders, out_dir


def normalize_ep(num_str: str) -> str:
    """Zero-pad integer episode numbers (e.g. '1' -> '01', '12.5' -> '12.5')."""
    if "." in num_str:
        whole, frac = num_str.split(".", 1)
        return f"{int(whole):02d}.{frac}"
    return f"{int(num_str):02d}"


def extract_ep_key(filename: str) -> Optional[str]:
    """Extract an episode number from common anime release filenames."""
    stem = Path(filename).stem

    # 1. Explicit patterns: S01E05, E05, EP05, Episode 05
    explicit = re.search(
        r"(?:s\d{1,2}\s*e|(?<![a-zA-Z])(?:ep|episode)\s*|(?<![a-zA-Z])e)(\d{1,3}(?:\.\d+)?)(?!\d)",
        stem,
        re.IGNORECASE,
    )
    if explicit:
        return normalize_ep(explicit.group(1))

    # 2. Bracketed episode number: Ai_Monogatari_9_Love_Stories_[01]_...
    bracket_ep = re.search(r"\[(\d{1,3}(?:\.\d+)?)\]", stem)
    if bracket_ep:
        return normalize_ep(bracket_ep.group(1))

    # Remove remaining bracketed tags and common technical tokens before fallback matching
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", stem)
    cleaned = re.sub(
        r"\b(?:\d{3,4}x\d{3,4}|\d{3,4}p|\d{1,2}bit|x26[45]|h\.?26[45]|av1|aac|flac|opus|ac3|eac3)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 3. Standard fansub delimiter: " - 05 "
    dash = re.search(r"-\s*(\d{1,3}(?:\.\d+)?)\b", cleaned)
    if dash:
        return normalize_ep(dash.group(1))

    # 4. Last standalone 1-3 digit number
    nums = re.findall(r"(?<![a-zA-Z\d])(\d{1,3}(?:\.\d+)?)(?![a-zA-Z\d])", cleaned)
    if nums:
        return normalize_ep(nums[-1])

    return None


def guess_base_title(filename: str) -> str:
    """Derive a clean base release title by stripping bracketed tags and trailing separators."""
    stem = Path(filename).stem
    stem = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", stem)
    stem = re.sub(r"[\s_.-]+$", "", stem)
    stem = re.sub(r"[\s_]+", "_", stem)
    stem = re.sub(r'[<>:"/\\|?*]+', "", stem)
    return stem.strip("_") or "Anime"


def build_spec_filename(
    base_title: str,
    ep_key: str,
    v_stream: StreamInfo,
    a_streams: List[StreamInfo],
) -> str:
    """Build a descriptive output filename such as Title_[01]_(H264_704x528_AAC_jpn).mkv."""
    specs: List[str] = []
    if v_stream.codec:
        specs.append(v_stream.codec.upper())
    if v_stream.extra:
        tokens = v_stream.extra.split()
        res_part = tokens[0] if tokens else ""
        if res_part:
            specs.append(res_part)
        if len(tokens) > 1 and ("10le" in tokens[1] or "10be" in tokens[1]):
            specs.append("10bit")
        elif len(tokens) > 1 and ("12le" in tokens[1] or "12be" in tokens[1]):
            specs.append("12bit")

    if a_streams:
        a_codecs: List[str] = []
        a_langs: List[str] = []
        for s in a_streams:
            c = s.codec.upper()
            if c and c not in a_codecs:
                a_codecs.append(c)
            if s.lang and s.lang not in a_langs:
                a_langs.append(s.lang)
        if a_codecs:
            specs.append("+".join(a_codecs))
        if a_langs:
            specs.append("+".join(a_langs))

    spec_str = "_".join(specs)
    safe_title = re.sub(r'[<>:"/\\|?*]+', "", base_title).strip() or "Anime"
    return f"{safe_title}_[{ep_key}]_({spec_str}).mkv"


def scan_folder(folder: Path) -> Dict[str, Path]:
    """Map detected episode keys to video files inside a single directory."""
    episodes: Dict[str, Path] = {}
    for file in sorted(folder.iterdir()):
        if not file.is_file() or file.suffix.lower() not in VIDEO_EXTS:
            continue
        key = extract_ep_key(file.name)
        if key is None:
            print(f"  [Warning] Could not detect episode number: {file.name}")
            continue
        if key in episodes:
            print(f"  [Warning] Duplicate episode {key} in '{folder.name}': {file.name} (keeping {episodes[key].name})")
            continue
        episodes[key] = file
    return episodes


def probe_file(path: Path, folder_idx: int) -> MediaInfo:
    """Inspect container duration and v/a/s/t streams via ffprobe JSON output."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path.name}: {res.stderr.strip()}")

    data = json.loads(res.stdout)
    fmt_dur = data.get("format", {}).get("duration")
    try:
        duration = float(fmt_dur) if fmt_dur is not None else 0.0
    except ValueError:
        duration = 0.0

    type_map = {"video": "v", "audio": "a", "subtitle": "s", "attachment": "t"}
    streams_by_type: Dict[str, List[StreamInfo]] = {"v": [], "a": [], "s": [], "t": []}

    for s in data.get("streams", []):
        ctype = s.get("codec_type")
        stype = type_map.get(ctype)
        if not stype:
            continue

        rel_idx = len(streams_by_type[stype])
        tags = s.get("tags") or {}
        lang = (tags.get("language") or tags.get("LANGUAGE") or "").lower()
        title = tags.get("title") or tags.get("TITLE") or tags.get("filename") or ""
        codec = s.get("codec_name") or s.get("mimetype") or ""
        is_pic = bool((s.get("disposition") or {}).get("attached_pic") == 1)

        extra = ""
        if stype == "v":
            w, h = s.get("width"), s.get("height")
            pix = s.get("pix_fmt", "")
            extra = f"{w}x{h} {pix}".strip()
        elif stype == "a":
            ch = s.get("channels")
            br = s.get("bit_rate")
            parts = []
            if ch:
                parts.append(f"{ch}ch")
            if br and str(br).isdigit():
                parts.append(f"{int(br) // 1000}kbps")
            extra = " ".join(parts)

        streams_by_type[stype].append(
            StreamInfo(
                folder_idx=folder_idx,
                stream_type=stype,
                rel_idx=rel_idx,
                codec=codec,
                lang=lang,
                title=title,
                extra=extra,
                is_attached_pic=is_pic,
            )
        )

    return MediaInfo(path=path, duration=duration, streams_by_type=streams_by_type)


def parse_multi_choice(raw: str, max_val: int, allow_empty: bool = True) -> Optional[List[int]]:
    """Parse comma/space-separated 1-based selections, 'all', or empty/0."""
    text = raw.strip().lower()
    if text in ("", "0", "none", "no", "-"):
        return [] if allow_empty else None
    if text in ("all", "*"):
        return list(range(max_val))

    picked: List[int] = []
    for token in re.split(r"[,\s]+", text):
        if not token.isdigit():
            return None
        num = int(token)
        if not (1 <= num <= max_val):
            return None
        idx = num - 1
        if idx not in picked:
            picked.append(idx)
    return picked


def ask_single(prompt: str, max_val: int, allow_none: bool = False) -> Optional[int]:
    while True:
        raw = input(prompt).strip().lower()
        if allow_none and raw in ("", "0", "none", "no", "-"):
            return None
        if raw.isdigit() and 1 <= int(raw) <= max_val:
            return int(raw) - 1
        hint = " (or press Enter for none)" if allow_none else ""
        print(f"  Enter a number from 1 to {max_val}{hint}.")


def ask_multi(prompt: str, max_val: int, allow_empty: bool = True) -> List[int]:
    while True:
        raw = input(prompt)
        res = parse_multi_choice(raw, max_val, allow_empty=allow_empty)
        if res is not None:
            return res
        empty_hint = "0/Enter to skip" if allow_empty else "at least one number"
        print(f"  Enter numbers separated by commas (e.g. 1, 2), 'all', or {empty_hint}.")


def ep_sort_key(key: str) -> Tuple[int, float]:
    return (int(key.split(".")[0]), float(key))


def main() -> None:
    check_dependencies()
    folders, out_dir = ask_folders()

    print("\nScanning folders and matching episode numbers...")
    folder_eps = [scan_folder(f) for f in folders]
    for f, eps in zip(folders, folder_eps):
        print(f"  {f.name}: found {len(eps)} episode(s)")

    common_keys = sorted(set.intersection(*(set(e.keys()) for e in folder_eps)), key=ep_sort_key)
    if not common_keys:
        print("Error: no common episodes found across all folders.")
        sys.exit(1)

    all_keys = sorted(set.union(*(set(e.keys()) for e in folder_eps)), key=ep_sort_key)
    missing_keys = [k for k in all_keys if k not in common_keys]
    if missing_keys:
        print(f"  [Warning] Episodes missing from one or more folders (skipped): {', '.join(missing_keys)}")

    sample_key = common_keys[0]
    print(f"\nUsing episode #{sample_key} as the template for stream selection:")
    sample_infos = [probe_file(eps[sample_key], i) for i, eps in enumerate(folder_eps)]

    for i, info in enumerate(sample_infos):
        t_cnt = len(info.streams_by_type["t"])
        print(f"\n--- Folder {i + 1}: {folders[i].name} ({info.path.name}, {info.duration:.2f}s) ---")
        for stype in ("v", "a", "s"):
            for s in info.streams_by_type[stype]:
                print("  " + s.label(folders[i].name))
        if t_cnt:
            print(f"  [{folders[i].name}] t: {t_cnt} attachment(s) (fonts/files)")

    all_v = [s for info in sample_infos for s in info.streams_by_type["v"]]
    all_a = [s for info in sample_infos for s in info.streams_by_type["a"]]
    all_s = [s for info in sample_infos for s in info.streams_by_type["s"]]
    folders_with_t = [i for i, info in enumerate(sample_infos) if info.streams_by_type["t"]]

    if not all_v:
        print("Error: no video streams found in the template episode.")
        sys.exit(1)

    print("\n=== 1. VIDEO SELECTION (1 stream) ===")
    for n, s in enumerate(all_v, 1):
        print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
    v_choice = all_v[ask_single("Select video stream number: ", len(all_v))]

    selected_a: List[StreamInfo] = []
    default_a_pos: Optional[int] = None
    if all_a:
        print("\n=== 2. AUDIO SELECTION (comma-separated, e.g. 1, 3; 'all' or Enter for none) ===")
        for n, s in enumerate(all_a, 1):
            print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
        a_idxs = ask_multi("Select audio stream(s): ", len(all_a), allow_empty=True)
        selected_a = [all_a[i] for i in a_idxs]
        if selected_a:
            print("Which audio stream should be DEFAULT (and placed first for compatibility)?")
            for n, s in enumerate(selected_a, 1):
                print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
            default_a_pos = ask_single("Default audio number (Enter for none): ", len(selected_a), allow_none=True)
            if default_a_pos is not None and default_a_pos != 0:
                chosen = selected_a.pop(default_a_pos)
                selected_a.insert(0, chosen)
                default_a_pos = 0

    selected_s: List[StreamInfo] = []
    default_s_pos: Optional[int] = None
    if all_s:
        print("\n=== 3. SUBTITLE SELECTION (comma-separated; 'all' or Enter for none) ===")
        for n, s in enumerate(all_s, 1):
            print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
        s_idxs = ask_multi("Select subtitle stream(s): ", len(all_s), allow_empty=True)
        selected_s = [all_s[i] for i in s_idxs]
        if selected_s:
            print("Which subtitle stream should be DEFAULT?")
            for n, s in enumerate(selected_s, 1):
                print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
            default_s_pos = ask_single("Default subtitle number (Enter for none): ", len(selected_s), allow_none=True)

    selected_t_folders: List[int] = []
    if folders_with_t:
        print("\n=== 4. EMBEDDED ATTACHMENTS / FONTS (t? streams) ===")
        for n, fi in enumerate(folders_with_t, 1):
            cnt = len(sample_infos[fi].streams_by_type["t"])
            print(f"  {n}. {folders[fi].name} ({cnt} file(s) in template)")
        t_idxs = ask_multi("Copy ALL attachments from folder(s) (Enter for none): ", len(folders_with_t), allow_empty=True)
        selected_t_folders = [folders_with_t[i] for i in t_idxs]

    used_folder_idxs = sorted(
        {v_choice.folder_idx}
        | {s.folder_idx for s in selected_a}
        | {s.folder_idx for s in selected_s}
        | set(selected_t_folders)
    )
    folder_to_input_idx = {fi: idx for idx, fi in enumerate(used_folder_idxs)}

    # Verify all matched episodes against the template
    print(f"\nVerifying all {len(common_keys)} episode(s) against template #{sample_key}...")
    warnings_by_ep: Dict[str, List[str]] = {}
    ep_infos_cache: Dict[str, Dict[int, MediaInfo]] = {}

    for key in common_keys:
        ep_warnings: List[str] = []
        infos: Dict[int, MediaInfo] = {}
        for fi in used_folder_idxs:
            infos[fi] = probe_file(folder_eps[fi][key], fi)
        ep_infos_cache[key] = infos

        # 1. Stream counts for v/a/s (attachment count differences are ignored for anime releases)
        for fi in used_folder_idxs:
            for stype in ("v", "a", "s"):
                expected = len(sample_infos[fi].streams_by_type[stype])
                actual = len(infos[fi].streams_by_type[stype])
                if actual != expected:
                    ep_warnings.append(
                        f"{folders[fi].name}: '{stype}' stream count = {actual} (template has {expected})"
                    )

        # 2. Codec and language signatures for selected streams
        for sel in [v_choice] + selected_a + selected_s:
            cur = infos[sel.folder_idx].get_stream(sel.stream_type, sel.rel_idx)
            if cur is None:
                ep_warnings.append(
                    f"Missing stream {sel.stream_type}:{sel.rel_idx} in '{folders[sel.folder_idx].name}'"
                )
            elif cur.signature() != sel.signature():
                ep_warnings.append(
                    f"Stream {sel.stream_type}:{sel.rel_idx} changed in '{folders[sel.folder_idx].name}': "
                    f"{cur.codec}/{cur.lang or '?'} instead of {sel.codec}/{sel.lang or '?'}"
                )

        # 3. Duration mismatch check (potential desync > 1.0s)
        base_dur = infos[v_choice.folder_idx].duration
        for fi in used_folder_idxs:
            if fi == v_choice.folder_idx:
                continue
            other_dur = infos[fi].duration
            diff = other_dur - base_dur
            if abs(diff) > DURATION_TOLERANCE_SEC:
                ep_warnings.append(
                    f"Duration differs from video ({base_dur:.2f}s): "
                    f"'{folders[fi].name}' = {other_dur:.2f}s ({diff:+.2f}s)"
                )

        if ep_warnings:
            warnings_by_ep[key] = ep_warnings

    run_mode = "a"
    if warnings_by_ep:
        print(f"\nFound warnings in {len(warnings_by_ep)} episode(s):")
        for key, msgs in warnings_by_ep.items():
            print(f"  Episode #{key}:")
            for m in msgs:
                print(f"    - {m}")
        print("\nHow would you like to proceed?")
        print("  [a] Remux ALL episodes (including those with warnings)")
        print("  [s] Skip flagged episodes, remux clean ones only")
        print("  [q] Quit")
        while True:
            ans = input("Choice [a/s/q]: ").strip().lower()
            if ans in ("a", "s", "q"):
                run_mode = ans
                break
        if run_mode == "q":
            print("Cancelled.")
            return
    else:
        print("All episodes match the template and pass the duration check (<= 1.0s delta).")

    print("\n=== 5. OUTPUT FILENAME FORMAT ===")
    orig_preview = f"{sample_infos[v_choice.folder_idx].path.stem}.mkv"
    suggested_title = guess_base_title(sample_infos[v_choice.folder_idx].path.name)
    spec_preview = build_spec_filename(suggested_title, sample_key, v_choice, selected_a)
    print(f"  1. Keep original filename -> {orig_preview}")
    print(f"  2. Use media specs        -> {spec_preview}")
    name_mode = ask_single("Choose naming mode [1/2]: ", 2)
    base_title = suggested_title
    if name_mode == 1:
        custom = input(f"Base title [{suggested_title}]: ").strip()
        if custom:
            base_title = custom

    out_dir.mkdir(parents=True, exist_ok=True)
    ok_count = 0
    skip_count = 0
    err_count = 0
    printed_cmd = False

    for idx_num, key in enumerate(common_keys, 1):
        if run_mode == "s" and key in warnings_by_ep:
            print(f"[{idx_num}/{len(common_keys)}] Skipping episode #{key} (flagged with warnings)")
            skip_count += 1
            continue

        infos = ep_infos_cache[key]
        if name_mode == 1:
            cur_v = infos[v_choice.folder_idx].get_stream("v", v_choice.rel_idx) or v_choice
            cur_a = [
                infos[s.folder_idx].get_stream("a", s.rel_idx) or s
                for s in selected_a
            ]
            out_name = build_spec_filename(base_title, key, cur_v, cur_a)
        else:
            out_name = f"{infos[v_choice.folder_idx].path.stem}.mkv"

        out_path = out_dir / out_name

        # Use `-v warning` so timestamp/DTS issues are visible instead of silently hidden
        cmd: List[str] = ["ffmpeg", "-y", "-v", "warning"]
        for fi in used_folder_idxs:
            cmd.extend(["-fflags", "+genpts", "-i", str(infos[fi].path)])

        cmd.extend(["-map", f"{folder_to_input_idx[v_choice.folder_idx]}:v:{v_choice.rel_idx}"])

        for s in selected_a:
            cmd.extend(["-map", f"{folder_to_input_idx[s.folder_idx]}:a:{s.rel_idx}"])

        for s in selected_s:
            cmd.extend(["-map", f"{folder_to_input_idx[s.folder_idx]}:s:{s.rel_idx}"])

        # `t?` ignores missing attachments without failing if an episode has no fonts
        for fi in selected_t_folders:
            cmd.extend(["-map", f"{folder_to_input_idx[fi]}:t?"])

        # Lossless copy + safe interleaving for multi-input MKV muxing
        cmd.extend(["-c", "copy", "-max_interleave_delta", "0"])

        for i in range(len(selected_a)):
            flag = "default" if default_a_pos == i else "0"
            cmd.extend([f"-disposition:a:{i}", flag])

        for i in range(len(selected_s)):
            flag = "default" if default_s_pos == i else "0"
            cmd.extend([f"-disposition:s:{i}", flag])

        cmd.append(str(out_path))

        if not printed_cmd:
            print("\nFFmpeg command (first episode):")
            print("  " + " ".join(f'"{c}"' if " " in c else c for c in cmd) + "\n")
            printed_cmd = True

        print(f"[{idx_num}/{len(common_keys)}] Remuxing episode #{key} -> {out_name} ...", end=" ", flush=True)
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0:
            print("OK")
            if res.stderr.strip():
                print("  [FFmpeg warnings]:")
                for line in res.stderr.strip().splitlines()[:8]:
                    print("    " + line)
            ok_count += 1
        else:
            print("ERROR")
            print("  " + res.stderr.strip().splitlines()[-1] if res.stderr.strip() else "  Unknown ffmpeg error")
            err_count += 1

    print(f"\nDone! Succeeded: {ok_count}, skipped: {skip_count}, errors: {err_count}.")
    print(f"Output saved to: {out_dir}")


if __name__ == "__main__":
    main()
