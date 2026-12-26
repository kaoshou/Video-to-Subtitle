
import os
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import customtkinter as ctk
import webbrowser
import platform
import time
import json
from functools import lru_cache
from pathlib import Path
from web_export_dialog import WebExportDialog, completion_video, ExportJob, export_completed_video
from web_export_model import SubtitleSource
from safe_files import atomic_write_text
from app_settings import DEFAULT_MODEL, resolve_settings_path, read_settings, write_settings
from ui_theme import (install_theme, ui_font, wrap_to_width, secondary_button_style, HoverHint, attach_placeholder, BACKGROUND, CARD,
                      SURFACE, BORDER, TEXT, MUTED, ACCENT, HOVER, FONT_FAMILY)
from ui_drop import dropped_paths, register_file_drop
from ui_open import open_local_page
from subtitle_review import review_cues
from ui_flow import AutoHideScrollableFrame, FlowToolbar
from ui_windows import DialogWindow, show_dialog

# Import core logic from transcriber.py
from transcriber import (
    SubtitleTranscriber, check_model_downloaded, download_model_with_progress,
    inspect_model_cache, effective_model_cache_root, is_direct_model_directory,
    MODEL_INFO, CorruptedModelError, ModelCacheAccessError, clear_model_cache,
    ensure_ffmpeg_path, check_ffmpeg_available, require_traditional_converter,
    TraditionalChineseConversionError
)

# Import EverCam subtitle player integration
import evercam_integration as evercam
import opencam_integration as opencam
from media_inputs import collect_media_inputs
from opencam_dialog import OpenCamSubtitleDialog

# 啟動時確保系統環境變數 PATH 包含 FFmpeg 常用路徑 (特別是 macOS Homebrew /opt/homebrew/bin)
ensure_ffmpeg_path()

def setup_ssl_certificates():
    """
    全域配置 SSL 根憑證路徑，特別解決 macOS 官方 Python 未執行 Install Certificates.command
    導致的 [SSL: CERTIFICATE_VERIFY_FAILED] 錯誤。
    """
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

UPDATE_REPO = "kaoshou/Video-to-Subtitle"
UPDATE_API = f"https://api.github.com/repos/{UPDATE_REPO}/"
UPDATE_PAGE = f"https://github.com/{UPDATE_REPO}/releases/latest"


def safe_urlopen(req, timeout=5):
    """Updates are optional. Never downgrade TLS or follow redirects."""
    import re
    import ssl
    import urllib.request

    if not re.fullmatch(re.escape(UPDATE_API) + r"(?:releases/latest|commits/v?[0-9]+\.[0-9]+\.[0-9]+)", req.full_url):
        raise ValueError("非預期的版本查詢網址。")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    # setup_ssl_certificates supplies certifi where available. Respect a
    # configured CA bundle and the platform's standard certificate checks.
    handler = urllib.request.HTTPSHandler(context=ssl.create_default_context())
    return urllib.request.build_opener(handler, NoRedirect()).open(req, timeout=timeout)


def _update_json(response):
    limit = 1024 * 1024
    raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("更新資訊超過大小限制。")
    return json.loads(raw)

# --- 嘗試匯入拖曳功能庫 (tkinterdnd2) ---
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except ImportError:
    DND_AVAILABLE = False
    print("提示: 若要啟用檔案拖曳功能，請執行 pip install tkinterdnd2")

import queue
import numpy as np

# --- 嘗試匯入影像與音訊播放庫 (Pillow, PyAV, sounddevice) ---
try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except Exception as e:
    PIL_AVAILABLE = False
    print(f"提示: 未偵測到 Pillow (PIL)，影音播放預覽將停用: {e}")

# --- 影音解碼與播放庫延遲載入 (PyAV, sounddevice) ---
av = None
AV_AVAILABLE = None
sd = None
SD_AVAILABLE = None

def ensure_av():
    """延遲載入 PyAV 函式庫，避免主介面啟動時預先載入 FFmpeg C 庫造成卡頓"""
    global av, AV_AVAILABLE
    if AV_AVAILABLE is None:
        try:
            import av as _av
            av = _av
            AV_AVAILABLE = True
        except Exception as e:
            AV_AVAILABLE = False
            print(f"提示: 未偵測到 PyAV (av)，影音播放預覽將停用: {e}")
    return AV_AVAILABLE

def ensure_sd():
    """延遲載入 sounddevice 函式庫，避免主介面啟動時查詢 PortAudio 裝置造成延遲"""
    global sd, SD_AVAILABLE
    if SD_AVAILABLE is None:
        try:
            import sounddevice as _sd
            sd = _sd
            SD_AVAILABLE = True
        except Exception as e:
            SD_AVAILABLE = False
            print(f"提示: 未偵測到 sounddevice，影片播放將無聲音: {e}")
    return SD_AVAILABLE

# --- 版本資訊讀取 ---
@lru_cache(maxsize=1)
def get_version():
    """啟動時讀取一次，所有視窗與更新檢查共用本次執行版本。

    原始碼模式下，執行期間更新 pyproject.toml 並不會更新已載入的
    Python 程式；重新啟動後才應採用新版號。
    """
    try:
        # 優先嘗試 Python 3.11+ 內建的 tomllib
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib
        
        # 獲取 pyproject.toml 的絕對路徑 (考慮打包後的環境)
        script_dir = os.path.dirname(os.path.abspath(__file__))
        toml_path = os.path.join(script_dir, "pyproject.toml")
        
        if os.path.exists(toml_path):
            with open(toml_path, "rb") as f:
                data = tomllib.load(f)
                return data.get("project", {}).get("version", "Unknown")
    except Exception as e:
        print(f"DEBUG: Failed to load version from pyproject.toml: {e}")
    
    return "2.12.3" # Fallback

# --- 設定外觀 ---
ctk.set_appearance_mode("System")  # Modes: "System" (standard), "Dark", "Light"
install_theme()

# --- 修正 CustomTkinter 在 Windows 上的視窗標題列閃爍問題 ---
def _patch_windows_set_titlebar_color(window_self, color_mode: str):
    """
    以現代 Windows DWM API 原地套用標題列深/淺色主題，
    徹底移除 CustomTkinter 內建粗暴的 super().withdraw() + super().update()，
    根本解決子視窗開啟時「像開啟又關閉，再開啟」的反覆閃爍問題。
    """
    if not sys.platform.startswith("win") or getattr(window_self, "_deactivate_windows_window_header_manipulation", False):
        return

    val = 1 if str(color_mode).lower() == "dark" else 0
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(window_self.winfo_id())
        if hwnd:
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(ctypes.c_int(val)), ctypes.sizeof(ctypes.c_int(val))
            )
            if res != 0:
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1,
                    ctypes.byref(ctypes.c_int(val)), ctypes.sizeof(ctypes.c_int(val))
                )
    except Exception:
        pass
    window_self._windows_set_titlebar_color_called = True

ctk.CTkToplevel._windows_set_titlebar_color = _patch_windows_set_titlebar_color
ctk.CTk._windows_set_titlebar_color = _patch_windows_set_titlebar_color

# 支援的檔案格式
SUPPORTED_EXTENSIONS = {".mp4", ".mp3", ".mkv", ".wav", ".mov", ".avi", ".m4a", ".flac", ".ogg", ".webm"}
def create_smooth_toplevel(parent):
    return DialogWindow(parent)

def center_and_smooth_show(window, parent, width, height, is_modal=True):
    show_dialog(window, parent, width, height, modal=is_modal)

# --- 圖形介面區 (CustomTkinter UI) ---

# 如果環境支援 TkinterDnD，則繼承它，否則只繼承 ctk.CTk
# 注意: ctk.CTk 已經繼承了 tk.Tk
BaseClass = ctk.CTk
if DND_AVAILABLE:
    class CTkDnD(ctk.CTk, TkinterDnD.DnDWrapper):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.TkdndVersion = TkinterDnD._require(self)
    BaseClass = CTkDnD

