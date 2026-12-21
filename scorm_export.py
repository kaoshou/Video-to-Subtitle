"""Build one SCORM 1.2 SCO from trusted player assets and local course data."""
from dataclasses import dataclass
import json
import math
import os
import shutil
from pathlib import Path
import re
import sys
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from safe_files import SafeDirectory, StagedDirectory, ExportCancelled
from web_export import open_source, player_resources, probe_video_stream, read_bounded, read_subtitle
from web_export_form import ExportFormState, find_subtitle_candidates
from web_export_model import SubtitleSource, validate_folder_name


@dataclass(frozen=True)
class Course:
    video: Path
    title: str
    tracks: tuple[SubtitleSource, ...]
    identity: tuple[int, int, int, int]
    chapters: list | None = None


def _identity(stream):
    stat = os.fstat(stream.fileno())
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


# Accept literal object data only. Never run or distribute the original JS.
_STRING = r'''("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')'''
_COMMENTS = re.compile(_STRING + r'|//[^\n]*|/\*.*?\*/', re.S)
_TOKEN = re.compile(_STRING + r'|(?<![\w$])([A-Za-z_$][\w$]*)(?=\s*:)|,(?=\s*[}\]])', re.S)


def _literal(match):
    string, key = match.groups()
    if string:
        if string.startswith("'"):
            return '"' + string[1:-1].replace("\\'", "'").replace('"', '\\"') + '"'
        return string
    return json.dumps(key) if key else ''


def _evercam(folder):
    raw = read_bounded(folder / 'config.js', 8 * 1024 * 1024).decode('utf-8-sig')
    raw = _COMMENTS.sub(lambda m: m.group(1) or ' ', raw)
    data = re.sub(r'^\s*(?:(?:var|let|const)\s+|window\.)?config\s*=\s*', '', raw)
    try:
        config = json.loads(_TOKEN.sub(_literal, data).strip().removesuffix(';'))
        if not isinstance(config, dict) or not isinstance(config.get('index', []), list):
            raise ValueError
        chapters = []
        for item in config.get('index', []):
            ms = float(item['time'])
            if not math.isfinite(ms) or ms < 0 or (chapters and ms < chapters[-1]['time']):
                raise ValueError
            chapters.append(dict(title=str(item.get('title') or '未命名章節'),
                                 time=ms, indent=int(item.get('indent') or 0)))
        return str(config.get('title') or folder.name), chapters
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError('無法安全讀取 EverCam 章節。請確認 config.js 為靜態課程資料，或改選 MP4。') from exc


def course_from(path):
    path = Path(path).absolute()
    if path.is_dir():
        title, chapters = _evercam(path)
        video = path / 'media.mp4'
    else:
        video, title, chapters = path, path.stem, None
    if video.suffix.lower() != '.mp4':
        raise ValueError('請選擇 MP4 影片或 EverCam 課程資料夾。')
    with open_source(video) as stream:
        identity = _identity(stream)
    candidates = find_subtitle_candidates(video)
    if chapters is not None:
        # Match EverCam's existing fallback for untagged media.srt.
        named = {c.language for c in candidates}
        candidates = [c if c.language != 'und' else SubtitleSource(c.path, 'zh-TW')
                      for c in candidates if c.language != 'und' or 'zh-TW' not in named]
    form = ExportFormState()
    form.offer_candidates(candidates)
    tracks = tuple(SubtitleSource(t.path, t.language) for t in form.tracks)
    if len(tracks) > 32:
        raise ValueError('單一教材最多支援 32 軌字幕。')
    return Course(video, title, tracks, identity, chapters)


