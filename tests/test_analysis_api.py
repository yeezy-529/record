"""Analysis interaction and API request regression tests; no paid requests."""
import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
SOURCES = {"App": PROJECT / "recorder_app.py", "Transcriber": PROJECT / "transcriber.py"}


def methods(class_name, names, namespace):
    source = SOURCES[class_name]
    tree = ast.parse(source.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    exec(compile(ast.Module(body=[cls], type_ignores=[]), str(source), "exec"), namespace)
    return namespace[class_name]


class InteractionTests(unittest.TestCase):
    def setUp(self):
        self.notices = []
        namespace = {"safe_messagebox_info": lambda *a: self.notices.append(a), "Path": Path}
        self.App = methods("App", {"_queue_changes_allowed", "_select_clicked_listbox_row",
            "remove_queue_on_double_click", "add_history_on_double_click", "remove_selected_queue",
            "add_selected_history_to_queue", "add_video_queue_from_dialog"}, namespace)
        self.app = self.App.__new__(self.App)
        self.app.transcription_running = False
        self.app.add_log = lambda *a: None
        self.saved = []
        self.app._save_transcription_queue = lambda: self.saved.append(True)
        self.app.refresh_queue_listbox = lambda: None

    def listbox(self, row=1, blank=False):
        self.selected = [0]
        def set_selection(index): self.selected[:] = [index]
        return SimpleNamespace(size=lambda: 3, nearest=lambda y: row,
            bbox=lambda index: (0, index * 20, 200, 20) if not blank else None,
            selection_clear=lambda *a: self.selected.clear(), selection_set=set_selection,
            curselection=lambda: tuple(self.selected))

    def test_double_click_removes_clicked_item_only(self):
        self.app.transcription_queue = [{"id": 0}, {"id": 1}, {"id": 2}]
        self.app.queue_listbox = self.listbox()
        self.assertEqual(self.app.remove_queue_on_double_click(SimpleNamespace(y=25)), "break")
        self.assertEqual(self.app.transcription_queue, [{"id": 0}, {"id": 2}])
        self.assertEqual(len(self.saved), 1)

    def test_blank_space_does_not_remove_last_row(self):
        self.app.transcription_queue = [{"id": 0}, {"id": 1}, {"id": 2}]
        self.app.queue_listbox = self.listbox(row=2)
        self.app.remove_queue_on_double_click(SimpleNamespace(y=95))
        self.assertEqual(len(self.app.transcription_queue), 3)
        self.assertEqual(self.saved, [])

    def test_running_double_click_refuses_queue_removal(self):
        self.app.transcription_running = True
        self.app.transcription_queue = [{"id": 0}, {"id": 1}, {"id": 2}]
        self.app.queue_listbox = self.listbox()
        self.app.remove_queue_on_double_click(SimpleNamespace(y=25))
        self.assertEqual(len(self.app.transcription_queue), 3)
        self.assertEqual(self.notices[0][0], "文字起こし中")

    def test_history_double_click_adds_clicked_folder(self):
        self.app.recording_history_listbox = self.listbox()
        self.app.recording_history_dirs = [Path("a"), Path("b"), Path("c")]
        added = []
        self.app._enqueue_recording_folder = lambda path: added.append(path)
        self.app.add_history_on_double_click(SimpleNamespace(y=25))
        self.assertEqual(added, [Path("b")])

    def test_running_history_and_video_addition_refused(self):
        self.app.transcription_running = True
        self.app.recording_history_listbox = self.listbox()
        self.app.add_history_on_double_click(SimpleNamespace(y=25))
        self.app.add_video_queue_from_dialog()
        self.assertEqual(len(self.notices), 2)


RETIRED_MODELS = ("gpt-4o-transcribe", "gpt-4o-mini-transcribe", "gpt-4o-transcribe-diarize")


class APITests(unittest.TestCase):
    def test_model_registry_and_presets(self):
        tree = ast.parse((PROJECT / "recorder_settings.py").read_text(encoding="utf-8"))
        values = {}
        names = {"MODEL_SIZE", "MODEL_CHOICES", "MODEL_FILENAME_CODES", "PATTERN_ROUTES", "API_TRANSCRIBE_MODELS"}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names:
                values[node.targets[0].id] = ast.literal_eval(node.value)
        self.assertEqual(values["MODEL_SIZE"], "gpt-transcribe")
        self.assertEqual(values["API_TRANSCRIBE_MODELS"], {"gpt-transcribe"})
        for routes in values["PATTERN_ROUTES"].values():
            self.assertTrue(all(route["model"] == "gpt-transcribe" for route in routes))
        supported = {"gpt-transcribe", "medium", "large-v3", "large-v3-turbo"}
        self.assertEqual(set(values["MODEL_CHOICES"]), supported)
        self.assertEqual(set(values["MODEL_FILENAME_CODES"]), supported)

    def test_settings_migrate_retired_models_and_preserve_local_model(self):
        from unittest.mock import Mock
        import os
        # Read and save isolated settings; the actual profile is never used.
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"USERPROFILE": folder}):
            import recorder_settings as settings
            path = Path(folder) / "settings.json"
            with patch.object(settings, "SETTINGS_FILE", path), patch.object(settings, "write_error_log", Mock()):
                for value in (*RETIRED_MODELS, "qwen3-asr-0.6b", ["invalid"], "large-v3"):
                    with self.subTest(model=value):
                        data = {"model_size": value, "beam_size": 10}
                        path.write_text(json.dumps(data), encoding="utf-8")
                        expected = "large-v3" if value == "large-v3" else "gpt-transcribe"
                        self.assertEqual(settings.load_user_settings(), {**data, "model_size": expected})
                        self.assertTrue(settings.save_user_settings(data))
                        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["model_size"], expected)

    def test_request_has_no_glossary_and_rejects_retired_models(self):
        calls = []
        mod = ModuleType("openai")
        mod.BadRequestError = type("BadRequestError", (Exception,), {})
        mod.APIStatusError = type("APIStatusError", (Exception,), {})
        class Client:
            def __init__(self, **kwargs):
                self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self.create))
            def create(self, **kwargs):
                calls.append(kwargs)
                return {"text": "テストです", "languages": [{"code": "ja"}]}
            def close(self): pass
        mod.OpenAI = Client
        namespace = {"LANGUAGE": "ja", "API_TRANSCRIBE_MODELS": {"gpt-transcribe"}}
        Transcriber = methods("Transcriber", {"_call_openai_transcription"}, namespace)
        t = Transcriber()
        t._api_client = t._api_client_key = None
        t.openai_api_key = "fake-not-a-real-key"
        t.resolve_api_key = lambda *a: t.openai_api_key
        t.vocab_prompt = "DO NOT SEND GLOSSARY"
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {"openai": mod}):
            audio = Path(folder) / "speech.wav"
            audio.write_bytes(b"mock")
            t.model_size = "gpt-transcribe"
            payload = t._call_openai_transcription(audio)
            self.assertEqual(payload["text"], "テストです")
            self.assertEqual(calls[-1]["model"], "gpt-transcribe")
            self.assertEqual(calls[-1]["response_format"], "json")
            self.assertEqual(calls[-1]["extra_body"], {"languages": ["ja"]})
            self.assertNotIn("language", calls[-1])
            self.assertNotIn("temperature", calls[-1])
            self.assertNotIn("prompt", calls[-1])
            self.assertNotIn("keywords", calls[-1].get("extra_body", {}))
            for model in RETIRED_MODELS:
                t.model_size = model
                with self.assertRaises(ValueError):
                    t._call_openai_transcription(audio)
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
