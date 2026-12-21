"""Desktop batch export. Read the home queue without modifying it."""
from pathlib import Path
import os
import queue
import subprocess
import sys
from tkinter import filedialog, messagebox

import customtkinter as ctk

from scorm_dialog import THRESHOLDS, score_option, selected_threshold
from scorm_export import batch_sources, export_batch
from ui_drop import dropped_paths, register_file_drop
from ui_flow import AutoHideScrollableFrame
from ui_theme import (BORDER, CARD, MUTED, SURFACE, keyboard_button, keyboard_choices,
                      secondary_button_style, ui_font, wrap_to_width)
from ui_windows import DialogWindow, show_dialog
from web_export_dialog import ExportJob


FORMATS = {'HTML 網頁': ('html',), 'SCORM 1.2': ('scorm12',), '兩者都要': ('html', 'scorm12')}


class BatchExportDialog(DialogWindow):
    def __init__(self, parent, files, *, app_version):
        super().__init__(parent)
        self.title('批次匯出教材')
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Escape>', lambda event: self.close())
        self.version = app_version
        self.job = self.destination = None
        self.paths = []
        self.rows = {}
        self.reports = queue.Queue()
        self.controls = []
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        head = ctk.CTkFrame(self, fg_color='transparent')
        head.grid(row=0, column=0, sticky='ew', padx=22, pady=(16, 0))
        ctk.CTkLabel(head, text='批次匯出教材', font=ui_font(size=21, weight='bold')).pack(side='left')
        self.count = ctk.CTkLabel(head, text='', fg_color=SURFACE, corner_radius=12, width=100)
        self.count.pack(side='left', padx=12)
        self.button(head, '加入資料夾', self.add_folder, 108).pack(side='right')
        self.button(head, '加入影片', self.add_files, 96).pack(side='right', padx=8)
        self.hint = ctk.CTkLabel(self, text='每支影片各自匯出，自動配對同名的 SRT、VTT 與多語字幕。',
                                 anchor='w', text_color=MUTED)
        self.hint.grid(row=1, column=0, sticky='ew', padx=22, pady=(3, 9))
        self.listing = AutoHideScrollableFrame(self, fg_color=CARD, border_color=BORDER, border_width=1)
        self.listing.grid(row=2, column=0, sticky='nsew', padx=20)
        settings = ctk.CTkFrame(self, fg_color=CARD, border_color=BORDER, border_width=1)
        settings.grid(row=3, column=0, sticky='ew', padx=20, pady=(12, 0))
        settings.columnconfigure(1, weight=1)
        ctk.CTkLabel(settings, text='輸出格式').grid(row=0, column=0, padx=14, pady=(14, 6))
        self.formats = ctk.CTkSegmentedButton(settings, values=list(FORMATS), command=self.format_changed,
                                                height=34, width=295, dynamic_resizing=False)
        self.formats.grid(row=0, column=1, sticky='w', pady=(14, 6))
        self.formats.set('HTML 網頁')
        self.rule = ctk.CTkFrame(settings, fg_color='transparent')
        self.rule.grid(row=0, column=2, sticky='e', padx=14, pady=(14, 6))
        ctk.CTkLabel(self.rule, text='完成門檻').pack(side='left', padx=(0, 8))
        self.threshold = ctk.CTkOptionMenu(self.rule, width=88, height=32,
            values=THRESHOLDS)
        self.threshold.set(THRESHOLDS[0])
        self.threshold.pack(side='right')
        keyboard_choices(self.formats, self.format_changed)
        keyboard_choices(self.threshold)
        self.report_score = score_option(settings)
        self.report_score.grid(row=1, column=1, columnspan=2, sticky='w', pady=(0, 2))
        self.controls.extend((self.formats, self.threshold, self.report_score))
        ctk.CTkLabel(settings, text='儲存位置').grid(row=2, column=0, padx=14, pady=(6, 14))
        self.location = ctk.CTkLabel(settings, text='', anchor='w', width=1, text_color=MUTED)
        self.location.grid(row=2, column=1, sticky='ew', pady=(6, 14))
        wrap_to_width(self.location)
        buttons = ctk.CTkFrame(settings, fg_color='transparent')
        buttons.grid(row=2, column=2, sticky='e', padx=14, pady=(6, 14))
        self.button(buttons, '變更位置', self.choose_destination, 84).pack(side='right')
        self.reset = self.button(buttons, '還原', lambda: self.set_destination(None), 60)
        self.reset.pack(side='right', padx=(0, 6))
        self.set_destination(None)
        self.progress = ctk.CTkProgressBar(self, height=4)
        self.progress.grid(row=4, column=0, padx=22, pady=(9, 0), sticky='ew')
        self.progress.set(0)
        self.progress.grid_remove()
        footer = ctk.CTkFrame(self, fg_color='transparent')
        footer.grid(row=5, column=0, sticky='ew', padx=20, pady=(12, 16))
        self.start_button = ctk.CTkButton(footer, text='開始匯出', height=38, width=124, command=self.start)
        self.start_button.pack(side='right')
        self.close_button = ctk.CTkButton(footer, text='關閉', height=38, width=78, command=self.close,
                                          **secondary_button_style())
        self.close_button.pack(side='right', padx=8)
        for button in (self.start_button, self.close_button):
            keyboard_button(button)
        self.clear = self.button(footer, '清空清單', self.clear_list, 86)
        self.clear.pack(side='left', padx=(0, 12))
        self.status = ctk.CTkLabel(footer, text='', width=1, anchor='w', justify='left', text_color=MUTED)
        self.status.pack(side='left', expand=True, fill='x')
        wrap_to_width(self.status)
        self.format_changed(self.formats.get())
        self.has_drop = register_file_drop(self, self.drop)
        self.merge([Path(f) for f in files if Path(f).suffix.lower() == '.mp4'])
        self.minsize(640, 435)
        show_dialog(self, parent, 700, 536, modal=True)

    def button(self, parent, text, command, width):
        button = ctk.CTkButton(parent, text=text, width=width, height=32,
                               command=command, **secondary_button_style())
        keyboard_button(button)
        self.controls.append(button)
        return button

    def format_changed(self, value):
        if value == 'HTML 網頁':
            self.rule.grid_remove()
            self.report_score.grid_remove()
        else:
            self.rule.grid()
            self.report_score.grid()

    def set_destination(self, destination):
        self.destination = destination
        self.location.configure(text=str(destination) if destination else '各影片所在資料夾')
        self.reset.configure(state='normal' if destination else 'disabled')

    def choose_destination(self):
        target = filedialog.askdirectory(parent=self, title='選擇所有教材的儲存位置', mustexist=True)
        if target:
            self.set_destination(Path(target))

    def drop(self, event):
        self.scan(dropped_paths(self, event.data))

    def add_files(self):
        self.scan(filedialog.askopenfilenames(parent=self, filetypes=[('MP4', '*.mp4')]))

    def add_folder(self):
        path = filedialog.askdirectory(parent=self, title='選擇影片或 EverCam 課程資料夾（包含子資料夾）')
        if path:
            self.scan([path])

    def scan(self, inputs):
        if self.job or not inputs:
            return
        self.stopping = False
        self.busy(True)
        self.status.configure(text='正在尋找 MP4…')
        self.job = ExportJob(lambda report, stop: batch_sources(inputs, cancelled=stop))
        self.after(80, self.poll, True)

    def clear_list(self):
        self.paths.clear()
        self.merge([])

    def remove(self, path):
        if not self.job:
            self.paths.remove(path)
            self.merge([])

    def merge(self, videos):
        self.paths = list(dict.fromkeys(self.paths + list(videos)))
        self.rows.clear()
        for w in self.listing.winfo_children():
            w.destroy()
        if not self.paths:
            text = '拖入 MP4 或課程資料夾' if self.has_drop else '請先加入 MP4 或課程資料夾'
            ctk.CTkLabel(self.listing, text=text, font=ui_font(size=16, weight='bold')).pack(pady=(35, 0))
            ctk.CTkLabel(self.listing, text='也可以從主畫面的待處理清單帶入影片。', text_color=MUTED).pack()
        for i, path in enumerate(self.paths, 1):
            row = ctk.CTkFrame(self.listing, fg_color='transparent')
            row.pack(fill='x', padx=8, pady=3)
            row.columnconfigure(1, weight=1)
            ctk.CTkLabel(row, text=f'{i:02}', width=36, height=30, fg_color=SURFACE,
                         corner_radius=8).grid(row=0, column=0, rowspan=2, padx=(2, 10))
            name = path.name
            if name == 'media.mp4' and (path.parent / 'config.js').is_file():
                name = f'{path.parent.name}  ·  EverCam'
            title = ctk.CTkLabel(row, text=name, font=ui_font(size=13, weight='bold'), width=1, anchor='w')
            title.grid(row=0, column=1, sticky='ew')
            wrap_to_width(title)
            detail = ctk.CTkLabel(row, text=str(path.parent), width=1, height=21, anchor='w',
                                  font=ui_font(size=12), text_color=MUTED, justify='left')
            detail.grid(row=1, column=1, sticky='ew')
            wrap_to_width(detail)
            action = ctk.CTkButton(row, text='移除', width=84, height=30,
                command=lambda p=path:self.remove(p), **secondary_button_style())
            keyboard_button(action)
            action.grid(row=0, column=2, rowspan=2, padx=(6, 2))
            self.rows[path] = (detail, action)
            if i < len(self.paths):
                ctk.CTkFrame(self.listing, height=1, fg_color=BORDER).pack(fill='x', padx=12, pady=2)
        self.count.configure(text=f'共 {len(self.paths)} 支影片')
        self.status.configure(text='已有同名教材時，會自動加上編號。' if self.paths else '請加入影片')
        self.busy(False)
        if self.has_drop:
            register_file_drop(self.listing, self.drop)

    def busy(self, enabled):
        state = 'disabled' if enabled else 'normal'
        for control in self.controls:
            control.configure(state=state)
        for _, button in self.rows.values():
            button.configure(state=state)
        self.start_button.configure(state=state if self.paths else 'disabled')
        self.close_button.configure(text='取消' if enabled else '關閉')
        if not enabled:
            self.set_destination(self.destination)
            self.clear.configure(state='normal' if self.paths else 'disabled')

    def start(self):
        if self.job or not self.paths:
            return
        videos = tuple(self.paths)
        formats = FORMATS[self.formats.get()]
        threshold = selected_threshold(self.threshold)
        report_score = 'scorm12' in formats and bool(self.report_score.get())
        self.stopping = False
        self.labels = {p: [] for p in videos}
        self.busy(True)
        for path, (detail, action) in self.rows.items():
            detail.configure(text='等待匯出', text_color=MUTED)
            action.configure(text='移除', command=lambda p=path:self.remove(p))
        self.progress.set(0)
        self.progress.grid()
        self.status.configure(text='正在準備教材…')
        self.job = ExportJob(lambda report, stop: export_batch(
            videos, formats, destination=self.destination, threshold=threshold, report_score=report_score,
            app_version=self.version, cancelled=stop, progress=report, on_result=self.reports.put))
        self.after(80, self.poll, False)

    def show_results(self):
        while True:
            try:
                result = self.reports.get_nowait()
            except queue.Empty:
                return
            detail, action = self.rows[result.video]
            label = 'HTML' if result.format == 'html' else 'SCORM'
            if result.error:
                self.labels[result.video].append(f'{label} 失敗 · {result.error}')
                detail.configure(text_color=('#AB3029', '#FFA49C'))
            else:
                if not self.labels[result.video]:
                    self.labels[result.video].append(f'{result.track_count} 軌字幕' if result.track_count else '無字幕')
                self.labels[result.video].append(result.path.name)
                action.configure(text='開啟位置', command=lambda p=result.path.parent:self.open_folder(p))
            detail.configure(text='  ·  '.join(self.labels[result.video]))

    def open_folder(self, folder):
        try:
            if not folder.is_dir():
                raise FileNotFoundError('找不到輸出資料夾。')
            if sys.platform == 'win32':
                os.startfile(str(folder))
            else:
                subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(folder)])
        except OSError as error:
            messagebox.showerror('無法開啟資料夾', str(error), parent=self)

    def poll(self, scanning):
        try:
            kind, result = self.job.events.get_nowait()
        except queue.Empty:
            if not scanning:
                self.show_results()
                done, total = self.job.progress
                self.progress.set(done / total)
                if not self.stopping:
                    self.status.configure(text=f'正在匯出教材 · {done / total:.0%}')
            self.after(80, self.poll, scanning)
            return
        self.job = None
        self.progress.grid_remove()
        self.busy(False)
        if kind == 'error':
            self.status.configure(text='作業中斷')
            messagebox.showerror('批次匯出', str(result), parent=self)
        elif scanning:
            if self.stopping:
                self.status.configure(text='已停止搜尋')
            elif not result:
                self.status.configure(text='找不到可加入的 MP4 影片。')
            else:
                self.merge(result)
        else:
            self.show_results()
            success = sum(bool(row.path) for row in result)
            prefix = '已停止 · ' if self.stopping else ''
            self.status.configure(text=f'{prefix}完成 {success} 份 · 失敗 {len(result) - success} 份')
            if self.stopping:
                for path, (detail, _) in self.rows.items():
                    if not self.labels[path]:
                        detail.configure(text='已停止，未匯出')

    def close(self):
        if self.job:
            self.stopping = True
            self.status.configure(text='正在停止，保留已完成的教材…')
            self.job.cancel()
        else:
            self.destroy()
