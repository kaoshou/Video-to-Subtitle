import os
import sys
import platform
import datetime
import shutil
import time
from tqdm.auto import tqdm
import json
import logging
import stat
from app_settings import DEFAULT_MODEL
from subtitle_languages import output_language
from subtitle_review import collect_segment_review
from dataclasses import dataclass

def ensure_ffmpeg_path():
    """
    確保系統環境變數 PATH 包含常見的 FFmpeg 安裝路徑。
    特別是針對 macOS GUI 應用程式（Finder / .app 啟動時不會繼承 shell 的 PATH），
    自動補充 Homebrew (/opt/homebrew/bin, /usr/local/bin) 等常用二進位路徑。
    返回目前找到的 ffmpeg 絕對路徑，若找不到則返回 None。
    """
    system_paths = os.environ.get("PATH", "").split(os.pathsep)
    extra_paths = []
    
    if platform.system() == "Darwin":
        # macOS 常見 Homebrew、MacPorts 與使用者 local bin 路徑
        extra_paths = [
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/local/sbin",
            "/opt/local/bin",
            os.path.expanduser("~/.local/bin"),
            os.path.expanduser("~/bin"),
        ]
    elif platform.system() == "Windows":
        # Windows 常見 WinGet 與預設安裝路徑
        extra_paths = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"),
            os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "ffmpeg", "bin"),
        ]
    else:
        # Linux
        extra_paths = [
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            os.path.expanduser("~/.local/bin"),
        ]
        
    # 加入當前 Python 直譯器所在目錄與 Scripts/bin 目錄 (適用於虛擬環境)
    if sys.executable:
        py_dir = os.path.dirname(os.path.abspath(sys.executable))
        extra_paths.append(py_dir)
        extra_paths.append(os.path.join(py_dir, "bin"))
        extra_paths.append(os.path.join(py_dir, "Scripts"))
        
    # 若存在 PyInstaller 打包暫存目錄 (_MEIPASS)
    if hasattr(sys, "_MEIPASS"):
        extra_paths.append(sys._MEIPASS)
        
    # 加入專案目錄與內建 bin 目錄
    script_dir = os.path.dirname(os.path.abspath(__file__))
    extra_paths.append(script_dir)
    extra_paths.append(os.path.join(script_dir, "ffmpeg"))
    extra_paths.append(os.path.join(script_dir, "bin"))

    # 依序檢查並加入尚未存在於 PATH 的目錄 (macOS 下優先全面注入 Homebrew 與 Local 路徑)
    for p in extra_paths:
        if p and (platform.system() == "Darwin" or os.path.isdir(p)) and p not in system_paths:
            system_paths.insert(0, p)
            
    os.environ["PATH"] = os.pathsep.join(system_paths)
    return shutil.which("ffmpeg")

# 模組載入時立即執行一次 PATH 補齊
ensure_ffmpeg_path()

def setup_ssl_certificates():
    """全域配置 SSL 根憑證路徑，特別解決 macOS 官方 Python 未執行憑證安裝導致的 SSL 失敗"""
    try:
        import certifi
        ca_path = certifi.where()
        if ca_path and os.path.exists(ca_path):
            os.environ.setdefault("SSL_CERT_FILE", ca_path)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", ca_path)
    except Exception:
        pass
        
    if platform.system() == "Darwin":
        for cand in ["/etc/ssl/cert.pem", "/opt/homebrew/etc/ca-certificates/cert.pem", "/usr/local/etc/openssl/cert.pem"]:
            if os.path.exists(cand):
                os.environ.setdefault("SSL_CERT_FILE", cand)
                break

setup_ssl_certificates()

def check_ffmpeg_available():
    """
    檢查系統中是否可用 ffmpeg，並返回 (is_available: bool, ffmpeg_path: str, friendly_error_message: str)
    """
    ffmpeg_path = ensure_ffmpeg_path()
    if ffmpeg_path:
        return True, ffmpeg_path, ""
        
    sys_name = platform.system()
    if sys_name == "Darwin":
        msg = (
            "【系統未偵測到 FFmpeg 影音轉碼工具】\n\n"
            "在 macOS (特別是 Apple Silicon MLX 模式) 下進行語音轉錄，需要使用 FFmpeg 進行音訊解碼。\n\n"
            "【解決方式】\n"
            "1. 請開啟 macOS 的「終端機」(Terminal)\n"
            "2. 執行以下指令安裝：\n"
            "   brew install ffmpeg\n\n"
            "（若您尚未安裝 Homebrew，請先前往 https://brew.sh 依說明安裝）"
        )
    elif sys_name == "Windows":
        msg = (
            "【系統未偵測到 FFmpeg 影音轉碼工具】\n\n"
            "進行音訊解碼需要 FFmpeg 工具。\n\n"
            "【解決方式】\n"
            "1. 開啟 PowerShell 並執行：winget install Gyan.FFmpeg\n"
            "2. 或從官方網站下載 ffmpeg.exe 並放置於系統 PATH 或本程式目錄中。"
        )
    else:
        msg = (
            "【系統未偵測到 FFmpeg 影音轉碼工具】\n\n"
            "請使用 Linux 套件管理員安裝，例如：sudo apt install ffmpeg 或 sudo dnf install ffmpeg"
        )
    return False, None, msg

converter_error = None
try:
    import opencc
    converter = opencc.OpenCC('s2twp.json') # 簡體到繁體 (台灣慣用語)
except Exception as error:
    converter = None
    converter_error = error
    logging.warning("繁體轉換元件 OpenCC 初始化失敗：%s", error)


class TraditionalChineseConversionError(RuntimeError):
    """The requested output cannot be guaranteed to use Traditional Chinese."""


def require_traditional_converter():
    """Never silently downgrade a requested Traditional Chinese transcription."""
    if converter is None:
        detail = str(converter_error) if converter_error is not None else 'OpenCC 未載入'
        raise TraditionalChineseConversionError(
            '無法啟用「強制繁體中文」：繁體轉換元件 OpenCC 未成功載入。\n'
            '已停止轉錄，避免輸出未經繁體轉換的字幕。\n'
            '請重新安裝修正版程式；原始碼執行時請確認 OpenCC 與字典安裝完整。\n'
            f'技術資訊：{detail}'
        ) from converter_error
    return converter


# 模型資訊對照表 (用於顯示預估大小、說明與磁碟空間檢查)
MODEL_INFO = {
    "tiny": {"repo_id": "Systran/faster-whisper-tiny", "mlx_repo": "mlx-community/whisper-tiny", "approx_size_mb": 75, "desc": "極速模型 (約 75 MB)"},
    "base": {"repo_id": "Systran/faster-whisper-base", "mlx_repo": "mlx-community/whisper-base", "approx_size_mb": 145, "desc": "基礎模型 (約 145 MB)"},
    "small": {"repo_id": "Systran/faster-whisper-small", "mlx_repo": "mlx-community/whisper-small", "approx_size_mb": 480, "desc": "標準模型 (約 480 MB)"},
    "medium": {"repo_id": "Systran/faster-whisper-medium", "mlx_repo": "mlx-community/whisper-medium", "approx_size_mb": 1500, "desc": "中型模型 (約 1.5 GB)"},
    "large-v3": {"repo_id": "Systran/faster-whisper-large-v3", "mlx_repo": "mlx-community/whisper-large-v3", "approx_size_mb": 3100, "desc": "高精準大型模型 (約 3.1 GB)"},
    "large-v3-turbo": {"repo_id": "mobiuslabsgmbh/faster-whisper-large-v3-turbo", "mlx_repo": "mlx-community/whisper-large-v3-turbo", "approx_size_mb": 1600, "desc": "極速大模型 (約 1.6 GB)"},
}


def check_disk_space(target_dir, required_mb):
    """
    檢查指定路徑所在磁碟的可用空間是否足夠
    返回 (free_mb, is_enough)
    """
    try:
        p = os.path.abspath(target_dir)
        while not os.path.exists(p):
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent
        usage = shutil.disk_usage(p)
        free_mb = usage.free / (1024 * 1024)
        return free_mb, free_mb >= required_mb
    except Exception:
        # 若系統不支援或檢測失敗，放行不阻擋
        return 999999, True


class CorruptedModelError(RuntimeError):
    """本地模型快取檔案損毀或不完整例外"""
    def __init__(self, message, model_size, cache_dir=None):
        super().__init__(message)
        self.model_size = model_size
        self.cache_dir = cache_dir


class ModelCacheAccessError(RuntimeError):
    """A blocked/unreadable model is not evidence of damaged model data."""
    def __init__(self, message, model_size, cache_dir=None):
        super().__init__(
            '模型快取目前無法存取，這不代表模型檔案已損毀。\n'
            '原有快取已保留，不需要清除或重新下載模型。\n\n'
            '如果剛從安裝完成畫面啟動，請先關閉程式與安裝程式，'
            '再從桌面捷徑或「開始」功能表開啟。\n'
            '若仍無法存取，請確認模型目錄權限及磁碟是否可讀取；'
            '不要關閉 Windows 安全防護。\n\n'
            f'技術資訊：{message}')
        self.model_size = model_size
        self.cache_dir = cache_dir


@dataclass(frozen=True)
class ModelCacheInspection:
    """Read-only cache status shared by the model manager and loader."""
    state: str
    path: str | None
    message: str
    missing_files: tuple = ()