class VideoPlayerWidget(ctk.CTkFrame):
    """
    原生高效影音播放與預覽控制器：
    1. 基於 PyAV + Pillow + sounddevice，支援毫秒級畫面解碼與即時聲音串流播放 (A/V Sync)。
    2. 採雙 Container 解耦架構，視訊與音訊獨立解碼與 Seek，杜絕死鎖與卡頓。
    3. 時間軸拖曳跳轉 (Seek)、播放/暫停、快轉/倒轉 (±5s)。
    4. 時間更新回報回呼 (on_time_update)，即時驅動字幕雙向同步。
    """
    def __init__(self, master, on_time_update=None, **kwargs):
        super().__init__(master, **kwargs)
        self.on_time_update = on_time_update
        
        self.video_path = None
        self.container = None
        self.video_stream = None
        self.duration_sec = 0.0
        self.fps = 25.0
        self.current_sec = 0.0
        self.is_playing = False
        self.has_video = False
        
        # 音訊串流相關
        self.has_audio = False
        self.audio_container = None
        self.audio_stream = None
        self.audio_resampler = None
        self.sd_stream = None
        self._audio_queue = queue.Queue(maxsize=35)
        self._audio_thread = None
        self._stop_audio = threading.Event()
        self._audio_gen = None
        self._audio_lock = threading.Lock()
        
        self._frame_gen = None
        self._latest_image = None
        self._photo_image = None
        self._play_start_wall = 0.0
        self._play_start_media = 0.0
        self._is_user_dragging = False
        self._play_timer = None
        self._debounce_timer = None
        
        # 音量與靜音控制 (0.0~1.0，支援一鍵靜音與記憶還原)
        self.volume = 1.0
        self.is_muted = False
        self._pre_mute_volume = 1.0
        
        # 多倍速播放 (0.75x, 1.0x, 1.25x, 1.5x, 2.0x)
        self.playback_speed = 1.0
        
        # 即時字幕疊加預覽 (CC / Subtitle Overlay)
        self.show_subtitle_overlay = True
        self.current_subtitle_text = ""
        
        self._build_ui()

    def _build_ui(self):
        # 1. 頂部控制列 (檔名與選擇按鈕)
        self.top_bar = ctk.CTkFrame(self, fg_color="transparent")
        self.top_bar.pack(fill="x", padx=10, pady=(10, 6))
        self.top_bar.grid_columnconfigure(1, weight=1)
        
        self.btn_select_video = ctk.CTkButton(
            self.top_bar, text="選擇影片", width=75, height=26,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=11, weight="bold"), command=self.browse_video
        )
        self.btn_select_video.grid(row=0, column=0, sticky="w")
        
        self.lbl_video_name = ctk.CTkLabel(
            self.top_bar, text="未載入影片", 
            font=ui_font(size=11), text_color=MUTED, anchor="w"
        )
        self.lbl_video_name.grid(row=0, column=1, padx=8, sticky="ew")
        wrap_to_width(self.lbl_video_name)
        
        self.btn_close_video = ctk.CTkButton(
            self.top_bar, text="關閉", width=45, height=26,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=11), command=self.close_video
        )
        self.btn_close_video.grid(row=0, column=2, sticky="e")
        
        # 2. 影片畫布 Canvas
        self.canvas_frame = ctk.CTkFrame(self, fg_color="black", corner_radius=6)
        self.canvas_frame.pack(fill="both", expand=True, padx=6, pady=4)
        
        self.canvas = tk.Canvas(self.canvas_frame, bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._on_canvas_resize())
        self.canvas.bind("<Button-1>", lambda e: self.toggle_play())
        
        # 3. 底部播放控制列
        self.controls_frame = ctk.CTkFrame(self, fg_color="transparent")
        # Reserve playback actions before the expanding canvas, including
        # when high-DPI displays constrain the native window height.
        self.controls_frame.pack(side="bottom", fill="x", padx=6, pady=(4, 6), before=self.canvas_frame)
        
        # 時間軸 Slider 與時間標籤
        slider_row = ctk.CTkFrame(self.controls_frame, fg_color="transparent")
        slider_row.pack(fill="x", pady=(0, 4))
        
        self.slider = ctk.CTkSlider(
            slider_row, from_=0.0, to=100.0, height=14,
            command=self._on_slider_move
        )
        self.slider.set(0.0)
        self.slider.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.slider.bind("<Button-1>", self._on_slider_press)
        self.slider.bind("<ButtonRelease-1>", self._on_slider_release)
        
        self.lbl_time = ctk.CTkLabel(
            slider_row, text="00:00:00 / 00:00:00",
            font=ui_font(family="Consolas", size=11), width=125, anchor="e"
        )
        self.lbl_time.pack(side="right")
        
        # 按鈕列
        btn_row = FlowToolbar(self.controls_frame)
        self.playback_toolbar = btn_row
        btn_row.pack(fill="x")
        
        self.btn_prev5 = ctk.CTkButton(
            btn_row, text="◀◀ -5s", width=55, height=26,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=11), command=lambda: self.seek_relative(-5.0)
        )
        btn_row.add(self.btn_prev5)
        
        self.btn_play = ctk.CTkButton(
            btn_row, text="播放 ▶", width=68, height=26,
            fg_color="#1f538d", hover_color="#14375e",
            text_color="white", font=ui_font(size=11, weight="bold"),
            command=self.toggle_play
        )
        btn_row.add(self.btn_play)
        
        self.btn_next5 = ctk.CTkButton(
            btn_row, text="+5s ▶▶", width=55, height=26,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=11), command=lambda: self.seek_relative(5.0)
        )
        btn_row.add(self.btn_next5)
        
        # 多倍速切換按鈕 (1.0x, 1.25x, 1.5x, 2.0x, 0.75x)
        self.btn_speed = ctk.CTkButton(
            btn_row, text="1.0x", width=42, height=26,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=11, weight="bold"), command=self._cycle_speed
        )
        btn_row.add(self.btn_speed)
        
        # 字幕疊加預覽開關按鈕 (CC)
        self.btn_cc = ctk.CTkButton(
            btn_row, text="CC", width=36, height=26,
            fg_color="#1f538d", hover_color="#14375e",
            text_color="white", border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=11, weight="bold"), command=self.toggle_subtitle_overlay
        )
        btn_row.add(self.btn_cc)
        
        # 音量控制區 (靜音切換 + 音量滑桿 + 百分比)
        volume_group = ctk.CTkFrame(btn_row, fg_color="transparent")
        self.btn_mute = ctk.CTkButton(
            volume_group, text="🔊", width=30, height=26,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=12), command=self._toggle_mute
        )
        self.btn_mute.pack(side="left", padx=(2, 3))
        
        self.slider_volume = ctk.CTkSlider(
            volume_group, from_=0.0, to=1.0, width=58, height=14,
            command=self._on_volume_slider
        )
        self.slider_volume.set(1.0)
        self.slider_volume.pack(side="left", padx=2)
        
        self.lbl_volume = ctk.CTkLabel(
            volume_group, text="100%", font=ui_font(family="Consolas", size=10),
            width=32, anchor="w", text_color=MUTED
        )
        self.lbl_volume.pack(side="left", padx=(2, 0))
        btn_row.add(volume_group)
        
        self.lbl_hotkey_tip = ctk.CTkLabel(
            self.controls_frame, text="點擊畫面或按空白鍵播放",
            font=ui_font(size=10), text_color=MUTED
        )
        self.lbl_hotkey_tip.pack(anchor="w", pady=(6, 0))
        for button in (self.btn_select_video, self.btn_close_video, self.btn_prev5,
                       self.btn_next5, self.btn_speed, self.btn_mute):
            button.configure(**secondary_button_style(), height=28)
        self.btn_play.configure(fg_color=ACCENT, hover_color=HOVER, height=28)
        
        self.after(100, self._render_canvas)

    @staticmethod
    def _format_time(sec):
        if sec is None or sec < 0: sec = 0
        total_s = int(sec)
        m, s = divmod(total_s, 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    def _toggle_mute(self):
        """切換靜音與原音量"""
        if self.is_muted:
            # 解除靜音
            self.is_muted = False
            self.volume = self._pre_mute_volume if self._pre_mute_volume > 0.05 else 0.5
            if hasattr(self, 'slider_volume'):
                self.slider_volume.set(self.volume)
        else:
            # 進入靜音
            self._pre_mute_volume = self.volume if self.volume > 0.05 else 1.0
            self.is_muted = True
            self.volume = 0.0
            if hasattr(self, 'slider_volume'):
                self.slider_volume.set(0.0)
        self._update_volume_ui()

    def _on_volume_slider(self, val):
        """音量滑桿拖曳回呼"""
        try:
            self.volume = max(0.0, min(1.0, float(val)))
        except (ValueError, TypeError):
            self.volume = 1.0
            
        if self.volume <= 0.01:
            self.is_muted = True
        else:
            self.is_muted = False
            self._pre_mute_volume = self.volume
            
        self._update_volume_ui()

    def _update_volume_ui(self):
        """更新音量圖示與百分比文字"""
        if self.is_muted or self.volume <= 0.01:
            icon = "🔇"
            text_str = "靜音"
        elif self.volume <= 0.5:
            icon = "🔉"
            text_str = f"{int(self.volume * 100)}%"
        else:
            icon = "🔊"
            text_str = f"{int(self.volume * 100)}%"
            
        if hasattr(self, 'btn_mute'):
            self.btn_mute.configure(text=icon)
        if hasattr(self, 'lbl_volume'):
            self.lbl_volume.configure(text=text_str)

    def _cycle_speed(self):
        """循環切換播放倍速：1.0x -> 1.25x -> 1.5x -> 2.0x -> 0.75x -> 1.0x"""
        speeds = [1.0, 1.25, 1.5, 2.0, 0.75]
        try:
            curr_idx = speeds.index(self.playback_speed)
            next_idx = (curr_idx + 1) % len(speeds)
        except ValueError:
            next_idx = 0
        self.set_speed(speeds[next_idx])

    def set_speed(self, speed):
        """設定播放倍速並同步音訊輸出取樣率"""
        speed = float(speed)
        if self.is_playing:
            # 結算當前播放點，重設時鐘基準點避免時間突變
            self._play_start_media = self.current_sec
            self._play_start_wall = time.time()
        self.playback_speed = speed
        if hasattr(self, 'btn_speed'):
            self.btn_speed.configure(text=f"{self.playback_speed}x")
        if self.has_audio:
            self._recreate_audio_stream_for_speed()

    def _recreate_audio_stream_for_speed(self):
        """依倍速重建 sounddevice 串流輸出，實現音訊變速與視訊同步"""
        ensure_sd()
        if not self.has_audio or not SD_AVAILABLE or not self.audio_container:
            return
        target_sr = int(44100 * self.playback_speed)
        was_playing = self.is_playing
        try:
            if self.sd_stream:
                try:
                    self.sd_stream.stop()
                    self.sd_stream.close()
                except Exception:
                    pass
            self.sd_stream = sd.OutputStream(
                samplerate=target_sr, channels=2, dtype='float32',
                callback=self._audio_callback, blocksize=1024
            )
            if was_playing:
                self.sd_stream.start()
        except Exception as e:
            print(f"Recreate audio stream for speed error: {e}")
            try:
                self.sd_stream = sd.OutputStream(
                    samplerate=44100, channels=2, dtype='float32',
                    callback=self._audio_callback, blocksize=1024
                )
                if was_playing:
                    self.sd_stream.start()
            except Exception:
                pass

    def toggle_subtitle_overlay(self):
        """一鍵切換影片畫面字幕疊加預覽 (CC)"""
        self.show_subtitle_overlay = not self.show_subtitle_overlay
        if hasattr(self, 'btn_cc'):
            if self.show_subtitle_overlay:
                self.btn_cc.configure(
                    fg_color="#1f538d", hover_color="#14375e", text_color="white"
                )
            else:
                self.btn_cc.configure(
                    fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
                    text_color=("#0f172a", "#f8fafc")
                )
        self._render_canvas()

    def set_overlay_text(self, text):
        """更新當前疊加在影片畫面上的字幕文字並重新渲染"""
        new_t = (text or "").strip()
        if new_t != self.current_subtitle_text:
            self.current_subtitle_text = new_t
            self._render_canvas()

    def browse_video(self):
        filetypes = [
            ("影片檔案", "*.mp4 *.mkv *.mov *.avi *.webm *.flv *.m4v *.ts *.mp3 *.wav"),
            ("所有檔案", "*.*")
        ]
        path = filedialog.askopenfilename(title="選擇要對照的影音檔案", filetypes=filetypes)
        if path:
            self.load_video(path)

    def _audio_callback(self, outdata, frames, time_info, status):
        """sounddevice 串流輸出回呼，持續從音訊緩衝隊列填充音效取樣"""
        filled = 0
        while filled < frames:
            try:
                chunk = self._audio_queue.get_nowait()
                chunk_len = len(chunk)
                needed = frames - filled
                if chunk_len <= needed:
                    outdata[filled:filled+chunk_len] = chunk
                    filled += chunk_len
                else:
                    outdata[filled:frames] = chunk[:needed]
                    with self._audio_lock:
                        self._audio_queue.queue.appendleft(chunk[needed:])
                    filled = frames
            except (queue.Empty, IndexError):
                outdata[filled:] = 0
                break

        # 即時音量與完全靜音增益運算
        vol = getattr(self, "volume", 1.0)
        is_muted = getattr(self, "is_muted", False)
        if is_muted or vol <= 0.001:
            outdata.fill(0)
        elif vol < 0.999 or vol > 1.001:
            outdata[:filled] *= vol

    def _audio_worker(self):
        """背景音訊解碼執行緒：在播放狀態下維持隊列約 0.5 秒音訊取樣"""
        while not self._stop_audio.is_set():
            if not self.is_playing or not self.has_audio or not self.audio_container:
                time.sleep(0.02)
                continue
            if self._audio_queue.qsize() >= 25:
                time.sleep(0.02)
                continue
            try:
                with self._audio_lock:
                    if self._audio_gen is None:
                        self._audio_gen = self.audio_container.decode(self.audio_stream)
                    frame = next(self._audio_gen)
                resampled = self.audio_resampler.resample(frame)
                for r in resampled:
                    arr = r.to_ndarray()
                    if arr.ndim == 2:
                        arr = arr.T
                    elif arr.ndim == 1:
                        arr = np.column_stack((arr, arr))
                    self._audio_queue.put(arr, timeout=0.1)
            except (StopIteration, Exception):
                time.sleep(0.02)

    def load_video(self, path):
        if not path or not os.path.exists(path):
            return False
        ensure_av()
        ensure_sd()
        if not AV_AVAILABLE or not PIL_AVAILABLE:
            missing_pkgs = []
            if not AV_AVAILABLE: missing_pkgs.append("PyAV (av)")
            if not PIL_AVAILABLE: missing_pkgs.append("Pillow")
            msg = f"系統未偵測到 {' 與 '.join(missing_pkgs)}，無法啟用影音播放。\n\n"
            msg += "【可能原因與解決方式】\n"
            msg += "1. 若以 Python 原始碼執行：請確認當前執行的 Python 環境已安裝套件：\n"
            msg += "   pip install av pillow sounddevice\n"
            msg += "2. 若為打包版 EXE：請確認 VideoToSubtitle.spec 已納入套件收集設定並重新打包。"
            messagebox.showwarning("缺少套件", msg)
            return False
            
        self.close_video()
        try:
            # 1. 開啟視訊 Container
            self.container = av.open(path)
            if not self.container.streams.video:
                messagebox.showinfo("提示", "所選檔案不包含視訊軌，僅支援時間軸同步。")
                return False
                
            self.video_stream = self.container.streams.video[0]
            self.fps = float(self.video_stream.average_rate) if self.video_stream.average_rate else 25.0
            
            if self.video_stream.duration:
                self.duration_sec = float(self.video_stream.duration * self.video_stream.time_base)
            elif self.container.duration:
                self.duration_sec = float(self.container.duration / 1000000.0)
            else:
                self.duration_sec = 0.0
                
            # 2. 開啟獨立音訊 Container 與 sounddevice 串流 (若存在音軌且支援 SD)
            self.has_audio = False
            if SD_AVAILABLE and len(self.container.streams.audio) > 0:
                try:
                    self.audio_container = av.open(path)
                    self.audio_stream = self.audio_container.streams.audio[0]
                    # 使用 planar float32 (fltp)，確保解碼 ndarray 形狀為 (channels, samples)
                    self.audio_resampler = av.AudioResampler(format='fltp', layout='stereo', rate=44100)
                    target_sr = int(44100 * getattr(self, 'playback_speed', 1.0))
                    self.sd_stream = sd.OutputStream(
                        samplerate=target_sr, channels=2, dtype='float32',
                        callback=self._audio_callback, blocksize=1024
                    )
                    self.has_audio = True
                except Exception as e:
                    print(f"Audio init warning: {e}")
                    self.has_audio = False
                    if self.audio_container:
                        try: self.audio_container.close()
                        except: pass
                    self.audio_container = None
                
            self.video_path = path
            self.has_video = True
            
            # 更新介面
            fname = os.path.basename(path)
            if len(fname) > 22:
                short_name = fname[:10] + "..." + fname[-9:]
            else:
                short_name = fname
            self.lbl_video_name.configure(text=short_name, text_color=("gray10", "gray90"))
            
            self.slider.configure(from_=0.0, to=max(0.1, self.duration_sec))
            self.slider.set(0.0)
            self.current_sec = 0.0
            self._update_time_label()
            
            # 讀取首幀畫面
            self.seek(0.0)
            return True
        except Exception as e:
            print(f"Error opening video {path}: {e}")
            self.close_video()
            return False

    def close_video(self):
        self.pause()
        # 關閉音訊串流與容器
        if self.sd_stream:
            try:
                self.sd_stream.close()
            except Exception:
                pass
            self.sd_stream = None
        if self.audio_container:
            try:
                self.audio_container.close()
            except Exception:
                pass
            self.audio_container = None
            self.audio_stream = None
            self.audio_resampler = None
        self.has_audio = False
        
        # 關閉視訊容器
        if self.container:
            try:
                self.container.close()
            except Exception:
                pass
        self.container = None
        self.video_stream = None
        self._frame_gen = None
        self.has_video = False
        self.video_path = None
        self.duration_sec = 0.0
        self.current_sec = 0.0
        self._latest_image = None
        self._photo_image = None
        
        self.lbl_video_name.configure(text="未載入影片", text_color=MUTED)
        self.slider.configure(from_=0.0, to=100.0)
        self.slider.set(0.0)
        self.lbl_time.configure(text="00:00:00 / 00:00:00")
        self._render_canvas()

    def _on_canvas_resize(self):
        self._render_canvas()

    def _render_canvas(self):
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
            
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        if cw <= 10 or ch <= 10:
            cw, ch = 440, 260
            
        self.canvas.delete("all")
        
        if self.has_video and self._latest_image is not None:
            try:
                img_w, img_h = self._latest_image.size
                scale = min(cw / img_w, ch / img_h)
                new_w = max(1, int(img_w * scale))
                new_h = max(1, int(img_h * scale))
                
                resized = self._latest_image.resize((new_w, new_h), Image.Resampling.BILINEAR)
                self._photo_image = ImageTk.PhotoImage(resized, master=self.canvas)
                self.canvas.create_image(cw // 2, ch // 2, image=self._photo_image, anchor="center")
                
                # 即時字幕疊加繪製 (Subtitle Overlay / Burn-in CC)
                if getattr(self, "show_subtitle_overlay", True) and getattr(self, "current_subtitle_text", ""):
                    self._draw_subtitle_overlay(cw, ch, new_h)
                return
            except Exception as e:
                print(f"Render canvas error: {e}")
                
        # 無影片或尚未渲染時顯示提示
        tip_text = "未載入影音檔案\n\n點選上方「選擇影片」載入對應檔案\n點選左側字幕畫面將即時同步跳轉\n播放或快轉時字幕列表將自動定位" if not self.has_video else "載入中..."
        self.canvas.create_text(
            cw // 2, ch // 2, text=tip_text, 
            fill="#718096", font=(FONT_FAMILY, 11), justify="center", width=max(40, cw - 32)
        )
        
        # 若無影片但有選中字幕，仍於下方置中疊加顯示字幕預覽
        if getattr(self, "show_subtitle_overlay", True) and getattr(self, "current_subtitle_text", ""):
            self._draw_subtitle_overlay(cw, ch, None)

    def _draw_subtitle_overlay(self, cw, ch, video_h=None):
        """在畫布中央底部渲染高對比字幕（深黑半透明底塊 + 清晰白字）"""
        if not self.current_subtitle_text:
            return
            
        # 動態計算合適的字體大小 (12pt ~ 20pt)
        font_size = max(12, min(18, int(ch * 0.055)))
        font_spec = (FONT_FAMILY, font_size, "bold")
        pad_x = max(10, int(font_size * 0.8))
        pad_y = max(4, int(font_size * 0.3))
        text_width = max(20, cw - 2 * pad_x - 12)
        
        cx = cw // 2
        # 若有影片畫面高度，將字幕貼近影片畫面底緣；否則放置於畫布 88% 高度處
        if video_h and video_h > 40:
            cy = (ch // 2) + (video_h // 2) - int(font_size * 2.2)
        else:
            cy = int(ch * 0.88)
            
        # 建立臨時文字以測量邊界 Bounding Box
        temp_id = self.canvas.create_text(
            cx, cy, text=self.current_subtitle_text,
            font=font_spec, justify="center", width=text_width
        )
        bbox = self.canvas.bbox(temp_id)
        self.canvas.delete(temp_id)
        
        if bbox:
            x1, y1, x2, y2 = bbox
            # Wrapped lines grow upward near the bottom, not off the canvas.
            shift = min(0, ch - 4 - pad_y - y2)
            cy += shift
            y1 += shift
            y2 += shift
            # 1. 繪製深黑底塊以確保在任何畫面背景下皆清晰易讀
            self.canvas.create_rectangle(
                x1 - pad_x, y1 - pad_y, x2 + pad_x, y2 + pad_y,
                fill="#000000", outline="#2b2b2b", width=1
            )
            # 2. 繪製亮白粗體文字
            self.canvas.create_text(
                cx, cy, text=self.current_subtitle_text,
                fill="#ffffff", font=font_spec, justify="center", width=text_width
            )

    def _update_time_label(self):
        cur_str = self._format_time(self.current_sec)
        dur_str = self._format_time(self.duration_sec)
        self.lbl_time.configure(text=f"{cur_str} / {dur_str}")

    def _on_slider_press(self, event):
        self._is_user_dragging = True

    def _on_slider_release(self, event):
        self._is_user_dragging = False
        target = self.slider.get()
        self.seek(target)

    def _on_slider_move(self, val):
        self.current_sec = float(val)
        self._update_time_label()
        if self._is_user_dragging:
            # 使用 debounce 避免高頻拖曳造成解碼阻塞
            if self._debounce_timer:
                self.after_cancel(self._debounce_timer)
            self._debounce_timer = self.after(80, lambda: self.seek(self.current_sec, notify_callback=True))

    def seek_relative(self, delta_sec):
        if not self.has_video: return
        self.seek(self.current_sec + delta_sec)

    def seek(self, target_sec, notify_callback=True):
        if not self.has_video or not self.container or not self.video_stream:
            return
            
        target_sec = max(0.0, min(self.duration_sec, float(target_sec)))
        self.current_sec = target_sec
        
        # 1. 視訊 Seek 與首幀解碼
        try:
            pts = int(target_sec / self.video_stream.time_base)
            self.container.seek(pts, stream=self.video_stream, backward=True)
            self._frame_gen = self.container.decode(self.video_stream)
            
            # 依序讀取到達 target_sec 的首個幀
            found_frame = None
            for frame in self._frame_gen:
                f_sec = float(frame.pts * self.video_stream.time_base)
                found_frame = frame
                if f_sec >= target_sec:
                    break
                    
            if found_frame is not None:
                self._latest_image = found_frame.to_image()
                self._render_canvas()
        except Exception as e:
            print(f"Seek video error: {e}")
            
        # 2. 音訊 Seek 與緩衝隊列重設
        if self.has_audio and self.audio_container and self.audio_stream:
            try:
                with self._audio_lock:
                    while not self._audio_queue.empty():
                        try: self._audio_queue.get_nowait()
                        except: pass
                    a_pts = int(target_sec / self.audio_stream.time_base)
                    self.audio_container.seek(a_pts, stream=self.audio_stream, backward=True)
                    self._audio_gen = self.audio_container.decode(self.audio_stream)
                    # 丟棄早於 target_sec 的音訊
                    for f in self._audio_gen:
                        f_sec = float(f.pts * self.audio_stream.time_base)
                        if f_sec >= target_sec - 0.05:
                            if self.is_playing:
                                resampled = self.audio_resampler.resample(f)
                                for r in resampled:
                                    arr = r.to_ndarray()
                                    if arr.ndim == 2: arr = arr.T
                                    elif arr.ndim == 1: arr = np.column_stack((arr, arr))
                                    self._audio_queue.put(arr)
                            break
            except Exception as e:
                print(f"Seek audio error: {e}")
            
        if not self._is_user_dragging:
            self.slider.set(self.current_sec)
        self._update_time_label()
        
        if self.is_playing:
            self._play_start_wall = time.time()
            self._play_start_media = self.current_sec
            
        if notify_callback and self.on_time_update:
            try:
                self.on_time_update(self.current_sec)
            except Exception:
                pass

    def play(self):
        if not self.has_video or not self.container:
            return
        if self.current_sec >= self.duration_sec - 0.1:
            self.seek(0.0)
            
        self.is_playing = True
        self.btn_play.configure(text="暫停 ⏸")
        self._play_start_wall = time.time()
        self._play_start_media = self.current_sec
        
        # 啟動音訊串流與解碼線程
        if self.has_audio and self.sd_stream:
            try:
                self._stop_audio.clear()
                with self._audio_lock:
                    while not self._audio_queue.empty():
                        try: self._audio_queue.get_nowait()
                        except: pass
                    a_pts = int(self.current_sec / self.audio_stream.time_base)
                    self.audio_container.seek(a_pts, stream=self.audio_stream, backward=True)
                    self._audio_gen = self.audio_container.decode(self.audio_stream)
                    for f in self._audio_gen:
                        f_sec = float(f.pts * self.audio_stream.time_base)
                        if f_sec >= self.current_sec - 0.05:
                            resampled = self.audio_resampler.resample(f)
                            for r in resampled:
                                arr = r.to_ndarray()
                                if arr.ndim == 2: arr = arr.T
                                elif arr.ndim == 1: arr = np.column_stack((arr, arr))
                                self._audio_queue.put(arr)
                            break
                if self._audio_thread is None or not self._audio_thread.is_alive():
                    self._audio_thread = threading.Thread(target=self._audio_worker, daemon=True)
                    self._audio_thread.start()
                self.sd_stream.start()
            except Exception as e:
                print(f"Error starting audio stream: {e}")
                
        self._render_loop()

    def pause(self):
        self.is_playing = False
        if hasattr(self, 'btn_play') and self.btn_play.winfo_exists():
            self.btn_play.configure(text="播放 ▶")
            
        # 停止音訊串流
        if self.has_audio and self.sd_stream:
            try:
                self.sd_stream.stop()
            except Exception:
                pass
        self._stop_audio.set()
        
        if self._play_timer:
            try:
                self.after_cancel(self._play_timer)
            except Exception:
                pass
            self._play_timer = None

    def toggle_play(self):
        if self.is_playing:
            self.pause()
        else:
            self.play()

    def _render_loop(self):
        if not self.is_playing or not self.has_video:
            return
            
        speed = getattr(self, "playback_speed", 1.0)
        elapsed = (time.time() - self._play_start_wall) * speed
        target_media = self._play_start_media + elapsed
        
        if target_media >= self.duration_sec:
            self.seek(self.duration_sec)
            self.pause()
            return
            
        frame = None
        if self._frame_gen is not None:
            try:
                while True:
                    f = next(self._frame_gen)
                    f_sec = float(f.pts * self.video_stream.time_base)
                    frame = f
                    if f_sec >= target_media:
                        break
            except StopIteration:
                self.seek(self.duration_sec)
                self.pause()
                return
            except Exception:
                pass
                
        if frame is not None:
            self._latest_image = frame.to_image()
            self._render_canvas()
            
        self.current_sec = target_media
        if not self._is_user_dragging:
            self.slider.set(self.current_sec)
        self._update_time_label()
        
        if self.on_time_update:
            try:
                self.on_time_update(self.current_sec)
            except Exception:
                pass
                
        # 依倍速動態調整視訊幀刷新間隔 (例如 1.5x 時約 23ms，確保流暢不卡頓)
        delay_ms = max(15, int(35 / speed)) if speed > 0 else 35
        self._play_timer = self.after(delay_ms, self._render_loop)

class SubtitleEditorWindow(DialogWindow):
    """
    全新專業高效字幕校對編輯器：
    1. 結構化表格模式：使用原生高效 ttk.Treeview，支援數千筆字幕秒開（<0.02秒）、順暢滾動零卡頓。
    2. 下方即時編輯面板：支援多行字幕輸入（絕不截斷或吃掉換行）、時間戳直接編輯與 ±0.5s 快速微調。
    3. 快捷鍵支援：Alt+Up / Alt+Down 快速跳轉上下條字幕，快速流暢校對。
    4. 即時關鍵字搜尋：輸入關鍵字立即過濾目標條目並跳轉定位。
    5. 雙模式自由切換：支援「結構化表格模式」與「純文字原始碼模式」切換。
    """
    def __init__(self, parent, file_path, video_path=None, review_evidence=None):
        super().__init__(parent)
        self.withdraw()  # 立即鎖定隱藏，避免 200x200 閃爍與 5ms 強制彈出！
        if platform.system() == "Windows":
            try:
                self.attributes("-alpha", 0.0)
            except Exception:
                pass
        self.title(f"快速校對編輯 - {os.path.basename(file_path)}")
        self.minsize(750, 480)
        self.resizable(True, True)
            
        # 套用 APP 圖標 (在隱藏狀態下直接套用，消除 200ms 延遲標題列抖動)
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
        if os.path.exists(icon_path):
            try:
                self.iconbitmap(icon_path)
            except Exception as e:
                print(f"Failed to set editor window icon: {e}")
        
        self.file_path = file_path
        self.review_evidence = list(review_evidence or ())
        self.review_flags = {}
        self.video_path = video_path
        self.is_txt = file_path.lower().endswith(".txt")
        self.is_vtt = file_path.lower().endswith(".vtt")
        
        # 尋找同目錄同名影片
        if not self.video_path and not self.is_txt:
            from subtitle_languages import matching_media
            matched = matching_media(file_path)
            if matched:
                self.video_path = str(matched)
                    
        self.items = []
        self.filtered_indices = []
        self.current_selected_idx = None
        self.is_raw_mode = False
        self._is_seeking_from_sub = False
        self._is_syncing_from_video = False
        self._video_visible = True
        
        # Never start an empty editor after a failed read. If the structure
        # cannot be represented in the table, keep the full source editable.
        try:
            original = self._load_file_text(file_path)
        except (OSError, ValueError) as error:
            self.destroy()
            messagebox.showerror("無法開啟字幕", str(error), parent=parent)
            return
        if self.is_txt:
            self.raw_content = original
        else:
            try:
                self.items = self._parse_subtitle_text(original)
            except ValueError:
                self.is_raw_mode = True
            self.filtered_indices = list(range(len(self.items)))

        self._build_ui()
        if self.is_raw_mode:
            self._show_raw_editor(original)
            self.lbl_stats.configure(text="無法完整解析，請在原始碼中檢查時間格式")
        self._saved_content = self._current_content()
        self._save_state_timer = None
        self._refresh_save_state()
        self.protocol('WM_DELETE_WINDOW', self.request_close)
        for sequence in ('<Control-s>', '<Control-S>'):
            self.bind(sequence, self._on_save_key)
        if platform.system() == 'Darwin':
            self.bind('<Command-s>', self._on_save_key)
        
        if not self.is_txt:
            self._apply_treeview_theme()
            self._populate_treeview()
            if self.items:
                self.after(100, lambda: self._select_tree_row(0))
            if self.video_path:
                self.after(250, lambda: self.video_player.load_video(self.video_path))
                
        # 綁定快捷鍵與視窗狀態監聽
        self.bind("<Alt-Up>", lambda e: self._navigate_item(-1))
        self.bind("<Alt-Down>", lambda e: self._navigate_item(1))
        self.bind("<Control-k>", lambda e: self._split_current_subtitle())
        self.bind("<Control-K>", lambda e: self._split_current_subtitle())
        self.bind("<Control-j>", lambda e: self._merge_with_next_subtitle())
        self.bind("<Control-J>", lambda e: self._merge_with_next_subtitle())
        self.bind("<space>", self._on_space_key)
        self.bind("<F11>", lambda e: self._toggle_maximize())
        self.bind("<Configure>", self._on_window_configure)
        
        # 後台佈局完全就緒後一次性置中並平滑呈現 (杜絕閃爍)
        center_and_smooth_show(self, parent, 1240, 740, is_modal=True)

    # --- 輔助時間解析與格式化 ---
    @staticmethod
    def _parse_time_ms(time_str):
        if not time_str: return 0
        s = time_str.strip().replace(',', '.')
        parts = s.split(':')
        try:
            if len(parts) == 3:
                h, m, sec = parts
                return int(float(h)*3600000 + float(m)*60000 + float(sec)*1000)
            elif len(parts) == 2:
                m, sec = parts
                return int(float(m)*60000 + float(sec)*1000)
        except Exception:
            pass
        return 0

    @staticmethod
    def _format_time_ms(ms, is_vtt=False):
        if ms < 0: ms = 0
        total_sec = ms // 1000
        rem_ms = ms % 1000
        h = total_sec // 3600
        m = (total_sec % 3600) // 60
        s = total_sec % 60
        delim = '.' if is_vtt else ','
        return f"{h:02d}:{m:02d}:{s:02d}{delim}{rem_ms:03d}"

    def _load_file_text(self, path):
        from web_export import read_bounded
        raw = read_bounded(path, 32 * 1024 * 1024)
        if b'\x00' in raw:
            raise ValueError('請選擇 UTF-8 或 Big5 編碼的字幕或文字檔。')
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('cp950')
        return text.replace('\r\n', '\n').replace('\r', '\n')

    def _parse_subtitle_text(self, raw_text):
        """Keep non-cue WebVTT blocks, identifiers and cue settings on edits."""
        import re
        blocks = re.split(r'\n(?:[ \t]*\n)+', raw_text.strip('\ufeff\r\n'))
        vtt = getattr(self, 'is_vtt', False)
        header = 'WEBVTT'
        if vtt and re.match(r'^WEBVTT(?:[ \t\n]|$)', blocks[0]):
            header = blocks.pop(0)
            if '-->' in header:
                raise ValueError('請在 WEBVTT 標頭後加上空行。')
        time = r'((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})'
        timing = re.compile(time + r'[ \t]*-->[ \t]*' + time + r'([ \t]+.*)?')
        items, pending = [], []
        for block in blocks:
            if not block.strip():
                continue
            lines = block.split('\n')
            if vtt and re.match(r'^(?:NOTE(?:[ \t]|$)|STYLE$|REGION$)', lines[0].strip()):
                pending.append(block)
                continue
            offset = 0 if '-->' in lines[0] else 1
            match = timing.fullmatch(lines[offset].strip()) if len(lines) > offset else None
            if (not match or (offset and not vtt and not lines[0].strip().isdigit())
                    or any(timing.fullmatch(line.strip()) for line in lines[offset + 1:])):
                raise ValueError(f'第 {len(items)+1} 段的時間格式或段落分隔有誤，請檢查原始碼。')
            identifier = lines[0] if offset else ''
            items.append({
                'index': identifier.strip() if identifier.strip().isdigit() else str(len(items)+1),
                'start': match[1], 'end': match[2],
                'text': '\n'.join(lines[offset + 1:]).strip(),
                'identifier': identifier, 'settings': match[3] or '', 'before': pending,
            })
            pending = []
        self._vtt_header, self._subtitle_tail = header, pending
        return items

    def _build_ui(self):
        # 頂部標題與工具列
        self.top_frame = ctk.CTkFrame(self, fg_color=CARD, border_width=1, border_color=BORDER)
        self.top_frame.pack(fill="x", padx=15, pady=(15, 10))
        
        # 標題與資訊
        header_sub = ctk.CTkFrame(self.top_frame, fg_color="transparent")
        header_sub.pack(fill="x", padx=12, pady=(10, 5))
        header_sub.grid_columnconfigure(0, weight=1)
        
        self.lbl_title = ctk.CTkLabel(
            header_sub, 
            text=f"字幕校對 · {os.path.basename(self.file_path)}",
            font=ui_font(size=15, weight="bold"), anchor="w"
        )
        self.lbl_title.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        wrap_to_width(self.lbl_title)
        header_actions = FlowToolbar(self.top_frame)
        self.header_actions = header_actions
        header_actions.pack(fill="x", padx=12, pady=(0, 6))
        
        total_count = len(self.items) if not self.is_txt else 1
        self.lbl_stats = ctk.CTkLabel(
            header_sub, 
            text=f"(共 {total_count} 筆字幕)" if not self.is_txt else "", 
            font=ui_font(size=12), text_color=MUTED
        )
        self.lbl_stats.grid(row=0, column=1, sticky="e")
        
        # 右側控制按鈕 (視窗最大化/還原、模式與預覽切換)
        self.btn_maximize = ctk.CTkButton(
            header_actions, text="最大化", width=85, height=28,
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            font=ui_font(size=12), command=self._toggle_maximize
        )
        header_actions.add(self.btn_maximize)
        self.btn_maximize.configure(**secondary_button_style())
        
        if not self.is_txt:
            self.btn_toggle_mode = ctk.CTkButton(
                header_actions, text="全文原始碼", width=110, height=28,
                fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
                text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
                font=ui_font(size=12, weight="bold"), command=self._toggle_raw_mode
            )
            header_actions.add(self.btn_toggle_mode)
            self.btn_toggle_mode.configure(**secondary_button_style())
            
            self.btn_toggle_video = ctk.CTkButton(
                header_actions, text="收合影片預覽", width=110, height=28,
                fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
                text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
                font=ui_font(size=12), command=self._toggle_video_preview
            )
            header_actions.add(self.btn_toggle_video)
            self.btn_toggle_video.configure(**secondary_button_style())
            
        # 搜尋過濾工具列 (僅在表格模式下顯示)
        if not self.is_txt:
            self.search_bar_frame = FlowToolbar(self.top_frame)
            self.search_bar_frame.pack(fill="x", padx=12, pady=(0, 8))
            
            self.search_bar_frame.add(ctk.CTkLabel(self.search_bar_frame, text="搜尋字幕", font=ui_font(size=12, weight="bold")))
            self.search_var = tk.StringVar()
            self.search_var.trace_add("write", lambda *args: self._on_search_change())
            
            self.search_entry = ctk.CTkEntry(
                self.search_bar_frame, textvariable=self.search_var, 
                placeholder_text="搜尋文字或時間…", width=190, height=28
            )
            self.search_bar_frame.add(self.search_entry)
            attach_placeholder(self.search_entry, self.search_var, '搜尋文字或時間…')
            
            self.btn_clear_search = ctk.CTkButton(
                self.search_bar_frame, text="清除", width=55, height=28,
                fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
                text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
                font=ui_font(size=11), command=lambda: self.search_var.set("")
            )
            self.search_bar_frame.add(self.btn_clear_search)
            self.btn_clear_search.configure(**secondary_button_style())
            
            self.lbl_search_result = ctk.CTkLabel(self.search_bar_frame, text="", font=ui_font(size=11), text_color=MUTED)
            self.search_bar_frame.add(self.lbl_search_result)

            self.review_summary = ctk.CTkLabel(self.search_bar_frame, text="", font=ui_font(size=12), text_color=MUTED)
            self.search_bar_frame.add(self.review_summary)
            self.review_only_var = tk.BooleanVar(value=False)
            self.review_only = ctk.CTkCheckBox(self.search_bar_frame, text="僅顯示待校對", variable=self.review_only_var,
                                              command=self._on_search_change, font=ui_font(size=12),
                                              checkbox_width=18, checkbox_height=18, height=24)
            self.search_bar_frame.add(self.review_only)

        # 中間主工作區容器
        self.main_container = ctk.CTkFrame(self, fg_color="transparent")
        self.main_container.pack(fill="both", expand=True, padx=15, pady=5)
        
        if self.is_txt:
            # 純文字 TXT 檔案直接顯示 Textbox
            self.txt_editor = ctk.CTkTextbox(self.main_container, font=ui_font(family="Consolas", size=13))
            self.txt_editor.pack(fill="both", expand=True)
            self.txt_editor.insert("0.0", self.raw_content)
        else:
            # 結構化模式主容器 (支援左右自由拖曳調整比例之 PanedWindow 分割佈局)
            self.structured_frame = ctk.CTkFrame(self.main_container, fg_color="transparent")
            self.structured_frame.pack(fill="both", expand=True)
            
            self.paned_window = ttk.PanedWindow(self.structured_frame, orient="horizontal")
            self.paned_window.pack(fill="both", expand=True)
            
            # --- 左側：字幕列表與編輯工作區 ---
            self.sub_frame = ctk.CTkFrame(self.paned_window, fg_color="transparent")
            
            # 1. 左側上半部：高效 Treeview 表格
            self.tree_container = ctk.CTkFrame(self.sub_frame, fg_color=CARD, border_width=1, border_color=BORDER)
            self.tree_container.pack(fill="both", expand=True, pady=(0, 10))
            self.tree_container.grid_rowconfigure(0, weight=1)
            self.tree_container.grid_columnconfigure(0, weight=1)
            
            columns = ("idx", "start", "end", "text")
            self.tree = ttk.Treeview(self.tree_container, columns=columns, show="headings", selectmode="browse")
            
            self.tree.heading("idx", text="#", anchor="center")
            self.tree.heading("start", text="開始時間", anchor="center")
            self.tree.heading("end", text="結束時間", anchor="center")
            self.tree.heading("text", text="字幕內容 · 點選校對", anchor="w")
            
            self.tree.column("idx", width=50, minwidth=40, anchor="center")
            self.tree.column("start", width=110, minwidth=85, anchor="center")
            self.tree.column("end", width=110, minwidth=85, anchor="center")
            self.tree.column("text", width=380, minwidth=180, anchor="w")
            
            vsb = ctk.CTkScrollbar(self.tree_container, orientation="vertical", command=self.tree.yview)
            hsb = ctk.CTkScrollbar(self.tree_container, orientation="horizontal", command=self.tree.xview)
            self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
            
            self.tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=(1, 0))
            vsb.grid(row=0, column=1, sticky="ns", pady=(1, 0))
            hsb.grid(row=1, column=0, sticky="ew", padx=(1, 0), pady=(0, 1))
            
            # 僅監聽單一標準選取事件 <<TreeviewSelect>>，避免重複觸發與畫面頓挫
            self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
            
            # 2. 左側下半部：即時詳細編輯工作面板 (Dock Panel)
            self.editor_dock = ctk.CTkFrame(self.sub_frame, fg_color=CARD, border_width=1, border_color=BORDER)
            # Reserve editing controls first; the table may shrink vertically
            # at high DPI instead of pushing the toolbar outside the pane.
            self.editor_dock.pack(side="bottom", fill="x", before=self.tree_container)
            tk.Misc.bind(self.editor_dock, '<Configure>', lambda event: self._ensure_editor_space(), add='+')
            
            selection_row = ctk.CTkFrame(self.editor_dock, fg_color="transparent")
            selection_row.pack(fill="x", padx=12, pady=(6, 3))
            selection_row.grid_columnconfigure(1, weight=1)
            self.lbl_edit_item_idx = ctk.CTkLabel(
                selection_row, text="[第 1 筆]", font=ui_font(family="Consolas", size=13, weight="bold"), width=80, anchor="w"
            )
            self.lbl_edit_item_idx.grid(row=0, column=0, sticky="nw", padx=(0, 6))
            self.review_detail = ctk.CTkLabel(selection_row, text="提醒僅供參考。", wraplength=240,
                                             font=ui_font(size=12), text_color=MUTED, anchor="w", justify="left")
            self.review_detail.grid(row=0, column=1, sticky="ew")
            wrap_to_width(self.review_detail)

            # Label/field pairs stay together; pairs and small adjustments wrap.
            time_row = FlowToolbar(self.editor_dock)
            time_row.pack(fill="x", padx=12, pady=(0, 5))
            start_group = ctk.CTkFrame(time_row, fg_color="transparent")
            ctk.CTkLabel(start_group, text="開始", font=ui_font(size=12)).pack(side="left", padx=(0, 5))
            self.entry_start = ctk.CTkEntry(start_group, width=110, height=28, font=ui_font(family="Consolas", size=12))
            self.entry_start.pack(side="left")
            self.entry_start.bind("<KeyRelease>", lambda e: self._on_time_edit())
            time_row.add(start_group)
            end_group = ctk.CTkFrame(time_row, fg_color="transparent")
            ctk.CTkLabel(end_group, text="結束", font=ui_font(size=12)).pack(side="left", padx=(0, 5))
            self.entry_end = ctk.CTkEntry(end_group, width=110, height=28, font=ui_font(family="Consolas", size=12))
            self.entry_end.pack(side="left")
            self.entry_end.bind("<KeyRelease>", lambda e: self._on_time_edit())
            time_row.add(end_group)
            for entry in (self.entry_start, self.entry_end):
                for sequence in ('<<Paste>>', '<<Cut>>'):
                    entry.bind(sequence, lambda event: self.after_idle(self._on_time_edit), add='+')
            button_style = dict(height=28, **secondary_button_style(), font=ui_font(size=12))
            for caption, offset in (("-0.5s", -500), ("+0.5s", 500)):
                time_row.add(ctk.CTkButton(time_row, text=caption, width=55, **button_style,
                                           command=lambda delta=offset: self._shift_current_time(delta)))

            tools_row = FlowToolbar(self.editor_dock)
            tools_row.pack(fill="x", padx=12, pady=(0, 6))
            for caption, width, command, hint in (
                ('上一條', 72, lambda: self._navigate_item(-1), '上一條字幕 · Alt+↑'),
                ('下一條', 72, lambda: self._navigate_item(1), '下一條字幕 · Alt+↓'),
                ('拆分', 64, self._split_current_subtitle, '在文字游標處拆分 · Ctrl+K'),
                ('合併下一條', 100, self._merge_with_next_subtitle, '與下一條字幕合併 · Ctrl+J'),
            ):
                button = tools_row.add(ctk.CTkButton(tools_row, text=caption, width=width,
                                                    command=command, **button_style))
                HoverHint(button, hint)

            # 編輯列 2：多行字幕文字編輯框 (支援貼上多行、換行，絕不壓縮破壞)
            text_row = ctk.CTkFrame(self.editor_dock, fg_color="transparent")
            text_row.pack(fill="x", padx=12, pady=(0, 10))
            
            self.txt_item_editor = ctk.CTkTextbox(text_row, height=72, fg_color=SURFACE,
                                                 border_width=1, border_color=BORDER, font=ui_font(size=14))
            self.txt_item_editor.pack(fill="x", expand=True)
            self.txt_item_editor.bind("<KeyRelease>", lambda e: self._on_text_edit())
            self.txt_item_editor.bind('<<Modified>>', self._on_item_modified)
            self.txt_item_editor.bind("<Control-k>", lambda e: self._on_txt_ctrl_k(e))
            self.txt_item_editor.bind("<Control-K>", lambda e: self._on_txt_ctrl_k(e))
            self.txt_item_editor.bind("<Control-j>", lambda e: self._on_txt_ctrl_j(e))
            self.txt_item_editor.bind("<Control-J>", lambda e: self._on_txt_ctrl_j(e))
            
            # --- 右側：影片同步播放與預覽視圖 (寬度可由中間分割條自由拖曳調整) ---
            self.video_pane = ctk.CTkFrame(self.paned_window, fg_color="transparent")
            self.video_player = VideoPlayerWidget(self.video_pane, on_time_update=self._on_video_time_update)
            self.video_player.pack(fill="both", expand=True)
            
            # 將左側字幕與右側影片面板加入水平分割窗
            self.paned_window.add(self.sub_frame, weight=6)
            self.paned_window.add(self.video_pane, weight=4)
            
            # 3. 原始碼模式容器 (預設隱藏)
            self.raw_frame = ctk.CTkFrame(self.main_container, fg_color="transparent")
            self.raw_editor = ctk.CTkTextbox(self.raw_frame, font=ui_font(family="Consolas", size=12))
            self.raw_editor.pack(fill="both", expand=True)

        for widget in ((self.txt_editor,) if self.is_txt else (self.raw_editor,)):
            widget.bind('<<Modified>>', lambda event, text=widget: self._on_document_modified(text))
            widget._textbox.edit_modified(False)

        # 底部控制與提示列
        self.footer_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.footer_frame.pack(side="bottom", fill="x", padx=15, pady=(10, 15), before=self.main_container)
        
        tip_str = "提示：編輯文字或調整時間軸，Alt+↑/↓ 跳轉，Ctrl+K 拆分，Ctrl+J 合併，空白鍵播放預覽。" if not self.is_txt else "提示：直接編輯文字內容，完成後點選儲存。"
        hint = ctk.CTkLabel(self.footer_frame, text=tip_str, font=ui_font(size=12),
                           text_color=MUTED, anchor="w", justify="left")
        hint.pack(fill="x", pady=(0, 6))
        wrap_to_width(hint)
        footer_actions = ctk.CTkFrame(self.footer_frame, fg_color="transparent")
        footer_actions.pack(fill="x")
        self.save_status = ctk.CTkLabel(footer_actions, text="已儲存", anchor="w",
                                       font=ui_font(size=12), text_color=MUTED)
        self.save_status.pack(side="left")
        
        self.btn_save = ctk.CTkButton(
            footer_actions, text="儲存並關閉",
            fg_color=ACCENT, hover_color=HOVER, width=160, height=36,
            font=ui_font(weight="bold"), command=self.save_and_close
        )
        self.btn_save.pack(side="right", padx=(10, 0))
        
        self.btn_cancel = ctk.CTkButton(
            footer_actions, text="取消",
            fg_color=("#e2e8f0", "#2d3748"), hover_color=("#cbd5e1", "#4a5568"),
            text_color=("#0f172a", "#f8fafc"), border_width=1, border_color=("#94a3b8", "#475569"),
            width=90, height=34, font=ui_font(size=12),
            command=self.request_close
        )
        self.btn_cancel.pack(side="right")
        self.btn_cancel.configure(**secondary_button_style(), text="關閉", height=36)
        self.btn_save_only = ctk.CTkButton(footer_actions, text="儲存", width=80, height=36,
                                           command=self.save_subtitle, **secondary_button_style())
        self.btn_save_only.pack(side="right", padx=10)
        HoverHint(self.btn_save_only, '儲存並繼續編輯 · Ctrl+S / macOS ⌘S')

    def _apply_treeview_theme(self):
        """為 ttk.Treeview 注入適配深淺色模式的現代風格"""
        from tkinter import font as tkfont
        style = ttk.Style()
        style.theme_use("clam")
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        # ttk positive sizes are points; CTk controls use scaled pixels. Use
        # the same pixel scaling and measured CJK line height for the table.
        font_size = -max(14, round(14 * scale))
        table_font = tkfont.Font(root=self, font=(FONT_FAMILY, font_size))
        row_height = table_font.metrics('linespace') + max(8, round(8 * scale))
        # ttk columns use physical pixels, unlike CTk's logical dimensions.
        # Reserve the full timecode width at every font/display scale.
        time_width = table_font.measure('00:00:00,000') + round(18 * scale)
        for column in ('start', 'end'):
            self.tree.column(column, width=time_width, minwidth=time_width, stretch=False)
        self.tree.column('idx', width=round(44 * scale), minwidth=round(44 * scale), stretch=False)
        self.tree.column('text', minwidth=round(180 * scale))
        
        is_dark = ctk.get_appearance_mode().lower() == "dark"
        bg_color = CARD[1 if is_dark else 0]
        fg_color = TEXT[1 if is_dark else 0]
        header_bg = SURFACE[1 if is_dark else 0]
        select_bg = ACCENT[1 if is_dark else 0]
        
        style.configure(
            "Treeview",
            background=bg_color,
            foreground=fg_color,
            fieldbackground=bg_color,
            rowheight=row_height,
            font=(FONT_FAMILY, font_size),
            borderwidth=0
        )
        style.configure(
            "Treeview.Heading",
            background=header_bg,
            foreground=fg_color,
            font=(FONT_FAMILY, font_size, "bold"),
            relief="flat",
            borderwidth=1
        )
        style.map(
            "Treeview",
            background=[("selected", select_bg)],
            foreground=[("selected", "#ffffff")]
        )

    def _set_appearance_mode(self, mode_string):
        super()._set_appearance_mode(mode_string)
        if hasattr(self, 'tree'):
            self._apply_treeview_theme()

    def _set_scaling(self, new_widget_scaling, new_window_scaling):
        super()._set_scaling(new_widget_scaling, new_window_scaling)
        if hasattr(self, 'tree'):
            self._apply_treeview_theme()

    def _populate_treeview(self):
        """將字幕高效寫入 Treeview (毫秒級瞬間完成)"""
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self._refresh_review()
        
        query = self.search_var.get().strip().lower() if hasattr(self, 'search_var') else ""
        self.filtered_indices = []
        
        for i, item in enumerate(self.items):
            if self.review_only_var.get() and i not in self.review_flags:
                continue
            full_text = item["text"]
            if query:
                if query not in full_text.lower() and query not in item["start"].lower() and query not in item["end"].lower():
                    continue
            self.filtered_indices.append(i)
            
            # 單行預覽截斷顯示於表格中，保留原始多行於編輯器
            display_text = full_text.replace("\n", " ⏎ ")
            self.tree.insert(
                "", "end", iid=str(i),
                values=(f"! {item['index']}" if i in self.review_flags else item["index"], item["start"], item["end"], display_text)
            )
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])
        if self.current_selected_idx not in self.filtered_indices:
            self._clear_editor_selection()
            
        if hasattr(self, 'lbl_search_result'):
            if query:
                self.lbl_search_result.configure(text=f"找到 {len(self.filtered_indices)} / {len(self.items)} 筆結果")
            else:
                self.lbl_search_result.configure(text="")
        self.search_bar_frame.request_layout()
        self._queue_save_state()

    def _refresh_review(self):
        import re
        def seconds(value):
            if not re.fullmatch(r'\d+:[0-5]\d:[0-5]\d[,.]\d{3}', value):
                return float('nan')
            return self._parse_time_ms(value) / 1000
        cues = [dict(start=seconds(item['start']), end=seconds(item['end']), text=item['text'])
                for item in self.items]
        self.review_flags = review_cues(cues, self.review_evidence)
        self.review_summary.configure(text=f"待校對 {len(self.review_flags)} / {len(self.items)} 段")
        self._show_review_reason()

    def _show_review_reason(self):
        reasons = self.review_flags.get(self.current_selected_idx, [])
        self.review_detail.configure(text=('建議校對：' + '、'.join(reasons) + '（僅供參考）') if reasons else
                                     '未標記待校對 · 仍建議人工確認')

    def _schedule_review_refresh(self):
        # Debounce full-list matching while typing; keep cursor/editor contents.
        previous = getattr(self, '_review_timer', None)
        if previous:
            self.after_cancel(previous)
        self._review_timer = self.after(250, self._finish_review_refresh)

    def _finish_review_refresh(self):
        self._review_timer = None
        self._populate_treeview()

    def _on_search_change(self):
        if not self.is_txt:
            self._populate_treeview()
            if self.filtered_indices:
                self._select_tree_row(self.filtered_indices[0])

    def _select_tree_row(self, item_index):
        """選取並高亮指定條目，自動捲動至可見區域並同步下方編輯器"""
        iid = str(item_index)
        if self.tree.exists(iid):
            curr_sel = self.tree.selection()
            if not curr_sel or curr_sel[0] != iid:
                self.tree.selection_set(iid)
            self.tree.see(iid)
            self._load_item_to_editor(item_index)
        else:
            self._clear_editor_selection()

    def _clear_editor_selection(self):
        # A filtered-out structural edit must never leave stale text writable:
        # Ctrl+J's following KeyRelease would otherwise overwrite the merge.
        self.current_selected_idx = None
        self._item_already_loaded = False
        for entry in (self.entry_start, self.entry_end):
            entry.configure(state='normal')
            entry.delete(0, 'end')
            entry.configure(state='disabled')
        self.txt_item_editor.configure(state='normal')
        self.txt_item_editor.delete('0.0', 'end')
        self.txt_item_editor.configure(state='disabled')
        self.txt_item_editor._textbox.edit_modified(False)
        self.lbl_edit_item_idx.configure(text='[未選取]')
        self.review_detail.configure(text='請從清單選取字幕；取消篩選可查看其他段落。')

    def _on_tree_select(self, event=None):
        selected = self.tree.selection()
        if selected:
            idx = int(selected[0])
            if idx == self.current_selected_idx and getattr(self, '_item_already_loaded', False):
                return
            self._load_item_to_editor(idx)

    def _load_item_to_editor(self, idx):
        if idx < 0 or idx >= len(self.items):
            return
        self.current_selected_idx = idx
        self._item_already_loaded = True
        item = self.items[idx]
        self._show_review_reason()
        for widget in (self.entry_start, self.entry_end, self.txt_item_editor):
            widget.configure(state='normal')
        
        self.lbl_edit_item_idx.configure(text=f"[第 {item['index']} 筆]")
        
        self.entry_start.delete(0, "end")
        self.entry_start.insert(0, item["start"])
        
        self.entry_end.delete(0, "end")
        self.entry_end.insert(0, item["end"])
        
        self.txt_item_editor.delete("0.0", "end")
        self.txt_item_editor.insert("0.0", item["text"])
        self.txt_item_editor._textbox.edit_modified(False)
        
        # 同步更新影片畫面疊加字幕 (零延遲)
        if hasattr(self, 'video_player'):
            self.video_player.set_overlay_text(item["text"])
        
        # 字幕選取同步驅動影片跳轉 (防抖 35ms 延遲，確保 UI 在 0 毫秒立即高亮與反應，徹底消除點擊頓挫感)
        if hasattr(self, 'video_player') and self.video_player.has_video and not getattr(self, '_is_syncing_from_video', False):
            if hasattr(self, '_sub_seek_timer') and self._sub_seek_timer:
                try:
                    self.after_cancel(self._sub_seek_timer)
                except Exception:
                    pass
            start_sec = self._parse_time_ms(item["start"]) / 1000.0
            self._sub_seek_timer = self.after(35, lambda s=start_sec: self._do_debounced_sub_seek(s))

    def _do_debounced_sub_seek(self, start_sec):
        """防抖執行的影片 Seek，連續點擊或滑動時僅處理最後停駐點"""
        self._sub_seek_timer = None
        if hasattr(self, 'video_player') and self.video_player.has_video:
            self._is_seeking_from_sub = True
            self.video_player.seek(start_sec, notify_callback=False)
            self.after(100, lambda: setattr(self, '_is_seeking_from_sub', False))

    def _load_item_to_editor_silent(self, idx):
        """僅更新下方編輯器文字與時間，不向影片發送跳轉請求 (避免循環觸發)"""
        if idx < 0 or idx >= len(self.items):
            return
        self.current_selected_idx = idx
        self._item_already_loaded = True
        item = self.items[idx]
        self._show_review_reason()
        for widget in (self.entry_start, self.entry_end, self.txt_item_editor):
            widget.configure(state='normal')
        
        self.lbl_edit_item_idx.configure(text=f"[第 {item['index']} 筆]")
        self.entry_start.delete(0, "end")
        self.entry_start.insert(0, item["start"])
        self.entry_end.delete(0, "end")
        self.entry_end.insert(0, item["end"])
        self.txt_item_editor.delete("0.0", "end")
        self.txt_item_editor.insert("0.0", item["text"])
        self.txt_item_editor._textbox.edit_modified(False)
        
        # 同步更新影片畫面疊加字幕
        if hasattr(self, 'video_player'):
            self.video_player.set_overlay_text(item["text"])

    def _on_video_time_update(self, current_sec):
        """影片播放或快轉倒轉時，自動定位並高亮選取當前時間所屬的字幕條目"""
        if getattr(self, '_is_seeking_from_sub', False) or not self.items:
            return
            
        current_ms = int(current_sec * 1000)
        matched_idx = self._find_subtitle_at_time(current_ms)
        
        if matched_idx is not None:
            if hasattr(self, 'video_player'):
                self.video_player.set_overlay_text(self.items[matched_idx]["text"])
                
            if matched_idx != self.current_selected_idx:
                iid = str(matched_idx)
                if self.tree.exists(iid):
                    self._is_syncing_from_video = True
                    self.tree.selection_set(iid)
                    self.tree.see(iid)
                    
                    # 若使用者正在下方打字或調整時間，避免打斷輸入焦點
                    try:
                        focused = self.focus_get()
                        if focused not in (self.txt_item_editor, self.entry_start, self.entry_end):
                            self._load_item_to_editor_silent(matched_idx)
                        else:
                            self.current_selected_idx = matched_idx
                            self.lbl_edit_item_idx.configure(text=f"[第 {self.items[matched_idx]['index']} 筆]")
                    except Exception:
                        self._load_item_to_editor_silent(matched_idx)
                        
                    self.after(80, lambda: setattr(self, '_is_syncing_from_video', False))
        else:
            if hasattr(self, 'video_player'):
                self.video_player.set_overlay_text("")

    def _find_subtitle_at_time(self, current_ms):
        """比對給定時間毫秒落在哪個字幕區間"""
        # 優先比對當前條目是否仍符合 (通常大部分連續播放幀都在當前條目內)
        if self.current_selected_idx is not None and 0 <= self.current_selected_idx < len(self.items):
            cur = self.items[self.current_selected_idx]
            s_ms = self._parse_time_ms(cur["start"])
            e_ms = self._parse_time_ms(cur["end"])
            if s_ms <= current_ms <= e_ms:
                return self.current_selected_idx

        # 全局遍歷搜尋
        for idx, item in enumerate(self.items):
            s_ms = self._parse_time_ms(item["start"])
            e_ms = self._parse_time_ms(item["end"])
            if s_ms <= current_ms <= e_ms:
                return idx
            if s_ms > current_ms:
                break
        return None

    def _toggle_video_preview(self):
        """一鍵收合或展開右側影片預覽面板"""
        if self._video_visible:
            if hasattr(self, 'paned_window'):
                try:
                    self.paned_window.forget(self.video_pane)
                except Exception:
                    pass
            elif hasattr(self, 'video_pane'):
                self.video_pane.pack_forget()
            if hasattr(self, 'btn_toggle_video'):
                self.btn_toggle_video.configure(text="展開影片預覽")
            self._video_visible = False
        else:
            if hasattr(self, 'paned_window'):
                try:
                    self.paned_window.add(self.video_pane, weight=4)
                except Exception:
                    pass
            elif hasattr(self, 'video_pane'):
                self.video_pane.pack(side="right", fill="both", expand=False)
            if hasattr(self, 'btn_toggle_video'):
                self.btn_toggle_video.configure(text="收合影片預覽")
            self._video_visible = True

    def _on_space_key(self, event):
        """按下空白鍵切換影片播放/暫停 (若在文字輸入框則正常輸入空格)"""
        try:
            focused = self.focus_get()
            f_str = str(focused).lower()
            if "entry" in f_str or "text" in f_str:
                return
        except Exception:
            pass
            
        if hasattr(self, 'video_player') and self.video_player.has_video:
            self.video_player.toggle_play()
            return "break"

    def _on_text_edit(self):
        """文字輸入時即時同步至記憶體與上方表格，零延遲"""
        if self.current_selected_idx is None: return
        idx = self.current_selected_idx
        new_text = self.txt_item_editor.get("0.0", "end").strip()
        self.items[idx]["text"] = new_text
        self._schedule_review_refresh()
        self._queue_save_state()
        
        iid = str(idx)
        if self.tree.exists(iid):
            display_text = new_text.replace("\n", " ⏎ ")
            self.tree.set(iid, "text", display_text)
            
        # 同步更新影片畫面疊加字幕
        if hasattr(self, 'video_player'):
            self.video_player.set_overlay_text(new_text)

    def _on_txt_ctrl_k(self, event=None):
        """文字框內按 Ctrl+K 觸發拆分並阻止預設按鍵行為"""
        self._split_current_subtitle()
        return "break"

    def _on_txt_ctrl_j(self, event=None):
        """文字框內按 Ctrl+J 觸發合併並阻止預設按鍵行為"""
        self._merge_with_next_subtitle()
        return "break"

    def _split_current_subtitle(self):
        """在文字游標處拆分當前字幕，依前後字數比例精確劃分時間軸 (Ctrl+K)"""
        if self.is_txt or self.is_raw_mode or self.current_selected_idx is None:
            return
        idx = self.current_selected_idx
        if idx < 0 or idx >= len(self.items):
            return
            
        cur_item = self.items[idx]
        full_text = self.txt_item_editor.get("0.0", "end").strip()
        if not full_text:
            messagebox.showinfo("提示", "當前字幕無文字內容，無法進行拆分。")
            return
            
        # 取得編輯框游標所在位置與前後文字
        try:
            cursor_pos = self.txt_item_editor.index("insert")
            left_text = self.txt_item_editor.get("0.0", cursor_pos).rstrip("\r\n ")
            right_text = self.txt_item_editor.get(cursor_pos, "end").lstrip("\r\n ").strip()
        except Exception:
            left_text = ""
            right_text = ""
            
        # 若游標在最前或最後導致一側為空，自動取文字中間半數均分
        if not left_text or not right_text:
            if len(full_text) > 1:
                mid = len(full_text) // 2
                left_text = full_text[:mid].strip()
                right_text = full_text[mid:].strip()
            else:
                messagebox.showinfo("提示", "文字過短或游標未置於適當拆分位置。\n請將游標移至欲拆分的文字中間後再按 Ctrl+K。")
                return

        start_ms = self._parse_time_ms(cur_item["start"])
        end_ms = self._parse_time_ms(cur_item["end"])
        dur_ms = max(0, end_ms - start_ms)
        
        # 依兩段字數比例分配時長 (至少保留 100ms)
        len1 = max(1, len(left_text))
        len2 = max(1, len(right_text))
        ratio = len1 / (len1 + len2)
        
        offset_ms = int(dur_ms * ratio)
        if dur_ms >= 300:
            split_ms = start_ms + max(100, min(dur_ms - 100, offset_ms))
        else:
            split_ms = start_ms + dur_ms // 2
            
        split_time_str = self._format_time_ms(split_ms, is_vtt=self.is_vtt)
        orig_end = cur_item["end"]
        
        # 前半段：更新結束時間與文字
        cur_item["end"] = split_time_str
        cur_item["text"] = left_text
        
        # 後半段：建立新條目並插入下一列
        new_item = {
            "index": str(idx + 2),
            "start": split_time_str,
            "end": orig_end,
            "settings": cur_item.get("settings", ""),
            "text": right_text
        }
        self.items.insert(idx + 1, new_item)
        
        # 重新排序與編號所有條目 (統一為字串格式)
        for i, item in enumerate(self.items):
            item["index"] = str(i + 1)
            
        if hasattr(self, 'lbl_stats'):
            self.lbl_stats.configure(text=f"(共 {len(self.items)} 筆字幕)")
            
        # 刷新列表並選中新產生的後半段字幕
        self._populate_treeview()
        self._select_tree_row(idx + 1)
        self.txt_item_editor.focus_set()

    def _merge_with_next_subtitle(self):
        """將當前字幕與下一條相鄰字幕合併，時間軸與文字自動接合 (Ctrl+J)"""
        if self.is_txt or self.is_raw_mode or self.current_selected_idx is None:
            return
        idx = self.current_selected_idx
        if idx < 0 or idx >= len(self.items) - 1:
            messagebox.showinfo("提示", "當前已是最後一條字幕，無法與下一條合併。")
            return
            
        cur_item = self.items[idx]
        next_item = self.items[idx + 1]
        
        # 取得當前可能正在編輯的最新文字
        cur_text = self.txt_item_editor.get("0.0", "end").strip() or cur_item["text"].strip()
        next_text = next_item["text"].strip()
        
        if cur_text and next_text:
            merged_text = f"{cur_text} {next_text}"
        else:
            merged_text = cur_text or next_text
            
        # 接合時間軸：起始取前條，結束取後條
        cur_item["end"] = next_item["end"]
        cur_item["text"] = merged_text
        
        # 刪除下一條
        del self.items[idx + 1]
        if next_item.get("before"):
            following = self.items[idx+1].setdefault("before", []) if idx+1 < len(self.items) else self._subtitle_tail
            following[:0] = next_item["before"]
        
        # 重新排序所有條目 (統一為字串格式)
        for i, item in enumerate(self.items):
            item["index"] = str(i + 1)
            
        if hasattr(self, 'lbl_stats'):
            self.lbl_stats.configure(text=f"(共 {len(self.items)} 筆字幕)")
            
        self._populate_treeview()
        self._select_tree_row(idx)
        self.txt_item_editor.focus_set()

    def _on_time_edit(self):
        """時間輸入時即時同步至記憶體與上方表格"""
        if self.current_selected_idx is None: return
        idx = self.current_selected_idx
        new_start = self.entry_start.get().strip()
        new_end = self.entry_end.get().strip()
        
        self.items[idx]["start"] = new_start
        self.items[idx]["end"] = new_end
        self._schedule_review_refresh()
        self._queue_save_state()
        
        iid = str(idx)
        if self.tree.exists(iid):
            self.tree.set(iid, "start", new_start)
            self.tree.set(iid, "end", new_end)

    def _shift_current_time(self, delta_ms):
        """平移當前字幕時間軸 ±500ms"""
        if self.current_selected_idx is None: return
        idx = self.current_selected_idx
        item = self.items[idx]
        
        ms_start = self._parse_time_ms(item["start"]) + delta_ms
        ms_end = self._parse_time_ms(item["end"]) + delta_ms
        
        item["start"] = self._format_time_ms(ms_start, is_vtt=self.is_vtt)
        item["end"] = self._format_time_ms(ms_end, is_vtt=self.is_vtt)
        self._schedule_review_refresh()
        self._queue_save_state()
        
        self.entry_start.delete(0, "end")
        self.entry_start.insert(0, item["start"])
        self.entry_end.delete(0, "end")
        self.entry_end.insert(0, item["end"])
        
        iid = str(idx)
        if self.tree.exists(iid):
            self.tree.set(iid, "start", item["start"])
            self.tree.set(iid, "end", item["end"])

    def _navigate_item(self, direction):
        """上一條 / 下一條切換"""
        if not self.filtered_indices: return
        if self.current_selected_idx is None:
            new_idx = self.filtered_indices[0]
        else:
            try:
                curr_pos = self.filtered_indices.index(self.current_selected_idx)
                new_pos = max(0, min(len(self.filtered_indices) - 1, curr_pos + direction))
                new_idx = self.filtered_indices[new_pos]
            except ValueError:
                new_idx = self.filtered_indices[0]
                
        self._select_tree_row(new_idx)

    def _toggle_raw_mode(self):
        """在表格視圖與純文字原始碼視圖之間切換"""
        if self.is_raw_mode:
            # 切回結構化表格模式：先讀取 raw_editor 的內容並重新解析
            new_raw = self.raw_editor.get("0.0", "end-1c")
            try:
                self.items = self._parse_subtitle_text(new_raw)
            except ValueError as error:
                messagebox.showwarning("保留原始碼", str(error), parent=self)
                return
            self.current_selected_idx = None
                    
            self.raw_frame.pack_forget()
            self.structured_frame.pack(fill="both", expand=True)
            self.search_bar_frame.pack(fill="x", padx=12, pady=(0, 8))
            self.btn_toggle_mode.configure(text="全文原始碼")
            self.header_actions.request_layout()
            self.is_raw_mode = False
            if hasattr(self, 'lbl_stats'):
                self.lbl_stats.configure(text=f"(共 {len(self.items)} 筆字幕)")
            
            self._populate_treeview()
            if self.items:
                self._select_tree_row(0)
        else:
            # 切換至純文字原始碼模式：先同步當前表格數據生成完整檔案內容
            self._flush_editor_edits()
            self._show_raw_editor(self._generate_subtitle_string(self.items))
        self._queue_save_state()

    def _show_raw_editor(self, raw_text):
        self.is_raw_mode = True
        self.raw_editor.delete("0.0", "end")
        self.raw_editor.insert("0.0", raw_text)
        self.structured_frame.pack_forget()
        self.search_bar_frame.pack_forget()
        self.raw_frame.pack(fill="both", expand=True)
        self.btn_toggle_mode.configure(text="返回表格校對")
        self.header_actions.request_layout()

    def _generate_subtitle_string(self, items):
        out = [getattr(self, '_vtt_header', 'WEBVTT')] if self.is_vtt else []
        for idx, item in enumerate(items):
            out.extend(item.get('before', ()))
            identifier = item.get('identifier', '') if self.is_vtt else item.get('index') or str(idx + 1)
            prefix = identifier + '\n' if identifier else ''
            out.append(f"{prefix}{item['start']} --> {item['end']}{item.get('settings', '')}\n{item['text']}")
        out.extend(getattr(self, '_subtitle_tail', ()))
        return '\n\n'.join(out) + '\n'

    def _current_content(self):
        if self.is_txt or self.is_raw_mode:
            widget = self.txt_editor if self.is_txt else self.raw_editor
            text = widget.get('0.0', 'end-1c')
            return text if text.endswith('\n') else text + '\n'
        return self._generate_subtitle_string(self.items)

    def _on_item_modified(self, event=None):
        text = self.txt_item_editor._textbox
        if text.edit_modified():
            text.edit_modified(False)
            if not self.is_raw_mode:
                self._on_text_edit()

    def _on_document_modified(self, widget):
        if widget._textbox.edit_modified():
            widget._textbox.edit_modified(False)
            self._queue_save_state()

    def _queue_save_state(self):
        if hasattr(self, '_saved_content') and getattr(self, '_save_state_timer', None) is None:
            self._save_state_timer = self.after_idle(self._refresh_save_state)

    def _refresh_save_state(self):
        if getattr(self, '_save_state_timer', None) is not None:
            self.after_cancel(self._save_state_timer)
        self._save_state_timer = None
        self.has_unsaved_changes = self._current_content() != self._saved_content
        self.save_status.configure(text='有未儲存修改' if self.has_unsaved_changes else '已儲存',
                                   text_color=ACCENT if self.has_unsaved_changes else MUTED)
        self.btn_save_only.configure(state='normal' if self.has_unsaved_changes else 'disabled')
        self.title(f"{'● ' if self.has_unsaved_changes else ''}字幕校對 · {os.path.basename(self.file_path)}")

    def _on_save_key(self, event=None):
        self.save_subtitle()
        return 'break'

    def _flush_editor_edits(self):
        if not self.is_txt and not self.is_raw_mode and self.current_selected_idx is not None:
            self._on_text_edit()
            self._on_time_edit()

    def save_subtitle(self):
        """Publish atomically; only mark saved after the write succeeds."""
        try:
            self._flush_editor_edits()
            content = self._current_content()
            if content == getattr(self, '_saved_content', None):
                return True
            atomic_write_text(self.file_path, content)
            self._saved_content = content
            self._refresh_save_state()
            return True
        except Exception as e:
            messagebox.showerror("儲存失敗", f"儲存檔案時發生錯誤:\n{e}", parent=self)
            return False

    def save_and_close(self):
        if self.save_subtitle():
            self.destroy()

    def request_close(self):
        self._flush_editor_edits()
        if self._current_content() != self._saved_content:
            choice = messagebox.askyesnocancel('尚未儲存', '字幕有未儲存的修改。是否儲存後關閉？', parent=self)
            if choice is None or (choice and not self.save_subtitle()):
                return
        self.destroy()

    def _toggle_maximize(self):
        """切換視窗最大化與一般尺寸狀態"""
        try:
            is_zoomed = False
            try:
                is_zoomed = (self.state() == "zoomed")
            except Exception:
                pass
                
            if is_zoomed:
                try:
                    self.state("normal")
                except Exception:
                    self.wm_state("normal")
                if hasattr(self, "btn_maximize"):
                    self.btn_maximize.configure(text="最大化")
            else:
                try:
                    self.state("zoomed")
                except Exception:
                    try:
                        self.attributes("-zoomed", True)
                    except Exception:
                        self.wm_state("zoomed")
                if hasattr(self, "btn_maximize"):
                    self.btn_maximize.configure(text="還原")
        except Exception as e:
            print(f"Toggle maximize warning: {e}")

    def _ensure_editor_space(self):
        if self.is_txt or not hasattr(self, 'footer_frame') or not hasattr(self, 'editor_dock'):
            return
        # Leave room for real table rows as well as the wrapped editing dock.
        # CTk minsize is in window-scaled units, not widget-scaled pixels.
        required = (self.top_frame.winfo_reqheight() + self.footer_frame.winfo_reqheight()
                    + self.editor_dock.winfo_reqheight() + 120 * self.editor_dock._get_widget_scaling())
        minimum = (750, max(480, int(required / self._get_window_scaling()) + 1))
        if getattr(self, '_editor_minimum', None) != minimum:
            self._editor_minimum = minimum
            self.minsize(*minimum)

    def _on_window_configure(self, event=None):
        """監聽視窗大小變更，當使用者透過系統標題列或快捷鍵最大化/還原時同步按鈕狀態"""
        if event and getattr(event, "widget", None) == self:
            self._ensure_editor_space()
            try:
                is_zoomed = (self.state() == "zoomed")
                target_text = "還原" if is_zoomed else "最大化"
                if hasattr(self, "btn_maximize") and self.btn_maximize.cget("text") != target_text:
                    self.btn_maximize.configure(text=target_text)
            except Exception:
                pass

    def destroy(self):
        """關閉視窗時安全釋放影音播放器資源與焦點鎖定"""
        if getattr(self, '_save_state_timer', None) is not None:
            self.after_cancel(self._save_state_timer)
            self._save_state_timer = None
        for name in ('_review_timer', '_sub_seek_timer'):
            timer = getattr(self, name, None)
            if timer is not None:
                self.after_cancel(timer)
                setattr(self, name, None)
        try:
            self.grab_release()
        except Exception:
            pass
        if hasattr(self, 'video_player'):
            try:
                self.video_player.close_video()
            except Exception:
                pass
        super().destroy()


