"""Fault injection and synthetic PCM only; no real recordings or paid API calls."""
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PROFILE = tempfile.TemporaryDirectory(prefix='record-v126-test-')
with patch.dict(os.environ, {'USERPROFILE': PROFILE.name}):
    import audio_recorder as audio
    import recorder_app as ui
    import speech_timing
    from transcriber import Transcriber
from api_pipeline import ApiWindowPipeline
from recording_io import BufferedAudioWriter, release_audio_session
from recording_library import RecordingLibrary
from transcript_store import atomic_json, find_transcript_file, recover_publication


def make_wav(path, value=1000, seconds=1, rate=16000, channels=1):
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
        stream.writeframes(struct.pack('<h', value) * round(seconds * rate * channels))


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=PROFILE.name)
        self.base = Path(self.temp.name)
        self.folder = self.base / '2026年10月01日10時00分'
        self.folder.mkdir()
        self.txt = self.folder / (self.folder.name + '.txt')
        self.rows = [dict(start=0., end=1., speaker='自分', source='mic', text='会議のテストです。')]
        self.t = Transcriber(Mock())
        self.library = RecordingLibrary(self.base, Mock())

    def tearDown(self):
        self.temp.cleanup()

    def test_json_prepare_failure_keeps_previous_success_visible(self):
        self.t.export_transcript(self.rows, self.txt)
        before = self.txt.read_bytes()
        with patch.object(self.t, 'export_transcript_json', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                self.t.export_transcript(self.rows, self.txt)
        self.assertEqual(self.txt.read_bytes(), before)
        self.assertEqual(find_transcript_file(self.folder, '.txt'), self.txt)
        self.assertFalse(self.txt.with_suffix('.pending').exists())

    def test_second_commit_failure_rolls_back_both_outputs(self):
        self.t.export_transcript(self.rows, self.txt)
        original = {p: p.read_bytes() for p in (self.txt, self.txt.with_suffix('.json'))}
        rename = Path.replace
        def fail_json(source, target):
            if source.name.endswith('.saving.json'):
                raise OSError('commit failure')
            return rename(source, target)
        with patch.object(Path, 'replace', fail_json), self.assertRaises(OSError):
            self.t.export_transcript([dict(self.rows[0], text='新しい結果です。')], self.txt)
        for path, content in original.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertFalse(self.txt.with_suffix('.pending').exists())

    def test_crash_marker_can_restore_previous_pair(self):
        self.t.export_transcript(self.rows, self.txt)
        for path in (self.txt, self.txt.with_suffix('.json')):
            path.with_suffix(path.suffix + '.previous').write_bytes(path.read_bytes())
        self.txt.write_text('incomplete new output', encoding='utf-8')
        atomic_json(self.txt.with_suffix('.pending'), dict(schema=1, had_pair=True))
        previous = find_transcript_file(self.folder, '.txt')
        self.assertTrue(previous.name.endswith('.previous'))
        recover_publication(self.txt)
        self.assertIn('会議のテスト', self.txt.read_text(encoding='utf-8'))
        self.assertFalse(self.txt.with_suffix('.pending').exists())

    def test_partial_preexisting_output_survives_failed_commit(self):
        self.txt.write_text('existing notes', encoding='utf-8')
        rename = Path.replace
        def fail_json(source, target):
            if source.name.endswith('.saving.json'): raise OSError('commit failure')
            return rename(source, target)
        with patch.object(Path,'replace',fail_json), self.assertRaises(OSError):
            self.t.export_transcript(self.rows,self.txt)
        self.assertEqual(self.txt.read_text(encoding='utf-8'),'existing notes')
        self.assertFalse(self.txt.with_suffix('.json').exists())

    def test_unknown_pending_is_not_destructively_repaired(self):
        self.txt.write_text('keep', encoding='utf-8')
        self.txt.with_suffix('.pending').write_text('legacy', encoding='utf-8')
        recover_publication(self.txt)
        self.assertEqual(self.txt.read_text(encoding='utf-8'), 'keep')

    def job(self):
        self.t.export_transcript(self.rows, self.txt)
        return dict(output_dir=self.folder, txt_out=self.txt, system_wav=self.folder/'system.wav',
                    mic_wav=self.folder/'mic.wav', auto_title_from_transcript=True)

    def test_file_rename_failure_cannot_stale_folder_reference(self):
        job = self.job()
        rename = Path.rename
        def fail_txt(source, target):
            if source.suffix == '.txt':
                raise OSError('locked txt')
            return rename(source, target)
        with patch.object(Path, 'rename', fail_txt), self.assertRaises(OSError):
            self.library.rename_from_transcript(job, self.rows)
        self.assertTrue(Path(job['output_dir']).is_dir())
        self.assertTrue(Path(job['txt_out']).is_file())

    def test_folder_rename_failure_rolls_back_file_names(self):
        job = self.job()
        rename = Path.rename
        def fail_folder(source, target):
            if source == self.folder:
                raise OSError('locked folder')
            return rename(source, target)
        with patch.object(Path, 'rename', fail_folder), self.assertRaises(OSError):
            self.library.rename_from_transcript(job, self.rows)
        self.assertTrue(self.txt.exists())
        self.assertTrue(self.txt.with_suffix('.json').exists())
        self.assertEqual(job['output_dir'], self.folder)

    def test_successful_rename_updates_all_job_paths(self):
        job = self.job()
        self.assertTrue(self.library.rename_from_transcript(job, self.rows))
        self.assertTrue(Path(job['txt_out']).is_file())
        self.assertEqual(Path(job['mic_wav']).parent, job['output_dir'])
        metadata = json.loads(Path(job['txt_out']).with_suffix('.json').read_text(encoding='utf-8'))['metadata']
        self.assertEqual(metadata['output_dir'], str(job['output_dir']))

    def prepare_mix(self, recorder_factory=audio.AudioRecorder, rows=None):
        for name in ('mic.wav', 'system.wav'):
            make_wav(self.folder/name)
        result = dict(output_dir=self.folder)
        rows = rows or [dict(source='mic'), dict(source='system')]
        self.library.prepare_safe_mix(result, rows, recorder_factory, Transcriber._probe_duration_seconds)
        return result

    def test_same_duration_silent_mix_is_not_trusted(self):
        audio.run_hidden(['ffmpeg', '-y', '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                          '-t', '1', '-c:a', 'aac', str(self.folder/'mixed.m4a')],
                         check=True, capture_output=True)
        helper = Mock()
        helper._create_mixed_audio.return_value = None
        result = self.prepare_mix(lambda *args: helper)
        self.assertFalse(result['safe_to_cleanup'])
        self.assertTrue((self.folder/'mic.wav').exists())

    def test_regenerated_silent_mix_is_rejected(self):
        def factory(*args):
            helper = SimpleNamespace()
            def create(*args):
                audio.run_hidden(['ffmpeg', '-y', '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                                  '-t', '1', '-c:a', 'aac', str(helper.mixed_compressed)],
                                 check=True, capture_output=True)
                return helper.mixed_compressed
            helper._create_mixed_audio = create
            return helper
        self.assertFalse(self.prepare_mix(factory)['safe_to_cleanup'])

    def test_fresh_decodable_mix_authorizes_only_verified_sources(self):
        result = self.prepare_mix()
        self.assertTrue(result['safe_to_cleanup'])
        self.assertEqual(set(result['validated_sources']), {'mic', 'system'})
        self.assertTrue(result['validated_mix'])
        self.assertTrue((self.folder/'mic.wav').exists())

    def test_estimated_time_preserves_sources_without_mixing(self):
        factory = Mock()
        rows = [dict(source='mic', timing='estimated_window'), dict(source='system')]
        self.assertFalse(self.prepare_mix(factory, rows)['safe_to_cleanup'])
        factory.assert_not_called()

    def test_changed_mix_cannot_authorize_cleanup(self):
        result = self.prepare_mix()
        Path(result['mixed_wav']).write_bytes(b'changed')
        app = ui.App.__new__(ui.App); app.add_log = Mock()
        app.cleanup_non_mixed_audio(result)
        self.assertTrue((self.folder/'mic.wav').exists())

    def test_duration_index_survives_restart(self):
        make_wav(self.folder/'mic.wav')
        first = self.library.scan(minimum=0)
        second = RecordingLibrary(self.base)
        with patch.object(second, 'duration', side_effect=AssertionError('must use persistent cache')):
            self.assertEqual(second.scan(minimum=0), first)

    def test_duration_change_invalidates_cache(self):
        make_wav(self.folder/'mic.wav')
        self.assertEqual(self.library.cached_duration(self.folder), 1.)
        make_wav(self.folder/'mic.wav', seconds=2)
        self.assertEqual(self.library.cached_duration(self.folder), 2.)


class BufferTests(unittest.TestCase):
    def test_device_producer_does_not_wait_for_disk(self):
        gate, entered = threading.Event(), threading.Event()
        received = []
        def append(data):
            entered.set(); gate.wait(2); received.append(data)
        writer = BufferedAudioWriter(append, Mock(), max_chunks=4)
        writer.submit(b'one'); self.assertTrue(entered.wait(1))
        start = time.monotonic()
        writer.submit(b'two'); writer.submit(b'three')
        self.assertLess(time.monotonic()-start, .1)
        self.assertFalse(writer.finish(.01))
        self.assertFalse(writer.submit(b'after stop'))
        gate.set(); self.assertTrue(writer.finish(1))
        self.assertEqual(received, [b'one', b'two', b'three'])

    def test_buffer_is_bounded_and_overflow_is_reported(self):
        gate, entered = threading.Event(), threading.Event()
        def append(data): entered.set(); gate.wait(2)
        writer = BufferedAudioWriter(append, Mock(), max_chunks=1)
        writer.submit(b'one'); self.assertTrue(entered.wait(1)); writer.submit(b'two')
        with self.assertRaises(RuntimeError): writer.submit(b'three')
        gate.set(); self.assertTrue(writer.finish(1))

    def test_writer_failure_is_reported(self):
        notice = Mock()
        writer = BufferedAudioWriter(Mock(side_effect=OSError('full disk')), notice)
        writer.submit(b'one'); self.assertTrue(writer.finish(1))
        self.assertIsInstance(writer.error, OSError)
        notice.assert_called_once()

    def test_blocked_read_session_is_quarantined_with_deadline(self):
        gate = threading.Event()
        thread = threading.Thread(target=gate.wait, daemon=True); thread.start()
        device = Mock(); stream = Mock()
        start = time.monotonic()
        self.assertFalse(release_audio_session(device, [('system', thread, stream)], None, Mock(), timeout=.02))
        self.assertLess(time.monotonic()-start, .2)
        stream.close.assert_not_called()
        gate.set(); thread.join(1)
        for _ in range(100):
            if stream.close.called: break
            time.sleep(.005)
        stream.close.assert_called_once()

    def test_recorder_flushes_both_buffers_before_publishing(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            r = audio.AudioRecorder(Mock()); r.output_dir = Path(folder)
            r.system_rate = r.mic_rate = 100
            r.system_channels = r.mic_channels = 1
            r.system_wav = r.output_dir/'system.wav'; r.mic_wav = r.output_dir/'mic.wav'
            r._open_recording_writers()
            r.p = Mock(); r.is_recording = True
            r._disk_writers = {k: BufferedAudioWriter(lambda data, kind=k:r._buffered_append(kind,data), Mock())
                               for k in ('system','mic')}
            for k in ('system','mic'): r._write_recording_frame(k, b'\x01\x00'*100)
            result = r.stop()
            self.assertFalse(result['needs_recovery'])
            for k in ('system','mic'):
                with wave.open(str(r.output_dir/(k+'.wav')), 'rb') as f:
                    self.assertEqual(f.getnframes(),100)
            for _ in range(100):
                if not r._device_cleanup_running: break
                time.sleep(.005)

    def test_backup_failure_does_not_drop_main_audio(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            r = audio.AudioRecorder(Mock()); r.output_dir=Path(folder)
            r.system_rate=r.mic_rate=100; r.system_channels=r.mic_channels=1
            r.system_wav=r.output_dir/'system.wav'; r.mic_wav=r.output_dir/'mic.wav'
            r._open_recording_writers()
            r._backups['mic']=Mock(write=Mock(side_effect=OSError('backup failure')))
            r._write_recording_frame('mic', b'\x01\x00'*100)
            self.assertIn('mic',r._backup_failed)
            self.assertEqual(r.mic_recorded_bytes,200)
            for k in ('system','mic'): r._finalize_recording_writer(k)
            with wave.open(str(r.mic_wav),'rb') as f: self.assertEqual(f.getnframes(),100)


class TimingAndApiTests(unittest.TestCase):
    def test_short_tail_is_merged_not_discarded(self):
        self.assertEqual(Transcriber._limit_speech_window(0,20.2),[(0.,20.2)])
        self.assertEqual(Transcriber._limit_speech_window(0,.2),[(0.,.2)])

    def test_quiet_nonzero_audio_is_retained(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            path=Path(folder)/'quiet.wav'; make_wav(path,value=50,seconds=2)
            windows, uncertain=speech_timing.detect_activity_windows(path,2)
            self.assertTrue(windows)
            self.assertEqual(windows[0][0],0)
            self.assertEqual(windows[-1][1],2)

    def test_only_exact_digital_silence_is_skipped(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            path=Path(folder)/'silent.wav'; make_wav(path,value=0)
            self.assertEqual(speech_timing.detect_activity_windows(path,1),([],[]))

    def test_api_quiet_cut_uses_displayed_five_percent_boundary_and_duration(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder, \
                patch('faster_whisper.vad.get_speech_timestamps', return_value=[]):
            path = Path(folder) / 'meter.wav'
            t = Transcriber(Mock())
            for value, seconds, expected in ((245, 1, []), (246, 1, [(0., 1.)]),
                                             (245, .5, [(0., .5)])):
                with self.subTest(value=value, seconds=seconds):
                    make_wav(path, value=value, seconds=seconds)
                    original = path.read_bytes()
                    self.assertEqual(t._detect_speech_windows(path, seconds), expected)
                    self.assertEqual(path.read_bytes(), original)

    def test_detected_quiet_speech_and_vad_failure_are_not_cut(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            path = Path(folder) / 'quiet_voice.wav'
            make_wav(path, value=100, seconds=2)
            t = Transcriber(Mock())
            with patch('faster_whisper.vad.get_speech_timestamps',
                       return_value=[{'start': 4000, 'end': 28000}]):
                self.assertEqual(t._detect_speech_windows(path, 2), [(.25, 1.75)])
                self.assertEqual(t._uncertain_windows, [])
            with patch('faster_whisper.vad.get_speech_timestamps', side_effect=RuntimeError('offline')):
                self.assertEqual(t._detect_speech_windows(path, 2), [(0., 2.)])
                self.assertEqual(t._uncertain_windows, [(0., 2.)])

    def test_cut_preserves_source_offsets_short_gap_and_audible_edges(self):
        import numpy as np
        rate = 16000
        # Audible, half-second quiet, audible, two seconds quiet, audible.
        pcm = np.repeat([400, 100, 400, 100, 400], [rate, rate//2, rate, 2*rate, rate]).astype('<i2')
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            path = Path(folder) / 'mixed_levels.wav'
            with wave.open(str(path), 'wb') as stream:
                stream.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
                stream.writeframes(pcm.tobytes())
            t = Transcriber(Mock())
            with patch('faster_whisper.vad.get_speech_timestamps', return_value=[]):
                self.assertEqual(t._detect_speech_windows(path, 5.5), [(0., 2.75), (4.25, 5.5)])

    def test_entire_quiet_track_skips_api_and_checkpoint_work(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            path = Path(folder) / 'quiet.wav'
            make_wav(path, value=100, seconds=3)
            t = Transcriber(Mock())
            t._new_window_worker = Mock(side_effect=AssertionError('unexpected API worker'))
            t._load_api_checkpoint = Mock(side_effect=AssertionError('unexpected checkpoint'))
            with patch('faster_whisper.vad.get_speech_timestamps', return_value=[]):
                self.assertEqual(ApiWindowPipeline(t).run(path, '相手', 3, 20), [])
            t._new_window_worker.assert_not_called()

    def test_forced_alignment_preserves_text_and_offsets(self):
        words=[dict(word='質問。',start=.1,end=1.,probability=.8),
               dict(word='補足。',start=7.,end=8.,probability=.8)]
        rows=speech_timing.rows_from_aligned_words(words,'質問。補足。','相手',10,10)
        self.assertEqual([r['start'] for r in rows],[10.1,17.])
        self.assertEqual(''.join(r['text'] for r in rows),'質問。補足。')
        self.assertTrue(all(r['timing']=='forced_alignment' for r in rows))

    def test_invalid_or_low_confidence_alignment_is_not_presented_as_exact(self):
        for words in ([dict(word='質問。',start=0,end=1,probability=.01)],
                      [dict(word='質問。',start=3,end=2,probability=.8)]):
            with self.assertRaises(ValueError):
                speech_timing.rows_from_aligned_words(words,'質問。','相手',0,5)

    def test_alignment_does_not_stretch_punctuation_across_a_pause(self):
        words=[dict(word='質問',start=.1,end=3),dict(word='。',start=3,end=4),
               dict(word='回答',start=4,end=5)]
        clipped=speech_timing.clip_alignment_pauses(words,[(0,1),(4,5)])
        self.assertEqual(clipped[0]['end'],1)
        self.assertEqual(clipped[1]['start'],1)
        self.assertEqual(clipped[1]['end'],1)

    def test_alignment_failure_is_explicit_and_preserves_text(self):
        t=Transcriber(Mock()); t._call_openai_transcription=Mock(return_value={'text':'質問です。'})
        with patch('transcriber.align_api_text',side_effect=RuntimeError('offline')):
            rows=t._transcribe_api_single('fake.wav','相手',5,2)
        self.assertEqual(rows[0]['text'],'質問です。')
        self.assertEqual(rows[0]['timing'],'estimated_window')

    def test_pcm_chunk_cut_does_not_reencode_or_spawn_ffmpeg(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            path=Path(folder)/'source.wav'; make_wav(path,seconds=2)
            t=Transcriber(Mock())
            def inspect_clip(path,*args,**kwargs):
                with wave.open(str(path),'rb') as f:
                    self.assertEqual(f.getnframes(),16000)
                return []
            t._transcribe_api_single=inspect_clip
            with patch('transcriber.run_hidden',side_effect=AssertionError('unexpected conversion')):
                t._transcribe_api_chunk_with_retry(path,'相手',.5,1.5,.5)

    def test_video_checkpoint_uses_original_source_not_random_extraction(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            folder=Path(folder); video=folder/'original.mp4'; video.write_bytes(b'original video')
            clips=[folder/'random-one.wav',folder/'random-two.wav']
            for p in clips: make_wav(p)
            t=Transcriber(Mock()); t.openai_api_key='fake'; t._prepare_api_audio=Mock(side_effect=clips)
            calls=[]
            def work(*args,**kwargs):
                rows,resume=t._load_api_checkpoint(1,20)
                if not rows:
                    calls.append(True); rows=[dict(start=0,end=1,speaker='動画',text='動画です。')]
                    t._save_api_checkpoint(rows,1,1,20)
                return rows
            t._transcribe_api_with_chunking=work
            for clip in clips: t.transcribe_file(clip,'動画',checkpoint_source=video)
            self.assertEqual(len(calls),1)
            self.assertTrue((folder/'original.gpt-transcribe.partial.json').exists())

    def test_parallel_completion_is_ordered_and_successes_survive_failure(self):
        with tempfile.TemporaryDirectory(dir=PROFILE.name) as folder:
            source=Path(folder)/'source.wav'; make_wav(source,seconds=4)
            t=Transcriber(Mock()); t._begin_api_checkpoint(source)
            t._detect_speech_windows=Mock(return_value=[(0.,1.),(1.,2.),(2.,3.),(3.,4.)])
            calls=[]; first_failure=[True]; active=[0,0]; lock=threading.Lock()
            class Worker:
                _api_client=None
                def _transcribe_api_chunk_with_retry(self,path,speaker,start,end,offset):
                    with lock:
                        calls.append(start); active[0]+=1; active[1]=max(active)
                    try:
                        time.sleep(.04 if start==0 else .005)
                        if start==0 and first_failure[0]: raise RuntimeError('temporary failure')
                        return [dict(start=start,end=end,speaker=speaker,text=str(start))]
                    finally:
                        with lock: active[0]-=1
            t._new_window_worker=Worker
            with self.assertRaises(RuntimeError): ApiWindowPipeline(t).run(source,'相手',4,20)
            completed=json.loads(t._checkpoint_path.read_text(encoding='utf-8'))['completed_windows']
            self.assertIn('1.000000:2.000000',completed)
            first_failure[0]=False
            rows=ApiWindowPipeline(t).run(source,'相手',4,20)
            self.assertEqual([r['start'] for r in rows],[0.,1.,2.,3.])
            self.assertEqual(calls.count(1.),1)
            self.assertEqual(calls.count(0.),2)
            self.assertLessEqual(active[1],2)


if __name__=='__main__':
    unittest.main(verbosity=2)
