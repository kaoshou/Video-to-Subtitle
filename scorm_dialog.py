"""One-video Moodle package wizard. No LMS credentials or network access."""
from pathlib import Path
import queue
from tkinter import filedialog, messagebox

import customtkinter as ctk

from scorm_export import course_from, export_scorm, next_name
from ui_drop import dropped_paths, register_file_drop
from ui_theme import (ACCENT, BORDER, CARD, HOVER, MUTED, SURFACE, TEXT,
                      keyboard_button, keyboard_choices, secondary_button_style, ui_font)
from ui_windows import DialogWindow, show_dialog
from web_export_dialog import ExportJob
from web_export_form import language_label


def score_option(parent):
    """Opt in per export, whether publishing one lesson or a batch."""
    import tkinter as tk
    option = ctk.CTkCheckBox(parent, text='將觀看比例回報為 Moodle 成績（滿分 100 分）',
                            height=28, checkbox_width=19, checkbox_height=19, border_width=2)
    tk.Frame.configure(option, takefocus=1)
    def toggle(event):
        option.toggle()
        return 'break'
    for key in ('space', 'Return'):
        tk.Misc.bind(option, f'<{key}>', toggle)
    tk.Misc.bind(option, '<FocusIn>', lambda _: option.configure(bg_color=SURFACE))
    tk.Misc.bind(option, '<FocusOut>', lambda _: option.configure(bg_color=CARD))
    return option


THRESHOLDS = ['不設定', '50%', '60%', '70%', '80%', '90%', '95%', '100%']


def selected_threshold(menu):
    value = menu.get()
    return None if value == THRESHOLDS[0] else int(value.rstrip('%'))