class EverCamConverterDialog:
    """
    EverCam 數位課程網頁轉換獨立工具對話框
    支援單一或批次轉換 EverCam 課程為現代化 HTML5 字幕播放器。
    可隨時開啟、支援拖曳、目錄瀏覽、子課程遞迴掃描、字幕解析與一鍵預覽。
    """
    def __init__(self, parent, initial_courses=None):
        self.parent = parent
        self.top = create_smooth_toplevel(parent)
        self.top.title("EverCam 課程網頁轉換工具")
        
        # 視窗圖示
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
        if os.path.exists(icon_path):
            try:
                self.top.iconbitmap(icon_path)
            except Exception:
                pass
                
        if platform.system() != "Darwin":
            self.top.transient(parent)

        self.courses = []
        
        # 彙整初始課程路徑
        self._collect_initial_courses(initial_courses)

        # 建立 UI
        self._build_ui()

        # 平滑置中呈現
        center_and_smooth_show(self.top, parent, width=780, height=530, is_modal=False)
        self.top.minsize(680, 420)
        self.refresh_list()

    def _collect_initial_courses(self, initial_courses):
        if initial_courses:
            for c in initial_courses:
                c_abs = os.path.abspath(c) if c else ""
                if c_abs and c_abs not in self.courses and evercam.is_evercam_folder(c_abs):
                    self.courses.append(c_abs)

        # 自動載入上一次轉錄成功的 EverCam 專案 (即使關閉了完成彈窗，也能在此一鍵轉換)
        if hasattr(self.parent, "last_completed_files") and self.parent.last_completed_files:
            for f in self.parent.last_completed_files:
                is_ec, c_dir = evercam.detect_evercam_project(f)
                if is_ec and c_dir:
                    c_abs = os.path.abspath(c_dir)
                    if c_abs not in self.courses:
                        self.courses.append(c_abs)

        # 若清單仍為空，自動載入當前主畫面待處理清單中的 EverCam 專案
        if not self.courses and hasattr(self.parent, "file_list") and self.parent.file_list:
            for f in self.parent.file_list:
                is_ec, c_dir = evercam.detect_evercam_project(f)
                if is_ec and c_dir:
                    c_abs = os.path.abspath(c_dir)
                    if c_abs not in self.courses:
                        self.courses.append(c_abs)

    def _build_ui(self):
        # 1. 頂部工具列
        header_frame = ctk.CTkFrame(self.top, fg_color="transparent")
        header_frame.pack(fill="x", padx=20, pady=(16, 8))

        title_box = ctk.CTkFrame(header_frame, fg_color="transparent")
        title_box.pack(fill="x")
        
        lbl_title = ctk.CTkLabel(
            title_box, text="🌐 EverCam 課程網頁轉換工具",
            font=ui_font(size=18, weight="bold")
        )
        lbl_title.pack(anchor="w")

        lbl_desc = ctk.CTkLabel(
            title_box, text="一鍵將 EverCam 課程目錄整合為現代化 HTML5 字幕播放器，支援繁中/雙語切換與關鍵字搜尋",
            font=ui_font(size=13), text_color=MUTED, anchor="w", justify="left"
        )
        lbl_desc.pack(fill="x", pady=(2, 0))
        wrap_to_width(lbl_desc)

        action_box = FlowToolbar(header_frame)
        action_box.pack(fill="x", pady=(12, 0))

        btn_add_folder = ctk.CTkButton(
            action_box, text="📁 選擇課程資料夾...",
            font=ui_font(size=12, weight="bold"),
            height=30, width=130, corner_radius=6,
            command=self.browse_single_course
        )
        action_box.add(btn_add_folder)

        btn_scan_batch = ctk.CTkButton(
            action_box, text="🔍 批次掃描母目錄...",
            font=ui_font(size=12),
            height=30, width=130, corner_radius=6,
            fg_color=SURFACE, hover_color=("#E0E8F3", "#3B5070"),
            text_color=("gray10", "gray95"),
            command=self.browse_batch_scan
        )
        action_box.add(btn_scan_batch)

        btn_clear = ctk.CTkButton(
            action_box, text="清空",
            font=ui_font(size=12),
            height=30, width=55, corner_radius=6,
            fg_color="transparent", border_width=1,
            text_color=("gray10", "#DCE4EE"),
            command=self.clear_courses
        )
        action_box.add(btn_clear)

        self.drop_hint = ctk.CTkLabel(
            self.top, text="將 EverCam 課程資料夾、影片或字幕拖入下方；也可拖入母目錄批次掃描。",
            fg_color=SURFACE, text_color=MUTED, corner_radius=8,
            anchor="w", justify="left", height=36)
        self.drop_hint.pack(fill="x", padx=20, pady=(0, 10))
        wrap_to_width(self.drop_hint, padding=20)

        # Reserve footer before the expanding course list.
        bottom_frame = ctk.CTkFrame(self.top, fg_color=CARD, corner_radius=0)
        bottom_frame.pack(fill="x", side="bottom")
        self.lbl_status_summary = ctk.CTkLabel(
            bottom_frame, text="準備就緒", text_color=MUTED, anchor="w", justify="left")
        self.lbl_status_summary.pack(fill="x", padx=20, pady=(10, 2))
        wrap_to_width(self.lbl_status_summary)
        btn_box = ctk.CTkFrame(bottom_frame, fg_color="transparent")
        btn_box.pack(anchor="e", padx=20, pady=(4, 12))

        # 2. 中間課程列表可滾動區
        list_container = ctk.CTkFrame(self.top, fg_color="transparent")
        list_container.pack(fill="both", expand=True, padx=20, pady=(0, 10))

        self.scroll_frame = AutoHideScrollableFrame(list_container, fg_color=BACKGROUND)
        self.scroll_frame.pack(fill="both", expand=True)

        self.btn_convert_all = ctk.CTkButton(
            btn_box, text="🚀 一鍵轉換全部的 EverCam 網頁",
            font=ui_font(size=13, weight="bold"),
            height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=HOVER,
            text_color="white",
            command=self.convert_all_courses
        )
        self.btn_convert_all.pack(side="left", padx=(0, 10))

        btn_close = ctk.CTkButton(
            btn_box, text="關閉",
            font=ui_font(size=13),
            width=75, height=34, corner_radius=8,
            fg_color=SURFACE, hover_color=("#E0E8F3", "#3B5070"),
            text_color=("gray10", "gray95"),
            command=self.top.destroy
        )
        btn_close.pack(side="left")

    def on_drop(self, event):
        paths = dropped_paths(self.top, event.data)
        added_count = 0
        unsupported = 0
        for p in paths:
            if not p or not os.path.exists(p):
                unsupported += 1
                continue
            before = len(self.courses)
            if os.path.isdir(p):
                if evercam.is_evercam_folder(p):
                    c_abs = os.path.abspath(p)
                    if c_abs not in self.courses:
                        self.courses.append(c_abs)
                        added_count += 1
                else:
                    sub_cs = evercam.scan_evercam_courses(p)
                    for sc in sub_cs:
                        if sc not in self.courses:
                            self.courses.append(sc)
                            added_count += 1
            elif os.path.isfile(p):
                is_ec, c_dir = evercam.detect_evercam_project(p)
                if is_ec and c_dir:
                    c_abs = os.path.abspath(c_dir)
                    if c_abs not in self.courses:
                        self.courses.append(c_abs)
                        added_count += 1
            if len(self.courses) == before:
                # Existing courses are accepted duplicates; other files are
                # reported explicitly instead of silently being ignored.
                is_course, course = evercam.detect_evercam_project(p)
                if not is_course and not (os.path.isdir(p) and evercam.scan_evercam_courses(p)):
                    unsupported += 1
        if added_count > 0:
            self.refresh_list()
        if unsupported or not paths:
            self.drop_hint.configure(text=f"未辨識 {unsupported or 1} 個項目：請拖入含 config.js 與影音檔的 EverCam 課程或母目錄。",
                                     text_color=('#B14536', '#FFB9A8'))
        else:
            self.drop_hint.configure(text=f"已加入 {added_count} 個 EverCam 課程（已在清單中的課程不重複加入）。", text_color=MUTED)
        return 'break'

    def browse_single_course(self):
        target_dir = filedialog.askdirectory(title="選擇 EverCam 課程資料夾", parent=self.top)
        if not target_dir:
            return
        if evercam.is_evercam_folder(target_dir):
            c_abs = os.path.abspath(target_dir)
            if c_abs not in self.courses:
                self.courses.append(c_abs)
                self.refresh_list()
            else:
                messagebox.showinfo("提示", "此 EverCam 課程已在清單中。", parent=self.top)
        else:
            subs = evercam.scan_evercam_courses(target_dir)
            if subs:
                added = 0
                for s in subs:
                    if s not in self.courses:
                        self.courses.append(s)
                        added += 1
                self.refresh_list()
                messagebox.showinfo("掃描完成", f"於該目錄及其子目錄中找到並載入 {len(subs)} 個 EverCam 課程！", parent=self.top)
            else:
                messagebox.showwarning("非 EverCam 課程", "所選目錄未包含 EverCam 課程特徵 (未偵測到 config.js 或影音檔案)。", parent=self.top)

    def browse_batch_scan(self):
        base_dir = filedialog.askdirectory(title="選擇包含多個 EverCam 課程的母目錄", parent=self.top)
        if not base_dir:
            return
        subs = evercam.scan_evercam_courses(base_dir)
        if subs:
            added = 0
            for s in subs:
                if s not in self.courses:
                    self.courses.append(s)
                    added += 1
            self.refresh_list()
            messagebox.showinfo("批次掃描完成", f"共成功找到 {len(subs)} 個 EverCam 課程 (新加入 {added} 個)！", parent=self.top)
        else:
            messagebox.showinfo("掃描結果", "在該目錄中未搜尋到任何符合特徵的 EverCam 課程目錄。", parent=self.top)

    def clear_courses(self):
        self.courses.clear()
        self.refresh_list()

    def remove_course(self, c_path):
        if c_path in self.courses:
            self.courses.remove(c_path)
            self.refresh_list()

    def convert_single(self, c_path):
        target_l = "en" if getattr(self.parent, "translate_en_var", None) and self.parent.translate_en_var.get() else "zh-TW"
        ok, msg, idx_p = evercam.deploy_evercam_player(c_path, target_lang=target_l)
        if ok:
            c_name = os.path.basename(c_path)
            if hasattr(self.parent, "log"):
                self.parent.log(f"✅ [EverCam] {msg} ({c_name})")
            ans = messagebox.askyesno(
                "轉換完成",
                f"【{c_name}】\n{msg}\n\n已成功建立現代化字幕播放器！\n是否立即於瀏覽器中開啟預覽？",
                parent=self.top
            )
            if ans and idx_p:
                open_local_page(idx_p, parent=self.top)
            self.refresh_list()
        else:
            messagebox.showerror("轉換失敗", msg, parent=self.top)

    def preview_course(self, c_path):
        idx_p = os.path.join(c_path, "index.html")
        if os.path.isfile(idx_p):
            open_local_page(idx_p, parent=self.top)
        else:
            messagebox.showinfo("提示", "此課程尚未建立網頁播放器首頁 (index.html)，請先點擊「轉換網頁」。", parent=self.top)

    def open_folder(self, c_path):
        if os.path.exists(c_path):
            if platform.system() == "Windows":
                os.startfile(c_path)
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", c_path])
            else:
                subprocess.Popen(["xdg-open", c_path])

    def convert_all_courses(self):
        if not self.courses:
            messagebox.showinfo("提示", "目前清單中尚無任何 EverCam 課程可供轉換。", parent=self.top)
            return
        target_l = "en" if getattr(self.parent, "translate_en_var", None) and self.parent.translate_en_var.get() else "zh-TW"
        success_count = 0
        first_preview = None

        for c_path in self.courses:
            ok, msg, idx_p = evercam.deploy_evercam_player(c_path, target_lang=target_l)
            if ok:
                success_count += 1
                if first_preview is None and idx_p:
                    first_preview = idx_p
                if hasattr(self.parent, "log"):
                    self.parent.log(f"✅ [EverCam] {msg} ({os.path.basename(c_path)})")
            else:
                if hasattr(self.parent, "log"):
                    self.parent.log(f"❌ [EverCam] 轉換失敗: {msg} ({os.path.basename(c_path)})")

        self.refresh_list()
        if success_count > 0:
            ans = messagebox.askyesno(
                "批次轉換完成",
                f"共成功轉換 {success_count} 個 EverCam 課程！\n\n已成功建立並更新現代化字幕播放器。\n是否立即於瀏覽器中開啟第一個課程預覽？",
                parent=self.top
            )
            if ans and first_preview:
                open_local_page(first_preview, parent=self.top)
        else:
            messagebox.showerror("轉換失敗", "未能成功轉換任何課程，請檢查檔案權限。", parent=self.top)

    def refresh_list(self):
        for w in self.scroll_frame.winfo_children():
            w.destroy()

        total = len(self.courses)
        sub_count = 0
        deployed_count = 0

        if total == 0:
            self.btn_convert_all.configure(state="disabled")
            self.lbl_status_summary.configure(text="目前尚未載入任何 EverCam 課程")

            empty_frame = ctk.CTkFrame(self.scroll_frame, fg_color=CARD, corner_radius=12)
            empty_frame.pack(fill="x", pady=12, padx=4)

            lbl_icon = ctk.CTkLabel(empty_frame, text="📁", font=ui_font(size=36))
            lbl_icon.pack(pady=(25, 5))

            lbl_empty_t = ctk.CTkLabel(
                empty_frame, text="目前尚未加入任何 EverCam 課程",
                font=ui_font(size=15, weight="bold")
            )
            lbl_empty_t.pack(pady=(0, 6))

            lbl_empty_d = ctk.CTkLabel(
                empty_frame,
                text="點選上方「選擇課程資料夾」或「批次掃描母目錄」\n也可將 EverCam 資料夾、影片或字幕拖入此視窗。",
                font=ui_font(size=13), text_color=MUTED, justify="center"
            )
            lbl_empty_d.pack(fill="x", padx=12, pady=(0, 20))
            wrap_to_width(lbl_empty_d)
            self._register_drop()
            return

        self.btn_convert_all.configure(state="normal")

        for idx, c_path in enumerate(self.courses):
            status = evercam.get_course_status(c_path)
            if status.get("has_subtitles"):
                sub_count += 1
            if status.get("is_deployed"):
                deployed_count += 1

            card = ctk.CTkFrame(
                self.scroll_frame,
                fg_color=CARD,
                corner_radius=8,
                border_width=1,
                border_color=BORDER
            )
            card.pack(fill="x", pady=4, padx=2)

            # 左側資訊區
            left_info = ctk.CTkFrame(card, fg_color="transparent")
            left_info.pack(fill="x", padx=12, pady=(10, 4))

            # 標題列 (序號 + 課程名 + 標籤)
            title_line = ctk.CTkFrame(left_info, fg_color="transparent")
            title_line.pack(fill="x", anchor="w")

            lbl_idx = ctk.CTkLabel(
                title_line, text=f"[{idx+1:02d}]",
                font=ui_font(family="Consolas", size=12, weight="bold"),
                text_color=("#1f538d", "#5dade2"), width=32
            )
            lbl_idx.pack(side="left")

            display_name = status.get("folder_name") or os.path.basename(c_path)
            lbl_cname = ctk.CTkLabel(
                title_line, text=display_name,
                font=ui_font(size=13, weight="bold")
            )
            lbl_cname.pack(side="left", fill="x", expand=True, padx=(4, 8))
            wrap_to_width(lbl_cname)

            badge_line = ctk.CTkFrame(left_info, fg_color="transparent")
            badge_line.pack(fill="x", pady=(4, 0))

            # 播放器狀態徽章
            if status.get("is_deployed"):
                badge_p = ctk.CTkLabel(
                    badge_line, text="已就緒播放器",
                    font=ui_font(size=10, weight="bold"),
                    fg_color=("#e8f5e9", "#1b3820"), text_color=("#2e7d32", "#81c784"),
                    corner_radius=4, padx=5, pady=1
                )
            else:
                badge_p = ctk.CTkLabel(
                    badge_line, text="原始 EverCam 課程",
                    font=ui_font(size=10),
                    fg_color=("gray88", "gray28"), text_color=("gray30", "gray80"),
                    corner_radius=4, padx=5, pady=1
                )
            badge_p.pack(side="left", padx=(0, 6))

            # 字幕狀態徽章
            subs = status.get("subtitles", [])
            if subs:
                for sub_info in subs[:2]:  # 最多顯示 2 個代表性字幕
                    sub_text = f"字幕: {sub_info['file']} ({sub_info['count']}條)"
                    badge_s = ctk.CTkLabel(
                        badge_line, text=sub_text,
                        font=ui_font(size=10, weight="bold"),
                        fg_color=("#e3f2fd", "#152836"), text_color=("#1976d2", "#64b5f6"),
                        corner_radius=4, padx=5, pady=1
                    )
                    badge_s.pack(side="left", padx=(0, 4))
                if len(subs) > 2:
                    lbl_more = ctk.CTkLabel(badge_line, text=f"+{len(subs)-2}", font=ui_font(size=10), text_color=MUTED)
                    lbl_more.pack(side="left")
            else:
                badge_s = ctk.CTkLabel(
                    badge_line, text="⚠️ 尚未偵測到字幕檔",
                    font=ui_font(size=10),
                    fg_color=("#fff3e0", "#332512"), text_color=("#e65100", "#ffb74d"),
                    corner_radius=4, padx=5, pady=1
                )
                badge_s.pack(side="left")

            # 第二行：路徑
            lbl_path = ctk.CTkLabel(
                left_info, text=c_path,
                font=ui_font(size=12), text_color=MUTED, anchor="w", justify="left"
            )
            lbl_path.pack(fill="x", anchor="w", pady=(3, 0))
            wrap_to_width(lbl_path)

            # 右側操作按鈕區
            right_btns = ctk.CTkFrame(card, fg_color="transparent")
            right_btns.pack(anchor="e", padx=12, pady=(4, 10))

            btn_cvt = ctk.CTkButton(
                right_btns, text="轉換網頁",
                font=ui_font(size=11, weight="bold"),
                width=72, height=28, corner_radius=6,
                fg_color=ACCENT, hover_color=HOVER,
                text_color="white",
                command=lambda p=c_path: self.convert_single(p)
            )
            btn_cvt.pack(side="left", padx=(0, 4))

            btn_prev = ctk.CTkButton(
                right_btns, text="預覽",
                font=ui_font(size=11),
                width=52, height=28, corner_radius=6,
                fg_color=("gray82", "gray32"), hover_color=("gray72", "gray42"),
                text_color=("gray10", "gray95"),
                state="normal" if status.get("is_deployed") else "disabled",
                command=lambda p=c_path: self.preview_course(p)
            )
            btn_prev.pack(side="left", padx=(0, 4))

            btn_folder = ctk.CTkButton(
                right_btns, text="目錄",
                font=ui_font(size=11),
                width=52, height=28, corner_radius=6,
                fg_color="transparent", border_width=1,
                text_color=("gray10", "#DCE4EE"),
                command=lambda p=c_path: self.open_folder(p)
            )
            btn_folder.pack(side="left", padx=(0, 4))

            btn_del = ctk.CTkButton(
                right_btns, text="✕",
                font=ui_font(size=12),
                width=28, height=28, corner_radius=6,
                fg_color="transparent", text_color=("gray40", "gray70"),
                hover_color=("gray90", "gray25"),
                command=lambda p=c_path: self.remove_course(p)
            )
            btn_del.pack(side="left")

        summary_text = f"共載入 {total} 個 EverCam 課程  (已偵測字幕: {sub_count} 個 | 已就緒播放器: {deployed_count} 個)"
        self.lbl_status_summary.configure(text=summary_text)
        self._register_drop()

    def _register_drop(self):
        self.drop_available = register_file_drop(self.top, self.on_drop)
        if not self.drop_available:
            self.drop_hint.configure(text="此環境未啟用檔案拖放，請使用上方按鈕選擇課程資料夾。")