def effective_model_cache_root(download_root=None):
    """Resolve the same Hub cache directory for status, download and logging."""
    if download_root:
        root = os.fspath(download_root)
    else:
        hf_home = os.environ.get('HF_HOME') or os.path.join(
            os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache'), 'huggingface')
        root = (os.environ.get('HF_HUB_CACHE') or os.environ.get('HUGGINGFACE_HUB_CACHE')
                or os.path.join(hf_home, 'hub'))
    return os.path.abspath(os.path.expanduser(root))


def _model_repo_id(model_size, device):
    info = MODEL_INFO.get(model_size, {})
    if device in ('mps', 'mlx'):
        return info.get('mlx_repo', f'mlx-community/whisper-{model_size}')
    if info.get('repo_id'):
        return info['repo_id']
    try:
        from faster_whisper.utils import _MODELS
    except ImportError:
        _MODELS = {}
    return _MODELS.get(model_size) or info.get('repo_id', f'Systran/faster-whisper-{model_size}')


def _inspect_model_directory(path, model_size, device):
    """Validate only files the selected inference backend actually consumes."""
    is_mlx = device in ('mps', 'mlx')
    required = ['config.json'] if is_mlx else ['config.json', 'tokenizer.json', 'model.bin']
    # Match the engines' precedence; unused legacy alternatives need not be valid.
    alternatives = ('model.safetensors', 'weights.safetensors', 'weights.npz') if is_mlx else ('vocabulary.json', 'vocabulary.txt')
    try:
        present = set()
        for name in required:
            try:
                if stat.S_ISREG(os.stat(os.path.join(path, name)).st_mode):
                    present.add(name)
            except FileNotFoundError:
                pass
        missing = [name for name in required if name not in present]
        available = []
        for name in alternatives:
            try:
                if stat.S_ISREG(os.stat(os.path.join(path, name)).st_mode):
                    available.append(name)
                    break
            except FileNotFoundError:
                pass
        if not available:
            missing.extend(alternatives)
        if missing:
            return ModelCacheInspection('incomplete', path,
                f'模型快取不完整，缺少：{", ".join(missing)}。可重新下載以續傳缺少的檔案。\n路徑：{path}', tuple(missing))
        for name in required + available:
            filename = os.path.join(path, name)
            with open(filename, 'rb') as handle:
                first_byte = handle.read(1)
            if not first_byte:
                raise ValueError(f'{name} 是空檔案')
            if name == 'model.bin' and os.path.getsize(filename) < 5 * 1024 * 1024:
                raise ValueError('model.bin 權重檔案過小，可能未完整寫入')
            if name.endswith('.json'):
                with open(filename, encoding='utf-8') as handle:
                    try:
                        data = json.load(handle)
                    except (ValueError, UnicodeError) as error:
                        raise ValueError(f'{name} 不是有效的 JSON：{error}') from error
                if not isinstance(data, dict) and not (name == 'vocabulary.json' and isinstance(data, list)):
                    raise ValueError(f'{name} 的 JSON 格式無效')
                if name == 'config.json':
                    identity = str(data.get('_name_or_path', '')).replace('\\', '/').rstrip('/').split('/')[-1]
                    for known_size in MODEL_INFO:
                        if identity in (f'whisper-{known_size}', f'faster-whisper-{known_size}') and known_size != model_size:
                            raise ValueError(f'config.json 指定模型 {known_size}，與所選模型 {model_size} 不符')
        return ModelCacheInspection('ready', path, f'模型快取就緒。\n路徑：{path}')
    except (OSError, UnicodeError) as error:
        return ModelCacheInspection('unavailable', path, f'無法讀取模型快取 {name}：{error}\n路徑：{path}')
    except ValueError as error:
        return ModelCacheInspection('incomplete', path,
            f'模型快取無法通過檢查：{error}\n路徑：{path}\n原有檔案已保留，請檢查檔案或選擇其他模型目錄。')


_DIRECT_MODEL_FILES = ('config.json', 'model.bin', 'weights.npz', 'model.safetensors', 'weights.safetensors')


def is_direct_model_directory(path):
    """Identify an explicit local model path, preserving access errors."""
    if not path:
        return False
    path = effective_model_cache_root(path)
    for name in _DIRECT_MODEL_FILES:
        try:
            os.lstat(os.path.join(path, name))
            return True
        except FileNotFoundError:
            continue
    return False


def inspect_model_cache(model_size, download_root=None, device='cpu'):
    """Inspect a direct model folder or Hub's current snapshot without network I/O.

    Resolve refs/main directly so readiness and inference use the same concrete
    snapshot path. Validate the inference files without a second Hub lookup.
    """
    clean_size = model_size.split()[0].strip()
    root = effective_model_cache_root(download_root)
    repo = os.path.join(root, 'models--' + _model_repo_id(clean_size, device).replace('/', '--'))
    try:
        # An explicit folder containing model files is also a supported input.
        if is_direct_model_directory(download_root):
            return _inspect_model_directory(root, clean_size, device)
        try:
            repo_mode = os.stat(repo).st_mode
        except FileNotFoundError:
            return ModelCacheInspection('missing', None, f'尚未下載模型。\n儲存目錄：{root}')
        if not stat.S_ISDIR(repo_mode):
            return ModelCacheInspection('unavailable', repo, f'模型快取路徑不是資料夾：{repo}')
        ref = os.path.join(repo, 'refs', 'main')
        try:
            with open(ref, encoding='utf-8') as handle:
                revision = handle.read().strip()
        except FileNotFoundError:
            return ModelCacheInspection('incomplete', repo,
                f'模型快取缺少版本索引 refs/main，可重新下載以補齊。\n路徑：{repo}', ('refs/main',))
        if not revision or '/' in revision or '\\' in revision or revision in ('.', '..'):
            return ModelCacheInspection('incomplete', repo, f'模型快取版本索引無效。\n路徑：{ref}')
        snapshot = os.path.join(repo, 'snapshots', revision)
        return _inspect_model_directory(snapshot, clean_size, device)
    except (OSError, UnicodeError) as error:
        return ModelCacheInspection('unavailable', repo, f'無法檢查模型快取：{error}\n路徑：{repo}')


def _remove_model_repository(parent, name, depth=0):
    """Remove a Hub tree through pinned parents. Snapshot symlinks are leaves."""
    info = parent.info(name)
    if info is None or depth > 32:
        raise OSError(f'快取內容已改變或層級異常：{name}')
    directory = stat.S_ISDIR(info.st_mode)
    if directory:
        with parent.child(name) as child:
            if child.fd is not None and not os.path.samestat(info, os.fstat(child.fd)):
                raise OSError(f'快取內容已改變：{name}')
            entries = child.names()
            if depth == 0:
                # A matching basename alone is not proof of Hub ownership.
                allowed = {'refs', 'snapshots', 'blobs', '.no_exist'}
                if not entries or not set(entries) <= allowed:
                    raise OSError('無法確認為受管理的模型快取，請檢查資料夾內容。')
                for entry in entries:
                    with child.child(entry):
                        pass  # All top-level cache namespaces must be real directories.
            for entry in entries:
                _remove_model_repository(child, entry, depth + 1)
    elif depth < 2 or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        raise OSError(f'快取中有非預期的檔案或連結：{name}')
    current = parent.info(name)
    if current is None or not os.path.samestat(info, current):
        raise OSError(f'快取內容已改變：{name}')
    remove = os.rmdir if directory else os.unlink
    if parent.fd is not None:
        remove(name, dir_fd=parent.fd)
    else:
        remove(parent._path(name))


def clear_model_cache(model_size, download_root=None, device="cpu"):
    """Only clear a selected, managed Hub cache. Never delete loose model files."""
    from safe_files import SafeDirectory
    if not isinstance(model_size, str) or model_size not in MODEL_INFO or device not in ('cpu', 'cuda', 'mlx', 'mps'):
        return False, '請選擇有效的模型及運算單元。'
    root = effective_model_cache_root(download_root)
    repo = 'models--' + _model_repo_id(model_size, device).replace('/', '--')
    try:
        with SafeDirectory(root) as cache:
            if any(cache.info(name) is not None for name in _DIRECT_MODEL_FILES):
                return False, '此目錄含自備模型檔案，不自動清除。請自行管理或改選模型快取路徑。'
            if cache.info(repo) is None:
                return False, f'找不到模型 [{model_size}] 的受管快取。'
            _remove_model_repository(cache, repo)
    except (OSError, ValueError) as error:
        return False, f'無法完整清除模型 [{model_size}] 的快取：{error}'
    return True, f'已成功清除模型 [{model_size}] 的快取檔案。'


def check_model_downloaded(model_size, download_root=None, device="cpu"):
    """
    快速檢測指定模型是否已下載至本地（含基礎大小完整性檢查，不發送網路請求）
    返回 True 表示已下載/離線可用，False 表示未下載或檔案損毀
    """
    return inspect_model_cache(model_size, download_root, device).state == 'ready'



try:
    from huggingface_hub.utils import tqdm as hf_tqdm
    BaseTqdm = hf_tqdm
except Exception:
    BaseTqdm = tqdm


class _DownloadProgressTqdm(BaseTqdm):
    """
    自訂 Tqdm 類別，攔截 Hugging Face 下載字節流並即時計算進度百分比、速度與 ETA
    """
    _log_callback = None
    _progress_callback = None
    _cancel_check_callback = None
    _last_update_time = 0.0
    _last_log_time = 0.0
    _last_log_pct = -10.0
    _start_time = 0.0

    @classmethod
    def reset(cls, log_cb=None, prog_cb=None, cancel_cb=None):
        cls._log_callback = log_cb
        cls._progress_callback = prog_cb
        cls._cancel_check_callback = cancel_cb
        cls._last_update_time = 0.0
        cls._last_log_time = 0.0
        cls._last_log_pct = -10.0
        cls._start_time = 0.0

    def __init__(self, *args, **kwargs):
        # 移除 huggingface_hub 內部傳入但原生 tqdm 不支援的額外參數 (如 'name')
        kwargs.pop("name", None)
        self.is_bytes_bar = (kwargs.get("unit") == "B")
        super().__init__(*args, **kwargs)
        if self.is_bytes_bar and _DownloadProgressTqdm._start_time == 0.0:
            _DownloadProgressTqdm._start_time = time.time()
            _DownloadProgressTqdm._last_update_time = 0.0 # 初次保持 0.0，確保首次 update 立即觸發 UI 回呼

    def update(self, n=1):
        super().update(n)
        if _DownloadProgressTqdm._cancel_check_callback and _DownloadProgressTqdm._cancel_check_callback():
            raise InterruptedError("使用者已手動取消模型下載。")

        if not self.is_bytes_bar:
            return

        now = time.time()
        # 限制更新頻率在約 80ms，避免過度刷新影響 UI
        if now - _DownloadProgressTqdm._last_update_time >= 0.08 or (self.total and self.n >= self.total):
            _DownloadProgressTqdm._last_update_time = now
            total = self.total if self.total and self.total > 0 else 0
            current = self.n
            fraction = (current / total) if total > 0 else 0.0
            percent = fraction * 100.0

            elapsed = now - _DownloadProgressTqdm._start_time
            speed_bps = (current / elapsed) if elapsed > 0.1 else 0.0
            if speed_bps >= 1024 * 1024:
                speed_str = f"{speed_bps / (1024 * 1024):.1f} MB/s"
            elif speed_bps >= 1024:
                speed_str = f"{speed_bps / 1024:.1f} KB/s"
            else:
                speed_str = f"{speed_bps:.0f} B/s"

            if total > current and speed_bps > 1024:
                remaining_secs = int((total - current) / speed_bps)
                mins = remaining_secs // 60
                secs = remaining_secs % 60
                eta_str = f"{mins:02d}:{secs:02d}"
            else:
                eta_str = "--:--"

            downloaded_mb = current / (1024 * 1024)
            total_mb = total / (1024 * 1024)

            info_dict = {
                "percent": percent,
                "fraction": fraction,
                "downloaded_mb": downloaded_mb,
                "total_mb": total_mb,
                "speed_str": speed_str,
                "eta_str": eta_str,
                "current_bytes": current,
                "total_bytes": total,
            }

            if _DownloadProgressTqdm._progress_callback:
                try:
                    _DownloadProgressTqdm._progress_callback(fraction, info_dict)
                except Exception as e:
                    print(f"DEBUG: progress_callback error: {e}")

            # 定期日誌輸出 (每 10% 或每 5 秒輸出一次)
            if percent - _DownloadProgressTqdm._last_log_pct >= 10.0 or (now - _DownloadProgressTqdm._last_log_time >= 5.0):
                _DownloadProgressTqdm._last_log_pct = percent
                _DownloadProgressTqdm._last_log_time = now
                if _DownloadProgressTqdm._log_callback:
                    try:
                        _DownloadProgressTqdm._log_callback(
                            f"  > 下載進度: {percent:5.1f}% ({downloaded_mb:.1f} MB / {total_mb:.1f} MB) | 速度: {speed_str} | 預估剩餘: {eta_str}"
                        )
                    except Exception as log_err:
                        print(f"DEBUG: log_callback error: {log_err}")



def download_model_with_progress(model_size, download_root=None, device="cpu", log_callback=None, progress_callback=None, cancel_check_callback=None):
    """
    下載指定模型並提供詳細百分比進度、速度、ETA 及完整例外處理
    返回下載後的快取路徑
    """
    clean_size = model_size.split()[0].strip()
    is_mlx = device in ["mps", "mlx"]
    
    repo_id = _model_repo_id(clean_size, device)
    cache_dir = effective_model_cache_root(download_root)
    
    # 1. 檢查是否已下載
    status = inspect_model_cache(clean_size, download_root=download_root, device=device)
    if cancel_check_callback and cancel_check_callback():
        raise InterruptedError("使用者已手動取消模型下載。")
    if status.state == 'ready':
        if log_callback:
            log_callback(f"[快取就緒] 模型 '{clean_size}' 已存在於本地快取中，無須重新下載。")
        return status.path
    if status.state == 'unavailable':
        raise ModelCacheAccessError(status.message, clean_size, cache_dir)
    if status.state == 'incomplete' and not status.missing_files:
        raise CorruptedModelError(status.message, clean_size, cache_dir)

    # 2. 檢查磁碟剩餘空間
    approx_mb = MODEL_INFO.get(clean_size, {}).get("approx_size_mb", 1500)
    free_mb, is_enough = check_disk_space(cache_dir, approx_mb + 300) # 保留 300MB 緩衝
    if not is_enough:
        err_msg = (
            f"[錯誤] 磁碟剩餘空間不足！\n\n"
            f"目標儲存路徑: {os.path.abspath(cache_dir)}\n"
            f"磁碟可用空間: {free_mb:.1f} MB\n"
            f"模型所需空間: 約 {approx_mb} MB (需保留至少 {approx_mb + 300} MB 空間)\n\n"
            f"【解決方案】\n"
            f"請至主畫面右下角的「模型儲存管理」，將儲存路徑變更至其他空間充裕的磁碟（例如 D 槽或外部硬碟）。"
        )
        if log_callback:
            log_callback(err_msg)
        raise RuntimeError(err_msg)

    # 3. 準備下載前資訊提示
    if log_callback:
        log_callback(f"--------------------------------------------------")
        log_callback(f"開始下載模型: {clean_size} ({MODEL_INFO.get(clean_size, {}).get('desc', '約 500MB~2GB')})")
        log_callback(f"儲存目錄: {os.path.abspath(cache_dir)}")
        log_callback(f"來源伺服器: Hugging Face ({repo_id})")
        log_callback(f"正在連線並取得檔案資訊，請稍候...")

    # 4. 初始化進度條與回調
    _DownloadProgressTqdm.reset(log_callback, progress_callback, cancel_check_callback)
    
    import huggingface_hub
    allow_patterns = None if is_mlx else [
        "config.json",
        "preprocessor_config.json",
        "model.bin",
        "tokenizer.json",
        "vocabulary.*",
    ]

    try:
        if cancel_check_callback and cancel_check_callback():
            raise InterruptedError("使用者已手動取消模型下載。")
            
        kwargs = {
            "cache_dir": cache_dir,
            "tqdm_class": _DownloadProgressTqdm,
            "etag_timeout": 15,
        }
        if allow_patterns:
            kwargs["allow_patterns"] = allow_patterns
        # Preserve a manually supplied direct folder; normal Hub resume fetches
        # only the absent core files and does not remove existing weights.
        if status.path == cache_dir:
            kwargs['local_dir'] = cache_dir
            kwargs['allow_patterns'] = list(status.missing_files)
            
        snapshot_path = huggingface_hub.snapshot_download(repo_id, **kwargs)
        if cancel_check_callback and cancel_check_callback():
            raise InterruptedError("使用者已手動取消模型下載。")
        validated = _inspect_model_directory(os.path.abspath(snapshot_path), clean_size, device)
        if validated.state == 'unavailable':
            raise ModelCacheAccessError(validated.message, clean_size, cache_dir)
        if validated.state != 'ready':
            raise CorruptedModelError(validated.message, clean_size, cache_dir)
        
        # 下載完成回呼 100%
        if progress_callback:
            try:
                progress_callback(1.0, {
                    "percent": 100.0,
                    "fraction": 1.0,
                    "downloaded_mb": approx_mb,
                    "total_mb": approx_mb,
                    "speed_str": "--",
                    "eta_str": "00:00"
                })
            except Exception:
                pass

        if log_callback:
            log_callback(f"[成功] 模型 '{clean_size}' 下載完成！正在校驗與載入中...")
            
        return validated.path

    except InterruptedError as e:
        if log_callback:
            log_callback("[已取消] 使用者已手動取消模型下載。")
        raise e
        
    except ModelCacheAccessError:
        raise
    except Exception as e:
        error_str = str(e).lower()
        logging.debug("Model download failed: %s", e)
        
        # 1. SSL 安全憑證錯誤 (公司內網/防毒軟體干擾)
        ssl_keywords = ["certificate_verify_failed", "sslcerterror", "self signed", "certificate verify failed"]
        if any(k in error_str for k in ssl_keywords):
            friendly_msg = (
                f"模型下載失敗：SSL 安全連線驗證失敗！\n\n"
                f"【可能原因】\n"
                f"您的電腦目前所在的網路（如公司/學校內部網路、公共 Wi-Fi）或電腦內安裝的防毒軟體正在進行 SSL 深度封包檢測，導致無法建立對 Hugging Face 的加密連線。\n\n"
                f"【解決步驟】\n"
                f"1. 請檢查防毒軟體（如卡巴斯基、趨勢等）是否有開啟「HTTPS/SSL 掃描」，可暫時將其關閉。\n"
                f"2. 若處於公司內網，建議切換至手機熱點或其他無憑證攔截的網路環境完成下載。\n"
                f"3. 下載完成後即支援永久離線使用。"
            )
            if log_callback:
                log_callback(f"[錯誤] SSL 憑證驗證失敗，無法安全連接伺服器。")
            raise RuntimeError(friendly_msg)

        # 2. 網路連線逾時 / 無法連線
        net_keywords = [
            "connectionerror", "connection error", "getaddrinfo", "max retries exceeded", 
            "timed out", "timeout", "offline mode", "unreachable", "localentrynotfound",
            "couldn't connect", "could not resolve", "failed to establish",
            "connection refused", "connection reset", "network is down",
            "cannot reach host", "cant reach host", "network unreachable"
        ]
        is_net_err = any(k in error_str for k in net_keywords)
        try:
            import requests
            if isinstance(e, requests.exceptions.RequestException):
                is_net_err = True
        except ImportError:
            pass

        if is_net_err:
            friendly_msg = (
                f"模型下載失敗 (模型: {clean_size})\n\n"
                "【原因】\n"
                "首次執行或使用新模型時，系統需要連線至 Hugging Face (huggingface.co) 下載模型權重檔案。\n"
                "目前偵測到無網路連線、連線逾時或伺服器連線中斷。\n\n"
                "【解決步驟】\n"
                "1. 請檢查您的網際網路連線是否正常 (若在公司/學校內網，可能需要設定代理或檢查防火牆)。\n"
                "2. 本程式支援「斷點續傳」，網路恢復後再次點擊，將自動從上次進度繼續下載。\n"
                "3. 您可透過主畫面右下角的「模型儲存管理」視窗預先下載模型，無須先載入影音檔案。"
            )
            if log_callback:
                log_callback(f"[錯誤] 網路連線失敗，無法下載模型 '{clean_size}'。")
            raise RuntimeError(friendly_msg)
            
        # 3. 磁碟空間或寫入錯誤
        if "no space left on device" in error_str or "disk full" in error_str:
            friendly_msg = (
                f"模型下載失敗：磁碟空間已滿！\n\n"
                f"儲存路徑 {os.path.abspath(cache_dir)} 空間不足。\n"
                f"請清理磁碟空間或至「模型儲存管理」切換至其他磁碟。"
            )
            if log_callback:
                log_callback("[錯誤] 磁碟空間不足，下載中止。")
            raise RuntimeError(friendly_msg)
            
        # 4. 存取權限不足
        if "permission denied" in error_str or "access is denied" in error_str:
            friendly_msg = (
                f"模型下載失敗：存取權限不足！\n\n"
                f"系統無法寫入目錄: {os.path.abspath(cache_dir)}\n"
                f"建議點擊右下角「模型儲存管理」更改儲存路徑至有完整讀寫權限的資料夾。"
            )
            if log_callback:
                log_callback("[錯誤] 存取權限不足，無法寫入模型目錄。")
            raise RuntimeError(friendly_msg)

        # 5. Windows 長路徑限制
        if os.name == 'nt' and ("path too long" in error_str or ("filenotfound" in error_str and len(os.path.abspath(cache_dir)) > 200)):
            friendly_msg = (
                f"模型下載失敗：路徑長度超過 Windows 限制！\n\n"
                f"目前儲存路徑層級過深 ({len(os.path.abspath(cache_dir))} 字元)。\n"
                f"【解決方案】\n"
                f"請至「模型儲存管理」將模型路徑設定為較短的路徑（例如 'C:\\whisper_models' 或 'D:\\models'）。"
            )
            if log_callback:
                log_callback("[錯誤] 路徑長度超過 Windows 系統限制。")
            raise RuntimeError(friendly_msg)


        if log_callback:
            log_callback(f"[錯誤] 模型下載異常: {e}")
        raise e


class SubtitleTranscriber:
    def __init__(self, model_size=DEFAULT_MODEL, device="cpu", compute_type="int8", download_root=None, cpu_threads=4):
        self.model_size = model_size.split()[0].strip()
        self.device = device
        self.compute_type = compute_type
        self.download_root = download_root
        self.cpu_threads = cpu_threads
        self.model = None
        self._batch_limits = {}

    def load_model(self, log_callback=None, progress_callback=None, cancel_check_callback=None):
        """載入模型 (第一次執行會自動下載，支援進度百分比、速度、ETA 與取消控制)"""
        logging.debug("Loading model %s, device=%s, root=%s", self.model_size, self.device, self.download_root)
        # 如果模型已經載入，直接返回
        if self.model or getattr(self, 'model_type', None) == 'mlx-whisper':
            print("DEBUG: Model already loaded.")
            return
        
        # 1. 確保模型已下載 (若尚未下載，先呼叫帶進度回饋與例外防護的下載器)
        snapshot_path = download_model_with_progress(
            self.model_size,
            download_root=self.download_root,
            device=self.device,
            log_callback=log_callback,
            progress_callback=progress_callback,
            cancel_check_callback=cancel_check_callback
        )
        
        if log_callback:
            log_callback(f"正在載入模型核心: {self.model_size} (Device: {self.device})...")
            log_callback(f"模型儲存路徑: {snapshot_path}")

        try:
            if self.device in ["mps", "mlx"]:
                print("DEBUG: Initializing MLX Whisper for Apple Silicon...")
                try:
                    import mlx
                    import mlx.core as mx
                    import mlx_whisper
                    # 執行輕量 Metal GPU 運算，確認 Metal Shader (metallib) 與加速運算完整就緒
                    _t = mx.array([1.0, 2.0]) + 1.0
                    mx.eval(_t)
                    print(f"DEBUG: MLX Metal GPU core verified successfully.")
                except Exception as e:
                    import traceback
                    tb_str = traceback.format_exc()
                    print(f"DEBUG: Error importing or initializing MLX: {tb_str}")
                    msg = f"Apple MLX 框架加速模組初始化失敗：{e}"
                    if log_callback:
                        log_callback(f"錯誤: {msg}\n{tb_str}")
                    raise RuntimeError(msg)
                
                self.model_type = "mlx-whisper"
                self.mlx_model_path = snapshot_path
                if log_callback:
                    log_callback(f"MLX 框架準備就緒，預計使用模型: {self.mlx_model_path}")
                print("DEBUG: MLX whisper config ready.")
            else:
                print("DEBUG: Initializing WhisperModel...")
                from faster_whisper import WhisperModel
                self.model = WhisperModel(
                    snapshot_path,
                    device=self.device, 
                    compute_type=self.compute_type,
                    cpu_threads=self.cpu_threads,
                    download_root=effective_model_cache_root(self.download_root),
                    local_files_only=True # 已由前置下載器下載完成，這裡強制離線載入避免靜默阻塞
                )
                self.model_type = "faster-whisper"
                print("DEBUG: WhisperModel initialized successfully.")
                
            if log_callback:
                log_callback("模型載入完成！")
        except Exception as e:
            logging.debug("Model loading failed: %s", e)
            error_str = str(e).lower()

            # 1. 檢查 GPU 驅動/cuDNN 相關錯誤
            if "cudnn" in error_str or "cublas" in error_str or "load symbol" in error_str or "dll" in error_str:
                friendly_msg = (
                    "啟動 GPU 模式失敗。\n"
                    "原因: 找不到必要的 NVIDIA 驅動程式或 cuDNN 函式庫。\n"
                    "解決方案: 請將「運算單元」切換為 'cpu' 模式。"
                )
                if log_callback:
                    log_callback("錯誤: 缺少 GPU 函式庫，請切換至 CPU 模式。")
                raise RuntimeError(friendly_msg)

            # Access failures (including blocked reparse traversal) must never
            # enter the destructive corruption-repair prompt. Keep the GPU
            # dependency classification above this generic file-open handling.
            if (isinstance(e, PermissionError) or getattr(e, 'winerror', None) in (5, 32, 33, 448)
                    or any(text in error_str for text in (
                        'unable to open file', 'cannot open', 'access is denied',
                        'permission denied', 'untrusted mount point', '[winerror 448]'))):
                raise ModelCacheAccessError(str(e), self.model_size, self.download_root) from e

            # 2. 檢查模型快取是否損毀或檔案不完整
            corrupted_keywords = [
                "corrupted", "invalid load key", "bad file",
                "magic number", "unexpected end of file", "badzipfile", "eof"
            ]
            if any(k in error_str for k in corrupted_keywords):
                friendly_msg = (
                    f"模型載入失敗：本地模型檔案損毀或未完整寫入！\n"
                    f"模型規格: {self.model_size}\n模型路徑: {snapshot_path}\n\n"
                    f"【原因】\n"
                    f"上次下載被異常強制中斷、非正常關機或防毒軟體鎖定，導致快取檔案不完整。\n\n"
                    f"【建議修復方式】\n"
                    f"原有快取已保留。請檢查模型檔案與存取權限，或於「模型儲存管理」選擇其他目錄重新下載。\n"
                    f"技術資訊: {e}"
                )
                if log_callback:
                    log_callback(f"[錯誤] 模型檔案損毀或無法開啟: {e}")
                raise CorruptedModelError(friendly_msg, model_size=self.model_size, cache_dir=self.download_root)

            # 3. 檢查記憶體不足 (OOM)
            oom_keywords = ["bad_alloc", "out of memory", "cannot allocate memory", "memoryerror", "std::bad_alloc"]
            if any(k in error_str for k in oom_keywords):
                friendly_msg = (
                    f"載入模型失敗：電腦記憶體不足 (Out of Memory)！\n"
                    f"模型: {self.model_size}\n\n"
                    f"【建議解決方案】\n"
                    f"1. 請將「準確度 (Model)」切換為較輕量的模型（例如 'small' 或 'base'）。\n"
                    f"2. 關閉其他佔用高記憶體的應用程式（如瀏覽器多個分頁或大型軟體）後再試。"
                )
                if log_callback:
                    log_callback(f"[錯誤] 記憶體不足，無法載入模型 {self.model_size}。")
                raise RuntimeError(friendly_msg)
            
            if log_callback:
                log_callback(f"模型載入失敗: {e}")
            raise e


    def format_timestamp(self, seconds, separator=","):
        """
        將秒數轉換為時間戳格式
        SRT 使用逗號 (,) 分隔毫秒: HH:MM:SS,mmm
        VTT 使用點號 (.) 分隔毫秒: HH:MM:SS.mmm
        """
        td = datetime.timedelta(seconds=seconds)
        total_seconds = int(td.total_seconds())
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        secs = total_seconds % 60
        millis = int(td.microseconds / 1000)
        return f"{hours:02}:{minutes:02}:{secs:02}{separator}{millis:03}"

    def run(self, file_path, log_callback=None, progress_callback=None, cancel_check_callback=None, output_format="srt", initial_prompt=None, task="transcribe", force_zh_tw=False, max_chars=35, hotwords=None, clean_punctuation="space", word_timestamps=True, spacing=True, case_correction=True, vad_filter=True, batch_acceleration=False, batch_size=4, review_callback=None, stage_callback=None, _tag_language=True):
        """Observers are advisory; only deliver evidence after a successful write."""
        evidence = []
        self.last_detected_language = None
        self.last_output_language = 'und'

        def notify(callback, *args):
            if callback:
                try:
                    callback(*args)
                except Exception:
                    logging.getLogger(__name__).warning('Transcription observer failed', exc_info=True)

        stage = lambda name, detail='': notify(stage_callback, name, detail)
        progress = (lambda value: progress_callback(min(value, .99))) if progress_callback else None
        if cancel_check_callback and cancel_check_callback():
            stage('cancelled')
            return None
        try:
            stage('model')
            result = self._run_job(file_path, log_callback, progress, cancel_check_callback,
                                   output_format, initial_prompt, task, force_zh_tw, max_chars,
                                   hotwords, clean_punctuation, word_timestamps, spacing,
                                   case_correction, vad_filter, batch_acceleration, batch_size,
                                   evidence, stage, _tag_language)
        except Exception:
            stage('failed')
            raise
        if result:
            notify(review_callback, result, evidence)
            stage('complete')
            if progress_callback:
                progress_callback(1.)
        else:
            stage('cancelled')
        return result

    def _run_job(self, file_path, log_callback, progress_callback, cancel_check_callback,
                 output_format, initial_prompt, task, force_zh_tw, max_chars, hotwords,
                 clean_punctuation, word_timestamps, spacing, case_correction, vad_filter,
                 batch_acceleration, batch_size, evidence, stage, _tag_language):
        """Optional batched inference retries into private output, publishing only success."""
        options = dict(log_callback=log_callback, progress_callback=progress_callback,
                       cancel_check_callback=cancel_check_callback, output_format=output_format,
                       initial_prompt=initial_prompt, task=task, force_zh_tw=force_zh_tw,
                       max_chars=max_chars, hotwords=hotwords, clean_punctuation=clean_punctuation,
                       word_timestamps=word_timestamps, spacing=spacing,
                       case_correction=case_correction, vad_filter=vad_filter,
                       _review_evidence=evidence, _stage_callback=stage, _tag_language=_tag_language)
        cancelled = lambda: bool(cancel_check_callback and cancel_check_callback())
        automatic = type(batch_size) is str and batch_size == 'auto'
        self.last_batch_decision = {'requested_mode': 'disabled' if not batch_acceleration else 'auto' if automatic else 'manual',
                                    'effective_size': None, 'reason': 'disabled'}
        if cancelled():
            return None
        if not batch_acceleration:
            return self._run_once(file_path, **options)
        if not automatic and (type(batch_size) is not int or not 2 <= batch_size <= 32):
            raise ValueError('批次大小必須為 auto 或 2～32 的整數。')
        log = log_callback or (lambda message: None)
        size = batch_size
        reason = 'automatic' if automatic else 'manual'
        mlx = self.device in ('mlx', 'mps')
        if not vad_filter:
            log('VAD 已關閉，沿用標準推論，避免長音訊在批次模式下無法切片。')
            size = None
            reason = 'vad_disabled'
        elif mlx:
            from mlx_inference import supports_batch
            import mlx_whisper
            if not supports_batch(mlx_whisper.transcribe):
                log('此 MLX 版本不提供批次解碼，沿用原生辨識。')
                size = None
                reason = 'unavailable'
        else:
            try:
                from faster_whisper import BatchedInferencePipeline
            except ImportError:
                log('目前轉錄核心不提供批次推論，沿用標準推論。')
                size = None
                reason = 'unavailable'
        if force_zh_tw and task == 'transcribe':
            require_traditional_converter()
        if size and not self.model:
            self.load_model(log_callback, progress_callback=progress_callback,
                            cancel_check_callback=cancel_check_callback)
            if cancelled():
                return None
        if size and mlx:
            # load_model() only resolves the snapshot on Apple. Account for the
            # weights once, using the same holder as native transcribe().
            from mlx_inference import prepare_model
            prepare_model(mlx_whisper.transcribe, self.mlx_model_path)
            if cancelled():
                return None
        if size and automatic:
            from batch_policy import choose_batch, probe_resources
            decision = choose_batch(self.model_size, self.device, self.compute_type, probe_resources(self.device))
            size = decision.size
            self.last_batch_decision['rationale'] = decision.reason
            log(f'自動批次決策：{size or "標準推論"}；{decision.reason}。')
            if mlx and not size:
                reason = 'memory_limit'
        elif size and mlx:
            from batch_policy import mlx_limit, probe_resources
            limit = mlx_limit(self.model_size, probe_resources(self.device))
            if not limit or size > limit:
                size = limit
                reason = 'memory_limit'
                log(f'MLX 依統一記憶體調整批次上限：{size or "原生辨識"}。')
        key = (id(self.model), self.device, self.compute_type, self.model_size,
               task, word_timestamps, initial_prompt, hotwords)
        if size and key in self._batch_limits:
            previous = self._batch_limits[key]
            size = min(size, previous) if previous else None
            log(f'沿用同一設定先前記憶體不足後的批次上限：{size or "標準推論"}。')
            reason = 'memory_limit'
        self.last_batch_decision.update(effective_size=size, reason=reason)
        from inference_optimizations import PreparedAudio
        with PreparedAudio(file_path, log=log, cancel_check=cancelled) as prepared:
            return self._run_with_retries(file_path, options, size, log, progress_callback,
                                          cancelled, prepared, key)

    def _run_with_retries(self, file_path, options, size, log, progress_callback, cancelled, prepared, key):
        import tempfile
        from pathlib import Path
        from safe_files import SafeDirectory, ExportCancelled
        from batch_quality import BatchQualityError
        started = time.monotonic()
        output_format = options['output_format']
        task = options['task']
        prepare_audio = bool(size)
        if size and self.device in ('mlx', 'mps') and self.last_batch_decision['requested_mode'] == 'auto':
            from mlx_inference import RATE, speech_ranges, prefer_native
            options['_stage_callback']('audio', 'MLX 分析語音與停頓')
            try:
                wave = prepared.get()
                # A single Whisper window cannot benefit from grouping speech.
                can_group = not isinstance(wave, (str, bytes, os.PathLike)) and len(wave) > 30 * RATE
                ranges = speech_ranges(wave) if can_group else []
                if not ranges or prefer_native(len(wave), ranges):
                    log('MLX 自動選擇原生辨識，分段能省下的運算較少。')
                    size = None
                    self.last_batch_decision.update(effective_size=None, reason='native')
                else:
                    options['_mlx_ranges'] = ranges
                    log(f'MLX 偵測到較多停頓，分成 {len(ranges)} 段辨識。')
                del wave
            except ExportCancelled:
                return None
            except Exception as error:
                log(f'MLX 語音分析無法使用（{type(error).__name__}），改用原生辨識。')
                size = None
                self.last_batch_decision.update(effective_size=None, reason='unavailable')
        reduced = False
        # Retry progress must never signal completion before the output is committed.
        if progress_callback:
            options['progress_callback'] = lambda value: progress_callback(min(value, .99))
        while True:
            if cancelled():
                log('作業已取消，未發布字幕檔案。')
                return None
            if progress_callback:
                progress_callback(0)
            log(f'批次推論：每批最多 {size} 段音訊。準備音訊期間進度可能暫停。' if size else '使用標準推論。')
            options['_stage_callback']('audio')
            with tempfile.TemporaryDirectory(prefix='vts-transcription-') as staging:
                try:
                    result = self._run_once(file_path, **options, _batch_size=size,
                                            _audio_input=prepared.get() if prepare_audio else None,
                                            _output_path=os.path.join(staging, 'subtitle.' + output_format.lower()))
                except ExportCancelled:
                    log('作業已取消，未發布字幕檔案。')
                    return None
                except BatchQualityError as error:
                    if not size:
                        raise
                    if cancelled():
                        log('作業已取消，未發布字幕檔案。')
                        return None
                    log(f'批次品質檢查：{error} 捨棄本次暫存，改用標準推論。')
                    options['_stage_callback']('retry', '批次品質檢查後改用標準推論')
                    size = None
                    self.last_batch_decision.update(effective_size=None, reason='quality')
                    # Quality depends on this input, not a model's memory ceiling.
                    reduced = False
                    continue
                except (RuntimeError, MemoryError) as error:
                    message = str(error).lower()
                    out_of_memory = isinstance(error, MemoryError) or any(
                        marker in message for marker in ('out of memory', 'cuda_error_out_of_memory',
                                                        'cublas_status_alloc_failed', 'std::bad_alloc'))
                    if not size or not out_of_memory:
                        raise
                    next_size = size // 2 if size >= 4 else None
                    log(f'記憶體不足，放棄本次暫存並從頭重試；改用批次大小 {next_size}。' if next_size
                        else '記憶體不足，放棄本次暫存並從頭改用標準推論。')
                    size = next_size
                    self.last_batch_decision.update(effective_size=size, reason='oom')
                    options['_stage_callback']('retry', f'記憶體不足，改用批次 {size}' if size else '記憶體不足，改用標準推論')
                    reduced = True
                    continue
                if not result or cancelled():
                    log('作業已取消，未發布字幕檔案。')
                    return None
                data = Path(result).read_bytes()
                base = os.path.splitext(os.path.abspath(file_path))[0]
                if options['_tag_language']:
                    base += '.' + self.last_output_language
                # Exclusive safe publication preserves existing subtitles and rejects links.
                with SafeDirectory(os.path.dirname(base)) as destination:
                    counter = 0
                    while True:
                        if cancelled():
                            return None
                        name = os.path.basename(base) + (f'_{counter}' if counter else '') + '.' + output_format.lower()
                        try:
                            destination.write_bytes(name, data, exclusive=True, cancel_check=cancelled)
                            break
                        except ExportCancelled:
                            log('作業已取消，未發布字幕檔案。')
                            return None
                        except FileExistsError:
                            counter += 1
                output = os.path.join(os.path.dirname(base), name)
                if reduced:
                    self._batch_limits[key] = size or 0
            log(f'總耗時（含準備與重試）：{time.monotonic() - started:.1f} 秒')
            log(f'檔案已儲存於: {output}')
            if progress_callback:
                progress_callback(1.0)
            return output

    def _run_once(self, file_path, log_callback=None, progress_callback=None, cancel_check_callback=None, output_format="srt", initial_prompt=None, task="transcribe", force_zh_tw=False, max_chars=35, hotwords=None, clean_punctuation="space", word_timestamps=True, spacing=True, case_correction=True, vad_filter=True, _batch_size=None, _output_path=None, _audio_input=None, _review_evidence=None, _stage_callback=None, _tag_language=True, _mlx_ranges=None):
        """
        執行轉錄
        output_format: "srt", "vtt", "txt", "tsv", "json"
        initial_prompt: 用於引導模型輸出的提示詞 (例如強制繁體中文)
        task: "transcribe" (轉錄) 或 "translate" (翻譯成英文)
        force_zh_tw: (bool) 是否透過 opencc 將所有文字強制轉為台灣繁體中文
        max_chars: (int) 單行防溢出最大字數上限 (預設 35 字，採用自然語意與停頓切分)
        hotwords: (str) 專有名詞 / 熱詞補強關鍵字 (以逗號分隔)
        clean_punctuation: (str) "none", "remove", "space"
        word_timestamps: (bool) 是否啟用單字級時間戳
        """
        logging.debug('run() called for file: %s', file_path)
        stage = _stage_callback or (lambda *args: None)
        if _review_evidence is not None:
            _review_evidence.clear()
        output_converter = require_traditional_converter() if force_zh_tw and task == 'transcribe' else None
        if max_chars is None or max_chars < 25:
            max_chars = 35 if task != "translate" else 80
        if not self.model and getattr(self, 'model_type', None) != 'mlx-whisper':
            print("DEBUG: Model not loaded in run(), calling load_model()...")
            self.load_model(log_callback, progress_callback=progress_callback, cancel_check_callback=cancel_check_callback)

        stage('audio')
        # --- 記錄開始時間 ---
        start_time = datetime.datetime.now()
        if log_callback:
            log_callback(f"--------------------------------------------------")
            log_callback(f"任務開始時間: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
            log_callback(f"處理檔案: {os.path.basename(file_path)}")
            
            model_path = effective_model_cache_root(self.download_root)
            log_callback(f"模型存放路徑: {model_path}")
            
            mode_text = "翻譯成英文 (Translate to English)" if task == "translate" else "原語轉錄 (Transcribe)"
            log_callback(f"任務模式: {mode_text}")
            log_callback(f"輸出格式: {output_format.upper()}")
            if output_converter is not None:
                log_callback('強制繁體中文：已啟用 OpenCC（台灣繁體與慣用詞）。')
            elif force_zh_tw and task == 'translate':
                log_callback('強制繁體中文：英文翻譯模式不套用中文轉換。')
        
            if initial_prompt and task == "transcribe":
                log_callback(f"啟用提示詞優化: {initial_prompt}")
            
            if hotwords:
                log_callback(f"啟用專有名詞提示: {hotwords}")
                
            log_callback(f"精準時間軸: {'開啟' if word_timestamps else '關閉'}")
            log_callback(f"VAD 靜音過濾: {'開啟' if vad_filter else '關閉'}")
            log_callback(f"標點符號處理: {clean_punctuation}")
        
        # 準備參數
        transcribe_options = {
            "beam_size": 5,
            "task": task,
            "vad_filter": vad_filter, # 啟用 Voice Activity Detection
            "vad_parameters": dict(min_silence_duration_ms=500) if vad_filter else None, 
            "word_timestamps": word_timestamps,
            "condition_on_previous_text": False # 關閉上下文關聯，避免模型陷入長句幻覺的無限迴圈
        }
        if initial_prompt:
            transcribe_options["initial_prompt"] = initial_prompt
        
        if hotwords:
            transcribe_options["hotwords"] = hotwords

        if log_callback:
            log_callback(">> 🚀 正在進行語音辨識與轉錄中，請耐心等候... (依硬體效能可能需要數十秒至數分鐘)")

        # 執行轉錄
        try:
            if getattr(self, "model_type", "faster-whisper") == "mlx-whisper":
                print("DEBUG: Preparing audio input for MLX Whisper...")
                import mlx_whisper
                
                # 優先使用內建 PyAV (faster-whisper.audio) 原生解碼音訊為 16kHz mono float32 陣列
                # 徹底解除對系統外部 FFmpeg 命令列的強制依賴
                audio_input = file_path
                try:
                    from faster_whisper.audio import decode_audio
                    if log_callback:
                        log_callback("提示: 正在使用內建 PyAV 核心進行高品質音訊解碼...")
                    if _audio_input is None or isinstance(_audio_input, (str, bytes, os.PathLike)):
                        audio_input = decode_audio(file_path)
                    else:
                        audio_input = _audio_input
                    print(f"DEBUG: Audio decoded successfully via PyAV, shape={getattr(audio_input, 'shape', None)}")
                except Exception as av_err:
                    print(f"DEBUG: PyAV decode failed or skipped, falling back to file path: {av_err}")
                    # 若 PyAV 解碼失敗，則檢查系統外部 FFmpeg
                    avail, ffmpeg_path, err_msg = check_ffmpeg_available()
                    if not avail:
                        if log_callback:
                            log_callback(f"❌ 影音解碼失敗且未安裝 FFmpeg: {av_err}")
                        raise RuntimeError(f"影音解碼失敗: {av_err}\n\n系統亦找不到 FFmpeg 工具。\n{err_msg}")

                if not _batch_size and not isinstance(audio_input, (str, bytes, os.PathLike)):
                    from inference_optimizations import as_mlx_audio
                    audio_input = as_mlx_audio(audio_input)

                print("DEBUG: calling MLX whisper transcribe...")
                if log_callback:
                    log_callback("使用 Apple MLX 辨識，進度依已完成的音訊區段更新。")
                
                native_options = {
                    "task": task,
                    "condition_on_previous_text": False,
                    "word_timestamps": word_timestamps
                }
                if initial_prompt:
                    native_options["initial_prompt"] = initial_prompt
                
                # 優先使用本地快取之絕對路徑，確保離線環境與自訂目錄下 100% 穩定讀取
                target_model = self.mlx_model_path

                from mlx_inference import transcribe as mlx_transcribe
                from safe_files import ExportCancelled
                from batch_quality import BatchQualityError
                stage('recognition', 'MLX 分段辨識' if _batch_size else 'MLX 原生辨識')
                try:
                    if _batch_size and isinstance(audio_input, (str, bytes, os.PathLike)):
                        raise BatchQualityError('無法準備分段音訊。')
                    result = mlx_transcribe(mlx_whisper.transcribe, audio_input,
                        dict(native_options, path_or_hf_repo=target_model), batch_size=_batch_size,
                        progress=progress_callback, cancelled=cancel_check_callback, stage=stage,
                        ranges=_mlx_ranges)
                except ExportCancelled:
                    return None
                except (BatchQualityError, MemoryError):
                    raise
                except Exception as error:
                    if not _batch_size:
                        raise
                    if any(marker in str(error).lower() for marker in
                           ('out of memory', 'std::bad_alloc', 'insufficient memory', 'allocation failed')):
                        raise MemoryError('MLX 記憶體不足') from error
                    raise BatchQualityError(f'MLX 分段辨識異常（{type(error).__name__}）。') from error
                
                class FakeInfo:
                    def __init__(self, lang, dur):
                        self.language = lang
                        self.duration = dur
                        
                class FakeSegment:
                    def __init__(self, s, e, t, words=None, avg_logprob=None, compression_ratio=None):
                        self.start = s
                        self.end = e
                        self.text = t
                        self.words = words
                        self.avg_logprob = avg_logprob
                        self.compression_ratio = compression_ratio
                        
                audio_duration = (len(audio_input) / 16000 if not isinstance(audio_input, (str, bytes, os.PathLike))
                                  else (result["segments"][-1]["end"] if result["segments"] else 0.0))
                info = FakeInfo(result.get("language", "unknown"), audio_duration)
                segments = [FakeSegment(s["start"], s["end"], s["text"], s.get('words'), s.get('avg_logprob'), s.get('compression_ratio')) for s in result["segments"]]
                print("DEBUG: MLX whisper transcribe finished.")
                
            else:
                print("DEBUG: calling faster-whisper transcribe...")
                stage('recognition', '含音訊解碼、辨識及串流字幕整理')
                if _batch_size:
                    from faster_whisper import BatchedInferencePipeline
                    pipeline = BatchedInferencePipeline(model=self.model)
                    segments, info = pipeline.transcribe(file_path if _audio_input is None else _audio_input, **transcribe_options,
                                                          batch_size=_batch_size, without_timestamps=False)
                else:
                    segments, info = self.model.transcribe(file_path if _audio_input is None else _audio_input, **transcribe_options)
                print("DEBUG: faster-whisper transcribe returned generator.")

        except Exception as e:
            # Keep the original exception for batch fallback even on legacy Windows consoles.
            error_str = str(e).lower()

            # 攔截缺少 ffmpeg 相關錯誤 (例如: [Errno 2] No such file or directory: 'ffmpeg')
            if "ffmpeg" in error_str and ("no such file" in error_str or "not found" in error_str or "errno 2" in error_str):
                _, _, ffmpeg_help = check_ffmpeg_available()
                if log_callback:
                    log_callback(f"\n❌ 影音解碼失敗：系統未安裝或找不到 FFmpeg。\n{ffmpeg_help}")
                raise RuntimeError(ffmpeg_help)
            net_keywords = [
                "connection", "getaddrinfo", "max retries", "timeout", "timed out",
                "huggingface", "offline", "unreachable", "localentrynotfound",
                "couldn't connect", "could not resolve", "failed to establish",
                "connection refused", "ssl", "proxy", "network is down",
                "cannot reach", "cant reach", "entry not found", "cannot find the requested files"
            ]
            if any(k in error_str for k in net_keywords):
                friendly_msg = (
                    f"模型下載/載入失敗\n\n"
                    "【原因】\n"
                    "轉錄需要從網路下載語音模型，但目前無網路連線或連線逾時。\n\n"
                    "【解決方法】\n"
                    "1. 請確認網路連線正常後再次執行。\n"
                    "2. 若為離線環境，請預先下載模型至指定快取目錄。"
                )
                if log_callback:
                    log_callback(f"❌ 網路連線失敗，無法下載模型。請確認網路已連線。")
                raise RuntimeError(friendly_msg)
            raise e
        
        total_duration = info.duration
        self.last_detected_language = getattr(info, 'language', None)
        self.last_output_language = output_language(self.last_detected_language, task=task, force_zh_tw=force_zh_tw)
        batch_guard = None
        if _batch_size:
            from batch_quality import BatchQualityGuard
            batch_guard = BatchQualityGuard(total_duration, word_timestamps)
        print(f"DEBUG: Video info - Duration: {total_duration}, Language: {info.language}")

        if log_callback:
            log_lang = info.language.upper() if hasattr(info, 'language') and info.language else "UNKNOWN"
            log_prob = getattr(info, 'language_probability', None)
            confidence = f" (信心度: {log_prob:.2f})" if log_prob is not None else ""
            log_callback(f"偵測來源語言: {log_lang}{confidence}")
            log_callback(f"影片長度: {datetime.timedelta(seconds=int(total_duration))}")
        
        ext = f".{output_format.lower()}"
        suffix = '.' + self.last_output_language if _tag_language else ''
        
        base_output_path = _output_path or (os.path.splitext(file_path)[0] + suffix + ext)
        output_path = base_output_path
        
        counter = 1
        while os.path.exists(output_path):
            path_no_ext = os.path.splitext(base_output_path)[0]
            output_path = f"{path_no_ext}_{counter}{ext}"
            counter += 1
        
        logging.debug('Output path determined: %s', output_path)

        json_results = []
        txt_results = []
        file_handle = None
        
        try:
            if output_format.lower() not in ["json", "txt"]:
                file_handle = open(output_path, "w", encoding="utf-8")
                if output_format.lower() == "vtt":
                    file_handle.write("WEBVTT\n\n")
                elif output_format.lower() == "tsv":
                    file_handle.write("start\tend\ttext\n")

            print("DEBUG: Starting segment loop...")
            import re
            
            # --- 建立長度優化用的分段器 (Streaming Segmenter) ---
            class StreamingSegmenter:
                def __init__(self, max_chars=35, gap_threshold=0.45, hotwords_str=None):
                    if max_chars is None or max_chars < 25:
                        self.max_chars = 35 if task != "translate" else 80
                    else:
                        self.max_chars = max_chars
                    self.gap_threshold = gap_threshold
                    self.current_piece = None
                    self.strong_punctuations = ["。", "！", "？", ".", "?", "!", "\n"]
                    self.all_punctuations = ["，", "。", "！", "？", "；", "、", ",", ".", "?", ";", "!", "\n"]
                    
                    self.multi_word_hotwords = []
                    if hotwords_str:
                        hw_list = [h.strip() for h in hotwords_str.split(',') if h.strip()]
                        self.multi_word_hotwords = sorted([h for h in hw_list if " " in h], key=len, reverse=True)

                def process(self, raw_text, start, end):
                    results = []
                    pieces = []
                    
                    protected_text = raw_text
                    if getattr(self, 'multi_word_hotwords', None):
                        for hw in self.multi_word_hotwords:
                            pattern = re.compile(re.escape(hw), re.IGNORECASE)
                            protected_text = pattern.sub(lambda m: m.group(0).replace(" ", "\uE000"), protected_text)
                    
                    protected_text = re.sub(r'(?<=[a-zA-Z0-9#+\-.])\s+(?=[a-zA-Z0-9])', '\uE000', protected_text)
                    protected_text = re.sub(r'(?<=[a-zA-Z0-9])\.(?=[a-zA-Z0-9])', '\uE001', protected_text)
                    protected_text = re.sub(r'(?<=[0-9]),(?=[0-9])', '\uE002', protected_text)
                    
                    chunks = re.split(r'([，。！？；、,.?;!\n\s])', protected_text)
                    merged_chunks = []
                    
                    for k in range(0, len(chunks) - 1, 2):
                        chunk_text = chunks[k].strip()
                        delimiter = chunks[k+1]
                        if chunk_text:
                            merged_chunks.append(chunk_text + delimiter)
                        elif merged_chunks:
                            merged_chunks[-1] += delimiter
                        elif delimiter.strip() or delimiter == " ":
                            merged_chunks.append(delimiter)
                    
                    if len(chunks) % 2 == 1 and chunks[-1].strip():
                        merged_chunks.append(chunks[-1].strip())
                    
                    total_chars = sum(len(c) for c in merged_chunks)
                    if total_chars == 0:
                        return []
                    
                    curr_start = start
                    seg_duration = end - start
                    for c in merged_chunks:
                        ratio = len(c) / total_chars
                        duration = seg_duration * ratio
                        restored_text = c.replace("\uE000", " ").replace("\uE001", ".").replace("\uE002", ",")
                        
                        pieces.append({
                            'start': curr_start,
                            'end': curr_start + duration,
                            'text': restored_text
                        })
                        curr_start += duration
                            
                    for p in pieces:
                        p_text = p['text'].strip()
                        if not p_text:
                            continue
                            
                        if not self.current_piece:
                            self.current_piece = {'start': p['start'], 'end': p['end'], 'text': p['text']}
                            continue
                            
                        gap = p['start'] - self.current_piece['end']
                        needs_extra_space = False
                        if not any(self.current_piece['text'].endswith(punc) for punc in self.all_punctuations + [" "]):
                             if not p['text'].startswith(" "):
                                 needs_extra_space = True
                        
                        space = " " if needs_extra_space else ""
                        combined_text = self.current_piece['text'] + space + p['text']
                        has_strong_punc = any(self.current_piece['text'].endswith(punc) for punc in self.strong_punctuations)
                        has_weak_punc = any(self.current_piece['text'].endswith(punc) for punc in ["，", "；", "、", ",", ";"])
                        
                        should_break = False
                        if has_strong_punc:
                            should_break = True
                        elif gap >= self.gap_threshold: # 自然停頓超過 0.45s
                            should_break = True
                        elif has_weak_punc and gap > 0.18: # 逗號+停頓
                            should_break = True
                        elif len(combined_text) >= self.max_chars: # 達到單行防溢出安全上限 (預設 35 字)
                            should_break = True
                            
                        if should_break:
                            results.append(self.current_piece)
                            self.current_piece = {'start': p['start'], 'end': p['end'], 'text': p['text']}
                        else:
                            self.current_piece['end'] = p['end']
                            self.current_piece['text'] = combined_text
                            
                    return results

                def flush(self):
                    if self.current_piece:
                        res = [self.current_piece]
                        self.current_piece = None
                        return res
                    return []

            # --- 建立基於單字級時間戳的精準自然分段器 (WordBasedSegmenter) ---
            class WordBasedSegmenter:
                def __init__(self, max_chars=35, gap_threshold=0.45):
                    if max_chars is None or max_chars < 25:
                        self.max_chars = 35 if task != "translate" else 80
                    else:
                        self.max_chars = max_chars
                    self.gap_threshold = gap_threshold
                    self.current_words = []
                    self.strong_punctuations = ["。", "！", "？", ".", "?", "!", "\n"]
                    self.all_punctuations = ["，", "。", "！", "？", "；", "、", ",", ".", "?", ";", "!", "\n"]
                    
                def get_clean_len(self, words_list):
                    text = "".join((w.word if hasattr(w, 'word') else w.get('word', '')) for w in words_list)
                    return len(re.sub(r'[，。！？；、,.?;!\s]', '', text))

                def find_best_split_index(self):
                    n = len(self.current_words)
                    if n <= 1:
                        return n

                    total_clean_len = self.get_clean_len(self.current_words)
                    # 長度未達到防溢出上限，不強行切分
                    if total_clean_len < self.max_chars:
                        return n

                    best_idx = n
                    min_penalty = 999999.0

                    # 尋找最適防溢出切分點
                    for i in range(1, n):
                        words_before = self.current_words[:i]
                        words_after = self.current_words[i:]
                        
                        len_before = self.get_clean_len(words_before)
                        len_after = self.get_clean_len(words_after)
                        
                        # 偏向在中央區域防溢出切分
                        penalty = abs(len_before - (total_clean_len / 2)) * 0.8
                        
                        # 極短行保護
                        if len_before < 4:
                            penalty += 40.0
                        if len_after < 4:
                            penalty += 40.0
                        
                        w_prev = self.current_words[i-1]
                        w_next = self.current_words[i]
                        
                        w_prev_text = w_prev.word if hasattr(w_prev, 'word') else w_prev.get('word', '')
                        w_next_text = w_next.word if hasattr(w_next, 'word') else w_next.get('word', '')
                        
                        w_prev_clean = w_prev_text.strip()
                        w_next_clean = w_next_text.strip()
                        
                        w_prev_end = w_prev.end if hasattr(w_prev, 'end') else w_prev.get('end', 0.0)
                        w_next_start = w_next.start if hasattr(w_next, 'start') else w_next.get('start', 0.0)
                        
                        gap = w_next_start - w_prev_end
                        
                        # 下一行開頭保護 (黏性字防拆)
                        if w_next_clean in ["的", "了", "得", "著", "地", "之"]:
                            penalty += 45.0
                        if w_next_clean in ["與", "或", "和", "於", "在", "以", "對", "為", "跟", "同"]:
                            penalty += 25.0
                        if w_next_clean in ["%", "個", "張", "本", "秒", "分", "元", "次", "度", "台", "輛", "間", "名", "位", "件"]:
                            penalty += 40.0
                        if w_next_clean in ["嗎", "呢", "吧", "啊", "呀", "喔", "哈"]:
                            penalty += 50.0

                        # 上一行結尾保護 (前綴/介詞防拆)
                        if w_prev_clean in ["第"]:
                            penalty += 45.0
                        if w_prev_clean in ["小", "大", "老", "副", "總", "超", "單", "雙", "多", "少", "無", "有"]:
                            penalty += 35.0
                        if w_prev_clean in ["被", "把", "讓", "令", "使", "代"]:
                            penalty += 40.0
                        if w_prev_clean in ["最", "太", "很", "更", "極", "越"]:
                            penalty += 35.0

                        # 英數與符號邊界防拆
                        if re.match(r'[a-zA-Z0-9]', w_prev_clean[-1:]) and re.match(r'[a-zA-Z0-9]', w_next_clean[0:1]):
                            penalty += 60.0
                        if re.match(r'[0-9]', w_prev_clean[-1:]) and w_next_clean == "%":
                            penalty += 60.0
                        
                        # 標點優選獎勵
                        if any(w_prev_text.endswith(punc) for punc in self.all_punctuations):
                            if any(w_prev_text.endswith(punc) for punc in self.strong_punctuations):
                                penalty -= 50.0
                            else:
                                penalty -= 35.0
                                
                        # 聲音發音連貫保護 (同單詞/語音流動)
                        if gap <= 0.03:
                            penalty += 30.0
                        elif gap > 0.15:
                            penalty -= min(gap, 0.8) * 35.0
                            
                        if penalty < min_penalty:
                            min_penalty = penalty
                            best_idx = i
                            
                    return best_idx

                def process_words(self, words_list):
                    results = []
                    
                    for w_item in words_list:
                        w_text = w_item.word if hasattr(w_item, 'word') else w_item.get('word', '')
                        w_start = w_item.start if hasattr(w_item, 'start') else w_item.get('start', 0.0)
                        
                        if not w_text.strip():
                            continue
                            
                        should_split = False
                        
                        if self.current_words:
                            prev_word = self.current_words[-1]
                            prev_end = prev_word.end if hasattr(prev_word, 'end') else prev_word.get('end', 0.0)
                            prev_text = prev_word.word if hasattr(prev_word, 'word') else prev_word.get('word', '')
                            gap = w_start - prev_end
                            
                            # 1. 停頓超過閾值 (0.45s) -> 自然語意停頓切分
                            if gap >= self.gap_threshold:
                                should_split = True
                            # 2. 強標點 (句號/問號/驚嘆號) 結束 -> 必定切分
                            elif any(prev_text.endswith(punc) for punc in self.strong_punctuations):
                                should_split = True
                            # 3. 弱標點 (逗號/分號) + 自然停頓 (0.18s) -> 子句切分
                            elif any(prev_text.endswith(punc) for punc in ["，", "；", "、", ",", ";"]) and gap >= 0.18:
                                should_split = True
                            # 4. 單行防溢出保護：只有在字數達標 (>= max_chars, 預設 35 字) 時才考慮切分
                            else:
                                clean_len = self.get_clean_len(self.current_words)
                                if clean_len >= self.max_chars:
                                    should_split = True
                                        
                        if should_split and self.current_words:
                            split_idx = self.find_best_split_index()
                            words_to_output = self.current_words[:split_idx]
                            self.current_words = self.current_words[split_idx:]
                            
                            if words_to_output:
                                seg_start = words_to_output[0].start if hasattr(words_to_output[0], 'start') else words_to_output[0].get('start', 0.0)
                                seg_end = words_to_output[-1].end if hasattr(words_to_output[-1], 'end') else words_to_output[-1].get('end', 0.0)
                                seg_text = "".join((w.word if hasattr(w, 'word') else w.get('word', '')) for w in words_to_output)
                                results.append({
                                    'start': seg_start,
                                    'end': seg_end,
                                    'text': seg_text
                                })
                                
                        self.current_words.append(w_item)
                        
                    return results

                def flush(self):
                    results = []
                    while self.current_words:
                        clean_len = self.get_clean_len(self.current_words)
                        if clean_len >= self.max_chars:
                            split_idx = self.find_best_split_index()
                            words_to_output = self.current_words[:split_idx]
                            self.current_words = self.current_words[split_idx:]
                        else:
                            words_to_output = self.current_words
                            self.current_words = []
                            
                        if words_to_output:
                            seg_start = words_to_output[0].start if hasattr(words_to_output[0], 'start') else words_to_output[0].get('start', 0.0)
                            seg_end = words_to_output[-1].end if hasattr(words_to_output[-1], 'end') else words_to_output[-1].get('end', 0.0)
                            seg_text = "".join((w.word if hasattr(w, 'word') else w.get('word', '')) for w in words_to_output)
                            results.append({
                                'start': seg_start,
                                'end': seg_end,
                                'text': seg_text
                            })
                    return results

            segmenter = StreamingSegmenter(max_chars=max_chars, hotwords_str=hotwords)
            word_segmenter = WordBasedSegmenter(max_chars=max_chars)
            use_word_segmenter = False
            output_i = 0
            
            # --- 字幕後處理美化與清理 ---
            def post_process_text(text):
                if not text:
                    return ""
                
                # 1. 強制簡轉繁
                if output_converter is not None:
                    try:
                        text = output_converter.convert(text)
                    except Exception as error:
                        raise TraditionalChineseConversionError(f'繁體字幕轉換失敗：{error}') from error
                    
                # 2. 熱詞大小寫校正
                if hotwords and task == "transcribe" and case_correction:
                    hw_list = [w.strip() for w in re.split(r'[,\n，]', hotwords) if w.strip()]
                    for hw in hw_list:
                        pattern = re.compile(r'(?<![a-zA-Z0-9])' + re.escape(hw) + r'(?![a-zA-Z0-9])', re.IGNORECASE)
                        text = pattern.sub(hw, text)

                # 3. 中英文混排自動空格 (CJK 漢字與英數字邊界)
                if spacing:
                    text = re.sub(r'([\u4e00-\u9fa5])([a-zA-Z0-9])', r'\1 \2', text)
                    text = re.sub(r'([a-zA-Z0-9])([\u4e00-\u9fa5])', r'\1 \2', text)

                # 4. 標點符號處理
                chinese_punc = r"[，。！？；、：（）「」『』——……“”]"
                if clean_punctuation == "remove":
                    text = re.sub(chinese_punc, "", text)
                    text = re.sub(r'(?<![a-zA-Z0-9])[.,?!;:"\'(){}\[\]\-+](?![a-zA-Z0-9])', '', text)
                    text = re.sub(r'[.,?!;:\s]+$', '', text)
                elif clean_punctuation == "space":
                    text = re.sub(chinese_punc, " ", text)
                    text = re.sub(r'(?<![a-zA-Z0-9])[.,?!;:"\'(){}\[\]\-+](?![a-zA-Z0-9])', ' ', text)
                    text = re.sub(r'\s+', ' ', text)

                return text.strip()
            
            def handle_segment_output(start_sec, end_sec, text, output_index):
                text = post_process_text(text)
                if not text:
                    return
                if _review_evidence is not None:
                    # Healthy baseline text is needed to validate a later
                    # merge with a flagged neighbor without inventing warnings.
                    _review_evidence.append(dict(start=start_sec, end=end_sec, text=text,
                                                 reasons=list(segment_reasons)))

                try:
                    print(f"DEBUG: Segment {output_index}: {start_sec:.2f}-{end_sec:.2f} {text[:20]}...")
                except UnicodeEncodeError:
                    print(f"DEBUG: Segment {output_index}: {start_sec:.2f}-{end_sec:.2f} (character print omitted due to encoding)")

                if log_callback:
                    log_timestamp = self.format_timestamp(start_sec)
                    log_callback(f"[{log_timestamp}] {text}")

                if output_format.lower() == "json":
                    json_results.append({
                        "id": output_index,
                        "start": start_sec,
                        "end": end_sec,
                        "text": text
                    })
                elif output_format.lower() == "txt":
                    txt_results.append(text)
                elif file_handle:
                    if output_format.lower() == "tsv":
                        file_handle.write(f"{int(start_sec * 1000)}\t{int(end_sec * 1000)}\t{text}\n")
                    else:
                        separator = "." if output_format.lower() == "vtt" else ","
                        start_time_str = self.format_timestamp(start_sec, separator)
                        end_time_str = self.format_timestamp(end_sec, separator)
                        
                        if output_format.lower() == "srt":
                            file_handle.write(f"{output_index + 1}\n")
                            file_handle.write(f"{start_time_str} --> {end_time_str}\n")
                            file_handle.write(f"{text}\n\n")
                        elif output_format.lower() == "vtt":
                            file_handle.write(f"{start_time_str} --> {end_time_str}\n")
                            file_handle.write(f"{text}\n\n")

            for _, segment in enumerate(segments):
                if cancel_check_callback and cancel_check_callback():
                    print("DEBUG: Task cancelled by user.")
                    if log_callback:
                        log_callback(">>> 使用者取消了作業 <<<")
                    if file_handle:
                        file_handle.write("\n[Interrupted by User]\n")
                    return None 
                
                if batch_guard is not None:
                    batch_guard.check(segment)
                segment_reasons = [reason for entry in collect_segment_review(segment)
                                   for reason in entry['reasons']]
                try:
                    raw_text = segment.text.strip() if hasattr(segment, 'text') else segment['text'].strip()
                    seg_start = segment.start if hasattr(segment, 'start') else segment['start']
                    seg_end = segment.end if hasattr(segment, 'end') else segment['end']
                    
                    if not raw_text:
                        continue

                    words = None
                    if hasattr(segment, 'words') and segment.words is not None:
                        words = segment.words
                    elif isinstance(segment, dict) and 'words' in segment:
                        words = segment['words']
                except Exception as e:
                    print(f"DEBUG: Error extracting segment properties: {e}")
                    continue
                
                clean_text = re.sub(r'[，。！？；、,.?;!\s]', '', raw_text)
                clean_len = len(clean_text)

                # 若啟用的 word_timestamps 且有單字列表
                if word_timestamps and words and len(words) > 0:
                    w_start = words[0].start if hasattr(words[0], 'start') else words[0].get('start', seg_start)
                    w_end = words[-1].end if hasattr(words[-1], 'end') else words[-1].get('end', seg_end)
                    
                    # 1. 常規自然段落 (<= max_chars)：直接保留 Whisper 原生自然 Segment，精準毫秒對齊
                    if clean_len <= max_chars:
                        handle_segment_output(w_start, w_end, raw_text, output_i)
                        output_i += 1
                    else:
                        # 2. 超長 Segment：僅在該 Segment 內部依據標點/空格或停頓安全拆分
                        sub_segs = word_segmenter.process_words(words)
                        sub_segs.extend(word_segmenter.flush())
                        for r_seg in sub_segs:
                            handle_segment_output(r_seg['start'], r_seg['end'], r_seg['text'], output_i)
                            output_i += 1
                else:
                    # 無單字級時間戳
                    if clean_len <= max_chars:
                        handle_segment_output(seg_start, seg_end, raw_text, output_i)
                        output_i += 1
                    else:
                        sub_segs = segmenter.process(raw_text, seg_start, seg_end)
                        sub_segs.extend(segmenter.flush())
                        for r_seg in sub_segs:
                            handle_segment_output(r_seg['start'], r_seg['end'], r_seg['text'], output_i)
                            output_i += 1

                if progress_callback and total_duration > 0 and getattr(self, 'model_type', None) != 'mlx-whisper':
                    progress = min(seg_end / total_duration, 1.0)
                    progress_callback(progress)
                
            print("DEBUG: Segment loop finished.")
            stage('output')
            if output_format.lower() == "json":
                with open(output_path, "w", encoding="utf-8") as f:
                    json.dump(json_results, f, ensure_ascii=False, indent=2)
            elif output_format.lower() == "txt":
                with open(output_path, "w", encoding="utf-8") as f:
                    current_para = "　　"
                    for idx, seg_text in enumerate(txt_results):
                        if current_para.strip() and not current_para.endswith(" ") and not seg_text.startswith(" "):
                            last_char = current_para[-1:]
                            first_char = seg_text[0:1]
                            if re.match(r'[a-zA-Z0-9]', last_char) and re.match(r'[a-zA-Z0-9]', first_char):
                                current_para += " "
                        
                        current_para += seg_text
                        
                        has_strong_punc = any(seg_text.endswith(p) for p in ["。", "！", "？", ".", "!", "?", "\n"])
                        if (len(current_para) > 140 and has_strong_punc) or idx == len(txt_results) - 1:
                            f.write(f"{current_para.strip()}\n\n")
                            current_para = "　　"
            
            if progress_callback:
                progress_callback(1.0)

        finally:
            if file_handle:
                file_handle.close()
            # Release in-flight batch state before retrying, also on cancellation.
            if hasattr(segments, 'close'):
                segments.close()
        
        end_time = datetime.datetime.now()
        duration = end_time - start_time
        
        if log_callback and not _output_path:
            log_callback(f"--------------------------------------------------")
            log_callback(f"任務結束時間: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
            log_callback(f"總耗時: {duration}")
            log_callback(f"檔案已儲存於: {output_path}")
        
        return output_path
