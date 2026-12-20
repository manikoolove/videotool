#!/usr/bin/env python3
"""
Інтерактивний пакетний ремуксер аніме-архівів (MKV/MP4 -> MKV) через ffprobe та ffmpeg.
Працює виключно на стандартній бібліотеці Python, без перекодування (-c copy).

Використання:
    python anime_remux.py "шлях/до/папки1" "шлях/до/папки2"
або просто:
    python anime_remux.py
(скрипт сам запитає шляхи до папок)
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
    rel_idx: int      # індекс потоку в межах свого типу (0, 1, 2...)
    codec: str
    lang: str
    title: str
    extra: str
    is_attached_pic: bool = False

    def signature(self) -> Tuple[str, str]:
        """Сигнатура для звірки серії зі зразком."""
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
            parts.append("[обкладинка]")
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
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        print(f"Помилка: не знайдено у PATH: {', '.join(missing)}.")
        print("Встанови FFmpeg (він включає й ffprobe) і спробуй ще раз.")
        sys.exit(1)


def clean_path(raw: str) -> Path:
    return Path(raw.strip().strip('"').strip("'")).expanduser().resolve()


def ask_folders() -> Tuple[List[Path], Path]:
    if len(sys.argv) >= 3:
        folders = [clean_path(arg) for arg in sys.argv[1:]]
    else:
        print("Введи шляхи до 2 або більше папок із серіями (порожній рядок — завершити):")
        folders = []
        while True:
            raw = input(f"  Папка {len(folders) + 1}: ").strip()
            if not raw:
                if len(folders) >= 2:
                    break
                print("  Потрібно вказати щонайменше 2 папки.")
                continue
            p = clean_path(raw)
            if not p.is_dir():
                print(f"  Не знайдено папку: {p}")
                continue
            folders.append(p)

    for p in folders:
        if not p.is_dir():
            print(f"Помилка: шлях не є папкою: {p}")
            sys.exit(1)

    default_out = folders[0].parent / "remuxed_mkv"
    raw_out = input(f"Папка для збереження готових .mkv [{default_out}]: ").strip()
    out_dir = clean_path(raw_out) if raw_out else default_out
    return folders, out_dir


def extract_ep_key(filename: str) -> Optional[str]:
    """Витягує номер серії з назви аніме-файлу (наприклад '01', '12', '12.5')."""
    stem = Path(filename).stem

    # 1. Явні шаблони S01E05 / E05 / EP05 / Episode 05
    explicit = re.search(
        r"(?:s\d{1,2}\s*e|(?<![a-zA-Z])(?:ep|episode)\s*|(?<![a-zA-Z])e)(\d{1,3}(?:\.\d+)?)(?!\d)",
        stem,
        re.IGNORECASE,
    )
    if explicit:
        return normalize_ep(explicit.group(1))

    # 2. Номер серії прямо у квадратних дужках: Ai_Monogatari_9_Love_Stories_[01]_...
    bracket_ep = re.search(r"\[(\d{1,3}(?:\.\d+)?)\]", stem)
    if bracket_ep:
        return normalize_ep(bracket_ep.group(1))

    # Прибираємо теги у дужках і технічні маркери (1080p, x265, 10bit, 1920x1080)
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", stem)
    cleaned = re.sub(
        r"\b(?:\d{3,4}x\d{3,4}|\d{3,4}p|\d{1,2}bit|x26[45]|h\.?26[45]|av1|aac|flac|opus|ac3|eac3)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 3. Класичний фансаб-шаблон " - 05 "
    dash = re.search(r"-\s*(\d{1,3}(?:\.\d+)?)\b", cleaned)
    if dash:
        return normalize_ep(dash.group(1))

    # 4. Останнє окреме число 1–3 цифри (не злиплене з літерами/підкресленням, крім _05_)
    nums = re.findall(r"(?<![a-zA-Z\d])(\d{1,3}(?:\.\d+)?)(?![a-zA-Z\d])", cleaned)
    if nums:
        return normalize_ep(nums[-1])

    return None


def guess_base_title(filename: str) -> str:
    """Акуратно витягує базову назву релізу без [01], характеристик і розширення."""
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
    """Формує назву виду Title_[01]_(H264_704x528_AAC+MP3_ukr+rus+jpn).mkv"""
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
        a_codecs = []
        a_langs = []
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


def normalize_ep(num_str: str) -> str:
    if "." in num_str:
        whole, frac = num_str.split(".", 1)
        return f"{int(whole):02d}.{frac}"
    return f"{int(num_str):02d}"


def scan_folder(folder: Path) -> Dict[str, Path]:
    episodes: Dict[str, Path] = {}
    for file in sorted(folder.iterdir()):
        if not file.is_file() or file.suffix.lower() not in VIDEO_EXTS:
            continue
        key = extract_ep_key(file.name)
        if key is None:
            print(f"  [Увага] Не вдалося визначити номер серії: {file.name}")
            continue
        if key in episodes:
            print(f"  [Увага] Дубль серії {key} у '{folder.name}': {file.name} (залишено {episodes[key].name})")
            continue
        episodes[key] = file
    return episodes


def probe_file(path: Path, folder_idx: int) -> MediaInfo:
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
        raise RuntimeError(f"ffprobe помилка для {path.name}: {res.stderr.strip()}")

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
    text = raw.strip().lower()
    if text in ("", "0", "none", "ні", "-"):
        return [] if allow_empty else None
    if text in ("all", "всі", "усі", "*"):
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
        if allow_none and raw in ("", "0", "none", "ні", "-"):
            return None
        if raw.isdigit() and 1 <= int(raw) <= max_val:
            return int(raw) - 1
        print(f"  Введи число від 1 до {max_val}" + (" (або Enter для 'без вибору')." if allow_none else "."))


def ask_multi(prompt: str, max_val: int, allow_empty: bool = True) -> List[int]:
    while True:
        raw = input(prompt)
        res = parse_multi_choice(raw, max_val, allow_empty=allow_empty)
        if res is not None:
            return res
        print(f"  Введи номери через кому (напр. 1, 2), 'all' або {'0/Enter щоб пропустити' if allow_empty else 'хоча б один номер'}.")


def ep_sort_key(key: str) -> Tuple[int, float]:
    return (int(key.split(".")[0]), float(key))


def main() -> None:
    check_dependencies()
    folders, out_dir = ask_folders()

    print("\nСканую папки та зіставляю номери серій...")
    folder_eps = [scan_folder(f) for f in folders]
    for f, eps in zip(folders, folder_eps):
        print(f"  {f.name}: знайдено {len(eps)} серій")

    common_keys = sorted(set.intersection(*(set(e.keys()) for e in folder_eps)), key=ep_sort_key)
    if not common_keys:
        print("Помилка: не знайдено жодної спільної серії у всіх папках.")
        sys.exit(1)

    all_keys = sorted(set.union(*(set(e.keys()) for e in folder_eps)), key=ep_sort_key)
    missing_keys = [k for k in all_keys if k not in common_keys]
    if missing_keys:
        print(f"  [Увага] Серії, яких бракує в частині папок (пропущено): {', '.join(missing_keys)}")

    sample_key = common_keys[0]
    print(f"\nВикористовую серію #{sample_key} як зразок для вибору доріжок:")
    sample_infos = [probe_file(eps[sample_key], i) for i, eps in enumerate(folder_eps)]

    for i, info in enumerate(sample_infos):
        t_cnt = len(info.streams_by_type["t"])
        print(f"\n--- Папка {i + 1}: {folders[i].name} ({info.path.name}, {info.duration:.2f} с) ---")
        for stype in ("v", "a", "s"):
            for s in info.streams_by_type[stype]:
                print("  " + s.label(folders[i].name))
        if t_cnt:
            print(f"  [{folders[i].name}] t: {t_cnt} вкладених файлів (шрифти/вкладення)")

    # Збираємо плоскі списки для вибору
    all_v = [s for info in sample_infos for s in info.streams_by_type["v"]]
    all_a = [s for info in sample_infos for s in info.streams_by_type["a"]]
    all_s = [s for info in sample_infos for s in info.streams_by_type["s"]]
    folders_with_t = [i for i, info in enumerate(sample_infos) if info.streams_by_type["t"]]

    if not all_v:
        print("Помилка: у зразку не знайдено жодної відеодоріжки.")
        sys.exit(1)

    print("\n=== 1. ВИБІР ВІДЕО (1 доріжка) ===")
    for n, s in enumerate(all_v, 1):
        print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
    v_choice = all_v[ask_single("Обери номер відеодоріжки: ", len(all_v))]

    selected_a: List[StreamInfo] = []
    default_a_pos: Optional[int] = None
    if all_a:
        print("\n=== 2. ВИБІР АУДІО (через кому, напр. 1, 3; 'all' або Enter = без звуку) ===")
        for n, s in enumerate(all_a, 1):
            print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
        a_idxs = ask_multi("Обери аудіодоріжки: ", len(all_a), allow_empty=True)
        selected_a = [all_a[i] for i in a_idxs]
        if selected_a:
            print("Яку аудіодоріжку зробити DEFAULT (та підняти першою для кращої сумісності)?")
            for n, s in enumerate(selected_a, 1):
                print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
            default_a_pos = ask_single("Номер default аудіо (Enter = без default): ", len(selected_a), allow_none=True)
            if default_a_pos is not None and default_a_pos != 0:
                chosen = selected_a.pop(default_a_pos)
                selected_a.insert(0, chosen)
                default_a_pos = 0

    selected_s: List[StreamInfo] = []
    default_s_pos: Optional[int] = None
    if all_s:
        print("\n=== 3. ВИБІР СУБТИТРІВ (через кому; 'all' або Enter = без субтитрів) ===")
        for n, s in enumerate(all_s, 1):
            print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
        s_idxs = ask_multi("Обери субтитри: ", len(all_s), allow_empty=True)
        selected_s = [all_s[i] for i in s_idxs]
        if selected_s:
            print("Яку субтитр-доріжку зробити DEFAULT?")
            for n, s in enumerate(selected_s, 1):
                print(f"  {n}. {s.label(folders[s.folder_idx].name)}")
            default_s_pos = ask_single("Номер default субтитрів (Enter = без default): ", len(selected_s), allow_none=True)

    selected_t_folders: List[int] = []
    if folders_with_t:
        print("\n=== 4. ВКЛАДЕНІ ШРИФТИ (потоки t?) ===")
        for n, fi in enumerate(folders_with_t, 1):
            cnt = len(sample_infos[fi].streams_by_type["t"])
            print(f"  {n}. {folders[fi].name} ({cnt} шт. у зразку)")
        t_idxs = ask_multi("З яких папок переносити ВСІ шрифти (Enter = не переносити): ", len(folders_with_t), allow_empty=True)
        selected_t_folders = [folders_with_t[i] for i in t_idxs]

    # Які папки реально потрібні для збірки
    used_folder_idxs = sorted(
        {v_choice.folder_idx}
        | {s.folder_idx for s in selected_a}
        | {s.folder_idx for s in selected_s}
        | set(selected_t_folders)
    )
    folder_to_input_idx = {fi: idx for idx, fi in enumerate(used_folder_idxs)}

    # Перевірка всіх серій зі зразком
    print(f"\nЗвіряю всі {len(common_keys)} серій зі зразком #{sample_key}...")
    warnings_by_ep: Dict[str, List[str]] = {}
    ep_infos_cache: Dict[str, Dict[int, MediaInfo]] = {}

    for key in common_keys:
        ep_warnings: List[str] = []
        infos: Dict[int, MediaInfo] = {}
        for fi in used_folder_idxs:
            infos[fi] = probe_file(folder_eps[fi][key], fi)
        ep_infos_cache[key] = infos

        # 1. Звірка кількості v/a/s у використаних папках (t ігноруємо)
        for fi in used_folder_idxs:
            for stype in ("v", "a", "s"):
                expected = len(sample_infos[fi].streams_by_type[stype])
                actual = len(infos[fi].streams_by_type[stype])
                if actual != expected:
                    ep_warnings.append(
                        f"{folders[fi].name}: кількість потоків '{stype}' = {actual} (у зразку {expected})"
                    )

        # 2. Звірка кодеків і мов для кожної обраної доріжки
        for sel in [v_choice] + selected_a + selected_s:
            cur = infos[sel.folder_idx].get_stream(sel.stream_type, sel.rel_idx)
            if cur is None:
                ep_warnings.append(
                    f"Відсутня доріжка {sel.stream_type}:{sel.rel_idx} у '{folders[sel.folder_idx].name}'"
                )
            elif cur.signature() != sel.signature():
                ep_warnings.append(
                    f"Змінилась доріжка {sel.stream_type}:{sel.rel_idx} у '{folders[sel.folder_idx].name}': "
                    f"{cur.codec}/{cur.lang or '?'} замість {sel.codec}/{sel.lang or '?'}"
                )

        # 3. Перевірка тривалості (ризик розсинхрону > 1 с)
        base_dur = infos[v_choice.folder_idx].duration
        for fi in used_folder_idxs:
            if fi == v_choice.folder_idx:
                continue
            other_dur = infos[fi].duration
            diff = other_dur - base_dur
            if abs(diff) > DURATION_TOLERANCE_SEC:
                ep_warnings.append(
                    f"Тривалість відрізняється від відео ({base_dur:.2f} с): "
                    f"'{folders[fi].name}' = {other_dur:.2f} с ({diff:+.2f} с)"
                )

        if ep_warnings:
            warnings_by_ep[key] = ep_warnings

    run_mode = "a"
    if warnings_by_ep:
        print(f"\nЗнайдено попередження у {len(warnings_by_ep)} серіях:")
        for key, msgs in warnings_by_ep.items():
            print(f"  Серія #{key}:")
            for m in msgs:
                print(f"    - {m}")
        print("\nЩо робити?")
        print("  [a] Зібрати ВСІ серії (включно з проблемними)")
        print("  [s] Пропустити проблемні, зібрати лише чисті")
        print("  [q] Скасувати")
        while True:
            ans = input("Твій вибір [a/s/q]: ").strip().lower()
            if ans in ("a", "s", "q"):
                run_mode = ans
                break
        if run_mode == "q":
            print("Скасовано.")
            return
    else:
        print("Усі серії повністю відповідають зразку та поріг тривалості (<= 1 с) витримано.")

    # Вибір формату імен вихідних файлів
    print("\n=== 5. ФОРМАТ НАЗВ ВИХІДНИХ ФАЙЛІВ ===")
    orig_preview = f"{sample_infos[v_choice.folder_idx].path.stem}.mkv"
    suggested_title = guess_base_title(sample_infos[v_choice.folder_idx].path.name)
    spec_preview = build_spec_filename(suggested_title, sample_key, v_choice, selected_a)
    print(f"  1. Залишити оригінальну назву -> {orig_preview}")
    print(f"  2. За характеристиками       -> {spec_preview}")
    name_mode = ask_single("Обери формат назв [1/2]: ", 2)
    base_title = suggested_title
    if name_mode == 1:
        custom = input(f"Базова назва [{suggested_title}]: ").strip()
        if custom:
            base_title = custom

    out_dir.mkdir(parents=True, exist_ok=True)
    ok_count = 0
    skip_count = 0
    err_count = 0
    printed_cmd = False

    for idx_num, key in enumerate(common_keys, 1):
        if run_mode == "s" and key in warnings_by_ep:
            print(f"[{idx_num}/{len(common_keys)}] Пропускаю серію #{key} (є попередження)")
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

        # -v warning замість -v error, щоб бачити попередження про DTS/таймкоди
        cmd: List[str] = ["ffmpeg", "-y", "-v", "warning"]
        for fi in used_folder_idxs:
            cmd.extend(["-fflags", "+genpts", "-i", str(infos[fi].path)])

        # Карта відео
        cmd.extend(["-map", f"{folder_to_input_idx[v_choice.folder_idx]}:v:{v_choice.rel_idx}"])

        # Карта аудіо
        for s in selected_a:
            cmd.extend(["-map", f"{folder_to_input_idx[s.folder_idx]}:a:{s.rel_idx}"])

        # Карта субтитрів
        for s in selected_s:
            cmd.extend(["-map", f"{folder_to_input_idx[s.folder_idx]}:s:{s.rel_idx}"])

        # Карта шрифтів/вкладень (t? — не падає, якщо в якійсь серії шрифтів немає)
        for fi in selected_t_folders:
            cmd.extend(["-map", f"{folder_to_input_idx[fi]}:t?"])

        # Без перекодування + безпечний інтерлівінг потоків із різних файлів у MKV
        cmd.extend(["-c", "copy", "-max_interleave_delta", "0"])

        # Явно виставляємо default для аудіо і субтитрів
        for i in range(len(selected_a)):
            flag = "default" if default_a_pos == i else "0"
            cmd.extend([f"-disposition:a:{i}", flag])

        for i in range(len(selected_s)):
            flag = "default" if default_s_pos == i else "0"
            cmd.extend([f"-disposition:s:{i}", flag])

        cmd.append(str(out_path))

        if not printed_cmd:
            print("\nКоманда FFmpeg (для першої серії):")
            print("  " + " ".join(f'"{c}"' if " " in c else c for c in cmd) + "\n")
            printed_cmd = True

        print(f"[{idx_num}/{len(common_keys)}] Збираю серію #{key} -> {out_name} ...", end=" ", flush=True)
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0:
            print("OK")
            if res.stderr.strip():
                print("  [Попередження FFmpeg]:")
                for line in res.stderr.strip().splitlines()[:8]:
                    print("    " + line)
            ok_count += 1
        else:
            print("ПОМИЛКА")
            print("  " + res.stderr.strip().splitlines()[-1] if res.stderr.strip() else "  Невідома помилка ffmpeg")
            err_count += 1

    print(f"\nГотово! Успішно: {ok_count}, пропущено: {skip_count}, помилок: {err_count}.")
    print(f"Результат збережено в: {out_dir}")


if __name__ == "__main__":
    main()