class SmoothProgressBar(ctk.CTkProgressBar):
    """
    符合現代 UI 規範的極速響應平滑進度條：
    1. 基於原生單一 CTkProgressBar，徹底消除雙層拼湊接縫與閃爍撕裂。
    2. 高靈敏平滑補間：以 60fps 高頻微步進緊貼目標值，將圖形與數字誤差降至肉眼不可察覺的極微程度 (<0.5%)。
    3. 到達 100% 或重置 0% 時立即精準到位，零拖沓延遲。
    4. 嚴格解耦進度數值與標籤文字，完全不干擾外部的文字顯示。
    """
    def __init__(self, master, height=12, corner_radius=6, **kwargs):
        super().__init__(master, height=height, corner_radius=corner_radius, mode="determinate", **kwargs)
        self._current_val = 0.0
        self._target_val = 0.0
        self._animating = False
        self._step_interval = 16  # ~60fps
        super().set(0.0)

    def set(self, value, animated=True):
        try:
            val = max(0.0, min(1.0, float(value)))
        except (ValueError, TypeError):
            val = 0.0

        self._target_val = val

        # 0% 重置、100% 完成或非動畫模式：立即精確同步
        if not animated or val <= 0.0 or val >= 1.0:
            self._animating = False
            self._current_val = val
            super().set(val)
            return

        diff = abs(self._target_val - self._current_val)
        # 若差距極小，直接賦值避免多餘計時器負擔
        if diff < 0.001:
            self._current_val = val
            super().set(val)
            return

        if not self._animating:
            self._animating = True
            self._animate_step()

    def _animate_step(self):
        if not self._animating:
            return
        
        try:
            if not self.winfo_exists():
                self._animating = False
                return
        except Exception:
            self._animating = False
            return

        diff = self._target_val - self._current_val
        
        if abs(diff) < 0.002:
            self._current_val = self._target_val
            super().set(self._current_val)
            self._animating = False
            return

        # 採用高靈敏追趕：每次跨越剩餘差距的 55%，約在 30~45ms (2~3 幀) 內平滑跟上
        # 保證視覺平順推進的同時，進度條完全緊跟真實進度與數字，毫無遲鈍滯後
        step = diff * 0.55
        if abs(step) < 0.003:
            step = 0.003 if diff > 0 else -0.003

        if abs(step) >= abs(diff):
            self._current_val = self._target_val
            super().set(self._current_val)
            self._animating = False
            return

        self._current_val += step
        super().set(self._current_val)
        self.after(self._step_interval, self._animate_step)

    def start(self):
        """切換為 indeterminate 模式並開始流動動畫"""
        self._animating = False
        self.configure(mode="indeterminate")
        super().start()

    def stop(self):
        """停止流動動畫並切回 determinate 模式"""
        super().stop()
        self.configure(mode="determinate")

