"""Exercise real WAV writers with synthetic PCM; never open audio devices."""
import os
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
profile = tempfile.TemporaryDirectory(prefix='record-storage-test-')
with patch.dict(os.environ, {'USERPROFILE': profile.name}):
    import audio_recorder as audio
from recording_safety import BACKUP_DIR


class AudioStorageTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(dir=profile.name)
        self.recorder = audio.AudioRecorder(lambda *args: None)
        self.recorder.output_dir = Path(self.folder.name)
        self.recorder.system_rate = self.recorder.mic_rate = 100
        self.recorder.system_channels = 2
        self.recorder.mic_channels = 1
        self.recorder.system_wav = self.recorder.output_dir / 'system.wav'
        self.recorder.mic_wav = self.recorder.output_dir / 'mic.wav'
        self.recorder._open_recording_writers()

    def tearDown(self):
        for kind in ('system', 'mic'):
            if getattr(self.recorder, kind + '_writer') is not None:
                self.recorder._finalize_recording_writer(kind)
        self.folder.cleanup()

    def test_checkpoint_is_playable_and_tracks_remain_separate(self):
        mic = struct.pack('<h', 1234) * 100
        system = struct.pack('<hh', 5678, -5678) * 100
        for kind, data in (('mic', mic), ('system', system)):
            self.recorder._write_recording_frame(kind, data)
            self.recorder._checkpoint_recording_writer(kind, force=True)
            with wave.open(str(getattr(self.recorder, kind + '_recording_wav')), 'rb') as wav:
                self.assertEqual(wav.getnframes(), 100)
                self.assertEqual(wav.readframes(100), data)
        self.assertIsNone(self.recorder.p)
        self.assertIsNone(self.recorder.mic_stream)
        self.assertIsNone(self.recorder.system_stream)

    def test_five_minute_boundary_and_finalization(self):
        pcm = struct.pack('<h', 800) * (301 * 100)
        self.recorder._write_recording_frame('mic', pcm)
        self.assertTrue(self.recorder._finalize_recording_writer('mic'))
        backup = self.recorder.output_dir / BACKUP_DIR
        parts = sorted(backup.glob('mic_*.wav'))
        self.assertEqual([p.name for p in parts], ['mic_000001.wav', 'mic_000002.wav'])
        counts = []
        for part in parts:
            with wave.open(str(part), 'rb') as wav:
                counts.append(wav.getnframes())
        self.assertEqual(counts, [30000, 100])
        with wave.open(str(self.recorder.mic_wav), 'rb') as wav:
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)
        self.assertFalse(self.recorder.mic_recording_wav.exists())

    def test_stopped_capture_does_not_append(self):
        self.recorder._capture_stop.set()
        self.recorder._write_recording_frame('mic', b'\x01\x00' * 20)
        self.assertEqual(self.recorder.mic_recorded_bytes, 0)

    def test_interrupted_wav_header_recovery(self):
        path = self.recorder.output_dir / 'interrupted.recording.wav'
        pcm = struct.pack('<h', 321) * 100
        with wave.open(str(path), 'wb') as wav:
            wav.setparams((1, 2, 100, 0, 'NONE', 'not compressed'))
            wav.writeframes(pcm)
        with path.open('r+b') as handle:
            handle.seek(4)
            handle.write(struct.pack('<I', 36))
            handle.seek(40)
            handle.write(struct.pack('<I', 0))
        self.assertTrue(audio.AudioRecorder._repair_incomplete_wav(path))
        with wave.open(str(path), 'rb') as wav:
            self.assertEqual(wav.getnframes(), 100)
            self.assertEqual(wav.readframes(100), pcm)


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        profile.cleanup()
