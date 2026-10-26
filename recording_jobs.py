"""Explicit job/state contracts shared by the UI and background services."""
from enum import Enum
from pathlib import Path
from typing import Optional, TypedDict, Union

PathValue = Union[str, Path]


class CaptureState(str, Enum):
    IDLE = 'idle'
    STARTING = 'starting'
    RECORDING = 'recording'
    SAVING = 'saving'
    RECOVERY_REQUIRED = 'recovery_required'


class TranscriptionJob(TypedDict, total=False):
    output_dir: PathValue
    system_wav: PathValue
    mic_wav: PathValue
    mixed_wav: Optional[PathValue]
    txt_out: PathValue
    memo_path: Optional[PathValue]
    video_path: PathValue
    transcription_pattern: str
    auto_title_from_transcript: bool
    teams_title_hint: str
    needs_recovery: bool
    safe_to_cleanup: bool


def validate_job(job):
    if not isinstance(job, dict) or not job.get('output_dir'):
        raise ValueError('録音フォルダが指定されていません。')
    if job.get('video_path') and not job.get('txt_out'):
        raise ValueError('動画の出力ファイルが指定されていません。')
    return job
