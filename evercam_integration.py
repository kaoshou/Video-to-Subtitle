# -*- coding: utf-8 -*-
"""
EverCam 網頁課程字幕播放器整合模組
與開源專案 evercam-subtitle-player (https://github.com/kaoshou/evercam-subtitle-player) 深度整合，
提供 EverCam 課程專案自動辨識、字幕原生解析轉檔、subtitles-data.js 生成與播放器一鍵自動部署功能。
"""

import os
import sys
import re
import json
import html
from safe_files import SafeDirectory
from datetime import datetime, timezone

SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".mp3", ".wav"}
MAX_SUBTITLE_BYTES = 32 * 1024 * 1024


def _read_limited(directory, name, limit=MAX_SUBTITLE_BYTES):
    with directory.open_read(name) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{name} 超過檔案大小限制。")
    return raw


def get_evercam_assets_dir():
    """取得內建 evercam_player 前端資產目錄路徑 (相容源碼模式與 PyInstaller 打包環境)"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base_dir = getattr(sys, "_MEIPASS")
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    
    asset_dir = os.path.join(base_dir, "assets", "evercam_player")
    return asset_dir


def is_evercam_folder(folder_path):
    """
    檢查指定目錄是否符合 EverCam 課程專案特徵
    條件：目錄存在、包含 config.js，且包含 media.mp4 或常見影音檔案
    """
    if not folder_path or not os.path.isdir(folder_path):
        return False
    
    config_file = os.path.join(folder_path, "config.js")
    if not os.path.isfile(config_file):
        return False
    
    # 檢查是否含有 media.mp4 或其他影音檔
    for item in os.listdir(folder_path):
        ext = os.path.splitext(item)[1].lower()
        if ext in SUPPORTED_VIDEO_EXTENSIONS and os.path.isfile(os.path.join(folder_path, item)):
            return True
            
    return False


def detect_evercam_project(path):
    """
    自給定檔案或目錄路徑，自動溯源檢測是否屬於 EverCam 專案
    回傳: (is_evercam: bool, course_folder: str or None)
    """
    if not path or not os.path.exists(path):
        return False, None
    
    if os.path.isdir(path):
        if is_evercam_folder(path):
            return True, os.path.abspath(path)
        return False, None
    
    # 若傳入的是檔案路徑，檢查其父目錄
    parent_dir = os.path.dirname(os.path.abspath(path))
    if is_evercam_folder(parent_dir):
        return True, parent_dir
        
    return False, None


def _canonical_language(lang_code):
    """將語言代碼標準化為 BCP 47 格式 (如 zh-tw -> zh-TW, en -> en)"""
    if not lang_code:
        return "zh-TW"
    parts = lang_code.split("-")
    if len(parts) == 1:
        return parts[0].lower()
    
    norm = [parts[0].lower()]
    for p in parts[1:]:
        if len(p) == 2:
            norm.append(p.upper())
        elif len(p) == 4:
            norm.append(p.capitalize())  # 如 Hant, Hans
        else:
            norm.append(p)
    return "-".join(norm)


def _convert_to_seconds(timecode_str):
    """將時間代碼字串 (00:01:23,456 或 01:23.456) 轉換為秒數 (float)"""
    s = timecode_str.strip()
    match = re.search(r"^(?:(\d+):)?(\d{2}):(\d{2})[,.](\d{1,3})", s)
    if not match:
        raise ValueError(f"無效的時間代碼: {timecode_str}")
    
    hours_str, minutes_str, seconds_str, fraction_str = match.groups()
    hours = int(hours_str) if hours_str else 0
    minutes = int(minutes_str)
    seconds = int(seconds_str)
    fraction_padded = fraction_str.ljust(3, "0")[:3]
    ms = int(fraction_padded)
    
    total_seconds = hours * 3600 + minutes * 60 + seconds + ms / 1000.0
    return round(total_seconds, 3)


def _clean_cue_text(text):
    """清理字幕內容：替換換行、去除 HTML 標籤與特殊標記"""
    if not text:
        return ""
    clean = re.sub(r"(?i)<br\s*/?>", "\n", text)
    clean = re.sub(r"\{[^\}]+\}", "", clean)  # 去除 ASS/SSA 標籤
    clean = re.sub(r"<[^>]+>", "", clean)     # 去除 HTML 標籤
    clean = html.unescape(clean)
    return clean.strip()


def parse_subtitles_to_cues(subtitle_path):
    """
    解析 SRT 或 WebVTT 字幕檔，提取時間軸與文字
    回傳: list[dict] [{'start': 1.23, 'end': 4.56, 'text': '...'}]
    """
    if not os.path.isfile(subtitle_path):
        return []
    
    # 支援 UTF-8 (含 UTF-8 BOM 自動消除)
    with SafeDirectory(os.path.dirname(os.path.abspath(subtitle_path))) as directory:
        content = _read_limited(directory, os.path.basename(subtitle_path)).decode("utf-8-sig", errors="replace")
        
    return _parse_subtitle_text(content)


def _parse_subtitle_text(content):
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = content.split("\n")
    cues = []
    line_index = 0
    total_lines = len(lines)
    
    while line_index < total_lines:
        line = lines[line_index].strip()
        if "-->" not in line:
            line_index += 1
            continue
            
        timing_parts = re.split(r"\s+-->\s+", line, maxsplit=1)
        if len(timing_parts) != 2:
            line_index += 1
            continue
            
        start_token = timing_parts[0].strip()
        end_token = timing_parts[1].strip().split()[0]  # 排除 VTT 可能帶有的樣式設定如 line:0%
        
        try:
            start_sec = _convert_to_seconds(start_token)
            end_sec = _convert_to_seconds(end_token)
        except Exception:
            line_index += 1
            continue
            
        line_index += 1
        text_lines = []
        while line_index < total_lines and lines[line_index].strip():
            text_lines.append(lines[line_index])
            line_index += 1
            
        clean_text = _clean_cue_text("\n".join(text_lines))
        if clean_text and end_sec > start_sec:
            cues.append({
                "start": start_sec,
                "end": end_sec,
                "text": clean_text
            })
            
        line_index += 1
        
    return cues


def generate_subtitles_data_js(course_folder):
    try:
        with SafeDirectory(course_folder) as directory:
            if not is_evercam_folder(course_folder):
                raise ValueError(f"指定路徑非合法 EverCam 課程目錄: {course_folder}")
            payload, script = _compile_subtitles(directory)
            directory.write_bytes("subtitles-data.js", script)
            summary = ", ".join(f"{t['language']}({len(t['cues'])}條)" for t in payload['tracks'])
            return True, f"成功編譯字幕資料 ({summary or '無字幕軌'})", payload
    except (OSError, ValueError) as exc:
        return False, f"字幕資料更新失敗：{exc}", {}


def _compile_subtitles(directory, preferred=None, replacement=None):
    """Compile all selected tracks, including any pending replacement, before deployment."""
        
    subtitle_pattern = re.compile(r"^media\.([A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)\.(srt|vtt)$", re.IGNORECASE)
    generic_pattern = re.compile(r"^media\.(srt|vtt)$", re.IGNORECASE)
    
    # An explicitly selected transcription wins, even if an older file in the
    # other format is present. Otherwise prefer VTT within the same language.
    names = directory.names()
    if replacement is not None and preferred not in names:
        names.append(preferred)
    all_files = sorted(names, key=lambda n: (
        n.casefold() != (preferred or "").casefold(), n != preferred,
        n.lower().endswith('.srt'), n.casefold(), n))
    named_subs = []
    generic_subs = []
    
    for fname in all_files:
        m = subtitle_pattern.match(fname)
        if m:
            named_subs.append((fname, _canonical_language(m.group(1))))
            continue
            
        m_gen = generic_pattern.match(fname)
        if m_gen:
            generic_subs.append(fname)
            
    # A valid named track wins. Retain alternatives until we find actual cues.
    generic = [(name, "zh-TW") for name in generic_subs]
    has_zh_tw = any(lang.lower() == "zh-tw" for _, lang in named_subs)
    final_sub_list = named_subs + generic if has_zh_tw else generic + named_subs
        
    tracks = []
    used_languages = set()
    
    for fname, lang in final_sub_list:
        lang_key = lang.lower()
        if lang_key in used_languages:
            continue  # 同一語言只保留一個
            
        raw = replacement if fname == preferred and replacement is not None else _read_limited(directory, fname)
        cues = _parse_subtitle_text(raw.decode('utf-8-sig', errors='replace'))
        if not cues:
            continue
        
        used_languages.add(lang_key)
        tracks.append({
            "language": lang,
            "source": fname,
            "cues": cues
        })
        
    default_lang = None
    if "zh-tw" in used_languages:
        default_lang = "zh-TW"
    elif tracks:
        default_lang = tracks[0]["language"]
        
    payload = {
        "version": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "defaultLanguage": default_lang,
        "tracks": tracks
    }
    
    js_content = (
        "/* Generated by Video to Subtitle. Do not edit by hand. */\n"
        f"window.EVERCAM_SUBTITLES = {json.dumps(payload, ensure_ascii=False, indent=2)};\n"
    )
    
    return payload, js_content.encode('utf-8')


def deploy_evercam_player(course_folder, source_srt=None, target_lang="zh-TW"):
    """
    一鍵部署 EverCam 現代化網頁播放器至指定課程目錄：
    1. 若有新轉錄的字幕檔，標準化放置至課程目錄 (如 media.zh-TW.srt)
    2. 自動備份原始 index.html 為 index.evercam-original.html (安全無損)
    3. 複製播放器靜態資源 (index.html, css/, js/, tools/, 更新字幕.cmd 等)
    4. 原生生成最新 subtitles-data.js
    回傳: (success: bool, message: str, index_html_path: str)
    """
    if not is_evercam_folder(course_folder):
        return False, "目標路徑不是合法的 EverCam 課程目錄 (未包含 config.js 或影片檔案)", ""
        
    assets_dir = get_evercam_assets_dir()
    if not os.path.isdir(assets_dir):
        return False, f"未找到播放器內建資產目錄: {assets_dir}", ""
        
    try:
        with SafeDirectory(course_folder) as directory:
            directory.check_file("config.js")
            directory.check_file("index.html")
            backup = directory.check_file("index.evercam-original.html")
            directory.check_file("subtitles-data.js")
            # Validate every owned destination before the first write.
            _deploy_assets(assets_dir, directory, check_only=True)
            for name in directory.names():
                if re.fullmatch(r"media(?:\.[A-Za-z0-9-]+)?\.(?:srt|vtt)", name, re.I):
                    info = directory.check_file(name)
                    if info is not None and info.st_size > MAX_SUBTITLE_BYTES:
                        raise ValueError(f"{name} 超過檔案大小限制。")
            subtitle = target_name = backup_name = None
            if source_srt:
                extension = os.path.splitext(source_srt)[1].lower()
                if extension not in (".srt", ".vtt"):
                    raise ValueError("請選擇含時間軸的 SRT 或 VTT 字幕。")
                canon_lang = _canonical_language(target_lang)
                if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", canon_lang):
                    raise ValueError("不合法的字幕語言")
                target_name = f"media.{canon_lang}{extension}"
                existing = directory.check_file(target_name)
                source = os.path.abspath(source_srt)
                with SafeDirectory(os.path.dirname(source)) as source_dir:
                    subtitle = _read_limited(source_dir, os.path.basename(source))
                if not _parse_subtitle_text(subtitle.decode("utf-8-sig")):
                    raise ValueError("未找到有效的字幕時間軸，已保留原有教材。")
                if existing is not None:
                    previous = _read_limited(directory, target_name)
                    if previous == subtitle:
                        subtitle = None
                    else:
                        from uuid import uuid4
                        backup_name = f"{target_name}.backup-{uuid4().hex}"
            _, script = _compile_subtitles(directory, target_name, subtitle)
            if directory.check_file("index.html") is not None and backup is None:
                original = _read_limited(directory, "index.html")
                sample = original.decode("utf-8", errors="ignore")[:2048]
                if "evercam-subtitle-player" not in sample and "EVERCAM_SUBTITLES" not in sample:
                    directory.write_bytes("index.evercam-original.html", original, exclusive=True)
            if subtitle is not None:
                if backup_name:
                    directory.write_bytes(backup_name, previous, exclusive=True)
                directory.write_bytes(target_name, subtitle, exclusive=existing is None)
            _deploy_assets(assets_dir, directory)
            directory.write_bytes("subtitles-data.js", script)
    except (OSError, ValueError) as exc:
        return False, f"部署中止（課程目錄：{course_folder}）：{exc}", ""
    note = f"\n原字幕已備份至 {backup_name}" if backup_name else ""
    return True, "EverCam 字幕播放器部署成功！" + note, os.path.join(course_folder, "index.html")


def _deploy_assets(source, destination, check_only=False):
    """Merge owned assets; never recursively delete user directories."""
    for name in os.listdir(source):
        if name == "subtitles-data.js":
            continue
        path = os.path.join(source, name)
        if os.path.isdir(path):
            if check_only and destination.info(name) is None:
                continue
            with destination.child(name, create=not check_only) as child:
                _deploy_assets(path, child, check_only)
        else:
            destination.check_file(name)
            if not check_only:
                with open(path, "rb") as stream:
                    destination.write_bytes(name, stream.read())


def scan_evercam_courses(base_folder, max_depth=3):
    """
    掃描指定目錄下所有的 EverCam 課程目錄 (支援遞迴搜尋多層子目錄)
    回傳: list[str] 所有符合特徵的 EverCam 課程絕對路徑清單 (排序去重)
    """
    if not base_folder or not os.path.isdir(base_folder):
        return []
        
    abs_base = os.path.abspath(base_folder)
    if is_evercam_folder(abs_base):
        return [abs_base]
        
    found_courses = []
    base_depth = abs_base.rstrip(os.sep).count(os.sep)
    
    for root, dirs, files in os.walk(abs_base):
        cur_depth = root.rstrip(os.sep).count(os.sep) - base_depth
        if cur_depth > max_depth:
            dirs.clear()
            continue
            
        if is_evercam_folder(root):
            found_courses.append(os.path.abspath(root))
            dirs.clear()  # 既已確認為 EverCam 課程目錄，不再深入其內部子資料夾
            
    return sorted(found_courses)


def get_course_status(course_folder):
    """
    取得 EverCam 課程的詳細狀態 (含字幕、影片與播放器就緒情況)
    回傳: dict
      {
        "is_valid": bool,
        "folder_name": str,
        "folder_path": str,
        "video_files": list[str],
        "subtitles": list[dict]: [{"file": str, "lang": str, "count": int}],
        "is_deployed": bool,
        "has_subtitles": bool,
        "preview_url": str
      }
    """
    if not is_evercam_folder(course_folder):
        return {
            "is_valid": False,
            "folder_name": os.path.basename(course_folder) if course_folder else "",
            "folder_path": course_folder,
            "video_files": [],
            "subtitles": [],
            "is_deployed": False,
            "has_subtitles": False,
            "preview_url": ""
        }
        
    folder_name = os.path.basename(course_folder)
    video_files = []
    subtitles = []
    
    subtitle_pattern = re.compile(r"^media(?:\.([A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*))?\.(srt|vtt)$", re.IGNORECASE)
    
    for item in sorted(os.listdir(course_folder)):
        fpath = os.path.join(course_folder, item)
        if not os.path.isfile(fpath):
            continue
            
        ext = os.path.splitext(item)[1].lower()
        if ext in SUPPORTED_VIDEO_EXTENSIONS:
            video_files.append(item)
            
        m = subtitle_pattern.match(item)
        if m:
            lang_part = m.group(1)
            canon_lang = _canonical_language(lang_part) if lang_part else "zh-TW (預設)"
            try:
                cues = parse_subtitles_to_cues(fpath)
                cue_count = len(cues)
            except Exception:
                cue_count = 0
            subtitles.append({
                "file": item,
                "lang": canon_lang,
                "count": cue_count
            })
            
    index_file = os.path.join(course_folder, "index.html")
    is_deployed = False
    if os.path.isfile(index_file):
        try:
            with SafeDirectory(course_folder) as directory, directory.open_read("index.html") as stream:
                head_content = stream.read(8192).decode("utf-8", errors="ignore")[:2048]
            if "evercam-subtitle-player" in head_content or "EVERCAM_SUBTITLES" in head_content:
                is_deployed = True
        except Exception:
            pass
            
    preview_url = f"file:///{os.path.abspath(index_file).replace(os.sep, '/')}" if os.path.isfile(index_file) else ""
    
    return {
        "is_valid": True,
        "folder_name": folder_name,
        "folder_path": os.path.abspath(course_folder),
        "video_files": video_files,
        "subtitles": subtitles,
        "is_deployed": is_deployed,
        "has_subtitles": len(subtitles) > 0,
        "preview_url": preview_url
    }