class ScormDialog(DialogWindow):
    def __init__(self, parent):
        super().__init__(parent)
        self.title('Moodle 教材包（SCORM 1.2）')
        self.course = self.job = None
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.resizable(True, False)
        heading = ctk.CTkFrame(self, fg_color='transparent')
        heading.pack(fill='x', padx=24, pady=(18, 0))
        ctk.CTkLabel(heading, text='匯出 Moodle 教材包', font=ui_font(size=21, weight='bold')).pack(side='left')
        ctk.CTkLabel(heading, text='SCORM 1.2', font=ui_font(size=12, weight='bold'),
                     fg_color=SURFACE, corner_radius=12, height=26, width=96).pack(side='right')
        ctk.CTkLabel(self, text='將影片、字幕與網頁播放器打包成 ZIP，直接上傳至 Moodle。',
                     text_color=MUTED, anchor='w').pack(fill='x', padx=24)
        box = ctk.CTkFrame(self, fg_color=CARD, border_width=1, border_color=BORDER)
        box.pack(fill='x', padx=22, pady=12)
        box.columnconfigure(1, weight=1)
        row = ctk.CTkFrame(box, fg_color='transparent')
        row.grid(row=0, column=0, columnspan=2, sticky='ew', padx=18, pady=(16, 4))
        self.mp4 = ctk.CTkButton(row, text='選擇 MP4', command=self.select, height=34,
                                 **secondary_button_style())
        self.mp4.pack(side='left', expand=True, fill='x', padx=(0, 6))
        self.evercam = ctk.CTkButton(row, text='選擇 EverCam 資料夾', command=lambda: self.select(True),
                                    height=34, **secondary_button_style())
        self.evercam.pack(side='left', expand=True, fill='x', padx=(6, 0))
        info = ctk.CTkFrame(box, fg_color='transparent')
        info.grid(row=1, column=0, columnspan=2, sticky='ew', padx=18, pady=(5, 12))
        self.source = ctk.CTkLabel(info, text='選擇一支影片或課程資料夾', anchor='w', height=23,
                                   font=ui_font(size=13, weight='bold'))
        self.source.pack(fill='x')
        self.details = ctk.CTkLabel(info, text='自動加入同名的 SRT、VTT 與多語字幕。', anchor='w',
                                    text_color=MUTED, height=22, font=ui_font(size=12))
        self.details.pack(fill='x')
        ctk.CTkFrame(info, fg_color=BORDER, height=1).pack(fill='x', pady=(10, 0))
        ctk.CTkLabel(box, text='教材名稱').grid(row=2, column=0, padx=18, sticky='w')
        self.name = ctk.CTkEntry(box, placeholder_text='選取影片後自動填入，可自行修改', height=34)
        self.name.grid(row=2, column=1, padx=(0, 18), sticky='ew')
        ctk.CTkLabel(box, text='完成門檻').grid(row=3, column=0, padx=18, sticky='w')
        rule = ctk.CTkFrame(box, fg_color='transparent')
        rule.grid(row=3, column=1, sticky='ew', pady=(12, 6), padx=(0, 18))
        self.threshold = ctk.CTkOptionMenu(rule, values=THRESHOLDS,
                                           width=94, height=32)
        self.threshold.set(THRESHOLDS[0])
        self.threshold.pack(side='left')
        keyboard_choices(self.threshold)
        ctk.CTkLabel(rule, text='累積閱讀時數，重播不增加觀看比例。', font=ui_font(size=12),
                     text_color=MUTED, anchor='w').pack(side='left', padx=10)
        self.report_score = score_option(box)
        self.report_score.grid(row=4, column=1, sticky='w', padx=(0, 18), pady=(0, 12))
        self.progress = ctk.CTkProgressBar(self, height=4)
        self.progress.set(0)
        footer = ctk.CTkFrame(self, fg_color='transparent')
        footer.pack(fill='x', padx=22, pady=(0, 16))
        self.export_button = ctk.CTkButton(footer, text='匯出 ZIP', height=38, state='disabled', command=self.export)
        self.export_button.pack(side='right')
        self.close_button = ctk.CTkButton(footer, text='關閉', width=90, height=38,
                                          command=self.close, **secondary_button_style())
        self.close_button.pack(side='right', padx=10)
        self.status = ctk.CTkLabel(footer, text='尚未選取教材', anchor='w', text_color=MUTED,
                                   justify='left', height=38, wraplength=194)
        self.status.pack(side='left', fill='x', expand=True)
        for button in (self.mp4, self.evercam, self.export_button, self.close_button):
            keyboard_button(button)
        if register_file_drop(self, self.drop):
            self.source.configure(text='也可以直接拖入 MP4 或 EverCam 資料夾')
        self.bind('<Escape>', lambda event: self.close())
        self.update_idletasks()
        height = round(self.winfo_reqheight() / self._get_window_scaling()) + 2
        self.minsize(530, height)
        show_dialog(self, parent, 552, height, modal=True)


    def select(self, evercam=False):
        path = (filedialog.askdirectory(parent=self, title='選擇含 media.mp4 與 config.js 的資料夾')
                if evercam else filedialog.askopenfilename(parent=self, filetypes=[('MP4', '*.mp4')]))
        if not path:
            return
        self.load_source(path)

    def drop(self, event):
        if self.job:
            return
        paths = dropped_paths(self, event.data)
        if len(paths) != 1:
            self.status.configure(text='一次請拖入一支影片或一個課程。')
            return
        path = Path(paths[0])
        if path.name.lower() == 'media.mp4' and (path.parent / 'config.js').is_file():
            path = path.parent
        self.load_source(path)

    def load_source(self, path):
        self.progress.place_forget()
        self.course = None
        for button in (self.mp4, self.evercam):
            button.configure(fg_color=SURFACE, hover_color=BORDER, text_color=TEXT)
        self.export_button.configure(state='disabled')
        self.name.delete(0, 'end')
        try:
            course = course_from(path)
        except (OSError, ValueError) as error:
            self.source.configure(text='請重新選取影片或課程資料夾')
            self.details.configure(text='請確認影片與字幕檔仍在原位置。')
            self.status.configure(text='無法載入教材')
            messagebox.showerror('無法載入教材', str(error), parent=self)
            return
        self.course = course
        selected = self.evercam if course.chapters is not None else self.mp4
        selected.configure(fg_color=ACCENT, hover_color=HOVER, text_color='white')
        self.name.insert(0, course.title)
        tracks = sorted(course.tracks, key=lambda t: t.language != 'zh-TW')
        languages = '、'.join(language_label(t.language) for t in tracks[:4])
        summary = f'{len(course.tracks)} 軌字幕' + (' · ' + languages if languages else '')
        if len(course.tracks) > 4:
            summary += '…'
        filename = course.video.name
        if course.chapters is not None:
            filename = course.video.parent.name + ' / ' + filename
            summary = f'{len(course.chapters)} 個章節 · ' + summary
        if len(filename) > 31:
            filename = filename[:17] + '…' + filename[-12:]
        self.source.configure(text=filename, text_color=TEXT)
        self.details.configure(text=summary if len(summary) <= 36 else summary[:35] + '…')
        self.progress.set(0)
        self.status.configure(text='已就緒，可匯出教材包' if course.tracks else '未找到字幕，仍可匯出影片。')
        self.export_button.configure(state='normal')

    def export(self):
        title = self.name.get().strip()
        if not title:
            self.status.configure(text='請填寫教材名稱。')
            self.name.focus_set()
            return
        course = self.course
        stem = course.video.stem if course.chapters is None else course.video.parent.name
        try:
            suggested = next_name(course.video.parent, stem, 'scorm12')
        except (OSError, ValueError):
            suggested = 'course-scorm.zip'
        target = filedialog.asksaveasfilename(parent=self, title='儲存 Moodle 教材包',
            initialdir=str(course.video.parent), initialfile=suggested,
            defaultextension='.zip', filetypes=[('SCORM 1.2 ZIP', '*.zip')])
        if not target:
            return
        if Path(target).exists():
            self.status.configure(text='檔名已存在，請另選名稱。')
            return
        threshold = selected_threshold(self.threshold)
        report_score = bool(self.report_score.get())
        self.busy(True)
        self.progress.set(0)
        self.progress.place(relx=.045, rely=1, y=-62, relwidth=.91)
        self.status.configure(text='正在封裝影片與播放器…')
        self.job = ExportJob(lambda report, stop: export_scorm(
            course, target, title=title, threshold=threshold, report_score=report_score,
            progress=report, cancelled=stop))
        self.after(80, self.poll)

    def busy(self, enabled):
        for control in (self.mp4, self.evercam, self.name, self.threshold, self.report_score, self.export_button):
            control.configure(state='disabled' if enabled else 'normal')
        self.close_button.configure(text='取消' if enabled else '關閉')

    def poll(self):
        done, total = self.job.progress
        self.progress.set(done / total)
        try:
            kind, result = self.job.events.get_nowait()
        except queue.Empty:
            self.after(80, self.poll)
            return
        self.job = None
        self.progress.place_forget()
        self.busy(False)
        if kind == 'success':
            self.progress.set(1)
            self.status.configure(text='教材包已建立，可上傳至 Moodle。')
            messagebox.showinfo('教材包已建立', f'{result}\n\n請直接上傳 ZIP，無須解壓縮。', parent=self)
        else:
            self.progress.set(0)
            self.status.configure(text='已取消匯出。' if kind == 'cancelled' else '未建立教材包。')
            if kind == 'error':
                messagebox.showerror('無法匯出教材包', str(result), parent=self)

    def close(self):
        if self.job:
            self.job.cancel()
            self.status.configure(text='正在取消匯出…')
        else:
            self.destroy()
