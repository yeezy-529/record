"""Quiet-mode regression tests with fake devices and synthetic audio only."""
import ast
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from silent_recording import (RECORD_ONLY_LABEL, RECORD_ONLY_MISSING_LABEL,
                              is_record_only_device, is_virtual_cable,
                              system_device_choices, validate_record_only_device)

profile = tempfile.TemporaryDirectory(prefix='record-quiet-test-')
with patch.dict(os.environ, {'USERPROFILE': profile.name}):
    import audio_recorder as audio

CABLE = {'name': 'CABLE Input (VB-Audio Virtual Cable) [Loopback]', 'index': 50,
         'defaultSampleRate': 48000, 'maxInputChannels': 2, 'isLoopbackDevice': True}


def app_methods():
    tree = ast.parse((ROOT / 'recorder_app.py').read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'App')
    names = {'_confirm_record_only_setup', '_warn_record_only_silence', 'update_timer',
             'start_recording', '_option_index'}
    cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
    namespace = dict(time=time, threading=SimpleNamespace(Thread=Mock()),
                     RECORD_ONLY_MISSING_LABEL=RECORD_ONLY_MISSING_LABEL,
                     RECORD_ONLY_SETUP='setup', validate_record_only_device=validate_record_only_device,
                     messagebox=SimpleNamespace(askyesno=Mock(return_value=False)),
                     safe_messagebox_info=Mock())
    exec(compile(ast.Module(body=[cls], type_ignores=[]), 'controller', 'exec'), namespace)
    return namespace