def _manifest(identifier, title, names):
    root = ET.Element('manifest', identifier='VTS-' + identifier, version='1.0', attrib={
        'xmlns': 'http://www.imsproject.org/xsd/imscp_rootv1p1p2',
        'xmlns:adlcp': 'http://www.adlnet.org/xsd/adlcp_rootv1p2'})
    meta = ET.SubElement(root, 'metadata')
    ET.SubElement(meta, 'schema').text = 'ADL SCORM'
    ET.SubElement(meta, 'schemaversion').text = '1.2'
    orgs = ET.SubElement(root, 'organizations', default='course')
    org = ET.SubElement(orgs, 'organization', identifier='course')
    ET.SubElement(org, 'title').text = title
    item = ET.SubElement(org, 'item', identifier='lesson', identifierref='player')
    ET.SubElement(item, 'title').text = title
    resource = ET.SubElement(ET.SubElement(root, 'resources'), 'resource', identifier='player',
                             type='webcontent', href='index.html', attrib={'adlcp:scormtype': 'sco'})
    for name in names:
        ET.SubElement(resource, 'file', href=name)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def export_scorm(course, destination, *, title=None, threshold=None, report_score=False,
                 progress=lambda n, total: None, cancelled=lambda: False):
    target = Path(destination).absolute()
    with SafeDirectory(target.parent) as directory:
        write_course(course, directory, target.name, title=title, threshold=threshold, report_score=report_score,
                     progress=progress, cancelled=cancelled)
    return target


def write_course(course, directory, name, *, title=None, threshold=None, default_subtitle=None,
                 progress, cancelled, publication=None, html=False, report_score=False):
    """Use a pinned parent for both desktop exports and authorized MCP jobs."""
    validate_folder_name(name)
    if not html and Path(name).suffix.lower() != '.zip':
        raise ValueError('請使用 .zip 副檔名。')
    if type(report_score) is not bool:
        raise ValueError('觀看比例計分須為布林值。')
    if threshold is not None and (type(threshold) is not int or not 1 <= threshold <= 100):
        raise ValueError('完成門檻須為 1 到 100 的整數。')
    title = (course.title if title is None else title).strip()
    if not title or re.search(r'[\x00-\x1f\ufffe\uffff]', title):
        raise ValueError('請輸入有效的教材名稱。')

    def check():
        if cancelled():
            raise ExportCancelled('已取消匯出教材。')

    check()
    uid = uuid4().hex
    files = player_resources(title)
    if not html:
        files['index.html'] = files['index.html'].replace(
            b'</head>', b'    <link rel="stylesheet" href="css/scorm12.css">\n</head>').replace(
            b'</body>', b'    <script src="js/scorm12.js"></script>\n</body>')
        base = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))
        for ext in ('css', 'js'):
            files[f'{ext}/scorm12.{ext}'] = (base / f'assets/scorm12.{ext}').read_bytes()
    tracks = []
    for track in course.tracks:
        check()
        _, cues = read_subtitle(track.path)
        tracks.append(dict(language=track.language, cues=cues))
    inventory = {t['language']: len(t['cues']) for t in tracks}
    if len(tracks) > 32 or len(inventory) != len(tracks):
        raise ValueError('教材最多可包含 32 軌不同語言的字幕。')
    default = default_subtitle or ('zh-TW' if 'zh-TW' in inventory else next(iter(inventory), 'off'))
    if default != 'off' and default not in inventory:
        raise ValueError('預設字幕不存在。')
    files['subtitles-data.js'] = ('window.EVERCAM_SUBTITLES = ' +
                                  json.dumps({'tracks': tracks}, allow_nan=False) + ';\n').encode()
    with open_source(course.video) as video:
        if _identity(video) != course.identity:
            raise ValueError('影片已變更，請重新選擇教材來源。')
        required = course.identity[2] + sum(map(len, files.values())) + 1024 * 1024
        if shutil.disk_usage(directory.path).free < required:
            raise OSError(f'磁碟空間不足，請預留約 {math.ceil(required / 1024**2)} MB 或改選其他磁碟。')
        info = probe_video_stream(video, course.video.name)
        video.seek(0)
        config = dict(title=title, duration=info['duration'], packageId=uid,
                      mode='evercam' if course.chapters else 'standalone',
                      index=course.chapters or [], defaultSubtitle=default,
                      src=[{'src': 'media.mp4', 'type': 'video/mp4'}])
        if not html:
            config['scormThreshold'] = threshold
            config['scormReportScore'] = report_score
        files['player-config.js'] = ('window.VTS_PLAYER_CONFIG = ' +
                                     json.dumps(config, allow_nan=False) + ';\n').encode()
        if html:
            with StagedDirectory(directory) as stage:
                stage.copy_from(video, 'media.mp4', progress=lambda n: progress(n, info['size']),
                                cancelled=cancelled)
                for resource, data in files.items():
                    check()
                    stage.write_bytes(resource, data)
                if _identity(video) != course.identity:
                    raise ValueError('匯出時影片已變更，請重新選擇教材來源。')
                check()
                stage.publish(name)
            return
        manifest = _manifest(uid, title, [*files, 'media.mp4'])

        def write(stream):
            with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as archive:
                archive.writestr('imsmanifest.xml', manifest)
                for name, data in files.items():
                    check()
                    archive.writestr(name, data)
                entry = ZipInfo('media.mp4')  # Already compressed, stream without recompression.
                entry.file_size = info['size']
                with archive.open(entry, 'w') as output:
                    copied = 0
                    while copied < info['size']:
                        check()
                        chunk = video.read(min(1024 * 1024, info['size'] - copied))
                        if not chunk:
                            raise OSError('匯出時影片大小發生變化，請重試。')
                        output.write(chunk)
                        copied += len(chunk)
                        progress(copied, info['size'])
                    if video.read(1) or _identity(video) != course.identity:
                        raise ValueError('匯出時影片已變更，請重新選擇教材來源。')

        directory.write_stream(name, write, exclusive=True, cancel_check=cancelled,
                               publication=(lambda: publication(inventory)) if publication else None)


