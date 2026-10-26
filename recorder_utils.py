"""Hidden child processes, safe filenames and Teams window titles."""
import os
import re
import subprocess
import ctypes
from ctypes import wintypes
from pathlib import Path
from recorder_settings import ASSET_DIR

def run_hidden(*args, **kwargs):
    """Run child commands without flashing a console window on Windows."""
    if args and isinstance(args[0], (list, tuple)) and args[0]:
        command = list(args[0])
        executable_name = str(command[0]).lower()
        if executable_name in {"ffmpeg", "ffmpeg.exe", "ffprobe", "ffprobe.exe"}:
            bundled_tool = ASSET_DIR / ("ffprobe.exe" if "ffprobe" in executable_name else "ffmpeg.exe")
            if bundled_tool.exists():
                command[0] = str(bundled_tool)
        args = (command, *args[1:])
    if os.name == "nt":
        kwargs.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return subprocess.run(*args, **kwargs)

def filename_component(text, max_length=36):
    """Windowsで安全な、短いフォルダ/ファイル名の一部を作る。"""
    text = re.sub(r'[\\/:*?"<>|\r\n]+', " ", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip(" ._-")
    return text[:max_length].rstrip(" .")

def _teams_title_from_window_caption(caption):
    caption = str(caption or "").strip()
    # Teamsのウィンドウ末尾・先頭に付くアプリ名を取り除く。
    caption = re.sub(r"\s*[|｜\-–—]\s*(new )?(microsoft )?teams\s*$", "", caption, flags=re.I)
    caption = re.sub(r"^(new )?(microsoft )?teams\s*[|｜\-–—]\s*", "", caption, flags=re.I)
    caption = filename_component(caption)
    if caption.lower() in {"teams", "microsoft teams", "new teams"}:
        return ""
    return caption

def get_open_teams_title():
    """開いているTeamsウィンドウの見出しを、追加APIなしで可能な範囲で取得する。"""
    if os.name != "nt":
        return ""
    candidates = []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        query_limited_information = 0x1000

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            title_buffer = ctypes.create_unicode_buffer(512)
            if user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer)) <= 0:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = kernel32.OpenProcess(query_limited_information, False, pid.value)
            if not process:
                return True
            try:
                image_path = ctypes.create_unicode_buffer(1024)
                path_size = wintypes.DWORD(len(image_path))
                if not kernel32.QueryFullProcessImageNameW(process, 0, image_path, ctypes.byref(path_size)):
                    return True
                if "teams" not in Path(image_path.value).name.lower():
                    return True
            finally:
                kernel32.CloseHandle(process)
            title = _teams_title_from_window_caption(title_buffer.value)
            if title:
                candidates.append(title)
            return True

        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(callback)
        user32.EnumWindows(enum_proc, 0)
    except Exception:
        return ""
    # 会議名・チャット名は一般に短いTeams本体タイトルより長いため、最長の候補を優先する。
    return max(candidates, key=len) if candidates else ""
