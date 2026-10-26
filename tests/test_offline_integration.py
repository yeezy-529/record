"""Opt-in full pipeline against synthesized speech and mocked paid responses."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


@unittest.skipUnless(os.getenv('RECORD_APP_TEST_ALIGNMENT_CACHE'), 'opt-in cached-model/SAPI integration test')
class OfflineIntegrationTests(unittest.TestCase):
    def test_recording_folder_to_api_text_alignment_mix_and_archive(self):
        with tempfile.TemporaryDirectory(prefix='record-full-pipeline-') as temporary:
            with patch.dict(os.environ,{'USERPROFILE':temporary,'OPENAI_API_KEY':'fake-test-key',
                                       'RECORD_APP_ALIGNMENT_CACHE':os.environ['RECORD_APP_TEST_ALIGNMENT_CACHE']}):
                import recorder_app as m
                from recording_library import RecordingLibrary
                from recording_safety import update_state, BACKUP_DIR
                from recorder_settings import DEFAULT_SETTINGS
                from transcriber import Transcriber
                import speech_timing
                folder=Path(temporary)/'2026年10月26日10時00分_合成音声テスト'
                folder.mkdir()
                source=folder/'synthetic-source.wav'
                escaped=str(source).replace("'","''")
                text='これは録音アプリのテストです。'
                command=("Add-Type -AssemblyName System.Speech; "
                         "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                         "try {$s.SelectVoice('Microsoft Haruka Desktop'); "
                         f"$s.SetOutputToWaveFile('{escaped}'); $s.Speak('{text}')}} "
                         "finally {$s.Dispose()}")
                m.run_hidden(['powershell','-NoProfile','-Command',command],check=True,capture_output=True)
                for kind in ('mic','system'):
                    m.run_hidden(['ffmpeg','-v','error','-y','-i',str(source),'-ac','1','-ar','48000',
                                  '-c:a','pcm_s16le',str(folder/(kind+'.wav'))],check=True,capture_output=True)
                backup=folder/BACKUP_DIR; backup.mkdir()
                shutil.copy2(folder/'mic.wav',backup/'mic_000001.wav')
                update_state(folder,schema=1,capture_issue=False,quality_warning=False,status='pending')
                app=m.App.__new__(m.App)
                app.app_settings=dict(DEFAULT_SETTINGS,openai_api_key='fake-test-key')
                app.add_log=Mock(); app.status_var=Mock(); app.current_transcription_var=Mock()
                app.transcriber=Transcriber(app.add_log); app.transcriber.set_settings(app.app_settings)
                app.recording_library=RecordingLibrary(temporary,app.add_log)
                app.run_on_ui_thread=lambda callback,*args,**kwargs:callback(*args,**kwargs)
                app.set_transcription_status=Mock(); app.refresh_recording_history=Mock()
                app.last_output_dir=None
                job=dict(output_dir=folder,mic_wav=folder/'mic.wav',system_wav=folder/'system.wav',
                         txt_out=folder/'initial.txt',transcription_pattern='online_one_to_one',
                         auto_title_from_transcript=False)
                speech_timing._FAILED_AT=0
                with patch.object(Transcriber,'_call_openai_transcription',return_value={'text':text}) as paid_api:
                    self.assertTrue(app.run_transcription(job,notify=False))
                self.assertEqual(paid_api.call_count,2)
                payload=json.loads(Path(job['txt_out']).with_suffix('.json').read_text(encoding='utf-8'))
                self.assertEqual({r['source'] for r in payload['segments']},{'mic','system'})
                self.assertTrue(all(r['text']==text for r in payload['segments']))
                self.assertTrue(all(r['timing']=='forced_alignment' for r in payload['segments']))
                self.assertTrue(job['safe_to_cleanup'])
                self.assertFalse((folder/'mic.wav').exists())
                self.assertFalse((folder/'system.wav').exists())
                self.assertTrue((folder/'mixed.m4a').is_file())
                self.assertTrue((backup/'mic_000001.wav').is_file())
                self.assertEqual(json.loads((backup/'backup_state.json').read_text(encoding='utf-8'))['status'],'succeeded')


if __name__=='__main__':
    unittest.main(verbosity=2)
