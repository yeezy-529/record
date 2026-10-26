"""Isolated regression tests: no real recordings, models, or paid API calls."""
import ast
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import recording_safety as safety


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.now = datetime(2026, 10, 6, 12).timestamp()
        self.old = datetime(2026, 9, 1, 12).timestamp()

    def tearDown(self):
        self.temp.cleanup()

    def recording(self, name="2026年09月01日12時00分", age=None, status="failed"):
        age = self.old if age is None else age
        root = self.base / name
        backup = root / safety.BACKUP_DIR
        backup.mkdir(parents=True)
        (backup / safety.STATE_NAME).write_text(json.dumps({"schema": 1, "ended_at": age, "status": status,
                                                          "outputs": ["transcript.txt", "transcript.json"]}))
        for name in ("mic_000001.wav", "system_000001.wav", "mic_000002.recording.wav"):
            p = backup / name
            p.write_bytes(b"synthetic-backup")
            os.utime(p, (age, age))
        for name in ("mixed.m4a", "mic.wav", "system.wav", "transcript.txt", "transcript.json"):
            (root / name).write_bytes(b"must remain")
        return root, backup

    def test_calendar_month_and_clamping(self):
        self.assertEqual(datetime.fromtimestamp(safety.month_ago(self.now)), datetime(2026, 9, 6, 12))
        self.assertEqual(datetime.fromtimestamp(safety.month_ago(datetime(2026, 3, 31, 12).timestamp())),
                         datetime(2026, 2, 28, 12))

    def test_only_old_chunks_deleted_failed_and_partial_included(self):
        root, backup = self.recording()
        items = safety.find_month_old_backups(self.base, now=self.now)
        self.assertEqual(len(items), 3)
        self.assertEqual(safety.delete_month_old_backups(self.base, items, now=self.now), (3, 0))
        for name in ("mixed.m4a", "mic.wav", "system.wav", "transcript.txt", "transcript.json"):
            self.assertTrue((root / name).exists())
        self.assertTrue((backup / safety.STATE_NAME).exists())

    def test_recent_and_exact_boundary_retained(self):
        self.recording(age=safety.month_ago(self.now))
        self.assertEqual(safety.find_month_old_backups(self.base, now=self.now), [])

    def test_protected_and_excluded_retained(self):
        root, backup = self.recording()
        self.assertEqual(safety.find_month_old_backups(self.base, excluded=[root], now=self.now), [])
        (backup / "保存する.txt").write_text("keep")
        self.assertEqual(safety.find_month_old_backups(self.base, now=self.now), [])

    def test_updated_files_and_forged_paths_retained(self):
        root, backup = self.recording()
        items = safety.find_month_old_backups(self.base, now=self.now)
        Path(items[0]["path"]).write_bytes(b"changed content after confirmation")
        items.append({"path": str(root / "mixed.m4a"), "size": 11, "mtime_ns": 0})
        removed, skipped = safety.delete_month_old_backups(self.base, items, now=self.now)
        self.assertEqual((removed, skipped), (2, 2))
        self.assertTrue((root / "mixed.m4a").exists())

    def test_corrupt_unknown_and_new_mtime_retained(self):
        root, backup = self.recording()
        for path in backup.glob("*.wav"):
            os.utime(path, (self.now, self.now))
        self.assertEqual(safety.find_month_old_backups(self.base, now=self.now), [])
        (backup / safety.STATE_NAME).write_text("broken")
        self.assertEqual(safety.find_month_old_backups(self.base, now=self.now), [])
        (backup / safety.STATE_NAME).unlink()
        root.rename(self.base / "unknown-date")
        self.assertEqual(safety.find_month_old_backups(self.base, now=self.now), [])

    def test_legacy_dated_folder(self):
        root, backup = self.recording()
        (backup / safety.STATE_NAME).unlink()
        self.assertEqual(len(safety.find_month_old_backups(self.base, now=self.now)), 3)

    def test_old_interrupted_recording_without_end_date(self):
        _, backup = self.recording()
        (backup / safety.STATE_NAME).write_text(json.dumps({"schema": 1, "started_at": self.old, "status": "recording"}))
        self.assertEqual(len(safety.find_month_old_backups(self.base, now=self.now)), 3)

    def test_invalid_json_shape_retained(self):
        _, backup = self.recording()
        (backup / safety.STATE_NAME).write_text("[]")
        self.assertEqual(safety.find_month_old_backups(self.base, now=self.now), [])
        self.assertEqual(safety.cleanup_expired_backups(self.base, now=self.now), 0)

    def test_automatic_retains_three_week_old_success(self):
        _, backup = self.recording(age=datetime(2026, 9, 15, 12).timestamp(), status="succeeded")
        (backup / "mic_000002.recording.wav").unlink()
        self.assertEqual(safety.cleanup_expired_backups(self.base, now=self.now), 0)
        self.assertTrue(backup.exists())

    def test_automatic_old_success_removes_only_completed_backups(self):
        root, backup = self.recording(status="succeeded")
        (backup / "mic_000002.recording.wav").unlink()
        self.assertEqual(safety.cleanup_expired_backups(self.base, now=self.now), 2)
        self.assertTrue((root / "mixed.m4a").exists())
        self.assertFalse(backup.exists())