class QuietModeTests(unittest.TestCase):
    def test_detects_only_exact_vendor_and_render_side(self):
        self.assertTrue(is_record_only_device(CABLE))
        self.assertTrue(is_record_only_device({'name': CABLE['name'].lower()}))
        for name in ('CABLE Output (VB-Audio Virtual Cable)', 'CABLE Input (Realtek)',
                     'Speaker', 'Microphone', ''):
            self.assertFalse(is_record_only_device({'name': name}))
        self.assertTrue(is_virtual_cable('CABLE Output (VB-Audio Virtual Cable)'))

    def test_missing_device_is_explicit_placeholder(self):
        self.assertEqual(system_device_choices([{'name': 'Speaker'}]), [None, RECORD_ONLY_MISSING_LABEL])
        self.assertEqual(system_device_choices([]), [RECORD_ONLY_MISSING_LABEL])
        self.assertEqual(system_device_choices([dict(CABLE, record_only=True)]), [RECORD_ONLY_LABEL])

    def test_validation_does_not_accept_physical_fallback(self):
        validate_record_only_device(dict(CABLE, record_only=True))
        for device in ({}, CABLE, {'name': 'Speaker', 'index': 1, 'record_only': True},
                       dict(CABLE, record_only=True, index=None)):
            with self.assertRaises(RuntimeError):
                validate_record_only_device(device)

    def test_enumeration_keeps_virtual_beyond_three_physical_devices(self):
        physical = [dict(CABLE, name=f'Speaker {i}', index=i) for i in range(5)]
        mic = dict(CABLE, name='Microphone Realtek', index=7, isLoopbackDevice=False)
        virtual_mic = dict(CABLE, name='CABLE Output (VB-Audio Virtual Cable)', isLoopbackDevice=False)
        p = Mock()
        p.get_loopback_device_info_generator.return_value = iter(physical + [CABLE])
        p.get_device_count.return_value = 2
        p.get_device_info_by_index.side_effect = [mic, virtual_mic]
        with patch.object(audio.pyaudio, 'PyAudio', return_value=p):
            system, microphones = audio.AudioRecorder.list_devices()
        self.assertEqual(len(system), 4)
        self.assertTrue(system[-1]['record_only'])
        self.assertEqual([d['index'] for d in microphones], [7])
        p.terminate.assert_called_once()
        p.open.assert_not_called()

    def test_invalid_record_only_start_never_opens_stream(self):
        recorder = audio.AudioRecorder(Mock())
        recorder.stop = Mock()
        p = Mock()
        p.get_device_info_by_index.return_value = dict(CABLE, name='Speaker Realtek')
        with patch.object(audio.pyaudio, 'PyAudio', return_value=p), patch.object(audio, 'write_error_log'):
            with self.assertRaises(RuntimeError):
                recorder.start(1, 2, record_only=True)
        p.open.assert_not_called()
        recorder.stop.assert_called_once()

    def test_input_stream_never_plays_to_output(self):
        recorder = audio.AudioRecorder(Mock())
        recorder.p = Mock()
        recorder.p.get_device_info_by_index.return_value = CABLE
        recorder._open_stream_with_fallback(50, 48000, 2, '相手音声')
        kwargs = recorder.p.open.call_args.kwargs
        self.assertTrue(kwargs['input'])
        self.assertEqual(kwargs['input_device_index'], 50)
        self.assertNotIn('output', kwargs)
        self.assertNotIn('output_device_index', kwargs)

    def test_setup_confirmation_can_cancel_and_is_cached(self):
        ns = app_methods()
        app = ns['App']()
        app.root = object()
        app._record_only_confirmed = False
        self.assertTrue(app._confirm_record_only_setup({'name': 'Speaker'}))
        device = dict(CABLE, record_only=True)
        self.assertFalse(app._confirm_record_only_setup(device))
        ns['messagebox'].askyesno.return_value = True
        self.assertTrue(app._confirm_record_only_setup(device))
        self.assertTrue(app._confirm_record_only_setup(device))
        self.assertEqual(ns['messagebox'].askyesno.call_count, 2)

    def test_missing_choice_returns_without_starting_worker(self):
        ns = app_methods()
        app = ns['App']()
        app._starting_recording = app._saving_recording = False
        app.recorder = SimpleNamespace(is_recording=False)
        app.stop_preview_level_meter = Mock()
        app.system_device_var = Mock(get=Mock(return_value=RECORD_ONLY_MISSING_LABEL))
        app.mic_device_var = Mock(get=Mock(return_value='Mic'))
        app._system_values = [RECORD_ONLY_MISSING_LABEL]
        app._mic_values = ['Mic']
        app.start_recording()
        ns['safe_messagebox_info'].assert_called_once()
        ns['threading'].Thread.assert_not_called()

    def test_valid_selection_passes_virtual_index_and_mode_to_recorder(self):
        ns = app_methods()
        class ImmediateThread:
            def __init__(self, target, **kwargs): self.target = target
            def start(self): self.target()
        ns['threading'].Thread = ImmediateThread
        app = ns['App']()
        app._starting_recording = app._saving_recording = False
        app.recorder = SimpleNamespace(is_recording=False, start=Mock())
        app.stop_preview_level_meter = Mock()
        app.system_device_var = Mock(get=Mock(return_value=RECORD_ONLY_LABEL))
        app.mic_device_var = Mock(get=Mock(return_value='Mic'))
        app.system_muted_var = Mock(get=Mock(return_value=False))
        app._system_values = [RECORD_ONLY_LABEL]
        app._mic_values = ['Mic']
        app.system_devices = [dict(CABLE, record_only=True)]
        app.mic_devices = [{'index': 7}]
        app._confirm_record_only_setup = Mock(return_value=True)
        app._finish_recording_start = Mock()
        app.run_on_ui_thread = Mock()
        for name in ('memo_text', 'status_var', 'start_btn', 'reload_btn', 'system_combo', 'mic_combo'):
            setattr(app, name, Mock())
        app.start_recording()
        app.recorder.start.assert_called_once_with(50, 7, record_only=True)
        app.run_on_ui_thread.assert_called_once_with(app._finish_recording_start, None)

    def test_short_audio_burst_is_remembered_between_ui_ticks(self):
        recorder = audio.AudioRecorder(Mock())
        stream = Mock()
        stream.read.return_value = b'\x00\x10' * 100
        recorder._write_recording_frame = Mock(side_effect=lambda *args: recorder._capture_stop.set())
        recorder._capture_loop(stream, 'system_level', 'test', 'test', 'system')
        self.assertTrue(recorder.system_audio_seen)
        self.assertGreater(recorder.system_level, 0)
        self.assertIsNone(recorder.capture_error)

    def test_silence_warning_never_stops_timer_or_recording(self):
        for quiet, seen, muted, expected in ((False, False, False, 0), (True, False, False, 1),
                                             (True, True, False, 0), (True, False, True, 0)):
            ns = app_methods()
            app = ns['App']()
            app.recorder = SimpleNamespace(capture_error=None, is_recording=True, record_only=quiet,
                                           system_audio_seen=seen, system_muted_by_user=muted)
            app._saving_recording = app._record_only_warning_shown = False
            app._recording_started_at = time.monotonic() - 16
            app.stop_recording = Mock()
            app.add_log = Mock()
            app.timer_var = Mock()
            app.refresh_status_banner = Mock()
            app.root = SimpleNamespace(after=Mock(return_value='scheduled'))
            app.update_timer()
            app.update_timer()
            self.assertEqual(ns['safe_messagebox_info'].call_count, expected)
            self.assertEqual(app.root.after.call_count, 2)
            app.stop_recording.assert_not_called()
            self.assertTrue(app.recorder.is_recording)


if __name__ == '__main__':
    unittest.main(verbosity=2)
