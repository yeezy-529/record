"""Independent PCM backups and conservative retention; no device/AI imports."""
import json
import math
import os
import re
import threading
import time
import wave
import calendar
from datetime import datetime
from pathlib import Path

BACKUP_DIR = "5分レコード"
STATE_NAME = "backup_state.json"
RETENTION_SECONDS = 31 * 24 * 60 * 60  # compatibility; cleanup uses a calendar month
STATE_LOCK = threading.RLock()


def month_ago(now=None):
    current = datetime.fromtimestamp(time.time() if now is None else now)
    year, month = (current.year - 1, 12) if current.month == 1 else (current.year, current.month - 1)
    return current.replace(year=year, month=month,
                           day=min(current.day, calendar.monthrange(year, month)[1])).timestamp()


def _plain_path(path):
    """Reject symlinks and Windows junctions/reparse points before deleting."""
    return not path.is_symlink() and not (getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def find_month_old_backups(base, excluded=(), now=None):
    """Preview only known audio chunks; never select the main audio or transcripts."""
    base = Path(base).resolve()
    cutoff = month_ago(now)
    excluded = {Path(p).resolve() for p in excluded if p}
    candidates = []
    if not base.is_dir():
        return candidates
    for recording in base.iterdir():
        try:
            if not recording.is_dir() or not _plain_path(recording) or recording.resolve() in excluded:
                continue
            folder = recording / BACKUP_DIR
            if not folder.is_dir() or not _plain_path(folder) or folder.resolve().parent != recording.resolve():
                continue
            if (folder / "保存する.txt").exists():
                continue
            state_path = folder / STATE_NAME
            if state_path.exists():
                if not _plain_path(state_path):
                    continue
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    continue
                # Crashed recordings can lack ended_at; file mtimes must also be old.
                ended = float(state.get("ended_at") or state.get("started_at", 0))
                if state.get("schema") != 1 or not math.isfinite(ended) or ended <= 0:
                    continue
            else:
                # Legacy folders without a state file have a dated recording name.
                match = re.match(r"(\d{4}年\d{2}月\d{2}日\d{2}時\d{2}分)", recording.name)
                if not match:
                    continue
                ended = datetime.strptime(match.group(1), "%Y年%m月%d日%H時%M分").timestamp()
            if ended >= cutoff:
                continue
            for path in folder.iterdir():
                if (not re.fullmatch(r"(?:mic|system)_\d{6}(?:\.recording)?\.wav", path.name)
                        or not path.is_file() or not _plain_path(path)):
                    continue
                stat = path.stat()
                if stat.st_mtime >= cutoff:
                    continue
                candidates.append({"path": str(path), "size": stat.st_size,
                                   "mtime_ns": stat.st_mtime_ns})
        except (OSError, ValueError, TypeError, OverflowError):
            continue
    return candidates


def delete_month_old_backups(base, candidates, excluded=(), now=None, log=lambda *a: None):
    """Revalidate the confirmed snapshot; do not add files after confirmation."""
    with STATE_LOCK:
        current = {item["path"]: item for item in find_month_old_backups(base, excluded, now)}
        removed, skipped = 0, 0
        removed_by_folder = {}
        for item in candidates:
            if current.get(item.get("path")) != item:
                skipped += 1
                continue
            path = Path(item["path"])
            try:
                # Windows denies access if a recording writer still has this file open.
                with open_recovery_file(path):
                    pass
                stat = path.stat()
                if stat.st_size != item["size"] or stat.st_mtime_ns != item["mtime_ns"]:
                    skipped += 1
                    continue
                path.unlink()
                removed += 1
                name = path.parent.parent.name
                removed_by_folder[name] = removed_by_folder.get(name, 0) + 1
            except OSError:
                skipped += 1
        for name, count in removed_by_folder.items():
            log(f"1か月より古い5分バックアップを削除: {name} ({count} ファイル)")
        return removed, skipped


def open_recovery_file(path):
    """Refuse to repair any file still open by another recorder on Windows."""
    if os.name != "nt":
        return open(path, "r+b")
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    handle = kernel.CreateFileW(str(path), 0xC0000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except Exception:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(fd, "r+b")


def update_state(folder, **updates):
    folder = Path(folder) / BACKUP_DIR
    if not folder.is_dir():
        return
    with STATE_LOCK:
        path = folder / STATE_NAME
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        state.update(updates)
        temporary = path.with_suffix(".saving")
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        temporary.replace(path)


class SegmentBackup:
    """One writer per track; filenames preserve exact five-minute boundaries."""
    def __init__(self, folder, kind, rate, channels, seconds=300, log=lambda *a: None):
        if kind not in ("mic", "system"):
            raise ValueError("Unknown audio track")
        self.folder = Path(folder) / BACKUP_DIR
        self.folder.mkdir(parents=True, exist_ok=True)
        self.kind, self.rate, self.channels = kind, int(rate), int(channels)
        self.limit = int(seconds * self.rate) * self.channels * 2
        if self.limit <= 0:
            raise ValueError("Invalid segment size")
        self.index, self.size = 0, 0
        self.writer = None
        self.path = None
        self.synced_at = time.monotonic()
        self.log = log

    def write(self, data):
        frame_bytes = self.channels * 2
        if len(data) % frame_bytes:
            raise ValueError("Incomplete PCM frame")
        remaining = memoryview(data)
        while remaining:
            if self.writer is None:
                self.index += 1
                self.path = self.folder / f"{self.kind}_{self.index:06d}.recording.wav"
                # Never overwrite a pre-existing backup.
                handle = self.path.open("xb")
                self.writer = wave.open(handle, "wb")
                self._handle = handle
                self.writer.setparams((self.channels, 2, self.rate, 0, "NONE", "not compressed"))
                self.size = 0
            amount = min(len(remaining), self.limit - self.size)
            self.writer.writeframesraw(remaining[:amount])
            remaining = remaining[amount:]
            self.size += amount
            if self.size == self.limit:
                self.close()
            elif time.monotonic() - self.synced_at >= 1:
                self.sync()

    def sync(self):
        if self.writer is not None:
            self.writer.writeframes(b"")
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self.synced_at = time.monotonic()

    def close(self):
        if self.writer is None:
            return
        self.sync()
        self.writer.close()
        self._handle.close()
        self.writer = None
        final = self.path.with_name(self.path.name.replace(".recording.wav", ".wav"))
        self.path.replace(final)
        self.log(f"5分バックアップ保存: {final.name} ({self.size / (self.rate * self.channels * 2):.1f}秒)")


def cleanup_expired_backups(base, excluded=(), now=None, log=lambda *a: None):
    """Delete only this module's completed chunks, never the main audio/results."""
    now = time.time() if now is None else now
    base = Path(base).resolve()
    excluded = {Path(p).resolve() for p in excluded if p}
    removed = 0
    for recording in base.iterdir():
        if not recording.is_dir() or not _plain_path(recording) or recording.resolve() in excluded:
            continue
        folder = recording / BACKUP_DIR
        if not folder.is_dir() or not _plain_path(folder) or folder.resolve().parent != recording.resolve():
            continue
        with STATE_LOCK:
            try:
                state = json.loads((folder / STATE_NAME).read_text(encoding="utf-8"))
                if not isinstance(state, dict) or not _plain_path(folder / STATE_NAME):
                    continue
                ended = float(state.get("ended_at", 0))
                if (state.get("schema") != 1 or state.get("status") != "succeeded"
                        or state.get("capture_issue") or state.get("quality_warning")
                        or not math.isfinite(ended) or ended <= 0 or ended >= month_ago(now)):
                    continue
                # A user can keep an apparently successful but inaccurate result's backups.
                if (folder / "保存する.txt").exists():
                    continue
                outputs = state.get("outputs", [])
                if len(outputs) != 2 or any(Path(n).name != n or not (recording / n).is_file() for n in outputs):
                    continue
                if any(recording.glob("*.pending")):
                    continue
                files = list(folder.iterdir())
                if any(not _plain_path(p) or not p.is_file() or
                       (p.name != STATE_NAME and not re.fullmatch(r"(?:mic|system)_\d{6}\.wav", p.name)) for p in files):
                    continue
                if any(p.stat().st_mtime >= month_ago(now) for p in files if p.name != STATE_NAME):
                    continue
                for p in files:
                    if p.name != STATE_NAME:
                        with open_recovery_file(p):
                            pass
                        p.unlink()
                        removed += 1
                (folder / STATE_NAME).unlink()
                folder.rmdir()
                log(f"1か月経過・文字起こし成功の5分バックアップを削除: {recording.name}")
            except (OSError, ValueError, TypeError):
                # Unknown/corrupt/in-use states must always be retained.
                continue
    return removed