@dataclass(frozen=True)
class BatchResult:
    video: Path
    format: str
    path: Path | None = None
    error: str = ''
    track_count: int = 0


def batch_sources(paths, *, cancelled=lambda: False):
    """Expand explicit folders, skipping our generated players and linked subtrees."""
    from media_inputs import collect_media_inputs
    files, _ = collect_media_inputs(paths, {'.mp4'}, skip_players=True, cancelled=cancelled)
    return [Path(f) for f in files]


def next_name(parent, stem, fmt):
    base = stem + ('-web' if fmt == 'html' else '-scorm')
    extension = '' if fmt == 'html' else '.zip'
    for i in range(1, 10001):
        name = base + ('' if i == 1 else f'-{i}') + extension
        if not os.path.lexists(Path(parent) / name):
            return validate_folder_name(name)
    raise FileExistsError('無法找到可用的教材名稱。')


def export_batch(videos, formats, *, destination=None, threshold=None, report_score=False, app_version='development',
                 cancelled=lambda: False, progress=lambda n, total: None, on_result=lambda row: None):
    """One atomic publication per output. Do not roll back earlier successes."""
    from web_export import export_package
    from web_export_model import ExportRequest, Metadata
    if not formats or not set(formats) <= {'html', 'scorm12'}:
        raise ValueError('請選擇 HTML 或 SCORM 1.2。')
    results = []
    total = len(videos) * len(formats)
    for video in map(Path, videos):
        if cancelled():
            break
        parent = Path(destination) if destination else video.parent
        evercam = video.name == 'media.mp4' and (video.parent / 'config.js').is_file()
        stem = video.parent.name if evercam else video.stem
        course = None
        for fmt in formats:
            if cancelled():
                return results
            def report(done, size):
                progress(len(results) + (done / size if size else 0), total)
            try:
                if course is None:
                    course = course_from(video.parent if evercam else video)
                name = next_name(parent, stem, fmt)
                if fmt == 'html' and course.tracks and course.chapters is None:
                    # Keep editable standalone exports compatible with the existing editor.
                    langs = [track.language for track in course.tracks]
                    req = ExportRequest(video, course.tracks, Metadata(course.title), parent,
                                        name, 'zh-TW' if 'zh-TW' in langs else langs[0])
                    export_package(req, app_version=app_version, progress=report, cancelled=cancelled,
                                   accept_warnings=True, expected_identity=course.identity)
                else:
                    with SafeDirectory(parent) as directory:
                        write_course(course, directory, name, html=fmt == 'html', threshold=threshold,
                                     report_score=report_score,
                                     progress=report, cancelled=cancelled)
                row = BatchResult(video, fmt, parent / name, track_count=len(course.tracks))
            except ExportCancelled:
                return results
            except Exception as error:
                row = BatchResult(video, fmt, error=str(error) or type(error).__name__)
            results.append(row)
            on_result(row)
            progress(len(results), total)
    return results