def load_app():
    # Execute the actual UI controller methods with fake widgets. The installed
    # No GUI/audio runtime or real recordings are needed for this test.
    import threading
    source = ast.parse((PROJECT / "recorder_app.py").read_text(encoding="utf-8"))
    names = {"start_transcription_queue", "_update_analysis_elapsed", "_queue_job_started",
             "set_transcription_status", "_run_transcription_queue_worker", "_finish_transcription_queue"}
    app_node = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == "App")
    app_node.body = [node for node in app_node.body if isinstance(node, ast.FunctionDef) and node.name in names]
    selected = ast.Module(body=[app_node], type_ignores=[])
    namespace = {"time": time, "Path": Path, "threading": threading, "safe_messagebox_info": lambda *a: None}
    exec(compile(selected, str(PROJECT / "recorder_app.py"), "exec"), namespace)
    return SimpleNamespace(**namespace)


def verify_ui():
    class Widget:
        def __init__(self):
            self.value = ""
            self.config = {}
            self.running = False
        def set(self, value): self.value = value
        def get(self): return self.value
        def configure(self, **kw): self.config.update(kw)
        def start(self): self.running = True
        def stop(self): self.running = False
    class Root:
        def __init__(self): self.callbacks = {}; self.counter = 0
        def after(self, delay, callback):
            self.counter += 1
            self.callbacks[self.counter] = callback
            return self.counter
        def after_cancel(self, token): self.callbacks.pop(token, None)
    class DeferredThread:
        def __init__(self, target, **kw): self.target = target
        def start(self): pass
    m = load_app()
    for success in (True, False):
        app = m.App.__new__(m.App)
        app.root = Root()
        for name in ("analysis_status_var", "analysis_detail_var", "status_var", "current_transcription_var",
                     "start_transcribe_btn", "backup_cleanup_btn", "analysis_progress"):
            setattr(app, name, Widget())
        app.transcription_queue = [{"output_dir": Path("meeting")}]
        app.transcription_running = app.is_closing = app._backup_cleanup_busy = False
        app._analysis_timer_job = None
        app.recorder = SimpleNamespace(is_recording=False)
        app.run_on_ui_thread = lambda fn, *a: fn(*a)
        app.add_log = lambda *a: None
        app._save_transcription_queue = lambda: None
        app.refresh_queue_listbox = lambda: None
        app.refresh_status_banner = lambda: None
        def simulated_job(*a, **kw):
            assert "実行中" in app.analysis_status_var.get()
            app._transcription_phase = "API 自分: 1/3 区間"
            app._update_analysis_elapsed()
            assert "経過" in app.analysis_detail_var.get()
            assert "API 自分" in app.analysis_detail_var.get()
            return success
        app.run_transcription = simulated_job
        with patch.object(m.threading, "Thread", DeferredThread):
            app.start_transcription_queue()
        assert app.transcription_running
        assert app.start_transcribe_btn.config["state"] == "disabled"
        assert app.analysis_progress.running
        assert "準備中" in app.analysis_status_var.get()
        app._run_transcription_queue_worker()
        assert not app.transcription_running
        assert app.start_transcribe_btn.config["state"] == "normal"
        assert app._analysis_timer_job is None
        assert not app.root.callbacks
        assert f"{int(success)}/1 件成功" in app.analysis_status_var.get()
        assert len(app.transcription_queue) == int(not success)
    text = "\n".join((PROJECT / name).read_text(encoding="utf-8")
                     for name in ("recorder_settings.py", "recorder_app.py", "transcriber.py"))
    assert "QwenLocalModel" not in text and "QWEN_MODEL" not in text
    assert "from qwen" not in text
    print("ANALYSIS_CONTROLLER_START_PROGRESS_SUCCESS_FAILURE_OK (rendering not tested)")


if __name__ == "__main__":
    ast.parse((PROJECT / "録音.py").read_text(encoding="utf-8"))
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BackupTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
    verify_ui()
