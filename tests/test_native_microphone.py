"""Native-channel capture regressions; no live devices, API calls or user audio."""
import json
import math
import os
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PROFILE = tempfile.TemporaryDirectory(prefix='record-native-mic-')
with patch.dict(os.environ, {'USERPROFILE': PROFILE.name}):
    import audio_recorder as audio
    import recorder_app as ui
from recording_io import pcm16_to_mono, PcmIntegrityMonitor, BufferedAudioWriter
from recording_safety import BACKUP_DIR, STATE_NAME


def pcm(values):
    return struct.pack('<' + 'h' * len(values), *values)


def corrupt_pcm(rate=48000):
    # Model the duplicated stereo pairs and packet gaps found in bad mono reads.
    values = []
    for i in range(rate // 2):
        value = int(8000 * math.sin(2 * math.pi * 130 * i / rate))
        if (i // 240) % 2:
            value += 8000
        values.extend((value, value))
    return pcm(values)


class NativeMicrophoneTests(unittest.TestCase):
    def setUp(self):
        self.recorder = audio.AudioRecorder(Mock())

    def open_input(self, channels, fail=None):
        device = {'name': 'Microphone Realtek', 'maxInputChannels': channels,
                  'defaultSampleRate': 48000, 'hostApi': 2}
        self.recorder.p = Mock()
        self.recorder.p.get_device_info_by_index.return_value = device
        self.recorder.p.get_host_api_info_by_index.return_value = {'name': 'Windows WASAPI'}
        if fail:
            self.recorder.p.open.side_effect = fail
        self.recorder._open_stream_with_fallback(12, 48000, 1, 'マイク')

    def test_stereo_microphone_is_never_opened_as_mono(self):
        self.open_input(2)
        self.assertEqual(self.recorder.p.open.call_args.kwargs['channels'], 2)
        self.assertEqual(self.recorder.mic_capture_channels, 2)
        self.assertEqual(self.recorder.mic_channels, 1)
        details = self.recorder._input_formats['mic']
        self.assertEqual(details['host_api'], 'Windows WASAPI')
        self.assertEqual(details['device_name'], 'Microphone Realtek')
        self.assertEqual((details['capture_channels'], details['saved_channels']), (2, 1))

    def test_true_mono_headset_remains_mono(self):
        self.open_input(1)
        self.assertEqual(self.recorder.p.open.call_args.kwargs['channels'], 1)
        self.assertEqual(self.recorder.mic_capture_channels, 1)

    def test_multichannel_microphone_is_not_silently_truncated(self):
        self.open_input(4)
        self.assertEqual(self.recorder.p.open.call_args.kwargs['channels'], 4)

    def test_failure_never_falls_back_to_unsafe_mono(self):
        with patch.object(audio.time, 'sleep'), patch.object(audio, 'write_error_log'):
            with self.assertRaises(RuntimeError):
                self.open_input(2, OSError('format rejected'))
        self.assertTrue(self.recorder.p.open.call_args_list)
        self.assertEqual({c.kwargs['channels'] for c in self.recorder.p.open.call_args_list}, {2})

    def test_downmix_preserves_frame_count_and_does_not_overflow(self):
        data = pcm([32767, 32767, -32768, -32768, 1000, 3000, -1000, 1000])
        self.assertEqual(pcm16_to_mono(data, 2), pcm([32767, -32768, 2000, 0]))
        mono = pcm([123, -456])
        self.assertIs(pcm16_to_mono(mono, 1), mono)
        self.assertEqual(pcm16_to_mono(pcm([100, 200, 300, 400]), 4), pcm([250]))

    def test_incomplete_frame_is_rejected(self):
        for data, channels in ((b'\0', 1), (b'\0\0', 2), (b'', 0)):
            with self.assertRaises(ValueError):
                pcm16_to_mono(data, channels)

    def storage(self, folder):
        r = self.recorder = audio.AudioRecorder(Mock())
        r.output_dir = Path(folder)
        r.system_rate = r.mic_rate = 100
        r.system_channels = 2
        r.mic_capture_channels = 2
        r.mic_channels = 1
        r.system_wav = r.output_dir / 'system.wav'
        r.mic_wav = r.output_dir / 'mic.wav'
        r._open_recording_writers()
        return r

    def finish(self):
        for kind in ('system', 'mic'):
            self.recorder._finalize_recording_writer(kind)

    def test_native_capture_is_downmixed_once_in_both_writer_paths(self):
        for buffered in (False, True):
            with self.subTest(buffered=buffered), tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
                r = self.storage(folder)
                if buffered:
                    r._disk_writers['mic'] = BufferedAudioWriter(
                        lambda data: r._buffered_append('mic', data), Mock())
                data = pcm([1000, 3000] * 100)
                r._write_recording_frame('mic', data)
                if buffered:
                    self.assertTrue(r._disk_writers['mic'].finish(2))
                    r._disk_writers.clear()
                self.finish()
                for path in (r.mic_wav, r.output_dir / BACKUP_DIR / 'mic_000001.wav'):
                    with wave.open(str(path), 'rb') as w:
                        self.assertEqual((w.getnchannels(), w.getnframes()), (1, 100))
                        self.assertEqual(w.readframes(100), pcm([2000] * 100))
                self.assertEqual(r.mic_recorded_bytes, 200)

    def test_mute_is_applied_before_downmix_and_retains_duration(self):
        r = self.recorder
        r.mic_capture_channels = 2
        r.mic_channels = 1
        r.mic_muted_by_user = True
        data, level = r._apply_mute_and_gate('mic', pcm([1000, 3000] * 20), 50)
        self.assertEqual(level, 0)
        self.assertEqual(r._prepare_recording_frame('mic', data), bytes(40))

    def test_warning_is_advisory_and_persisted_without_changing_audio(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            r = self.storage(folder)
            r.mic_capture_channels = 1
            r.mic_rate = 48000
            r._mic_integrity = PcmIntegrityMonitor(48000)
            r.is_recording = True
            data = corrupt_pcm()
            self.assertEqual(r._prepare_recording_frame('mic', data), data)
            self.assertTrue(r.capture_warning)
            self.assertTrue(r.is_recording)
            self.assertIsNone(r.capture_error)
            self.assertFalse(r._capture_stop.is_set())
            info = json.loads((r.output_dir / 'recording_info.json').read_text(encoding='utf-8'))
            self.assertEqual(info['quality_warnings'][0]['code'], 'paired_pcm_discontinuity')
            state = json.loads((r.output_dir / BACKUP_DIR / STATE_NAME).read_text(encoding='utf-8'))
            self.assertTrue(state['quality_warning'])
            self.finish()

    def test_stereo_duplicate_channels_are_not_a_warning_after_downmix(self):
        self.recorder.mic_capture_channels = 2
        self.recorder.mic_channels = 1
        self.recorder._mic_integrity = PcmIntegrityMonitor(48000)
        samples = [int(10000 * math.sin(2 * math.pi * 220 * i / 48000)) for i in range(48000)]
        stereo = pcm([v for sample in samples for v in (sample, sample)])
        self.assertEqual(self.recorder._prepare_recording_frame('mic', stereo), pcm(samples))
        self.assertIsNone(self.recorder.capture_warning)

    def test_stop_preserves_quality_warning_for_source_and_backup_retention(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            r = self.storage(folder)
            r.p = Mock()
            r.is_recording = True
            r.capture_warning = 'audio needs review'
            r._write_recording_frame('mic', pcm([1000, 3000] * 100))
            r.stop()
            state = json.loads((r.output_dir / BACKUP_DIR / STATE_NAME).read_text(encoding='utf-8'))
            self.assertTrue(state['quality_warning'])
            self.assertTrue(r.mic_wav.exists())

    def test_monitor_handles_chunk_boundaries_and_does_not_report_twice(self):
        m = PcmIntegrityMonitor(48000)
        data = corrupt_pcm()
        issues = [m.feed(data[i:i + 4096]) for i in range(0, len(data), 4096)]
        self.assertEqual(sum(issue is not None for issue in issues), 1)
        self.assertIsNone(m.feed(data))
        self.assertEqual(len(m._buffer), 0)

    def test_silence_and_clean_audio_do_not_trigger_warning(self):
        for data in (bytes(96000), pcm([1500] * 48000),
                     pcm([int(12000 * math.sin(i * .02)) for i in range(48000)])):
            self.assertIsNone(PcmIntegrityMonitor(48000).feed(data))

    def test_warning_is_visible_on_recording_status(self):
        app = ui.App.__new__(ui.App)
        app.status_banner = object()
        app.recorder = SimpleNamespace(record_only=False, capture_warning='check audio')
        app.status_var = Mock(get=Mock(return_value='録音中'))
        app.timer_var = Mock(get=Mock(return_value='録音時間: 00:10'))
        app.current_transcription_var = Mock(get=Mock(return_value='待機中'))
        app.accent_color = 'blue'; app.text_color = 'white'; app.muted_color = 'gray'
        for name in ('status_title_var', 'status_detail_var', 'status_title_label',
                     'status_detail_label', 'current_transcription_label'):
            setattr(app, name, Mock())
        app.refresh_status_banner()
        app.status_title_var.set.assert_called_with('● 録音中（音声要確認）')
        self.assertIn('録音は継続中', app.status_detail_var.set.call_args.args[0])


if __name__ == '__main__':
    unittest.main(verbosity=2)