class App(BaseClass):
    def __init__(self):
        super().__init__()
        
        # 智慧螢幕尺寸偵測：針對筆電或 125%/150% 縮放螢幕自動匹配最佳高度，確保不沉入工作列
        scale = self._get_window_scaling() if hasattr(self, '_get_window_scaling') else 1.0
        screen_h = int(self.winfo_screenheight() / scale)
        init_h = min(780, max(580, screen_h - 70))
        self.title(f"Video to Subtitle (v{get_version()}) - 本地語音轉字幕工具")
        self.geometry(f"800x{init_h}")
        self.minsize(760, 560)
        self.is_adv_settings_visible = False
        
        # Windows 工作列圖示與進程組 ID 宣告，防止 Windows 使用 Python 預設火箭圖示
        if platform.system() == "Windows":
            try:
                import ctypes
                myappid = 'kaoshou.subtitletranscriber.v2'
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
            except Exception as e:
                print(f"Failed to set AppUserModelID: {e}")
                
        # 設定主視窗圖示
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
        if os.path.exists(icon_path):
            try:
                self.iconbitmap(icon_path)
            except Exception as e:
                print(f"Failed to set main window icon: {e}")
        
        # 初始化變數
        self.transcriber = None
        self._review_by_path = {}
        self._stage_events = queue.Queue()
        self._stage_token = 0
        self._stage_active = False
        self.is_running = False
        self.cancel_flag = False
        self.file_list = [] # 儲存多個檔案路徑
        self.available_models = ["tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"]
        self.model_var = ctk.StringVar(value=DEFAULT_MODEL)
        self.device_var = ctk.StringVar(value="cpu")
        self.format_var = ctk.StringVar(value="srt")
        self.zh_tw_var = ctk.BooleanVar(value=False) 
        self.translate_en_var = ctk.BooleanVar(value=False) 
        self.max_chars_var = ctk.StringVar(value="35") 
        self.hotwords_var = ctk.StringVar(value="") 
        self.prompt_var = ctk.StringVar(value="") 
        self.model_path_var = ctk.StringVar(value="") 
        
        # 進階設定變數
        self.clean_punc_var = ctk.StringVar(value="標點轉空格 (space)")
        self.word_timestamps_var = ctk.BooleanVar(value=True)
        self.spacing_var = ctk.BooleanVar(value=True)
        self.case_correction_var = ctk.BooleanVar(value=True)
        self.cpu_threads_var = ctk.StringVar(value="4")
        self.vad_filter_var = ctk.BooleanVar(value=True)
        self.batch_acceleration_var = ctk.BooleanVar(value=True)
        self.mlx_batch_var = ctk.BooleanVar(value=False)
        self.batch_size_var = ctk.StringVar(value="auto")
        self.mlx_batch_size_var = ctk.StringVar(value="auto")
        
        self.clean_punc_mapping = {
            "none": "保留標點 (none)",
            "remove": "移除標點 (remove)",
            "space": "標點轉空格 (space)"
        }
        self.clean_punc_mapping_rev = {v: k for k, v in self.clean_punc_mapping.items()}

        # 記錄最近一次批次轉錄完成之檔案清單 (供關閉完成視窗後隨時呼叫 EverCam 轉換工具)
        self.last_completed_files = []

        # 讀取設定檔 (持久化)
        self.config_file = resolve_settings_path(Path(__file__).resolve().parent)
        self.load_settings()

        # Grid configuration
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1) # Main content expands

        # 建構 UI
        self.create_widgets()
        for area in (self.main_frame, self.settings_frame, self.progress_frame):
            tk.Misc.bind(area, '<Configure>', self._resize_message_area, add='+')
        self.setup_dnd()
        
        # 視窗關閉攔截 (保護背景下載與轉錄安全結束，避免損毀快取)
        self.protocol("WM_DELETE_WINDOW", self.on_app_closing)
        
        # 啟動後檢查更新 (非同步)
        threading.Thread(target=self.check_for_updates, daemon=True).start()

    def on_app_closing(self):
        """關閉視窗攔截保護：避免下載中或轉錄中強制關閉產生損毀檔案"""
        if self.is_running:
            is_dl = (hasattr(self, 'btn_cancel') and "下載" in self.btn_cancel.cget("text"))
            task_type = "模型下載" if is_dl else "影片轉錄"
            msg = (
                f"目前正在進行【{task_type}】任務！\n\n"
                f"強制關閉程式可能導致模型快取損毀或作業不完整。\n"
                f"確定要強制退出嗎？"
            )
            if not messagebox.askyesno("強制關閉確認", msg, parent=self):
                return
            
            # 若使用者確定退出，標記取消並安全退出
            self.cancel_flag = True
            self._stop_stage_tracking()
            self.status_label.configure(text="正在安全中止並退出...")
            self.after(200, self._finish_safe_close)
        else:
            self._stop_stage_tracking()
            self.destroy()

    def _finish_safe_close(self):
        # A GUI child must exit and release its inference lock before Tk goes
        # away. Detached MCP jobs have their own lifetime and are untouched.
        if self.is_running or getattr(self, '_storage_current_target', None):
            self.after(200, self._finish_safe_close)
        else:
            self.destroy()

    def open_mcp_settings(self):
        from mcp_dialog import MCPSettingsDialog
        dialog = getattr(self, '_mcp_settings_dialog', None)
        if dialog is not None and not dialog.closed:
            dialog.top.lift()
            return
        self._mcp_settings_dialog = MCPSettingsDialog(self)


    def setup_dnd(self):
        if DND_AVAILABLE:
            try:
                # 綁定拖曳功能到主視窗
                self.drop_target_register(DND_FILES)
                self.dnd_bind('<<Drop>>', self.on_drop)
            except Exception as e:
                print(f"拖曳功能初始化失敗: {e}")

    def add_files_from_paths(self, paths):
        """統一處理拖曳或選取的檔案，辨識 EverCam／OpenCam 專案與影音格式。"""
        if not paths:
            return

        valid_files_added = 0
        media, invalid_files = collect_media_inputs(paths, SUPPORTED_EXTENSIONS)
        existing = {os.path.normcase(os.path.abspath(path)) for path in self.file_list}
        for f in media:
            identity = os.path.normcase(os.path.abspath(f))
            if identity in existing:
                continue
            existing.add(identity)
            self.file_list.append(f)
            valid_files_added += 1
            if opencam.detect_opencam_project(f)[0]:
                self.log(f"💡 偵測並載入 OpenCam 網頁播放器: {os.path.basename(os.path.dirname(f))}")
            elif evercam.detect_evercam_project(f)[0]:
                self.log(f"💡 偵測到 EverCam 課程媒體: {os.path.basename(f)}")

        self.update_file_list_ui()

        # 檢查當前清單中是否含有 EverCam 專案
        total_ec = sum(1 for p in self.file_list if evercam.detect_evercam_project(p)[0])
        total_oc = sum(1 for p in self.file_list if opencam.detect_opencam_project(p)[0])

        if valid_files_added > 0 or len(self.file_list) > 0:
            status_msg = f"目前共有 {len(self.file_list)} 個檔案"
            if total_ec > 0:
                status_msg += f" (💡 包含 {total_ec} 個 EverCam 課程)"
            if total_oc > 0:
                status_msg += f" (OpenCam {total_oc} 個)"
            self.status_label.configure(text=status_msg)
            self.btn_run.focus_set()

        if invalid_files:
            msg = f"已忽略不支援的檔案:\n{', '.join(invalid_files[:3])}"
            if len(invalid_files) > 3:
                msg += "..."
            self.log(f"⚠️ {msg}")
            messagebox.showwarning("格式不支援", f"以下檔案非影片或音訊格式，已忽略：\n\n{msg}")

    def on_drop(self, event):
        files_data = event.data
        # 處理 tkinterdnd2 的路徑格式 (大括號包覆含空白的路徑)
        new_files = self.parse_dnd_files(files_data)
        self.add_files_from_paths(new_files)

    def parse_dnd_files(self, data):
        # 簡單且強健的 Windows 路徑解析
        if not data: return []
        
        # 如果是單一檔案且被 {} 包圍 (tkinterdnd2 常見格式)
        if data.startswith('{') and data.endswith('}') and data.count('{') == 1:
            return [data[1:-1]]
            
        # 嘗試利用 tk 的 splitlist (處理多個檔案與帶空白路徑)
        try:
             # self.tk 是主視窗底層的 Tk 物件
             return self.tk.splitlist(data)
        except:
             # Fallback: 簡單空白分割 (失敗率較高)
             return data.split()

    def update_file_list_ui(self):
        for child in self.file_rows.winfo_children():
            child.destroy()
        self.file_remove_buttons = {}
        self.file_name_labels = {}
        self.file_path_labels = {}
        self.file_project_badges = {}
        if not self.file_list:
            label = ctk.CTkLabel(self.file_rows, text='將影片或音訊拖曳到這裡\n或按右側「加入檔案」開始。',
                                 text_color=MUTED, anchor='w', justify='left', font=ui_font(size=13))
            label.pack(fill='x', padx=10, pady=16)
            wrap_to_width(label)
        for path in self.file_list:
            row = ctk.CTkFrame(self.file_rows, fg_color=CARD, corner_radius=8)
            row.pack(fill='x', pady=(0, 6))
            row.grid_columnconfigure(0, weight=1)
            name = ctk.CTkLabel(row, text=os.path.basename(path), anchor='w', justify='left',
                                height=20, font=ui_font(size=13, weight='bold'))
            name.grid(row=0, column=0, sticky='ew', padx=10, pady=(4, 0))
            wrap_to_width(name)
            location = ctk.CTkLabel(row, text=os.path.dirname(path), text_color=MUTED,
                                    height=20, anchor='w', justify='left', font=ui_font(size=12))
            location.grid(row=1, column=0, sticky='ew', padx=10, pady=(0, 4))
            wrap_to_width(location)
            remove = ctk.CTkButton(row, text='移除', width=50, height=28,
                                    command=lambda selected=path: self.remove_file(selected),
                                    state='disabled' if self.is_running else 'normal', **secondary_button_style())
            remove.grid(row=0, column=1, rowspan=2, padx=(2, 10), pady=8)
            # A separate compact line keeps long filenames from squeezing
            # either the badge or the remove action in narrow windows.
            project = 'OpenCam' if opencam.detect_opencam_project(path)[0] else (
                'EverCam' if evercam.detect_evercam_project(path)[0] else None)
            if project:
                badge = ctk.CTkLabel(row, text=project, height=20, corner_radius=5,
                                     fg_color=('#e5f2ee', '#203c36'), text_color=('#245f4f', '#a5d9c6'),
                                     font=ui_font(size=11, weight='bold'))
                badge.grid(row=2, column=0, sticky='w', padx=10, pady=(0, 5), ipadx=6)
                self.file_project_badges[path] = badge
            self.file_remove_buttons[path] = remove
            self.file_name_labels[path] = name
            self.file_path_labels[path] = location
        self.file_count.configure(text=f"{len(self.file_list)} 個檔案")

    def remove_file(self, path):
        if self.is_running:
            return
        if path in self.file_list:
            self.file_list.remove(path)
            self.update_file_list_ui()
            self.status_label.configure(text=f'已移除：{os.path.basename(path)}')

    def _set_file_clear_state(self, state):
        self.btn_clear.configure(state=state)
        for button in self.file_remove_buttons.values():
            button.configure(state=state)

    def create_widgets(self):
        # --- 1. Header Frame (Top) ---
        self.header_frame = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
        self.header_frame.grid(row=0, column=0, sticky="ew", padx=20, pady=(15, 0))
        self.header_frame.grid_columnconfigure(1, weight=1)
        
        self.logo_label = ctk.CTkLabel(self.header_frame, text="Video to Subtitle", font=ui_font(size=24, weight="bold"))
        self.logo_label.grid(row=0, column=0, sticky="w")
        
        self.subtitle_label = ctk.CTkLabel(self.header_frame, text="加入影音 · 產生字幕 · 校對與分享", font=ui_font(size=12), text_color=MUTED)
        self.subtitle_label.grid(row=0, column=1, sticky="w", padx=12)
        self.version_label = ctk.CTkLabel(self.header_frame, text=f"v{get_version()}", width=70, height=28,
                     fg_color=SURFACE, corner_radius=14, text_color=MUTED,
                     font=ui_font(size=12))
        self.version_label.grid(row=0, column=2, sticky="e")

        # --- 2. Main Content Area (Middle) ---
        self.main_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.main_frame.grid(row=1, column=0, sticky="nsew", padx=20, pady=(5, 5))
        self.main_frame.grid_columnconfigure(0, weight=1)
        self.main_frame.grid_rowconfigure(1, weight=1)
        self.main_frame.grid_rowconfigure(4, weight=0, minsize=50)

        # File Selection Frame (Batch Processing)
        self.file_frame = ctk.CTkFrame(self.main_frame, fg_color=CARD, corner_radius=12,
                                     border_width=1, border_color=BORDER)
        self.file_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.file_frame.grid_columnconfigure(0, weight=1) # Textbox expands
        
        self.label_file = ctk.CTkLabel(self.file_frame, text="Step 1.  待處理清單", font=ui_font(size=14, weight="bold"))
        self.label_file.grid(row=0, column=0, padx=15, pady=(10, 6), sticky="w")
        self.file_count = ctk.CTkLabel(self.file_frame, text="0 個檔案", text_color=MUTED, font=ui_font(size=12))
        self.file_count.grid(row=0, column=1, padx=15, pady=(10, 6), sticky="e")

        # File List Textbox
        self.file_rows = AutoHideScrollableFrame(self.file_frame, height=116, fg_color=SURFACE,
                                               border_width=1, border_color=BORDER, corner_radius=8)
        # CTkScrollbar defaults to a 200px minimum request, which would
        # otherwise enlarge this compact list and squeeze the settings pane.
        self.file_rows._scrollbar.configure(height=40)
        self.file_rows.grid(row=1, column=0, padx=(15, 10), pady=(2, 12), sticky="ew")
        
        # Buttons Frame within File Frame (Right side)
        self.btns_file_frame = ctk.CTkFrame(self.file_frame, fg_color="transparent")
        self.btns_file_frame.grid(row=1, column=1, padx=(0, 15), pady=(2, 12), sticky="n")
        
        self.btn_add = ctk.CTkButton(self.btns_file_frame, text="加入檔案...", command=self.browse_file, width=115, height=26)
        self.btn_add.pack(fill="x", pady=(0, 4))
        
        self.btn_clear = ctk.CTkButton(self.btns_file_frame, text="清除清單", command=self.clear_files, width=125, height=28, **secondary_button_style())
        self.btn_clear.pack(fill="x", pady=(0, 4))
        
        self.btn_edit_manual = ctk.CTkButton(self.btns_file_frame, text="編輯現有字幕", command=self.open_manual_edit, width=125, height=28,
                                             **secondary_button_style())
        self.btn_edit_manual.pack(fill="x", pady=(0, 4))

        self.btn_evercam_tool = ctk.CTkButton(self.btns_file_frame, text="網頁播放器", command=self.open_web_player, width=115, height=26,
                                              **secondary_button_style(), font=ui_font(size=12))
        self.btn_evercam_tool.pack(fill="x")
        self.update_file_list_ui()

        # Settings Frame
        # Keep the heading in the scrollable body so compact/high-DPI
        # windows retain enough viewport height to reveal advanced controls.
        self.settings_frame = AutoHideScrollableFrame(
            self.main_frame, height=244, corner_radius=12, border_width=1,
            border_color=BORDER, fg_color=CARD)
        self.settings_frame.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        self.settings_frame.grid_columnconfigure(1, weight=1)
        self.settings_frame.grid_columnconfigure(3, weight=1)

        self.label_settings = ctk.CTkLabel(
            self.settings_frame, text="Step 2.  轉換設定", anchor="w",
            font=ui_font(size=14, weight="bold"), fg_color="transparent")
        self.label_settings.grid(row=0, column=0, columnspan=4,
                                 padx=(2, 15), pady=(6, 4), sticky="ew")
        
        # Row 1: Comboboxes
        self.label_model = ctk.CTkLabel(self.settings_frame, text="辨識模型")
        self.label_model.grid(row=1, column=0, padx=15, pady=(2, 4), sticky="e")
        
        self.model_frame = ctk.CTkFrame(self.settings_frame, fg_color="transparent")
        self.model_frame.grid(row=1, column=1, padx=15, pady=(2, 4), sticky="ew")
        
        self.combo_model = ctk.CTkOptionMenu(self.model_frame, variable=self.model_var, 
                                             values=self.available_models,
                                             command=self.on_model_select, height=28)
        self.combo_model.pack(side="left", fill="x", expand=True, padx=(0, 6))
        
        self.btn_download_model = ctk.CTkButton(self.model_frame, text="下載模型", width=75, height=28,
                                                font=ui_font(size=12),
                                                command=self.manual_download_model)
        self.btn_download_model.pack(side="right")
        
        self.label_device = ctk.CTkLabel(self.settings_frame, text="運算單元:")
        self.label_device.grid(row=1, column=2, padx=15, pady=(2, 4), sticky="e")
        
        device_values = ["cpu", "mlx"] if platform.system() == "Darwin" else ["cpu", "cuda"]
        self.combo_device = ctk.CTkOptionMenu(self.settings_frame, variable=self.device_var, values=device_values,
                                              command=lambda _: self.refresh_model_menu(), height=28)
        self.combo_device.grid(row=1, column=3, padx=15, pady=(2, 4), sticky="ew")

        # Row 2: Format & Checkboxes
        self.label_fmt = ctk.CTkLabel(self.settings_frame, text="輸出格式:")
        self.label_fmt.grid(row=2, column=0, padx=15, pady=(2, 4), sticky="e")
        self.combo_fmt = ctk.CTkOptionMenu(self.settings_frame, variable=self.format_var, 
                                           values=["srt", "vtt", "txt", "tsv", "json"], width=100, height=28)
        self.combo_fmt.grid(row=2, column=1, padx=15, pady=(2, 4), sticky="w")
        
        # Checkboxes 
        self.chk_frame = ctk.CTkFrame(self.settings_frame, fg_color="transparent")
        self.chk_frame.grid(row=2, column=2, columnspan=2, sticky="w")
        
        self.chk_zhtw = ctk.CTkCheckBox(self.chk_frame, text="強制繁體中文", variable=self.zh_tw_var, command=self.on_check_zhtw)
        self.chk_zhtw.pack(side="left", padx=(15, 10), pady=(2, 4))

        self.chk_trans = ctk.CTkCheckBox(self.chk_frame, text="翻譯為英文", variable=self.translate_en_var, command=self.on_check_trans)
        self.chk_trans.pack(side="left", padx=10, pady=(2, 4))

        # Row 3: Initial Prompt (清理預設範例文字，保持乾淨簡約)
        self.label_prompt = ctk.CTkLabel(self.settings_frame, text="前導提示")
        self.label_prompt.grid(row=3, column=0, padx=15, pady=(2, 4), sticky="e")
        
        self.prompt_container = ctk.CTkFrame(self.settings_frame, fg_color="transparent")
        self.prompt_container.grid(row=3, column=1, columnspan=3, padx=15, pady=(2, 4), sticky="ew")
        
        self.entry_prompt = ctk.CTkEntry(self.prompt_container, textvariable=self.prompt_var,
                                         placeholder_text="", fg_color=SURFACE, height=28)
        self.entry_prompt.pack(side="left", fill="x", expand=True)
        attach_placeholder(self.entry_prompt, self.prompt_var, '（選填）')
        
        self.btn_help_prompt = ctk.CTkButton(self.prompt_container, text="?", width=28, height=28,
                                             **secondary_button_style(),
                                             command=self.show_prompt_help)
        self.btn_help_prompt.pack(side="left", padx=(5, 0))
        
        self.entry_prompt.bind("<FocusIn>", lambda e: self.show_temp_status("提示: 前導提示詞能引導 Whisper 理解語境、文風與專業領域。"))

        # Row 4: Hotwords
        self.label_hotwords = ctk.CTkLabel(self.settings_frame, text="專有名詞")
        self.label_hotwords.grid(row=4, column=0, padx=15, pady=(2, 6), sticky="e")
        
        self.hotwords_container = ctk.CTkFrame(self.settings_frame, fg_color="transparent")
        self.hotwords_container.grid(row=4, column=1, columnspan=3, padx=15, pady=(2, 6), sticky="ew")
        
        self.entry_hotwords = ctk.CTkEntry(self.hotwords_container, textvariable=self.hotwords_var, 
                                           placeholder_text="例如: Python, Unity, 鄭郁翰 (以逗號分隔)", fg_color=SURFACE, height=28)
        self.entry_hotwords.pack(side="left", fill="x", expand=True)
        attach_placeholder(self.entry_hotwords, self.hotwords_var, '（選填）例如：Python, Unity（以逗號分隔）')
        
        # New: Import Button for Hotwords
        self.btn_import_hotwords = ctk.CTkButton(self.hotwords_container, text="載入", width=45, height=28,
                                                **secondary_button_style(),
                                                command=self.load_hotwords_from_file)
        self.btn_import_hotwords.pack(side="left", padx=(5, 0))
        
        self.btn_help_hotwords = ctk.CTkButton(self.hotwords_container, text="?", width=28, height=28, 
                                                **secondary_button_style(),
                                                command=self.show_hotwords_help)
        self.btn_help_hotwords.pack(side="left", padx=(5, 0))
        
        self.entry_hotwords.bind("<FocusIn>", lambda e: self.show_temp_status("提示: 使用逗號分隔關鍵字，可大幅減少專有名詞的拼寫錯誤。"))

        # 進階設定折疊按鈕 (移除 Emoji)
        self.btn_toggle_adv = ctk.CTkButton(self.settings_frame, text="顯示進階設定", 
                                           **secondary_button_style(),
                                           command=self.toggle_advanced_settings, height=26)
        self.btn_toggle_adv.grid(row=5, column=0, columnspan=4, sticky="w", padx=15, pady=(2, 8))

        # Give each settings row the same breathing room while preserving
        # the existing controls, order, variables and callbacks.
        for control in (self.label_model, self.model_frame, self.label_device, self.combo_device,
                        self.label_fmt, self.combo_fmt, self.chk_frame,
                        self.label_prompt, self.prompt_container,
                        self.label_hotwords, self.hotwords_container):
            control.grid_configure(pady=(3, 4))

        # 進階設定面板：兩欄呈現，沿用設定卡片的捲動區，避免窄視窗截斷。
        self.adv_settings_frame = ctk.CTkFrame(self.settings_frame, fg_color=SURFACE, corner_radius=8,
                                            border_width=1, border_color=BORDER)
        self.adv_settings_frame.grid_remove() # 預設隱藏
        self.adv_settings_frame.grid_columnconfigure((0, 1), weight=1, uniform='advanced')
        
        # Checkboxes: two columns retain readable labels at high DPI.
        self.chk_word_ts = ctk.CTkCheckBox(self.adv_settings_frame, text="精準時間軸 (Word Timestamps)", variable=self.word_timestamps_var,
                                           font=ui_font(size=12), checkbox_width=18, checkbox_height=18)
        self.chk_word_ts.grid(row=0, column=0, padx=(12, 4), pady=(6, 3), sticky="w")
        
        self.chk_spacing = ctk.CTkCheckBox(self.adv_settings_frame, text="中英文自動加空格", variable=self.spacing_var,
                                           font=ui_font(size=12), checkbox_width=18, checkbox_height=18)
        self.chk_spacing.grid(row=0, column=1, padx=(4, 4), pady=(6, 3), sticky="w")
        
        self.chk_case_corr = ctk.CTkCheckBox(self.adv_settings_frame, text="專有名詞大小寫自動校正", variable=self.case_correction_var,
                                             font=ui_font(size=12), checkbox_width=18, checkbox_height=18)
        self.chk_case_corr.grid(row=1, column=0, padx=(12, 4), pady=3, sticky="w")
        
        self.chk_vad = ctk.CTkCheckBox(self.adv_settings_frame, text="VAD 靜音過濾", variable=self.vad_filter_var,
                                       font=ui_font(size=12), checkbox_width=18, checkbox_height=18)
        self.chk_vad.grid(row=1, column=1, padx=(4, 12), pady=3, sticky="w")
        
        # Parameters: separate machine/punctuation and sentence controls.
        self.chars_frame = ctk.CTkFrame(self.adv_settings_frame, fg_color="transparent")
        self.chars_frame.grid(row=2, column=0, padx=(12, 4), pady=(1, 3), sticky="ew")
        format_frame = ctk.CTkFrame(self.adv_settings_frame, fg_color="transparent")
        format_frame.grid(row=2, column=1, padx=(4, 12), pady=(1, 3), sticky="ew")
        menu_style = dict(fg_color=CARD, button_color=CARD, button_hover_color=BORDER)

        self.label_threads = ctk.CTkLabel(self.chars_frame, text="CPU 執行緒", font=ui_font(size=12))
        self.label_threads.grid(row=0, column=0, sticky="w", padx=(0, 4), pady=3)

        self.combo_threads = ctk.CTkOptionMenu(self.chars_frame, variable=self.cpu_threads_var,
                                               values=["1", "2", "4", "8", "16"], width=90, height=26, font=ui_font(size=12), **menu_style)
        self.combo_threads.grid(row=0, column=1, sticky="w", padx=(0, 12), pady=3)

        self.label_clean_punc = ctk.CTkLabel(format_frame, text="標點處理", font=ui_font(size=12))
        self.label_clean_punc.grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)

        clean_punc_values = list(self.clean_punc_mapping.values())
        self.combo_clean_punc = ctk.CTkOptionMenu(format_frame, variable=self.clean_punc_var,
                                                  values=clean_punc_values, width=146, height=26, font=ui_font(size=12), **menu_style)
        self.combo_clean_punc.grid(row=0, column=1, columnspan=2, sticky="w", pady=3)

        self.label_max_chars = ctk.CTkLabel(self.chars_frame, text="斷句策略", font=ui_font(size=12))
        self.label_max_chars.grid(row=1, column=0, sticky="w", padx=(0, 4), pady=3)

        self.label_strategy_desc = ctk.CTkLabel(self.chars_frame, text="自然語意與停頓", font=ui_font(size=12, weight="bold"))
        self.label_strategy_desc.grid(row=1, column=1, sticky="w", padx=(0, 10), pady=3)

        self.label_limit = ctk.CTkLabel(format_frame, text="防溢上限", font=ui_font(size=12))
        self.label_limit.grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)

        self.entry_max_chars = ctk.CTkEntry(format_frame, textvariable=self.max_chars_var, width=64, height=26, font=ui_font(size=12))
        self.entry_max_chars.grid(row=1, column=1, sticky="w", padx=(0, 4), pady=3)

        self.label_chars_hint = ctk.CTkLabel(format_frame, text="字", font=ui_font(size=11), text_color=MUTED)
        self.label_chars_hint.grid(row=1, column=2, sticky="w", pady=3)

        self.batch_frame = ctk.CTkFrame(self.adv_settings_frame, fg_color="transparent")
        self.batch_frame.grid(row=3, column=0, columnspan=2, sticky="ew", padx=12, pady=(2, 6))
        self.batch_frame.grid_columnconfigure(3, weight=1)
        self.chk_batch = ctk.CTkCheckBox(self.batch_frame, text="批次加速（試用）",
                                        variable=self.batch_acceleration_var, command=self.update_batch_controls,
                                        font=ui_font(size=12), checkbox_width=18, checkbox_height=18)
        self.chk_batch.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(self.batch_frame, text="批次大小", font=ui_font(size=12)).grid(row=0, column=1, padx=(8, 6))
        self.batch_size_display_var = ctk.StringVar()
        self.combo_batch_size = ctk.CTkOptionMenu(self.batch_frame, variable=self.batch_size_display_var,
                                                command=lambda value: self.batch_size_setting().set('auto' if value == '自動（建議）' else value),
                                                values=["自動（建議）", "2", "4", "8", "16", "32"], width=125, height=28,
                                                font=ui_font(size=12), state="disabled", **menu_style)
        self.combo_batch_size.grid(row=0, column=2, sticky="e")
        self.batch_hint = ctk.CTkLabel(self.batch_frame, text="", height=20, font=ui_font(size=12),
                                      text_color=MUTED, anchor="w", justify="left", wraplength=410)
        self.batch_hint.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(2, 0))
        wrap_to_width(self.batch_hint)
        for variable in (self.batch_acceleration_var, self.mlx_batch_var, self.device_var,
                         self.vad_filter_var, self.batch_size_var, self.mlx_batch_size_var):
            variable.trace_add('write', lambda *_: self.update_batch_controls())
        self.update_batch_controls()

        # Action Buttons
        self.action_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.action_frame.grid(row=2, column=0, sticky="ew", pady=(0, 6))

        self.btn_run = ctk.CTkButton(self.action_frame, text="開始產生字幕", command=self.start_thread,
                                     font=ui_font(size=14, weight="bold"), height=40)
        self.btn_run.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.btn_cancel = ctk.CTkButton(self.action_frame, text="取消", command=self.cancel_task,
                                        **secondary_button_style(), width=120,
                                        font=ui_font(size=14, weight="bold"), height=40, state="disabled")
        self.btn_cancel.pack(side="right")

        # Progress Bar Frame (兼顧特效與進度顯示)
        self.progress_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.progress_frame.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.progress_frame.grid_columnconfigure(0, weight=1)

        self.progressbar = SmoothProgressBar(self.progress_frame)
        self.progressbar.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        self.progressbar.set(0) # 0%
        
        self.progress_label = ctk.CTkLabel(self.progress_frame, text="0.0%", width=45, font=ui_font(size=12, weight="bold"))
        self.progress_label.grid(row=0, column=1, sticky="e")
        self.stage_label = ctk.CTkLabel(self.progress_frame, text="", anchor="w", justify="left",
                                       font=ui_font(size=11), text_color=MUTED, height=20)
        self.stage_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 0))
        self.stage_label.grid_remove()  # No blank extra row in the original idle layout.
        wrap_to_width(self.stage_label)

        # Log Area (自動伸縮展延，滿足需求 1)
        self.log_textbox = ctk.CTkTextbox(self.main_frame, height=96, border_width=1, border_color=BORDER,
                                        fg_color=CARD, font=ui_font(family="Consolas", size=12))
        self.log_textbox.grid(row=4, column=0, sticky="nsew", pady=(0, 4))
        self.log_textbox.configure(state="disabled")

        # --- 3. Footer Controls (Row 2) ---
        self.controls_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.controls_frame.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 10))
        self.controls_frame.grid_columnconfigure(0, weight=1) # Spacer spans

        # Left: Appearance Mode
        self.label_mode = ctk.CTkLabel(self.controls_frame, text="外觀", text_color=MUTED)
        self.label_mode.pack(side="left", padx=(0, 5))
        
        self.appearance_mode_optionemenu = ctk.CTkOptionMenu(self.controls_frame, values=["System", "Light", "Dark"],
                                                               command=self.change_appearance_mode_event, width=100)
        self.appearance_mode_optionemenu.pack(side="left")

        # Right: Storage & About Buttons
        self.btn_about = ctk.CTkButton(self.controls_frame, text="關於本程式", command=self.show_about,
                                       width=120, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"))
        self.btn_about.pack(side="right")

        self.btn_storage = ctk.CTkButton(self.controls_frame, text="模型儲存管理", command=self.show_storage_settings,
                                        width=120, fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"))
        self.btn_storage.pack(side="right", padx=(0, 10))

        self.btn_mcp = ctk.CTkButton(self.controls_frame, text="AI 工具連接", command=self.open_mcp_settings,
                                    width=110, fg_color="transparent", border_width=1,
                                    text_color=("gray10", "#DCE4EE"))
        self.btn_mcp.pack(side="right", padx=(0, 10))

        # --- 4. Status Bar (Row 3 - Bottom) ---
        self.status_frame = ctk.CTkFrame(self, height=24, corner_radius=0, fg_color=BACKGROUND)
        self.status_frame.grid(row=3, column=0, sticky="ew")
        self.status_frame.grid_columnconfigure(0, weight=1) # Status label expands

        # Left: Status
        self.status_label = ctk.CTkLabel(self.status_frame, text="就緒 - 請加入檔案", anchor="w", font=ui_font(size=12))
        self.status_label.grid(row=0, column=0, sticky="ew", padx=10)
        wrap_to_width(self.status_label)

        # Right: Credits
        self.credit_label = ctk.CTkLabel(self.status_frame, text="© 2026 鄭郁翰（Yu-Han Cheng）",
                                         font=ui_font(size=10), text_color=MUTED)
        self.credit_label.grid(row=0, column=1, sticky="e", padx=10)

        # 初始化模型下拉選單標籤
        self.refresh_model_menu()

    def _resize_message_area(self, event):
        # Keep settings scrollable on short screens. On taller screens only
        # reserve their natural content height, giving surplus space to logs.
        minimum = 60 if self.winfo_height() / self._get_window_scaling() < 640 else 96
        canvas = self.settings_frame._parent_canvas
        fixed = (self.main_frame.winfo_reqheight() - self.log_textbox.winfo_reqheight()
                 - canvas.winfo_reqheight())
        available = self.main_frame.winfo_height() - fixed - self.settings_frame.winfo_reqheight()
        height = max(minimum, int(available / self.log_textbox._get_widget_scaling()))
        if self.log_textbox.cget('height') != height:
            self.log_textbox.configure(height=height)

    def get_clean_model_name(self, raw_val=None):
        """從選單文字中取得乾淨的模型名稱 (例如從 'large-v3-turbo [已下載]' 取出 'large-v3-turbo')"""
        val = raw_val if raw_val is not None else self.model_var.get()
        if not val:
            return DEFAULT_MODEL
        return val.split()[0].strip()

    def refresh_model_menu(self, preferred_model=None):
        """根據本地快取狀態，刷新模型下拉選單標籤 (已下載 / 未下載)"""
        if preferred_model is None:
            current_clean = self.get_clean_model_name()
        else:
            current_clean = preferred_model.split()[0].strip()
        
        current_download_root = self.model_path_var.get().strip()
        if not current_download_root:
            current_download_root = None
        
        device = self.device_var.get().strip()
        try:
            direct_model = is_direct_model_directory(current_download_root)
        except OSError:
            direct_model = False  # Keep per-model access errors visible below.
        
        new_values = []
        matched_item = None
        
        for m in self.available_models:
            inspection = inspect_model_cache(m, download_root=current_download_root, device=device)
            status = {"ready": "已下載", "missing": "未下載", "incomplete": "下載未完成",
                      "unavailable": "無法讀取"}[inspection.state]
            if direct_model and inspection.state == "ready":
                status = "自備目錄"
            tag = f" [{status}]"
            item_label = f"{m}{tag}"
            new_values.append(item_label)
            if m == current_clean:
                matched_item = item_label
                
        if hasattr(self, 'combo_model'):
            self.combo_model.configure(values=new_values)
            if matched_item:
                self.model_var.set(matched_item)
            elif new_values:
                self.model_var.set(next((value for value in new_values if value.split()[0] == DEFAULT_MODEL), new_values[0]))
                
        self.update_download_button_state()

    def on_model_select(self, val):
        """當使用者切換模型下拉選單時觸發"""
        self.update_download_button_state()
        self.save_settings()

    def update_download_button_state(self):
        """根據目前選取的模型是否已下載，更新主介面按鈕文字與樣式"""
        if not hasattr(self, 'btn_download_model'):
            return
            
        clean_name = self.get_clean_model_name()
        current_download_root = self.model_path_var.get().strip() or None
        device = self.device_var.get().strip()
        
        inspection = inspect_model_cache(clean_name, download_root=current_download_root, device=device)
        is_dl = inspection.state == "ready"
        
        if self.is_running:
            return
            
        if is_dl:
            self.btn_download_model.configure(
                text="已就緒", 
                **secondary_button_style(),
                state="normal"
            )
        else:
            self.btn_download_model.configure(
                text=("檢查存取" if inspection.state == "unavailable" else
                      "繼續下載" if inspection.state == "incomplete" else "下載模型"),
                fg_color=ACCENT, hover_color=HOVER, text_color="white",
                state="normal"
            )

    def manual_download_model(self):
        """主介面手動預先下載模型"""
        if self.is_running or getattr(self, "_storage_current_target", None):
            messagebox.showwarning("提示", "目前已有任務正在執行中，請稍候再試。")
            return
            
        clean_name = self.get_clean_model_name()
        current_download_root = self.model_path_var.get().strip() or None
        device = self.device_var.get().strip()
        
        is_dl = check_model_downloaded(clean_name, download_root=current_download_root, device=device)
        if is_dl:
            if not messagebox.askyesno("重新下載確認", f"模型 [{clean_name}] 在本地已經存在。\n\n是否要重新下載並校驗檔案？"):
                return

        # 鎖定 UI 控制項
        self.is_running = True
        self.cancel_flag = False
        self.current_downloading_model = clean_name
        
        self.btn_run.configure(state="disabled")
        self.btn_add.configure(state="disabled")
        self._set_file_clear_state('disabled')
        self.btn_download_model.configure(state="disabled", text="下載中...")
        self.btn_cancel.configure(state="normal", text="取消下載")
        
        # 重設進度條與標籤
        self._target_progress = 0.0
        self._current_progress = 0.0
        if hasattr(self, 'progress_label'):
            self.progress_label.configure(text="0.0%")
        self.progressbar.set(0)
        
        self.status_label.configure(text=f"準備下載模型 [{clean_name}]...")
        self.log(f"\n==================================================")
        self.log(f"手動預先下載模型任務啟動: {clean_name}")
        self.log(f"運算單元: {device} | 儲存路徑: {current_download_root or '系統預設快取'}")
        
        def _worker():
            def _progress_cb(fraction, info_dict):
                pct = info_dict.get("percent", fraction * 100.0)
                downloaded_mb = info_dict.get("downloaded_mb", 0.0)
                total_mb = info_dict.get("total_mb", 0.0)
                speed_str = info_dict.get("speed_str", "--")
                eta_str = info_dict.get("eta_str", "--:--")
                
                status_text = f"正在下載模型 [{clean_name}]: {pct:.1f}% ({downloaded_mb:.1f} MB / {total_mb:.1f} MB) | 速度: {speed_str} | 預估剩餘: {eta_str}"
                
                def _update_ui():
                    self.progressbar.set(fraction)
                    if hasattr(self, 'progress_label'):
                        self.progress_label.configure(text=f"{pct:.1f}%")
                    self.status_label.configure(text=status_text)
                    
                self.after(0, _update_ui)
                
            try:
                download_model_with_progress(
                    clean_name,
                    download_root=current_download_root,
                    device=device,
                    log_callback=self.log,
                    progress_callback=_progress_cb,
                    cancel_check_callback=lambda: self.cancel_flag
                )
                
                def _on_success():
                    self.progressbar.set(1.0)
                    if hasattr(self, 'progress_label'):
                        self.progress_label.configure(text="100.0%")
                    self.status_label.configure(text=f"✅ 模型 [{clean_name}] 已成功下載並就緒！")
                    self.log(f"\n✅ 模型 [{clean_name}] 下載完成！現在您可以直接加入影音檔案開始轉錄。")
                    self.refresh_model_menu(preferred_model=clean_name)
                    messagebox.showinfo("下載完成", f"模型 [{clean_name}] 已成功下載完畢！\n隨時可以開始轉錄語音檔案。")
                self.after(0, _on_success)
                
            except InterruptedError:
                self.log(f"\n⚠️ 使用者已取消模型 [{clean_name}] 的下載。下次執行將自動斷點續傳。")
                def _on_cancel():
                    self.status_label.configure(text=f"模型 [{clean_name}] 下載已取消")
                    messagebox.showinfo("已取消", f"已取消模型 [{clean_name}] 的下載。\n下次再次點擊時將自動從中斷處繼續下載。")
                self.after(0, _on_cancel)
                
            except ModelCacheAccessError as access_error:
                self.log(f"\n⚠️ 模型快取無法存取：{access_error}")
                self.after(0, lambda err=access_error: self.show_model_cache_access_error(err))
            except CorruptedModelError as c_err:
                self.log(f"\n❌ 模型 [{clean_name}] 快取損毀: {c_err}")
                def _on_corrupted(err=c_err):
                    self.status_label.configure(text=f"快取損毀: {clean_name}")
                    if messagebox.askyesno("快取檔案損毀", f"{err}\n\n是否立即清除損毀快取並重新嘗試下載？"):
                        clear_ok, clear_msg = clear_model_cache(err.model_size, download_root=err.cache_dir, device=device)
                        self.log(f"快取清理: {clear_msg}")
                        if clear_ok:
                            self.manual_download_model()
                        else:
                            messagebox.showwarning("未清除快取", clear_msg, parent=self)
                self.after(0, _on_corrupted)
                
            except Exception as e:
                err_msg = str(e)
                self.log(f"\n❌ 模型 [{clean_name}] 下載失敗: {err_msg}")
                def _on_err(err=err_msg):
                    self.status_label.configure(text=f"下載失敗: {clean_name}")
                    title = "網路連線錯誤" if ("網路" in err or "下載" in err) else "下載失敗"
                    messagebox.showerror(title, err)
                self.after(0, _on_err)

                
            finally:
                self.is_running = False
                self.cancel_flag = False
                self.current_downloading_model = None
                def _cleanup():
                    self.progressbar.stop()
                    self.progressbar.set(0)
                    self._target_progress = 0.0
                    self._current_progress = 0.0
                    if hasattr(self, 'progress_label'):
                        self.progress_label.configure(text="0.0%")
                    self.btn_run.configure(state="normal")
                    self.btn_add.configure(state="normal")
                    self._set_file_clear_state('normal')
                    self.btn_cancel.configure(state="disabled", text="取消")
                    self.update_download_button_state()
                self.after(0, _cleanup)

        threading.Thread(target=_worker, daemon=True).start()

    def show_model_cache_access_error(self, error, parent=None):
        """Report access restrictions without offering destructive repair."""
        self.status_label.configure(text="模型暫時無法存取，原有快取已保留")
        target = parent if parent is not None and parent.winfo_exists() else self
        messagebox.showerror("模型快取無法存取", str(error), parent=target)

    def change_appearance_mode_event(self, new_appearance_mode: str):
        ctk.set_appearance_mode(new_appearance_mode)
        self.save_settings()

    def show_storage_settings(self):
        """顯示模型儲存路徑管理視窗 (含磁碟空間檢測與模型預先下載功能)"""
        # 避免重複開啟
        if hasattr(self, "storage_window") and self.storage_window is not None and self.storage_window.winfo_exists():
            self.storage_window.lift()
            self.storage_window.focus_force()
            return

        self.storage_window = create_smooth_toplevel(self)
        self.storage_window.title("模型儲存管理與預先下載")
        self.storage_window.resizable(True, True)
        self.storage_window.minsize(600, 360)
        
        # 套用 APP 圖標 (直接套用，消除 200ms 延遲標題列抖動)
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
        if os.path.exists(icon_path):
            try:
                self.storage_window.iconbitmap(icon_path)
            except Exception as e:
                print(f"Failed to set storage window icon: {e}")
        
        if platform.system() != "Darwin":
            self.storage_window.transient(self)
        
        # 狀態控制變數
        storage_cancel_flag = [False]
        is_downloading = [False]

        # Keep actions outside scrollable content, including when the window
        # manager caps the native height at high display scaling.
        body = ctk.CTkFrame(self.storage_window, fg_color="transparent")
        body.pack(fill="both", expand=True)
        content = AutoHideScrollableFrame(body, fg_color=BACKGROUND)
        content.pack(fill="both", expand=True)
        
        # 1. 標題與說明
        ctk.CTkLabel(content, text="模型快取與儲存管理", font=ui_font(size=18, weight="bold")).pack(pady=(15, 5))
        
        desc_text = (
            "Whisper 模型檔案較大 (約 75MB 至 3.1GB)，初次使用需自網路下載。\n"
            "您可以在此檢視各模型下載狀態、自訂儲存磁碟，或預先下載所需模型避免轉錄時久候。"
        )
        ctk.CTkLabel(content, text=desc_text, justify="left", wraplength=600, font=ui_font(size=12)).pack(padx=20, pady=(0, 10))

        # 2. 路徑與磁碟空間顯示區
        path_frame = ctk.CTkFrame(content)
        path_frame.pack(fill="x", padx=20, pady=5)
        
        path_header = ctk.CTkFrame(path_frame, fg_color="transparent")
        path_header.pack(fill="x", padx=15, pady=(8, 2))
        
        ctk.CTkLabel(path_header, text="目前模型儲存路徑:", font=ui_font(weight="bold")).pack(side="left")
        lbl_disk_free = ctk.CTkLabel(path_header, text="磁碟剩餘空間: 檢測中...", font=ui_font(size=11), text_color=MUTED)
        lbl_disk_free.pack(side="right")
        
        path_display = ctk.CTkEntry(path_frame, height=34, font=ui_font(size=12))
        path_display.pack(fill="x", padx=15, pady=5)
        
        def get_current_root():
            current_path = self.model_path_var.get().strip()
            return effective_model_cache_root(current_path or None)

        def update_path_and_disk():
            target_p = get_current_root()
            path_display.configure(state="normal")
            path_display.delete(0, "end")
            path_display.insert("end", os.path.abspath(target_p))
            path_display.configure(state="disabled")
            
            from transcriber import check_disk_space
            free_mb, _ = check_disk_space(target_p, 0)
            if free_mb >= 1024:
                lbl_disk_free.configure(text=f"磁碟可用空間: {free_mb / 1024:.1f} GB")
            else:
                lbl_disk_free.configure(text=f"磁碟可用空間: {free_mb:.0f} MB")

        update_path_and_disk()

        # 路徑變更按鈕區
        btn_path_frame = ctk.CTkFrame(path_frame, fg_color="transparent")
        btn_path_frame.pack(fill="x", padx=15, pady=(0, 10))
        
        def on_change():
            if is_downloading[0] or self.is_running or getattr(self, "_storage_current_target", None):
                messagebox.showwarning("提示", "正在下載模型中，請先等待下載完成或取消下載再更換路徑。", parent=self.storage_window)
                return
            self.browse_model_path()
            update_path_and_disk()
            refresh_models_list()

        ctk.CTkButton(btn_path_frame, text="更改路徑...", command=on_change, width=100, height=32, **secondary_button_style()).pack(side="left", padx=(0, 10))
        ctk.CTkButton(btn_path_frame, text="開啟資料夾", command=self.open_model_path, width=100, height=32, **secondary_button_style()).pack(side="left")

        # 3. 模型下載狀態清單
        list_frame = ctk.CTkFrame(content)
        list_frame.pack(fill="both", expand=True, padx=20, pady=10)
        
        ctk.CTkLabel(list_frame, text="本地模型清單 (點擊可立即預先下載)", font=ui_font(weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        models_scroll = ctk.CTkFrame(list_frame, height=1, fg_color="transparent")
        models_scroll.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        # 4. 底部下載進度區域
        dl_progress_frame = ctk.CTkFrame(self.storage_window, fg_color="transparent")
        dl_progress_frame.pack(side="bottom", fill="x", padx=20, pady=(0, 10), before=body)
        
        dl_status_label = ctk.CTkLabel(dl_progress_frame, text="就緒 - 點擊上方按鈕可預先下載模型", font=ui_font(size=12), anchor="w")
        dl_status_label.pack(fill="x", pady=(0, 4))
        
        dl_bar = ctk.CTkProgressBar(dl_progress_frame, height=12)
        dl_bar.pack(fill="x", pady=(0, 4))
        dl_bar.set(0)
        
        btn_dl_cancel = ctk.CTkButton(dl_progress_frame, text="取消下載", width=90, height=32, state="disabled", **secondary_button_style())
        btn_dl_cancel.pack(side="right")
        
        def cancel_download():
            if is_downloading[0]:
                storage_cancel_flag[0] = True
                dl_status_label.configure(text="正在取消下載...")
                btn_dl_cancel.configure(state="disabled")
                
        btn_dl_cancel.configure(command=cancel_download)

        # 渲染模型清單
        model_action_btns = {}
        model_status_labels = {}

        def refresh_models_list():
            for widget in models_scroll.winfo_children():
                widget.destroy()
            model_action_btns.clear()
            model_status_labels.clear()

            device = self.device_var.get().strip()
            download_root = self.model_path_var.get().strip() or None

            try:
                direct_model = is_direct_model_directory(download_root)
            except OSError:
                direct_model = False  # inspect_model_cache reports access errors per row.
            for m in self.available_models:
                row = ctk.CTkFrame(models_scroll, fg_color=SURFACE)
                row.pack(fill="x", pady=3, padx=5)
                row.grid_columnconfigure(0, weight=1)

                info = MODEL_INFO.get(m, {})
                desc = info.get("desc", m)
                approx_mb = info.get("approx_size_mb", 0)
                size_str = f"約 {approx_mb} MB" if approx_mb < 1000 else f"約 {approx_mb / 1000:.1f} GB"

                lbl_name = ctk.CTkLabel(row, text=m, font=ui_font(weight="bold", size=13), anchor="w")
                lbl_name.grid(row=0, column=0, sticky="ew", padx=12, pady=(6, 0))

                lbl_desc = ctk.CTkLabel(row, text=f"{desc}", font=ui_font(size=12), text_color=MUTED, anchor="w")
                lbl_desc.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))
                wrap_to_width(lbl_desc)

                # 檢查該模型是否目前正處於下載中 (主畫面預先下載、轉錄下載或本對話框下載)
                is_actively_downloading = (
                    getattr(self, "current_downloading_model", None) == m
                    or (is_downloading[0] and getattr(self, "_storage_current_target", None) == m)
                )

                if is_actively_downloading:
                    status_text = "下載中..."
                    status_color = ("#e67e22", "#f39c12")
                    lbl_st = ctk.CTkLabel(row, text=status_text, font=ui_font(size=12, weight="bold"), text_color=status_color, width=70)
                    lbl_st.grid(row=0, column=1, rowspan=2, padx=5, pady=6)
                    model_status_labels[m] = lbl_st

                    btn_act = ctk.CTkButton(row, text="下載中...", width=80, height=26, font=ui_font(size=11), fg_color="gray", state="disabled")
                    btn_act.grid(row=0, column=2, rowspan=2, padx=8, pady=6)
                    model_action_btns[m] = btn_act
                    continue

                inspection = inspect_model_cache(m, download_root=download_root, device=device)
                is_dl = inspection.state == "ready"
                
                status_text = {"ready": "已下載", "missing": "未下載", "incomplete": "下載未完成",
                               "unavailable": "無法讀取"}[inspection.state]
                if direct_model and is_dl:
                    status_text = "自備目錄"
                status_color = ("#1f8b4c", "#2ecc71") if is_dl else "gray"
                lbl_st = ctk.CTkLabel(row, text=status_text, font=ui_font(size=12, weight="bold"), text_color=status_color, width=70)
                lbl_st.grid(row=0, column=1, rowspan=2, padx=5, pady=6)
                model_status_labels[m] = lbl_st

                if direct_model and is_dl:
                    ctk.CTkLabel(row, text="自備模型，請自行管理", font=ui_font(size=11),
                                 text_color=MUTED).grid(row=0, column=2, columnspan=2, rowspan=2, padx=10)
                    continue
                if is_dl:
                    btn_del = ctk.CTkButton(
                        row, text="清除快取", width=65, height=26, font=ui_font(size=11),
                        fg_color="transparent", border_width=1, text_color=("gray20", "#DCE4EE")
                    )
                    btn_del.configure(command=lambda mod=m: delete_model_cache(mod))
                    btn_del.grid(row=0, column=3, rowspan=2, padx=(2, 10), pady=6)

                btn_text = ("重新下載" if is_dl else "檢查存取" if inspection.state == "unavailable"
                            else "繼續下載" if inspection.state == "incomplete" else "立即下載")
                btn_color = "gray" if is_dl else ("#1f538d", "#14375e")
                btn_act = ctk.CTkButton(row, text=btn_text, width=80, height=26, font=ui_font(size=11), fg_color=btn_color)
                btn_act.configure(command=lambda mod=m: start_download_model(mod))
                btn_act.grid(row=0, column=2, rowspan=2, padx=8, pady=6)
                model_action_btns[m] = btn_act

        def delete_model_cache(target_model):
            if is_downloading[0] or self.is_running or getattr(self, "_storage_current_target", None):
                messagebox.showwarning("提示", "目前正在進行下載，請稍候再清除。", parent=self.storage_window)
                return
            if messagebox.askyesno("清除快取確認", f"確定要清除模型 [{target_model}] 的本地快取檔案嗎？\n\n清除後可釋放硬碟空間，若日後需要使用可隨時重新下載。", parent=self.storage_window):
                download_root = self.model_path_var.get().strip() or None
                device = self.device_var.get().strip()
                ok, msg = clear_model_cache(target_model, download_root=download_root, device=device)
                if ok:
                    self.log(f"[快取管理] {msg}")
                    refresh_models_list()
                    update_path_and_disk()
                    self.refresh_model_menu()
                    messagebox.showinfo("成功", f"模型 [{target_model}] 快取已成功清除！", parent=self.storage_window)
                else:
                    messagebox.showerror("錯誤", f"清除快取失敗:\n{msg}", parent=self.storage_window)


        def start_download_model(target_model):
            if is_downloading[0] or self.is_running or getattr(self, "_storage_current_target", None):
                messagebox.showwarning("提示", "目前已有模型正在下載中，請等待完成或取消後再試。", parent=self.storage_window)
                return
            
            is_downloading[0] = True
            storage_cancel_flag[0] = False
            self._storage_current_target = target_model
            # Capture Tk values on the UI thread; keep this download bound to
            # the same backend and directory even if other settings change.
            device = self.device_var.get().strip()
            download_root = self.model_path_var.get().strip() or None
            btn_dl_cancel.configure(state="normal")
            
            refresh_models_list()

            dl_bar.set(0)
            dl_status_label.configure(text=f"正在準備下載模型 [{target_model}]...")
            self.log(f"--- 開始下載模型: {target_model} ---")

            def _dl_worker():
                def _progress_cb(fraction, info_dict):
                    pct = info_dict.get("percent", fraction * 100.0)
                    dl_mb = info_dict.get("downloaded_mb", 0.0)
                    tot_mb = info_dict.get("total_mb", 0.0)
                    sp = info_dict.get("speed_str", "--")
                    eta = info_dict.get("eta_str", "--:--")
                    msg = f"下載中 [{target_model}]: {pct:.1f}% ({dl_mb:.1f} MB / {tot_mb:.1f} MB) | 速度: {sp} | 剩餘: {eta}"
                    
                    def _update():
                        if self.storage_window.winfo_exists():
                            dl_bar.set(fraction)
                            dl_status_label.configure(text=msg)
                    self.after(0, _update)

                try:
                    download_model_with_progress(
                        target_model,
                        download_root=download_root,
                        device=device,
                        log_callback=self.log,
                        progress_callback=_progress_cb,
                        cancel_check_callback=lambda: storage_cancel_flag[0]
                    )
                    
                    def _on_success():
                        if self.storage_window.winfo_exists():
                            dl_bar.set(1.0)
                            dl_status_label.configure(text=f"✅ 模型 [{target_model}] 下載成功！")
                            refresh_models_list()
                            update_path_and_disk()
                            messagebox.showinfo("下載完成", f"模型 [{target_model}] 已成功下載並快取完畢！", parent=self.storage_window)
                        self.refresh_model_menu(preferred_model=target_model)
                    self.after(0, _on_success)

                except InterruptedError:
                    self.log(f"⚠️ 模型 [{target_model}] 下載已取消。")
                    def _on_cancel():
                        if self.storage_window.winfo_exists():
                            dl_bar.set(0)
                            dl_status_label.configure(text="已取消下載。支援斷點續傳。")
                    self.after(0, _on_cancel)

                except ModelCacheAccessError as access_error:
                    self.log(f"⚠️ 模型快取無法存取：{access_error}")
                    def _on_access_error(err=access_error):
                        if self.storage_window.winfo_exists():
                            dl_bar.set(0)
                            dl_status_label.configure(text="模型暫時無法存取，原有快取已保留")
                        self.show_model_cache_access_error(err, parent=self.storage_window)
                    self.after(0, _on_access_error)
                except Exception as e:
                    self.log(f"❌ 模型 [{target_model}] 下載失敗: {e}")
                    def _on_error(err=e):
                        if self.storage_window.winfo_exists():
                            dl_bar.set(0)
                            dl_status_label.configure(text=f"下載失敗: {err}")
                            messagebox.showerror("下載失敗", str(err), parent=self.storage_window)
                    self.after(0, _on_error)

                finally:
                    is_downloading[0] = False
                    storage_cancel_flag[0] = False
                    self._storage_current_target = None
                    def _cleanup():
                        if self.storage_window.winfo_exists():
                            btn_dl_cancel.configure(state="disabled")
                            refresh_models_list()
                    self.after(0, _cleanup)

            threading.Thread(target=_dl_worker, daemon=True).start()

        refresh_models_list()

        # 5. 底部關閉按鈕
        # Reserve the action area before the expanding list can consume it.
        footer = ctk.CTkFrame(self.storage_window, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=20, pady=(5, 15), before=dl_progress_frame)
        ctk.CTkButton(footer, text="完成 (Close)", command=self.storage_window.destroy,
                      width=120, height=40).pack()
        
        # 後台渲染完成後一次性置中並平滑呈現 (杜絕閃爍)
        center_and_smooth_show(self.storage_window, self, 660, 660, is_modal=True)


    def browse_model_path(self):
        directory = filedialog.askdirectory(title="選擇模型儲存路徑")
        if directory:
            self.model_path_var.set(directory)
            self.save_settings()
            self.refresh_model_menu()

    def open_model_path(self):
        path = effective_model_cache_root(self.model_path_var.get().strip() or None)
            
        if not os.path.exists(path):
            try:
                os.makedirs(path, exist_ok=True)
            except:
                messagebox.showerror("錯誤", f"路徑不存在且無法建立:\n{path}")
                return
        
        # 根據平台開啟資料夾
        if platform.system() == "Windows":
            os.startfile(path)
        elif platform.system() == "Darwin":
            import subprocess
            subprocess.Popen(["open", path])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", path])

    def batch_size_setting(self, device=None):
        return self.mlx_batch_size_var if (device or self.device_var.get()) in ('mlx', 'mps') else self.batch_size_var

    def selected_batch_size(self, device=None):
        value = self.batch_size_setting(device).get()
        return 'auto' if value == 'auto' else int(value)

    def update_batch_controls(self):
        """Only editable when enabled and actually supported by this backend."""
        mlx = self.device_var.get() in ('mlx', 'mps')
        variable = self.mlx_batch_var if mlx else self.batch_acceleration_var
        enabled = variable.get()
        vad = self.vad_filter_var.get()
        if self.chk_batch.cget('variable') is not variable:
            self.chk_batch.configure(variable=variable)
        choices = ['自動（建議）', '2', '4', '8']
        if not mlx:
            choices.extend(['16', '32'])
        value = self.batch_size_setting().get()
        self.batch_size_display_var.set('自動（建議）' if value == 'auto' else value)
        self.combo_batch_size.configure(values=choices, state='normal' if enabled and vad else 'disabled')
        if mlx and not enabled:
            hint = 'MLX 預設使用原生辨識。可勾選試用語音分段，速度與斷句會依教材而異。'
        elif not enabled:
            hint = '啟用後可調整批次大小。批次越大，需要的記憶體越多。'
        elif not vad:
            hint = '目前使用標準辨識。請先開啟語音活動偵測（VAD）才能使用批次加速。'
        elif value != 'auto':
            hint = f'每批最多 {value} 段。若記憶體不足，請減少批次大小或改用自動。'
        elif mlx:
            hint = 'MLX 依停頓與記憶體自動選擇。短片或連續講課優先使用原生辨識。'
        else:
            hint = '依可用記憶體自動調整批次大小。可在下方訊息查看實際使用的設定。'
        self.batch_hint.configure(text=hint)

    def load_settings(self):
        """從 config.json 載入設定"""
        if not os.path.exists(self.config_file):
            return
            
        try:
            config = read_settings(self.config_file)
                
            if "model" in config:
                clean_m = config["model"].split()[0].strip()
                self.model_var.set(clean_m)
            if "device" in config: self.device_var.set(config["device"])
            if "format" in config: self.format_var.set(config["format"])
            if "zh_tw" in config: self.zh_tw_var.set(config["zh_tw"])
            if "translate_en" in config: self.translate_en_var.set(config["translate_en"])
            self.batch_acceleration_var.set(config.get('batch_acceleration', True) is True)
            self.mlx_batch_var.set(config.get('mlx_batch_acceleration') is True)
            mlx_size = config.get('mlx_batch_size')
            self.mlx_batch_size_var.set(str(mlx_size) if type(mlx_size) is int and mlx_size in (2,4,8) else 'auto')
            saved_size = config.get('batch_size', 'auto')
            self.batch_size_var.set(str(saved_size) if type(saved_size) is int and saved_size in (2,4,8,16,32) else 'auto')
            saved_threads = str(config.get('cpu_threads', '4'))
            self.cpu_threads_var.set(saved_threads if saved_threads in ('1', '2', '4', '8', '16') else '4')
            if "max_chars" in config:
                val = str(config["max_chars"])
                try:
                    if int(val) < 25: val = "35"
                except:
                    val = "35"
                self.max_chars_var.set(val)
            if "hotwords" in config: self.hotwords_var.set(config["hotwords"])
            if "prompt" in config: self.prompt_var.set(config["prompt"])
            if "model_path" in config:
                saved_path = config["model_path"].strip()
                if saved_path:
                    drive, _ = os.path.splitdrive(saved_path)
                    if drive and not os.path.exists(drive):
                        print(f"DEBUG: Saved model drive '{drive}' does not exist. Fallback to default.")
                        self.model_path_var.set("") # 回退至預設系統快取
                        self.after(500, lambda d=drive: self.show_temp_status(f"注意: 原設定磁碟 {d} 未連接，已自動使用預設模型路徑。"))
                    else:
                        self.model_path_var.set(saved_path)

            if "appearance_mode" in config: 
                ctk.set_appearance_mode(config["appearance_mode"])
                # 更新下拉選單顯示 (如果有)
                if hasattr(self, 'appearance_mode_optionemenu'):
                    self.appearance_mode_optionemenu.set(config["appearance_mode"])
        except Exception as e:
            print(f"DEBUG: Failed to load config: {e}")

    def save_settings(self):
        """將目前設定儲存至 config.json"""
        config = {
            "model": self.get_clean_model_name(),
            "device": self.device_var.get(),
            "format": self.format_var.get(),
            "zh_tw": self.zh_tw_var.get(),
            "translate_en": self.translate_en_var.get(),
            "batch_acceleration": self.batch_acceleration_var.get(),
            "mlx_batch_acceleration": self.mlx_batch_var.get(),
            "batch_size": self.selected_batch_size('cpu'),
            "mlx_batch_size": self.selected_batch_size('mlx'),
            "cpu_threads": self.cpu_threads_var.get(),
            "max_chars": self.max_chars_var.get(),
            "hotwords": self.hotwords_var.get(),
            "prompt": self.prompt_var.get(),
            "model_path": self.model_path_var.get(),
            "appearance_mode": ctk.get_appearance_mode()
        }
        try:
            write_settings(self.config_file, config)
        except Exception as e:
            print(f"DEBUG: Failed to save config: {e}")

    def show_prompt_help(self):
        help_msg = (
            "【自訂前導提示詞 (Initial Prompt) 使用說明】\n\n"
            "前導提示詞是在語音辨識開始前，提供給 Whisper 模型的「上下文提示或開場語境」。\n\n"
            "1. 運作原理：\n"
            "   Whisper 會將這段文字作為開端，藉此推論影音的語境、行業主題、文風語氣或標點風格。\n\n"
            "2. 適用場景：\n"
            "   • 特定領域演講/課程：例如「這是一場關於機器學習與 Python 資料科學的線上教學。」\n"
            "   • 訪談對話風格：例如「以下是主持人與來賓關於全球科技趨勢的深度訪談。」\n"
            "   • 多語種或專有名詞情境：引導模型建立正確的詞彙理解方向。\n\n"
            "3. 與「專有名詞 (Hotwords)」的差異：\n"
            "   • 前導提示詞：適合「完整語意句子」，奠定整篇語境與文風風格。\n"
            "   • 專有名詞：適合「以逗號分隔的特定單詞/人名/術語」，協助模型辨識這些詞彙。\n"
            "   • 兩者可同時搭配使用，達到最佳的轉錄精準度！\n\n"
            "4. 注意事項：\n"
            "   • 請保持精簡扼要（建議 1~3 句話以內），避免填寫過長造成注意力分散。\n"
            "   • 若有勾選「強制繁體中文」，系統會自動將繁中引導語與您的自訂提示詞完美融合。"
        )
        parent = self.about_window if (hasattr(self, 'about_window') and self.about_window is not None and self.about_window.winfo_exists()) else self
        self.after(100, lambda: messagebox.showinfo("功能說明: 自訂前導提示詞", help_msg, parent=parent))

    def show_hotwords_help(self):
        help_msg = (
            "【專有名詞 (Hotwords) 使用說明】\n\n"
            "這個功能可以幫助模型更精準地辨識專用術語、人名或品牌名。\n\n"
            "1. 如何輸入：在欄位中輸入詞彙，並使用「半型逗號 (,)」或「全型逗號 (，)」隔開。\n"
            "   例如：Python, TensorFlow, 鄭郁翰\n\n"
            "2. 適用場景：教學影片中的程式名、公司名稱、或是錄音品質較差時的關鍵字。\n\n"
            "3. 注意事項：請勿輸入過長的整段句子，這會導致模型產生幻覺輸出。"
        )
        # 修正：優先使用關於視窗做為父視窗，若無則使用主視窗
        parent = self.about_window if (hasattr(self, 'about_window') and self.about_window is not None and self.about_window.winfo_exists()) else self
        self.after(100, lambda: messagebox.showinfo("功能說明: 專有名詞", help_msg, parent=parent))

    def load_hotwords_from_file(self):
        """從文字檔匯入熱詞"""
        file_path = filedialog.askopenfilename(
            filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")],
            title="選擇專有名詞清單檔 (每行一個詞或以逗號分隔)"
        )
        if not file_path:
            return
            
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
                
            # 分割邏輯：支援換行或逗號
            import re
            words = [w.strip() for w in re.split(r'[,\n，]', content) if w.strip()]
            
            if not words:
                messagebox.showwarning("匯入提示", "選取的檔案中沒有偵測到有效的詞彙。")
                return
                
            # 與現有的熱詞合併
            existing_words = [w.strip() for w in re.split(r'[,\n，]', self.hotwords_var.get()) if w.strip()]
            
            # 使用 set 去重但保持基本順序的邏輯
            new_list = existing_words.copy()
            for w in words:
                if w not in new_list:
                    new_list.append(w)
            
            result_str = ", ".join(new_list)
            self.hotwords_var.set(result_str)
            self.log(f"成功從檔案匯入 {len(words)} 個專有名詞。")
            self.show_temp_status(f"已匯入 {len(words)} 個專有名詞")
            
        except Exception as e:
            messagebox.showerror("匯入失敗", f"讀取專有名詞檔案時發生錯誤：\n{e}")

    def check_for_updates(self, manual=False):
        """檢查 GitHub 上是否有新版本
        manual: 若為 True，則在無更新時也會提示「已是最新版本」
        """
        if manual and hasattr(self, 'btn_manual_update'):
            self.btn_manual_update.configure(state="disabled", text="檢查中...")

        current_version = get_version()
        url = UPDATE_API + "releases/latest"
        
        try:
            import urllib.request
            import json
            import re
            
            # 建立請求，增加 User-Agent 避免被 GitHub 拒絕
            req = urllib.request.Request(url, headers={'User-Agent': 'SubtitleTranscriber-Updater'})
            with safe_urlopen(req, timeout=5) as response:
                data = _update_json(response)
                tag_name = data.get("tag_name") or ""
                match = re.fullmatch(r"v?([0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8})", tag_name)
                if not match or data.get("draft") or data.get("prerelease"):
                    if manual:
                        messagebox.showinfo("檢查結果", "暫時無法取得正式版本資訊。", parent=getattr(self, 'about_window', self))
                    return
                latest_version = match[1]
                if tuple(map(int, latest_version.split('.'))) > tuple(map(int, current_version.split('.'))):
                    release_url = UPDATE_PAGE
                    body = (data.get("body") or "").strip()
                    
                    # 智慧 Fallback：若 GitHub Release 未填寫 description (body 為空/None)
                    # 自動透過 Commit API 取得該版本對應之 Commit Message (使用者撰寫之詳細更新說明)
                    if not body:
                        try:
                            commit_url = UPDATE_API + "commits/" + tag_name
                            c_req = urllib.request.Request(commit_url, headers={'User-Agent': 'SubtitleTranscriber-Updater'})
                            with safe_urlopen(c_req, timeout=5) as c_resp:
                                c_data = _update_json(c_resp)
                                c_msg = (c_data.get("commit", {}).get("message") or "").strip()
                                if c_msg:
                                    body = c_msg
                        except Exception as e_commit:
                            print(f"Fallback fetch commit message warning: {e_commit}")
                            
                    if not body:
                        body = "無更新說明"
                    
                    # 彈出提示
                    target_parent = getattr(self, 'about_window', self)
                    self.after(500 if manual else 2000, lambda: self.show_update_dialog(latest_version, release_url, body, parent=target_parent))
                elif manual:
                    messagebox.showinfo("檢查結果", f"目前已是最新版本 (v{current_version})", parent=getattr(self, 'about_window', self))
                    
        except Exception as e:
            msg = f"更新檢查失敗: {e}"
            if "404" in str(e):
                msg = "尚未在 GitHub 建立 Release (404)"
            
            if manual:
                messagebox.showerror("檢查失敗", f"無法連線至 GitHub 檢查更新：\n{msg}", parent=getattr(self, 'about_window', self))
            else:
                self.after(3000, lambda: self.status_label.configure(text=msg))
        finally:
            if manual and hasattr(self, 'btn_manual_update'):
                self.btn_manual_update.configure(state="normal", text="檢查更新")

    def show_update_dialog(self, latest_version, url, body, parent=None):
        """顯示更新提示視窗"""
        parent = parent if parent else self
        safe_body = body.strip() if body else "無更新說明"
        if len(safe_body) > 600:
            display_body = safe_body[:600] + "\n..."
        else:
            display_body = safe_body
            
        msg = f"發現新版本：v{latest_version}\n目前版本：v{get_version()}\n\n是否要前往下載新版本？\n\n【更新說明】\n{display_body}"
        if messagebox.askyesno("軟體更新提示", msg, parent=parent):
            webbrowser.open_new(UPDATE_PAGE)

    def on_check_zhtw(self):
        if self.zh_tw_var.get() and self.translate_en_var.get():
            self.show_temp_status("注意: 若勾選「翻譯成英文」，則「強制繁體中文」將無效。")
        else:
            self.show_temp_status("提示: 勾選「強制繁體中文」可避免出現簡體字。")

    def show_temp_status(self, msg, duration=3000):
        current_status = self.status_label.cget("text")
        self.status_label.configure(text=msg)
        self.after(duration, lambda: self.status_label.configure(text=current_status))

    def on_check_trans(self):
        self.on_check_zhtw()

    def show_about(self):
        # 避免重複開啟關於視窗
        if hasattr(self, "about_window") and self.about_window is not None and self.about_window.winfo_exists():
            self.about_window.lift()
            self.about_window.focus_force()
            return

        # Create a new Toplevel window
        self.about_window = create_smooth_toplevel(self)
        self.about_window.title("關於本程式")
        self.about_window.resizable(False, False)
        
        # 套用 APP 圖標 (直接套用，消除 200ms 延遲標題列抖動)
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
        if os.path.exists(icon_path):
            try:
                self.about_window.iconbitmap(icon_path)
            except Exception as e:
                print(f"Failed to set about window icon: {e}")
        
        if platform.system() != "Darwin":
            self.about_window.transient(self)
            
        # Bind local variable for compatibility with the rest of the layout logic
        about_window = self.about_window
        
        # Helper for clickable links
        def create_link(parent, text, url):
            link = ctk.CTkLabel(parent, text=text, text_color=("#0078d7", "#4da3ff"), cursor="hand2")
            link.bind("<Button-1>", lambda e: webbrowser.open_new(url))
            return link

        # Main Scrollable Frame
        scroll_frame = AutoHideScrollableFrame(about_window, fg_color=BACKGROUND)
        scroll_frame.pack(fill="both", expand=True, padx=10, pady=10)

        # Title
        ctk.CTkLabel(scroll_frame, text="Video to Subtitle", font=ui_font(size=24, weight="bold")).pack(pady=(10, 0))
        ctk.CTkLabel(scroll_frame, text="本地語音轉字幕 · 校對與分享", text_color=MUTED).pack(pady=(0, 6))
        
        version_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        version_frame.pack(pady=(0, 20))
        
        ctk.CTkLabel(version_frame, text=f"Version {get_version()}").pack(side="left", padx=5)
        
        self.btn_manual_update = ctk.CTkButton(version_frame, text="檢查更新", width=80, height=24, 
                                              font=ui_font(size=11),
                                              command=lambda: self.check_for_updates(manual=True))
        self.btn_manual_update.pack(side="left", padx=5)

        # --- Developer Info Section ---
        dev_frame = ctk.CTkFrame(scroll_frame)
        dev_frame.pack(fill="x", pady=10)
        
        ctk.CTkLabel(dev_frame, text="開發與聯絡", font=ui_font(weight="bold")).pack(pady=5)
        ctk.CTkLabel(dev_frame, text="鄭郁翰 (Yu-Han Cheng)").pack()
        ctk.CTkLabel(dev_frame, text="E-mail: kaoshou@gmail.com").pack()
        
        # GitHub Link
        create_link(dev_frame, "GitHub 專案與使用說明 ↗", "https://github.com/kaoshou/Video-to-Subtitle/").pack(pady=5)

        # --- Open Source Section ---
        os_frame = ctk.CTkFrame(scroll_frame)
        os_frame.pack(fill="x", pady=10)
        
        ctk.CTkLabel(os_frame, text="開源專案與授權", font=ui_font(weight="bold")).pack(pady=(10, 5))
        ctk.CTkLabel(os_frame, text="本軟體使用以下開源專案：", font=ui_font(size=12)).pack(pady=(0, 10))

        # List of libraries
        from third_party import COMPONENTS
        libs = COMPONENTS

        for name, license_, url in libs:
            item_frame = ctk.CTkFrame(os_frame, fg_color="transparent")
            item_frame.pack(fill="x", pady=2)
            title_text = f"• {name} ({license_})" if license_ else f"• {name}"
            label = ctk.CTkLabel(item_frame, text=title_text, font=ui_font(weight="bold"),
                                anchor='w', justify='left', width=1, height=1)
            label.pack(fill='x', padx=20)
            wrap_to_width(label)
            create_link(item_frame, "查看專案與授權 ↗", url).pack(anchor="w", padx=40)
        ctk.CTkButton(os_frame, text='完整第三方授權說明', command=self.show_third_party_notices,
                      **secondary_button_style()).pack(pady=12)

        # Close Button
        ctk.CTkButton(about_window, text="關閉", command=about_window.destroy, width=100).pack(pady=10)
        
        # 後台渲染完成後一次性置中並平滑呈現 (杜絕閃爍)
        center_and_smooth_show(self.about_window, self, 500, 600, is_modal=True)

    def show_third_party_notices(self):
        parent = self.about_window if getattr(self, 'about_window', None) is not None else self
        top = create_smooth_toplevel(parent)
        top.title('第三方元件與授權聲明')
        text = ctk.CTkTextbox(top, wrap='word', font=ui_font(size=13))
        text.pack(fill='both', expand=True, padx=16, pady=16)
        root = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))
        text.insert('1.0', (root / 'THIRD_PARTY_NOTICES.md').read_text(encoding='utf-8'))
        text.configure(state='disabled')
        ctk.CTkButton(top, text='關閉', command=top.destroy, **secondary_button_style()).pack(pady=(0, 12))
        center_and_smooth_show(top, parent, 720, 600, is_modal=False)

    def log(self, msg):
        def _update():
            try:
                if not self.winfo_exists():
                    return
                self.log_textbox.configure(state="normal")
                self.log_textbox.insert("end", msg + "\n")
                self.log_textbox.see("end")
                self.log_textbox.configure(state="disabled")
                if not self._stage_active:
                    self.status_label.configure(text=msg)
            except Exception:
                pass
        try:
            self.after(0, _update)
        except Exception:
            pass

    def _begin_stage_tracking(self):
        self._stop_stage_tracking()
        self.stage_label.grid()
        self._stage_token += 1
        token = self._stage_token
        self._stage_active = True
        self._stage_started = self._stage_changed = time.monotonic()
        self._stage_name = 'model'
        self._stage_detail = ''
        self._stage_tick = None
        self._poll_stage_tracking(token)
        return token

    def _stop_stage_tracking(self):
        self._stage_active = False
        self._stage_token += 1
        timer = getattr(self, '_stage_tick', None)
        if timer:
            self.after_cancel(timer)
        self._stage_tick = None

    def queue_stage(self, token, stage, detail=''):
        # A worker writes plain data only; the main thread owns every Tk call.
        self._stage_events.put((token, stage, detail))

    def _poll_stage_tracking(self, token):
        if token != self._stage_token or not self._stage_active or not self.winfo_exists():
            return
        if self._stage_tick:
            self.after_cancel(self._stage_tick)
            self._stage_tick = None
        now = time.monotonic()
        progress = None
        while True:
            try:
                event_token, stage, detail = self._stage_events.get_nowait()
            except queue.Empty:
                break
            if event_token != token:
                continue
            if stage == 'progress':
                progress = detail
                continue
            if stage == 'review':
                path, evidence = detail
                self._review_by_path[os.path.abspath(path)] = evidence
                continue
            if stage == 'terminal':
                self._stage_active = False
                stage = detail
                detail = ''
            if stage != self._stage_name:
                self._stage_changed = now
                self._stage_name = stage
                if self._stage_active and stage in ('model', 'audio', 'recognition', 'retry'):
                    progress = None
                    self.progressbar.start()
                    self.progress_label.configure(text='處理中')
            self._stage_detail = detail
        if progress is not None and (self._stage_active or self._stage_name == 'complete'):
            self.progressbar.stop()
            self.progressbar.set(progress)
            self.progress_label.configure(text=f'{progress * 100:.1f}%')
        labels = {'model': '模型準備', 'audio': '音訊準備', 'recognition': '語音辨識／串流整理',
                  'output': '字幕整理與儲存', 'retry': '調整設定並重試', 'complete': '已完成',
                  'cancelled': '已取消', 'failed': '處理失敗'}
        def clock(seconds):
            seconds = max(0, int(seconds))
            return f'{seconds // 60:02d}:{seconds % 60:02d}'
        label = labels.get(self._stage_name, self._stage_name)
        self.stage_label.configure(text=f'{label} · 階段 {clock(now - self._stage_changed)} · 總耗時 {clock(now - self._stage_started)}'
                                   + (f' · {self._stage_detail}' if self._stage_detail else ''))
        self.status_label.configure(text=label)
        if self._stage_active:
            self._stage_tick = self.after(250, lambda: self._poll_stage_tracking(token))
        else:
            self.progressbar.stop()

    def browse_file(self):
        try:
            # 支援所有媒體副檔名以及 EverCam 設定檔 (*.js)
            media_patterns = " ".join([f"*{ext}" for ext in sorted(SUPPORTED_EXTENSIONS)])
            filenames = filedialog.askopenfilenames(
                parent=self,
                title="選擇要轉錄的影音檔案或 EverCam 課程",
                filetypes=[
                    ("影音媒體與 EverCam 專案", f"{media_patterns} *.js"),
                    ("所有檔案", "*.*")
                ]
            )
            if filenames:
                self.add_files_from_paths(filenames)
        except Exception as e:
            # 降級相容機制：若系統 dialog 參數異常，回退至最安全的無過濾模式
            try:
                filenames = filedialog.askopenfilenames(
                    parent=self,
                    title="選擇要轉錄的檔案"
                )
                if filenames:
                    self.add_files_from_paths(filenames)
            except Exception:
                pass

    def clear_files(self):
        self.file_list = []
        self.update_file_list_ui()
        self.status_label.configure(text="清單已清除")

    def cancel_task(self):
        if self.is_running:
            action_desc = "下載" if "下載" in self.btn_cancel.cget("text") else "轉錄"
            if messagebox.askyesno("取消確認", f"確定要停止目前的{action_desc}任務嗎？"):
                self.cancel_flag = True
                self.btn_cancel.configure(text="正在停止...", state="disabled")

    def start_thread(self):
        if self.is_running: return
        if getattr(self, "_storage_current_target", None):
            messagebox.showwarning("提示", "目前正在下載模型，請等待完成或取消後再開始轉錄。")
            return
        if not self.file_list:
            messagebox.showerror(
                "錯誤", 
                "請先加入至少一個影片檔案！\n\n"
                "提示：若您想先下載模型，可直接點選「準確度」旁的「下載模型」按鈕進行預先下載。"
            )
            return

        self.is_running = True
        self.cancel_flag = False
        self.btn_run.configure(state="disabled")
        self.btn_add.configure(state="disabled") # 執行中不給加檔案
        self._set_file_clear_state('disabled')
        if hasattr(self, 'btn_download_model'):
            self.btn_download_model.configure(state="disabled")
        self.btn_cancel.configure(state="normal", text="取消")
        
        self.save_settings() # 開始轉錄前先儲存設定
        
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("0.0", "end")
        self.log_textbox.configure(state="disabled")
        
        self._target_progress = 0.0
        self._current_progress = 0.0
        if hasattr(self, 'progress_label'):
            self.progress_label.configure(text="0.0%")
        self.progressbar.start()

        token = self._begin_stage_tracking()
        thread = threading.Thread(target=self.process_batch, args=(token,))
        thread.daemon = True
        thread.start()

    def process_batch(self, stage_token=None):
        stage_token = self._stage_token if stage_token is None else stage_token
        outcome = 'failed'
        inference_batch = None
        try:
            model_size = self.get_clean_model_name()
            device = self.device_var.get()
            output_fmt = self.format_var.get()
            compute_type = "int8" if device == "cpu" else "float16"
            try:
                threads_count = int(self.cpu_threads_var.get())
            except (ValueError, TypeError):
                threads_count = 4
            
            use_zh_tw = self.zh_tw_var.get()
            translate_to_en = self.translate_en_var.get()
            user_prompt = self.prompt_var.get().strip()
            
            task = "translate" if translate_to_en else "transcribe"
            if use_zh_tw and not translate_to_en:
                # Preflight before downloading/loading a model for the whole batch.
                require_traditional_converter()
                if user_prompt:
                    # 智慧融合：繁中前導引導句 + 使用者自訂提示詞
                    initial_prompt = f"以下是使用台灣繁體中文撰寫的字幕。{user_prompt}"
                else:
                    initial_prompt = "以下是使用台灣繁體中文撰寫的字幕。"
            else:
                initial_prompt = user_prompt if user_prompt else None
            
            try:
                user_max_chars = int(self.max_chars_var.get())
                if user_max_chars < 25: user_max_chars = 35
            except:
                user_max_chars = 35
                
            hotwords = self.hotwords_var.get().strip()

            # 若使用 macOS MLX 模式，檢查外部 FFmpeg 狀態 (若無則自動啟用內建 PyAV 原生音訊解碼)
            if device in ["mps", "mlx"]:
                avail, ffmpeg_path, _ = check_ffmpeg_available()
                if not avail:
                    self.log("💡 提示: 系統未偵測到外部 FFmpeg，已自動啟用內建 PyAV 原生音訊解碼核心。")
                else:
                    self.log(f"💡 提示: 偵測到系統 FFmpeg ({ffmpeg_path})。")

            self.log(f"--- 批次任務開始: 共 {len(self.file_list)} 個檔案 (斷句策略: 自然語意與停頓, 防溢出上限: {user_max_chars} 字) ---")
            
            # --- 初始化轉錄核心與模型載入 (含錯誤處理) ---
            # 先嘗試用預設路徑 (系統緩存)
            # 若發生權限錯誤，詢問使用者是否改用本地 ./models 目錄
            
            current_download_root = self.model_path_var.get().strip()
            if not current_download_root: current_download_root = None

            from mcp_inference import InferenceBatch, ProcessTranscriber
            inference_batch = InferenceBatch(self)
            # The shared lock is already held during the final policy read.
            # Direct mode preserves all existing intra-GUI model reuse.
            if inference_batch.use_proxy:
                engine_class = ProcessTranscriber
            else:
                inference_batch.retain_direct()
                engine_class = SubtitleTranscriber

            def make_engine(model_size, device, compute_type, **options):
                previous = self.transcriber
                if isinstance(previous, ProcessTranscriber):
                    previous.close()
                if inference_batch.use_proxy:
                    options['state_path'] = inference_batch.state.path
                return engine_class(model_size, device, compute_type, **options)
            
            # 建立或更新實例
            if not self.transcriber:
                self.transcriber = make_engine(model_size, device, compute_type, download_root=current_download_root, cpu_threads=threads_count)
            else:
                 # 若參數變更，重新建立
                if (self.transcriber.model_size != model_size or 
                    self.transcriber.device != device or 
                    getattr(self.transcriber, 'download_root', None) != current_download_root or
                    self.transcriber.cpu_threads != threads_count):
                     self.transcriber = make_engine(model_size, device, compute_type, download_root=current_download_root, cpu_threads=threads_count)

            # 定義模型下載專用即時進度回呼
            def on_download_progress(fraction, info_dict):
                pct = info_dict.get("percent", fraction * 100.0)
                downloaded_mb = info_dict.get("downloaded_mb", 0.0)
                total_mb = info_dict.get("total_mb", 0.0)
                speed_str = info_dict.get("speed_str", "--")
                eta_str = info_dict.get("eta_str", "--:--")
                
                status_text = f"正在下載模型 [{model_size}]: {pct:.1f}% ({downloaded_mb:.1f} MB / {total_mb:.1f} MB) | 速度: {speed_str} | 預估剩餘: {eta_str}"
                
                def _update_ui():
                    self.progressbar.set(fraction)
                    if hasattr(self, 'progress_label'):
                        self.progress_label.configure(text=f"{pct:.1f}%")
                    self.status_label.configure(text=status_text)
                    
                self.after(0, _update_ui)

            # 嘗試載入模型
            try:
                self.current_downloading_model = model_size
                self.transcriber.load_model(
                    log_callback=self.log,
                    progress_callback=on_download_progress,
                    cancel_check_callback=lambda: self.cancel_flag
                )
                self.current_downloading_model = None
                
                def _on_model_ready():
                    self.progressbar.set(0)
                    if hasattr(self, 'progress_label'):
                        self.progress_label.configure(text="0.0%")
                    self.status_label.configure(text=f"模型 [{model_size}] 載入完成，準備開始轉錄...")
                    self.refresh_model_menu()
                self.after(0, _on_model_ready)
                
            except InterruptedError:
                self.log("\n⚠️ 模型下載已被手動取消。下次執行支援斷點續傳。")
                self.after(0, lambda: messagebox.showinfo("已取消", "模型下載任務已取消。\n\n本程式支援斷點續傳，下次再次點擊時，將自動從上次進度繼續下載。"))
                return
            except ModelCacheAccessError as access_error:
                self.log(f"\n⚠️ 模型快取無法存取：{access_error}")
                self.after(0, lambda err=access_error: self.show_model_cache_access_error(err))
                return
            except CorruptedModelError as c_err:
                self.log(f"\n❌ 模型快取檔案損毀: {c_err}")
                def _handle_corrupted(err=c_err):
                    if messagebox.askyesno("模型快取損毀", f"{err}\n\n是否立即自動為您清除損毀快取並重新下載？"):
                        clear_ok, clear_msg = clear_model_cache(err.model_size, download_root=err.cache_dir, device=device)
                        self.log(f"快取清理結果: {clear_msg}")
                        if clear_ok:
                            messagebox.showinfo("已清理快取", "損毀的快取檔案已清除！\n請再次點擊「開始轉錄」即可重新下載並轉錄。")
                            self.refresh_model_menu(preferred_model=err.model_size)
                        else:
                            messagebox.showwarning("未清除快取", clear_msg, parent=self)
                self.after(0, _handle_corrupted)
                return
            except Exception as e:
                error_str = str(e).lower()

                # 若為 Apple MLX 模組在當前 macOS 環境下載入異常，自動無縫切換至 CPU 模式繼續轉錄！
                # 徹底消滅要求使用者打開終端機執行 pip 的冷冰冰彈窗，真正實現「簡單使用，不需額外安裝任何東西」！
                if device in ["mps", "mlx"] and ("mlx" in error_str or "apple mlx" in error_str or "dylib" in error_str or "metal" in error_str):
                    self.log(f"\n⚠️ 提示: 本機系統環境載入 Apple MLX 模組遇到限制: {e}")
                    self.log("💡 系統已自動為您無縫切換至內建高效 CPU 核心進行轉錄，無需任何手動安裝！")
                    device = "cpu"
                    compute_type = "int8"
                    self.after(0, lambda: self.device_var.set("cpu"))
                    try:
                        self.transcriber = make_engine(model_size, device, compute_type, download_root=current_download_root, cpu_threads=threads_count)
                        self.transcriber.load_model(
                            log_callback=self.log,
                            progress_callback=on_download_progress,
                            cancel_check_callback=lambda: self.cancel_flag
                        )
                        self.current_downloading_model = None
                        self.after(0, self.refresh_model_menu)
                    except Exception as retry_e:
                        raise retry_e

                # 檢查是否為權限或存取相關錯誤 (排除網路/模型下載失敗的相關錯誤)
                elif (
                    ("permission denied" in error_str or "access is denied" in error_str or "read-only file system" in error_str)
                    and not ("模型下載" in str(e) or "網路" in str(e) or "connection" in error_str or "huggingface" in error_str)
                ):
                    self.log(f"⚠️ 預設路徑存取失敗: {e}")
                    
                    # 詢問使用者
                    if messagebox.askyesno("權限錯誤 (Permission Error)", 
                                           "系統無法寫入預設模型快取目錄 (通常發生在權限受限的環境，如 MacOS 或公司電腦)。\n\n"
                                           "是否要改為下載模型到本程式下的 'models' 資料夾？\n(Download models to local './models' folder?)"):
                        
                        # 定義本地路徑
                        local_models_dir = os.path.join(os.getcwd(), "models")
                        try:
                            os.makedirs(local_models_dir, exist_ok=True)
                            self.log(f"正在切換模型儲存路徑至: {local_models_dir}")
                            
                            # 使用新的 download_root 重新初始化
                            self.transcriber = make_engine(model_size, device, compute_type, download_root=local_models_dir, cpu_threads=threads_count)
                            
                            # 再次嘗試載入
                            self.transcriber.load_model(
                                log_callback=self.log,
                                progress_callback=on_download_progress,
                                cancel_check_callback=lambda: self.cancel_flag
                            )
                            self.after(0, self.refresh_model_menu)
                            
                        except InterruptedError:
                            self.log("\n⚠️ 模型下載已被手動取消。")
                            return
                        except Exception as retry_e:
                            self.log(f"❌ 切換至本地目錄仍失敗: {retry_e}")
                            messagebox.showerror("錯誤", f"無法建立或寫入本地目錄:\n{retry_e}")
                            return
                    else:
                        self.log("❌ 使用者拒絕切換目錄，任務中止。")
                        return
                else:
                    # 其他錯誤（包含網路連線、GPU、磁碟空間等）直接拋出交由外層統一安全處理
                    raise e

            check_cancel = lambda: self.cancel_flag

            completed_count = 0
            produced_files = []
            produced_sources = {}
            
            for idx, file_path in enumerate(self.file_list):
                if self.cancel_flag:
                    break
                
                self.log(f"\n>> 正在處理 ({idx+1}/{len(self.file_list)}): {os.path.basename(file_path)}")
                def _start_progress():
                    self._target_progress = 0.0
                    self._current_progress = 0.0
                    if hasattr(self, 'progress_label'):
                        self.progress_label.configure(text="0.0%")
                    self.progressbar.start()
                self.after(0, _start_progress)
                
                try:
                    clean_punc = self.clean_punc_mapping_rev.get(self.clean_punc_var.get(), "space")
                    word_ts = self.word_timestamps_var.get()
                    spacing = self.spacing_var.get()
                    case_corr = self.case_correction_var.get()
                    vad_filter = self.vad_filter_var.get()
                    
                    result = self.transcriber.run(
                        file_path, 
                        log_callback=self.log,
                        progress_callback=lambda value: self.queue_stage(stage_token, 'progress', value),
                        stage_callback=lambda stage, detail='': self.queue_stage(stage_token, stage, detail),
                        review_callback=lambda path, evidence: self.queue_stage(stage_token, 'review', (path, evidence)),
                        cancel_check_callback=check_cancel,
                        output_format=output_fmt,
                        initial_prompt=initial_prompt,
                        task=task,
                        force_zh_tw=use_zh_tw,
                        max_chars=user_max_chars,
                        hotwords=hotwords if hotwords else None,
                        clean_punctuation=clean_punc,
                        word_timestamps=word_ts,
                        spacing=spacing,
                        case_correction=case_corr,
                        vad_filter=vad_filter,
                        batch_acceleration=(self.mlx_batch_var if device in ('mlx', 'mps')
                                            else self.batch_acceleration_var).get(),
                        batch_size=self.selected_batch_size(device)
                    )
                    
                    if result:
                        completed_count += 1
                        produced_files.append(result)
                        produced_sources[str(result)] = str(file_path)
                    else:
                        self.log(f"檔案 {idx+1} 已中止。")
                        
                except Exception as e:
                    error_str = str(e)
                    if isinstance(e, TraditionalChineseConversionError):
                        raise
                    # 若為模型下載失敗、網路連線中斷、缺少 FFmpeg 或重大核心問題，應直接中止後續檔案，避免無效重複報錯
                    if ("模型下載" in error_str or "網路連線失敗" in error_str or "無法取得模型" in error_str 
                        or "缺少 GPU 函式庫" in error_str or "缺少 FFmpeg" in error_str or "ffmpeg" in error_str.lower()):
                        raise e
                    self.log(f"檔案 {os.path.basename(file_path)} 發生錯誤: {e}")
                    continue

            if self.cancel_flag:
                outcome = 'cancelled'
                self.log("\n--- 批次任務已手動取消 ---")
                messagebox.showwarning("已取消", "批次轉錄已中止。")
            else:
                outcome = 'complete' if completed_count == len(self.file_list) else 'failed'
                self.log(f"\n--- 批次任務完成: 成功 {completed_count} / {len(self.file_list)} ---")
                def show_results():
                    # Drain evidence first, even if the user opens the editor
                    # before the next 250 ms progress tick.
                    self._poll_stage_tracking(stage_token)
                    self.show_completion_dialog(completed_count, produced_files, produced_sources,
                                                'en' if task == 'translate' else 'zh-TW' if use_zh_tw else '')
                self.after(0, show_results)
            
        except Exception as e:
            error_msg = str(e)
            self.log(f"\n❌ 任務中止: {error_msg}")
            if "缺少 FFmpeg" in error_msg or "ffmpeg" in error_msg.lower():
                title = "缺少 FFmpeg 工具"
            elif "網路" in error_msg or "下載" in error_msg:
                title = "網路連線錯誤"
            else:
                title = "發生錯誤"
            messagebox.showerror(title, f"{error_msg}")
        
        finally:
            if inference_batch is not None:
                inference_batch.close()
            if self.cancel_flag:
                outcome = 'cancelled'
            self.queue_stage(stage_token, 'terminal', outcome)
            self.is_running = False
            self.current_downloading_model = None
            def _reset_progress():
                if stage_token != self._stage_token:
                    return
                self.progressbar.stop()
                self.progressbar.set(1 if outcome == 'complete' else 0)
                self._target_progress = 0.0
                self._current_progress = 0.0
                if hasattr(self, 'progress_label'):
                    self.progress_label.configure(text="100.0%" if outcome == 'complete' else "0.0%")
            self.after(0, _reset_progress)
            self.after(0, lambda: self.btn_run.configure(state="normal"))
            self.after(0, lambda: self.btn_add.configure(state="normal"))
            self.after(0, lambda: self._set_file_clear_state('normal'))
            self.after(0, lambda: self.btn_cancel.configure(state="disabled", text="取消"))
            self.after(0, self.update_download_button_state)

    def toggle_advanced_settings(self):
        if self.is_adv_settings_visible:
            self.adv_settings_frame.grid_remove()
            self.btn_toggle_adv.configure(text="顯示進階設定")
            self.is_adv_settings_visible = False
            # 收起時復原日誌區最小高度保證
            try:
                self.main_frame.grid_rowconfigure(4, weight=0, minsize=50)
            except Exception:
                pass
            self.after_idle(self._reveal_settings_toggle)
        else:
            self._settings_scroll_before_advanced = self.settings_frame._parent_canvas.yview()[0]
            # 設定卡片可捲動；在矮視窗中適度保留日誌與操作區。
            try:
                scale = self._get_window_scaling() if hasattr(self, '_get_window_scaling') else 1.0
                cur_h = int(self.winfo_height() / scale)
                # 若處於極矮小視窗 (<640px)，適度讓位給日誌區，保證按鈕與進度條 100% 不被擠出
                min_log_h = 30 if cur_h < 640 else 50
                self.main_frame.grid_rowconfigure(4, weight=0, minsize=min_log_h)
            except Exception:
                pass

            self.adv_settings_frame.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(0, 8), padx=15)
            self.btn_toggle_adv.configure(text="隱藏進階設定")
            self.is_adv_settings_visible = True
            self.after_idle(self._reveal_settings_toggle)

    def _reveal_settings_toggle(self):
        """Reveal the opened panel after layout; restore the prior view on close."""
        canvas = self.settings_frame._parent_canvas
        canvas.update_idletasks()
        if self.is_adv_settings_visible:
            bounds = canvas.bbox('all')
            if bounds and bounds[3] > bounds[1]:
                # CTk roots track window scaling, not widget scaling. Read it
                # from the actual control, including before any scale change.
                margin = 8 * self.btn_toggle_adv._get_widget_scaling()
                top = self.btn_toggle_adv.winfo_y() - margin
                first_top = self.adv_settings_frame.winfo_y() + self.chk_word_ts.winfo_y()
                # Prefer keeping the toggle visible, but prioritize the first
                # option when a compact viewport cannot show both.
                top = max(top, first_top + self.chk_word_ts.winfo_height()
                          + margin - canvas.winfo_height())
                top = min(top, first_top)
                canvas.yview_moveto(max(0, top - bounds[1]) / (bounds[3] - bounds[1]))
        else:
            canvas.yview_moveto(getattr(self, '_settings_scroll_before_advanced', 0))

    def open_manual_edit(self):
        file_types = [("字幕與文字檔案", "*.srt *.vtt *.txt"), ("SRT 字幕檔", "*.srt"), ("VTT 字幕檔", "*.vtt"), ("TXT 純文字檔", "*.txt"), ("所有檔案", "*.*")]
        selected_file = filedialog.askopenfilename(
            title="選擇要校對編輯的檔案",
            filetypes=file_types
        )
        if selected_file:
            SubtitleEditorWindow(self, selected_file,
                                 review_evidence=self._review_by_path.get(os.path.abspath(selected_file)))

    def open_evercam_tool(self, initial_courses=None):
        """開啟獨立的 EverCam 課程網頁轉換工具視窗"""
        EverCamConverterDialog(self, initial_courses=initial_courses)

    def open_opencam_tool(self, folder=None, subtitles=()):
        grabbed = self.grab_current()
        if grabbed:
            grabbed.grab_release()
        return OpenCamSubtitleDialog(self, folder=folder, subtitles=subtitles)

    def open_web_player(self):
        from ui_theme import keyboard_button
        choice = create_smooth_toplevel(self)
        choice.title('網頁播放器')
        choice.bind('<Escape>', lambda event: choice.destroy())
        ctk.CTkLabel(choice, text='建立網頁播放器', anchor='w',
                     font=ui_font(size=21, weight='bold')).pack(fill='x', padx=24, pady=(18, 12))

        def open_mode(mode):
            choice.destroy()
            if mode == 'standalone':
                WebExportDialog(self, app_version=get_version())
            elif mode == 'scorm':
                from scorm_dialog import ScormDialog
                ScormDialog(self)
            elif mode == 'batch':
                from web_export_batch_dialog import BatchExportDialog
                BatchExportDialog(self, self.file_list, app_version=get_version())
            elif mode == 'opencam':
                self.open_opencam_tool()
            else:
                self.open_evercam_tool()
        for mode, badge, title, hint in (
            ('standalone', 'MP4', '一般影片＋字幕', '自動配對同名字幕，建立可搜尋逐字稿的網頁。'),
            ('evercam', 'EC', 'EverCam 課程轉換', '沿用課程章節，整合影片與多語字幕。'),
            ('opencam', 'OC', 'OpenCam 置入字幕', '備份原有播放器，再將字幕加入錄影專案。'),
            ('scorm', 'ZIP', 'Moodle 教材包（SCORM 1.2）', '打包 MP4 或 EverCam，讓平台記錄時間與進度。'),
            ('batch', '多檔', '批次匯出教材', '一次為多支影片建立 HTML 網頁、SCORM 教材包或兩者。'),
        ):
            card = ctk.CTkFrame(choice, fg_color=CARD, border_width=1, border_color=BORDER)
            card.pack(fill='x', padx=22, pady=(0, 9))
            card.columnconfigure(1, weight=1)
            badge_label = ctk.CTkLabel(card, text=badge, width=46, height=40, corner_radius=10,
                                       font=ui_font(size=12, weight='bold'),
                                       fg_color=('#E4F4EF', '#204743') if mode == 'scorm' else SURFACE,
                                       text_color=(('#126355', '#A6E8D5') if mode == 'scorm'
                                                   else ('#205EA3', '#B8DAFF')))
            badge_label.grid(row=0, column=0, rowspan=2, padx=(14, 12))
            action = ctk.CTkButton(card, text=title, anchor='w', height=28,
                                   font=ui_font(size=14, weight='bold'), border_spacing=0, corner_radius=2,
                                   text_color=TEXT, fg_color=CARD, hover=False,
                                   command=lambda selected=mode: open_mode(selected))
            action.grid(row=0, column=1, sticky='ew', pady=(8, 0))
            keyboard_button(action)
            label = ctk.CTkLabel(card, text=hint, anchor='w', text_color=MUTED,
                                 height=21, font=ui_font(size=12))
            label.grid(row=1, column=1, sticky='ew', padx=(2, 0), pady=(0, 10))
            arrow = ctk.CTkLabel(card, text='›', text_color=MUTED, width=20, font=ui_font(size=22))
            arrow.grid(row=0, column=2, rowspan=2, padx=12)
            for surface in (card, badge_label, label, arrow):
                surface.configure(cursor='hand2')
                surface.bind('<Button-1>', lambda event, b=action: b.invoke())
            for surface in (card, badge_label, label, arrow, action):
                surface.bind('<Enter>', lambda event, c=card: c.configure(border_color=ACCENT))
                surface.bind('<Leave>', lambda event, c=card: c.configure(border_color=BORDER))
        choice.update_idletasks()
        height = round(choice.winfo_reqheight() / choice._get_window_scaling()) + 8
        choice.minsize(480, height)
        center_and_smooth_show(choice, self, 520, height)

    def export_completion_web(self, dialog, video, subtitle, language, button, status):
        """Keep progress/results in the modal list instead of opening a blocked sibling."""
        if button.cget('state') == 'disabled':
            return
        button.configure(state='disabled', text='正在建立…')
        status.configure(text='正在建立網頁，原始影片與字幕不會被修改。', text_color=MUTED)
        status.grid()
        version = get_version()
        job = ExportJob(lambda progress, cancelled: export_completed_video(
            video, subtitle, language, app_version=version, progress=progress, cancelled=cancelled))

        def poll():
            visible = dialog.winfo_exists()
            if not visible:
                job.cancel()
            try:
                kind, result = job.events.get_nowait()
            except queue.Empty:
                if visible:
                    done, total = job.progress
                    status.configure(text=f'正在建立網頁… {done / total:.0%}（可關閉清單取消）')
                self.after(80, poll)
                return
            if kind == 'success':
                self.log(f'✅ 字幕網頁已建立：{result.folder}')
                if visible:
                    status.configure(text=f'已建立：{result.folder}', text_color=MUTED)
                    button.configure(state='normal', text='開啟網頁',
                        command=lambda: open_local_page(result.index_path, parent=dialog))
            else:
                details = str(result)
                if hasattr(result, 'staging_path'):
                    details += f'\n保留的暫存：{result.staging_path}'
                self.log(f'❌ 字幕網頁未建立：{details}')
                if visible:
                    status.configure(text=f'未完成：{details}', text_color=('#B42318', '#FF9B91'))
                    button.configure(state='normal', text='重試匯出')

        self.after(80, poll)

    def show_completion_dialog(self, count, files, sources=None, subtitle_language=''):
        sources = sources or {}
        from subtitle_languages import subtitle_language as language_from_path

        def completion_language(path):
            return subtitle_language or language_from_path(path, sources.get(str(path)))

        self.last_completed_files = list(files) if files else []
        if not files:
            messagebox.showinfo("任務完成", f"批次處理結束！\n共成功轉錄 0 個檔案。")
            return
            
        dialog = create_smooth_toplevel(self)
        dialog.title("轉錄任務完成")
        
        if platform.system() != "Darwin":
            dialog.transient(self)
            
        # 套用 APP 圖標
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app_icon.ico")
        if os.path.exists(icon_path):
            try:
                dialog.iconbitmap(icon_path)
            except Exception as e:
                print(f"Failed to set dialog icon: {e}")
            
        # 檢測是否有 EverCam 課程專案檔案
        evercam_projects = {}
        for f_path in files:
            is_ec, c_dir = evercam.detect_evercam_project(f_path)
            if is_ec and f_path.lower().endswith((".srt", ".vtt")) and c_dir not in evercam_projects:
                evercam_projects[c_dir] = f_path
        opencam_projects = opencam.completed_projects(files, sources)

        file_count = len(files)
        # 精準動態高度計算，提供充足留白並確保底部控制列 100% 完整可見
        if file_count == 1:
            dialog_h = 310
        elif file_count == 2:
            dialog_h = 360
        elif file_count == 3:
            dialog_h = 410
        else:
            dialog_h = min(480, 260 + min(220, file_count * 48))

        # --- 1. 頂部標題與說明區域 ---
        top_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        top_frame.pack(side="top", fill="x", padx=24, pady=(16, 6))

        label_title = ctk.CTkLabel(
            top_frame, text="轉錄任務已完成",
            font=ui_font(size=18, weight="bold"),
            text_color=("#1f538d", "#DCE4EE")
        )
        label_title.pack(anchor="center")
        
        ec_count = len(evercam_projects)
        msg = f"已成功轉錄 {count} 個影音檔案"
        if ec_count > 0:
            msg += f"，並偵測到 {ec_count} 個 EverCam 數位課程專案"
        if opencam_projects:
            msg += f"，OpenCam 播放器 {len(set(f for f, s in opencam_projects))} 個"
        msg += "。您可以在下方直接進行操作："
        label_msg = ctk.CTkLabel(top_frame, text=msg, font=ui_font(size=12), text_color=("gray30", "gray75"))
        label_msg.pack(anchor="center", pady=(3, 0))

        # --- 2. 底部控制區域 (side='bottom' 優先 pack，保證絕對不被中間列表擠出) ---
        bottom_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        bottom_frame.pack(side="bottom", fill="x", padx=24, pady=(10, 16))

        def deploy_and_preview_evercam(target_folder, srt_file):
            target_l = completion_language(srt_file)
            ok, msg, idx_p = evercam.deploy_evercam_player(target_folder, source_srt=srt_file, target_lang=target_l)
            if ok:
                self.log(f"✅ [EverCam] {msg} ({os.path.basename(target_folder)})")
                messagebox.showinfo("EverCam 網頁轉換完成", f"{msg}\n\n已成功建立現代化字幕播放器！\n即將於瀏覽器中開啟預覽。", parent=dialog)
                open_local_page(idx_p, parent=dialog)
            else:
                self.log(f"❌ [EverCam] 轉換失敗: {msg}")
                messagebox.showerror("EverCam 網頁轉換失敗", msg, parent=dialog)

        bottom_btn_box = ctk.CTkFrame(bottom_frame, fg_color="transparent")
        bottom_btn_box.pack(anchor="center")

        if evercam_projects:
            def deploy_all_evercam():
                success_count = 0
                first_preview_path = None
                
                for c_dir, s_file in evercam_projects.items():
                    target_l = completion_language(s_file)
                    ok, msg, idx_p = evercam.deploy_evercam_player(c_dir, source_srt=s_file, target_lang=target_l)
                    if ok:
                        success_count += 1
                        if first_preview_path is None and idx_p:
                            first_preview_path = idx_p
                        self.log(f"✅ [EverCam] {msg} ({os.path.basename(c_dir)})")
                    else:
                        self.log(f"❌ [EverCam] 轉換失敗: {msg} ({os.path.basename(c_dir)})")
                
                if success_count > 0:
                    dialog_text = "共成功轉換 1 個 EverCam 網頁課程！\n\n已成功建立現代化字幕播放器，即將於瀏覽器中開啟預覽。" if success_count == 1 else f"共成功轉換 {success_count} 個 EverCam 網頁課程！\n\n已成功建立現代化字幕播放器，即將於瀏覽器中開啟預覽。"
                    messagebox.showinfo("EverCam 網頁轉換完成", dialog_text, parent=dialog)
                    if first_preview_path:
                        open_local_page(first_preview_path, parent=dialog)
                else:
                    messagebox.showerror("轉換失敗", "未能成功轉換任何 EverCam 網頁課程，請檢查檔案權限。", parent=dialog)

            btn_ec_title = "🚀 一鍵轉換全部的 EverCam 網頁" if len(evercam_projects) > 1 else "🚀 立即轉換為 EverCam 網頁播放器"
            btn_ec_main = ctk.CTkButton(
                bottom_btn_box, text=btn_ec_title,
                fg_color=ACCENT, hover_color=HOVER,
                text_color="white", font=ui_font(size=13, weight="bold"), height=34, corner_radius=8,
                command=deploy_all_evercam
            )
            btn_ec_main.pack(side="left", padx=8)

        btn_close = ctk.CTkButton(
            bottom_btn_box, text="關閉",
            fg_color=SURFACE, hover_color=("#E0E8F3", "#3B5070"),
            text_color=("gray10", "gray95"), font=ui_font(size=13, weight="bold"),
            width=88, height=34, corner_radius=8,
            command=dialog.destroy
        )
        btn_close.pack(side="left", padx=8)

        # --- 3. 中間列表區域 ---
        list_outer = ctk.CTkFrame(dialog, fg_color="transparent")
        list_outer.pack(side="top", fill="both", expand=True, padx=24, pady=(0, 6))

        # 關鍵優化：若檔案數量 <= 3 個，使用一般 Frame，徹底消除右側突兀粗糙的灰色長捲軸！
        if file_count <= 3:
            content_box = ctk.CTkFrame(list_outer, fg_color="transparent")
            content_box.pack(fill="x")
        else:
            content_box = ctk.CTkScrollableFrame(list_outer, fg_color="transparent")
            content_box.pack(fill="both", expand=True)

        def open_file(f_path):
            if os.path.exists(f_path):
                if platform.system() == "Windows":
                    os.startfile(f_path)
                elif platform.system() == "Darwin":
                    import subprocess
                    subprocess.Popen(["open", f_path])
                else:
                    import subprocess
                    subprocess.Popen(["xdg-open", f_path])
                    
        def open_folder(f_path):
            output_dir = os.path.dirname(f_path)
            if os.path.exists(output_dir):
                if platform.system() == "Windows":
                    os.startfile(output_dir)
                elif platform.system() == "Darwin":
                    import subprocess
                    subprocess.Popen(["open", output_dir])
                else:
                    import subprocess
                    subprocess.Popen(["xdg-open", output_dir])
                    
        def edit_file(f_path):
            SubtitleEditorWindow(self, f_path, video_path=completion_video(f_path, sources),
                                 review_evidence=self._review_by_path.get(os.path.abspath(f_path)))

        # 逐一填入檔案精緻卡片
        for i, f_path in enumerate(files):
            row_frame = ctk.CTkFrame(
                content_box,
                fg_color=CARD,
                corner_radius=8,
                border_width=1,
                border_color=BORDER
            )
            row_frame.pack(fill="x", pady=3, padx=2)
            row_frame.grid_columnconfigure(0, weight=1)
            
            # 左側資訊區
            info_left = ctk.CTkFrame(row_frame, fg_color="transparent")
            info_left.grid(row=0, column=0, sticky="ew", padx=(8, 4), pady=5)
            info_left.grid_columnconfigure(1, weight=1)

            # 序號標籤
            lbl_idx = ctk.CTkLabel(
                info_left, text=f"[{i+1:02d}]",
                font=ui_font(family="Consolas", size=12, weight="bold"),
                text_color=("#1f538d", "#5dade2"), width=34
            )
            lbl_idx.grid(row=0, column=0)

            # 檔名標籤
            short_name = os.path.basename(f_path)
            if len(short_name) > 34:
                display_name = short_name[:17] + "..." + short_name[-14:]
            else:
                display_name = short_name

            lbl_name = ctk.CTkLabel(info_left, text=display_name, width=1, anchor="w", font=ui_font(size=12, weight="bold"))
            lbl_name.grid(row=0, column=1, sticky="ew", padx=4)

            def fit_filename(event, label=lbl_name, name=short_name):
                available = max(1, event.width / label._get_widget_scaling())
                font = label.cget('font')
                text = name
                if font.measure(text) > available:
                    suffix = Path(name).suffix
                    tail = name[-14:]
                    prefix = name[:-len(tail)]
                    while prefix and font.measure(prefix + '…' + tail) > available:
                        prefix = prefix[:-1]
                    while len(tail) > len(suffix) and font.measure(prefix + '…' + tail) > available:
                        tail = tail[1:]
                    text = prefix + '…' + tail
                label.configure(text=text)
            lbl_name.bind('<Configure>', fit_filename, add='+')

            # A result's explicit source identifies OpenCam, even for TXT.
            # Timed SRT/VTT eligibility for insertion is checked separately.
            is_oc_row, oc_row_dir = opencam.detect_opencam_project(sources.get(str(f_path)))

            # 若為 EverCam 專案，顯示精美徽章
            is_ec_row, ec_row_dir = evercam.detect_evercam_project(f_path)
            if is_oc_row:
                lbl_badge = ctk.CTkLabel(
                    info_left, text="OpenCam 播放器", font=ui_font(size=10, weight="bold"),
                    fg_color=("#e3f2fd", "#152836"), text_color=("#1976d2", "#64b5f6"),
                    corner_radius=4, padx=5, pady=1
                )
                lbl_badge.grid(row=0, column=2, padx=(2, 0))
            elif is_ec_row:
                lbl_badge = ctk.CTkLabel(
                    info_left, text="EverCam 課程", font=ui_font(size=10, weight="bold"),
                    fg_color=("#e8f5e9", "#1b3820"), text_color=("#2e7d32", "#81c784"),
                    corner_radius=4, padx=5, pady=1
                )
                lbl_badge.grid(row=0, column=2, padx=(2, 0))

            # 右側按鈕群組 (Button Group：精緻化次要按鈕 + 品牌主按鈕，消除雜亂笨重感)
            btn_group = ctk.CTkFrame(row_frame, fg_color="transparent")
            btn_group.grid(row=0, column=1, padx=(4, 6), pady=5)

            can_edit = f_path.lower().endswith((".srt", ".vtt", ".txt"))

            # 按鈕 1：開啟字幕 (精緻幽靈次要按鈕)
            btn_open = ctk.CTkButton(
                btn_group, text="開啟字幕", width=66, height=26, font=ui_font(size=11),
                fg_color=("gray90", "gray28"), hover_color=("gray80", "gray38"),
                text_color=("gray20", "gray90"), corner_radius=6,
                command=lambda p=f_path: open_file(p)
            )
            btn_open.pack(side="left", padx=2)

            # 按鈕 2：開啟目錄 (精緻幽靈次要按鈕)
            btn_dir = ctk.CTkButton(
                btn_group, text="開啟目錄", width=66, height=26, font=ui_font(size=11),
                fg_color=("gray90", "gray28"), hover_color=("gray80", "gray38"),
                text_color=("gray20", "gray90"), corner_radius=6,
                command=lambda p=f_path: open_folder(p)
            )
            btn_dir.pack(side="left", padx=2)

            # 按鈕 3：字幕校對 (品牌深藍核心按鈕)
            if can_edit:
                btn_edit = ctk.CTkButton(
                    btn_group, text="字幕校對", width=68, height=26, font=ui_font(size=11, weight="bold"),
                    fg_color=("#1f538d", "#14375e"), hover_color=("#163d66", "#1a4675"), text_color="white",
                    corner_radius=6,
                    command=lambda p=f_path: edit_file(p)
                )
            else:
                btn_edit = ctk.CTkButton(
                    btn_group, text="字幕校對", width=68, height=26, font=ui_font(size=11),
                    state="disabled", fg_color=("gray90", "gray28"), text_color=MUTED, corner_radius=6
                )
            btn_edit.pack(side="left", padx=2)

            source_video = completion_video(f_path, sources)
            if source_video:
                if is_oc_row:
                    ctk.CTkButton(
                        btn_group, text='OpenCam 置入字幕', width=116, height=26,
                        command=lambda fld=oc_row_dir, s=f_path: self.open_opencam_tool(
                            fld, (SubtitleSource(Path(s), completion_language(s)),))
                    ).pack(side='left', padx=2)
                else:
                    export_status = ctk.CTkLabel(row_frame, text='', anchor='w', justify='left',
                        font=ui_font(size=12), wraplength=680)
                    export_status.grid(row=1, column=0, columnspan=2, sticky='ew', padx=12, pady=(0, 6))
                    wrap_to_width(export_status)
                    export_status.grid_remove()
                    export_button = ctk.CTkButton(
                        btn_group, text='匯出字幕網頁', width=96, height=26,
                    )
                    export_button.configure(command=lambda v=source_video, s=f_path, b=export_button, t=export_status:
                        self.export_completion_web(dialog, v, s, completion_language(s), b, t))
                    export_button.pack(side='left', padx=2)

            # 按鈕 4 (若為 EverCam 專案)：EverCam網頁轉換 (質感翡翠綠特色按鈕)
            if is_ec_row and f_path.lower().endswith((".srt", ".vtt")):
                btn_row_ec = ctk.CTkButton(
                    btn_group, text="EverCam網頁轉換", width=110, height=26, font=ui_font(size=11, weight="bold"),
                    fg_color=ACCENT, hover_color=HOVER, text_color="white",
                    corner_radius=6,
                    command=lambda fld=ec_row_dir, s_f=f_path: deploy_and_preview_evercam(fld, s_f)
                )
                btn_row_ec.pack(side="left", padx=2)

        # 後台渲染完成後一次性置中並平滑呈現 (杜絕閃爍)
        center_and_smooth_show(dialog, self, 780, dialog_h, is_modal=True)

