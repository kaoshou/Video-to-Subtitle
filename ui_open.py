"""Open an exported local player, preserving its actual filename on Windows."""
import os
from pathlib import Path
import sys
import webbrowser
from tkinter import messagebox

from safe_files import SafeDirectory


def launch_local_page(path):
    """Launch without Tk calls, so background jobs can report errors safely."""
    target = Path(path).absolute()
    if target.suffix.lower() not in ('.html', '.htm'):
        raise ValueError(f'請選擇 HTML 網頁檔案：{target}')
    try:
        target.lstat()
    except FileNotFoundError as error:
        raise FileNotFoundError(f'找不到網頁檔案：{target}') from error
    # A file association can launch more than a browser. Check the local
    # page itself and keep it open until the launch request returns.
    with SafeDirectory(target.parent) as folder, folder.open_read(target.name):
        if sys.platform == 'win32':
            os.startfile(str(target))
        elif not webbrowser.open_new_tab(target.as_uri()):
            raise OSError(f'預設瀏覽器未接受網頁：{target}')
    return True


def open_local_page(path, *, parent=None):
    """Use Windows' file association, not the handler for a file:// URL.

    No shell commands or browser-specific executables: spaces, Unicode, #
    and percent signs remain literal parts of the exported filename.
    """
    try:
        launch_local_page(path)
    except (OSError, ValueError, TypeError) as error:
        messagebox.showerror('無法開啟網頁',
                             f'{error}\n\n請確認網頁檔案仍存在，且已設定預設網頁瀏覽器。',
                             parent=parent)
        return False
    return True