def launch_after_install():
    """Ask the existing desktop to launch the installed app, then exit.

    This bootstrap never creates App or opens a model cache. The desktop's
    normal launch path is used without altering any process security policy.
    """
    try:
        if sys.platform != 'win32' or not getattr(sys, 'frozen', False):
            raise RuntimeError('安裝後啟動只適用於 Windows 封裝程式')
        from ui_installer_launch import launch_via_desktop
        executable = os.path.abspath(sys.executable)
        launch_via_desktop(executable, os.path.dirname(executable))
        return 0
    except Exception as error:
        messagebox.showwarning(
            '請由捷徑開啟程式',
            '安裝已完成，但目前無法交由桌面啟動程式。\n'
            '請關閉安裝程式，再從桌面捷徑或「開始」功能表開啟 Video to Subtitle。\n'
            '已下載的模型不會被清除，也不需要停用安全防護。\n\n'
            f'技術資訊：{error}')
        return 1


if __name__ == "__main__":
    if '--from-installer' in sys.argv:
        sys.exit(launch_after_install())
    import multiprocessing
    import sys
    import traceback
    import os
    import io
    
    # 強制將標準輸出與標準錯誤輸出設為 UTF-8 (修正 Windows cp950 編碼錯誤)
    if sys.stdout is not None and isinstance(sys.stdout, io.TextIOWrapper):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    if sys.stderr is not None and isinstance(sys.stderr, io.TextIOWrapper):
        try:
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass
    
    # Enable multiprocessing support for frozen executables
    multiprocessing.freeze_support()

    # Disposable CI checks the actual OS file association with the bundled
    # page opener. Never create a blocking messagebox in this explicit mode.
    if "--test-open-page" in sys.argv:
        import argparse
        from ui_open import open_local_page
        parser = argparse.ArgumentParser(description='Verify bundled local-page opening')
        parser.add_argument('--test-open-page', type=Path, required=True)
        parser.add_argument('--test-report', type=Path, required=True)
        options, _ = parser.parse_known_args()
        errors = []
        original_showerror = messagebox.showerror
        messagebox.showerror = lambda title, text, **kwargs: errors.append(str(text))
        try:
            report = {'success': open_local_page(options.test_open_page)}
            if errors:
                report['error'] = '\n'.join(errors)
        except Exception as error:
            report = {'success': False, 'error': str(error),
                      'traceback': traceback.format_exc()}
        finally:
            messagebox.showerror = original_showerror
        try:
            atomic_write_text(options.test_report, json.dumps(report, ensure_ascii=False, indent=2))
        except Exception:
            sys.exit(1)
        sys.exit(0 if report['success'] else 1)

    # Verify the real bundled converter before any model or GUI is created.
    if "--test-traditional-chinese" in sys.argv:
        import argparse
        parser = argparse.ArgumentParser(description='Verify bundled Traditional Chinese subtitle output')
        parser.add_argument('--test-report', type=Path)
        options, _ = parser.parse_known_args()
        report = {'success': True}
        try:
            from scripts.smoke_traditional_chinese import run_smoke
            run_smoke()
        except Exception as error:
            # Windowed frozen builds otherwise show a blocking bootloader
            # traceback dialog, making a deliberately failing CI probe hang.
            if sys.stderr is not None:
                print(f'Traditional Chinese subtitle smoke failed: {error}', file=sys.stderr)
            report = {'success': False, 'error_type': type(error).__name__,
                      'error': str(error), 'traceback': traceback.format_exc()}
        if options.test_report is not None:
            try:
                atomic_write_text(options.test_report, json.dumps(report, ensure_ascii=False, indent=2))
            except Exception as error:
                if sys.stderr is not None:
                    print(f'Cannot save Traditional Chinese smoke report: {error}', file=sys.stderr)
                sys.exit(1)
        sys.exit(0 if report['success'] else 1)

    # Exercise the packaged exporter and bundled assets without models or GUI.
    # Own the temporary directory so this diagnostic never overwrites user files.
    if "--test-web-export" in sys.argv:
        import tempfile
        from scripts.smoke_web_export import run_smoke
        with tempfile.TemporaryDirectory(prefix='vts-export-smoke-') as smoke_folder:
            run_smoke(smoke_folder)
        sys.exit(0)

    # 確保 macOS 下動態庫搜尋路徑包含 App Bundle 內部與 Frameworks 目錄，並自動同調部署 MLX metallib
    if sys.platform == 'darwin' and getattr(sys, 'frozen', False):
        import shutil
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
        fw_dir = os.path.abspath(os.path.join(app_dir, "..", "Frameworks"))
        res_dir = os.path.abspath(os.path.join(app_dir, "..", "Resources"))
        mlx_lib = os.path.join(app_dir, "mlx", "lib")
        fw_mlx_lib = os.path.join(fw_dir, "mlx", "lib")
        existing_dyld = os.environ.get('DYLD_LIBRARY_PATH', '')
        os.environ['DYLD_LIBRARY_PATH'] = f"{app_dir}:{fw_dir}:{mlx_lib}:{fw_mlx_lib}:{existing_dyld}".rstrip(':')

        # 自動尋找任何存在的 metallib 並同步分發至 MLX 所有潛在尋訪路徑 (MacOS/Resources/Frameworks/mlx/lib)
        cand_metallibs = [
            os.path.join(app_dir, "mlx.metallib"),
            os.path.join(app_dir, "default.metallib"),
            os.path.join(app_dir, "Resources", "mlx.metallib"),
            os.path.join(app_dir, "Resources", "default.metallib"),
            os.path.join(fw_dir, "mlx.metallib"),
            os.path.join(fw_dir, "default.metallib"),
            os.path.join(res_dir, "mlx.metallib"),
            os.path.join(res_dir, "default.metallib"),
            os.path.join(fw_mlx_lib, "mlx.metallib"),
            os.path.join(fw_mlx_lib, "default.metallib"),
            os.path.join(res_dir, "mlx", "lib", "mlx.metallib"),
            os.path.join(app_dir, "mlx", "lib", "mlx.metallib"),
            os.path.join(app_dir, "mlx", "mlx.metallib"),
        ]
        found_lib = next((p for p in cand_metallibs if os.path.isfile(p)), None)
        if found_lib:
            target_folders = [
                app_dir,
                os.path.join(app_dir, "Resources"),
                os.path.join(app_dir, "mlx"),
                mlx_lib,
                fw_dir,
                os.path.join(fw_dir, "Resources"),
                fw_mlx_lib,
                res_dir,
            ]
            for target_folder in target_folders:
                try:
                    os.makedirs(target_folder, exist_ok=True)
                    for alias in ["mlx.metallib", "default.metallib"]:
                        dest = os.path.join(target_folder, alias)
                        if not os.path.exists(dest):
                            shutil.copy2(found_lib, dest)
                except Exception:
                    pass

    # CI/CD 或打包後 Smoke Test 支援
    if "--test-import-mlx" in sys.argv:
        print("=== [Smoke Test] 正在檢測 Apple MLX 與 mlx-whisper 運算核心 ===")
        try:
            import mlx
            import mlx.core as mx
            print(f"✅ MLX 核心模組載入成功！版本: {getattr(mlx, '__version__', 'unknown')}")

            # 實際執行 Metal Tensor GPU 運算，確認 Metal shader (.metallib) 與加速運算完整就緒
            a = mx.array([1.0, 2.0, 3.0, 4.0])
            b = mx.array([10.0, 20.0, 30.0, 40.0])
            c = a + b
            mx.eval(c)
            print(f"✅ MLX Metal GPU 運算驗證成功: {c.tolist()}")

            import mlx_whisper
            print(f"✅ mlx_whisper 模組載入成功！路徑: {getattr(mlx_whisper, '__file__', 'unknown')}")

            from faster_whisper.audio import decode_audio
            print("✅ faster_whisper 原生 PyAV 音訊解碼器載入成功！(支援免外部 FFmpeg 原生音訊解碼)")

            print("=== [Smoke Test] Apple MLX 核心功能 100% 驗證通過！ ===")
            sys.exit(0)
        except Exception as e:
            traceback.print_exc()
            print(f"❌ MLX 驗證失敗: {e}")
            sys.exit(1)
    
    # 避免在 PyInstaller 封裝沒有 console 模式下 (特別是 macOS) 因為 print 導致閃退
    if getattr(sys, 'frozen', False):
        if sys.stdout is None:
            sys.stdout = open(os.devnull, 'w', encoding='utf-8', errors='ignore')
        if sys.stderr is None:
            sys.stderr = open(os.devnull, 'w', encoding='utf-8', errors='ignore')
        if sys.platform == 'darwin':
            try:
                sys.stdout = open(os.devnull, 'w', encoding='utf-8', errors='ignore')
                sys.stderr = open(os.devnull, 'w', encoding='utf-8', errors='ignore')
            except Exception:
                pass

    # Global exception handler to show errors in GUI before crashing
    def show_error(exc_type, exc_value, tb):
        err_msg = "".join(traceback.format_exception(exc_type, exc_value, tb))
        try:
            messagebox.showerror("Unhandled Error (未預期的錯誤)", f"發生錯誤導致程式崩潰:\n\n{err_msg}")
        except:
            pass # Creating messagebox failed
        sys.__excepthook__(exc_type, exc_value, tb)

    sys.excepthook = show_error

    # Windows DPI awareness fix
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except:
        pass
        
    app = App()
    app.mainloop()
