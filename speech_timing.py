"""Local forced alignment of API text; no extra paid request or text replacement."""
import math
import os
import re
import threading
import time
import wave
from pathlib import Path
from recording_io import METER_RMS_GAIN, PCM16_FULL_SCALE

_QUIET_METER_MAX = 5
_QUIET_MIN_SECONDS = 1.0
_QUIET_EDGE_SECONDS = .25

_LOCK = threading.Lock()
_MODEL = None
_FAILED_AT = 0.


def _load_model(log):
    global _MODEL, _FAILED_AT
    if _MODEL is not None:
        return _MODEL
    if _FAILED_AT and time.monotonic() - _FAILED_AT < 300:
        raise RuntimeError('時刻補正モデルの読み込みを保留しています。')
    try:
        from faster_whisper import WhisperModel
        from recorder_settings import BASE_DIR
        log('API本文の時刻補正モデルを読み込みます（初回のみtinyモデルをダウンロード）。')
        options = dict(device='cpu', compute_type='int8', cpu_threads=2, num_workers=1,
                       download_root=os.environ.get('RECORD_APP_ALIGNMENT_CACHE', str(BASE_DIR / '.models')))
        try:
            _MODEL = WhisperModel('tiny', local_files_only=True, **options)
        except (OSError, ValueError):
            _MODEL = WhisperModel('tiny', **options)
        return _MODEL
    except Exception:
        _FAILED_AT = time.monotonic()
        raise


def rows_from_aligned_words(words, text, speaker, offset, duration):
    compact = lambda value: re.sub(r'\s+', '', value or '')
    if not words or compact(''.join(w.get('word', '') for w in words)) != compact(text):
        raise ValueError('時刻補正の本文が一致しません。')
    rows, piece = [], []
    previous = 0.
    for word in words:
        start, end = float(word['start']), float(word['end'])
        if not (math.isfinite(start) and math.isfinite(end) and
                0 <= start <= end <= duration + .5 and start >= previous - .05):
            raise ValueError('時刻補正の範囲が不正です。')
        if piece and (start - float(piece[-1]['end']) > .5 or end - float(piece[0]['start']) > 5):
            rows.append(_word_row(piece, speaker, offset, duration)); piece = []
        piece.append(word)
        previous = end
        if re.search(r'[。！？!?]$', word.get('word', '').strip()):
            rows.append(_word_row(piece, speaker, offset, duration)); piece = []
    if piece:
        rows.append(_word_row(piece, speaker, offset, duration))
    probabilities = [float(w.get('probability', 1)) for w in words]
    if sum(probabilities) / len(probabilities) < .12 or not any(r['end'] > r['start'] for r in rows):
        raise ValueError('時刻補正の信頼度が低いため推定時刻として保持します。')
    return rows


def _word_row(words, speaker, offset, duration):
    return dict(start=offset + min(duration, float(words[0]['start'])),
                end=offset + min(duration, float(words[-1]['end'])), speaker=speaker,
                text=''.join(w['word'] for w in words).strip(), timing='forced_alignment',
                words=[dict(word=w['word'], start=offset + min(duration, float(w['start'])),
                            end=offset + min(duration, float(w['end']))) for w in words])


def clip_alignment_pauses(words, activity):
    """DTW can stretch punctuation/last words across silence; use acoustic bounds."""
    result = []
    for original in words:
        word = dict(original)
        if result and re.fullmatch(r'[\s。、！？!?…,.「」『』（）()]+', word.get('word', '')):
            word['start'] = word['end'] = result[-1]['end']
        else:
            for start, end in activity:
                if start <= word['start'] < end and word['end'] > end:
                    word['end'] = end
                    break
        result.append(word)
    return result


def align_api_text(audio_path, text, speaker, offset, duration, log=lambda *args: None):
    # Loading, feature extraction and alignment are serialized and CPU-bounded.
    # The tiny model supplies attention alignment, not replacement transcript text.
    with _LOCK:
        import numpy as np
        from faster_whisper.tokenizer import Tokenizer
        model = _load_model(log)
        with wave.open(str(audio_path), 'rb') as stream:
            if stream.getnchannels() != 1 or stream.getsampwidth() != 2 or stream.getframerate() != 16000:
                raise ValueError('時刻補正には16kHzモノラルPCMが必要です。')
            audio = np.frombuffer(stream.readframes(stream.getnframes()), dtype='<i2').astype(np.float32) / 32768
        tokenizer = Tokenizer(model.hf_tokenizer, model.model.is_multilingual, language='ja', task='transcribe')
        tokens = tokenizer.encode(text)
        if len(tokens) > 400:
            raise ValueError('時刻補正の文字数上限を超えています。')
        features = model.feature_extractor(audio)
        frames = min(features.shape[-1], max(1, math.ceil(len(audio) / model.feature_extractor.hop_length)))
        encoded = model.encode(features)
        words = model.find_alignment(tokenizer, [tokens], encoded, num_frames=frames)[0]
        activity, _uncertain = detect_activity_windows(audio_path, duration, log)
        words = clip_alignment_pauses(words, activity)
        return rows_from_aligned_words(words, text, speaker, offset, duration)


def _retain_audible_sections(normalized, rate):
    """Sample spans to keep in a non-speech block; the meter uses floored RMS."""
    import numpy as np
    total = len(normalized)
    hop = rate // 20  # Measure over 50ms, close to the capture meter's PCM chunk.
    whole = total // hop * hop
    windows = normalized[:whole].reshape(-1, hop)
    boundary_power = ((_QUIET_METER_MAX + 1) / METER_RMS_GAIN) ** 2
    quiet = (np.mean(windows * windows, axis=1, dtype=np.float64) < boundary_power).tolist()
    if whole < total:
        tail = normalized[whole:]
        quiet.append(float(np.mean(tail * tail, dtype=np.float64)) < boundary_power)

    start = 0
    pending_quiet = None
    cuts = []
    pad = int(_QUIET_EDGE_SECONDS * rate)
    # Find sustained runs of quiet frames, preserving a margin at audible edges.
    for index, is_quiet in enumerate(quiet + [False]):
        if is_quiet:
            if pending_quiet is None:
                pending_quiet = index * hop
        elif pending_quiet is not None:
            end = min(index * hop, total)
            if end - pending_quiet >= int(_QUIET_MIN_SECONDS * rate):
                a = pending_quiet + (pad if pending_quiet > 0 else 0)
                b = end - (pad if end < total else 0)
                if b > a:
                    cuts.append((a, b))
            pending_quiet = None
    for a, b in cuts:
        if a > start:
            yield start, a
        start = b
    if start < total:
        yield start, total


def detect_activity_windows(audio_path, duration, log=lambda *args: None, *, skip_quiet=False):
    """Bounded-memory VAD. Only API uploads opt into trimming confirmed quiet spans."""
    import numpy as np
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    speech, uncertain = [], []
    with wave.open(str(audio_path), 'rb') as stream:
        rate = stream.getframerate()
        if rate != 16000 or stream.getnchannels() != 1 or stream.getsampwidth() != 2:
            raise ValueError('発話検出には16kHzモノラルPCMが必要です。')
        # Five-minute blocks bound inference memory; 0.5s overlap protects boundaries.
        block, overlap = 300 * rate, rate // 2
        position, total = 0, stream.getnframes()
        while position < total:
            stream.setpos(position)
            pcm = np.frombuffer(stream.readframes(min(block, total-position)), dtype='<i2')
            if not np.any(pcm):
                if position + len(pcm) >= total:
                    break
                position += block - overlap
                continue
            normalized = pcm.astype(np.float32) / PCM16_FULL_SCALE
            peak = float(np.max(np.abs(normalized)))
            # Normalize a *detection copy* so a quiet voice is not rejected by absolute gain.
            detection = normalized / max(peak, 1e-8) * .8
            options = VadOptions(threshold=.35, min_speech_duration_ms=100,
                                 min_silence_duration_ms=250, speech_pad_ms=250)
            try:
                detected = get_speech_timestamps(detection, options)
            except Exception as exc:
                log(f'発話検出を保守的な全音声処理へ切り替えます: {exc}')
                detected = None  # Detection failure is not evidence of silence.
            if detected:
                for item in detected:
                    speech.append(((position + item['start'])/rate,
                                   min(duration, (position + item['end'])/rate)))
            elif skip_quiet and detected is not None:
                # Trim the previous "uncertain" fallback only. Detected speech and
                # its padding are never removed on the basis of volume.
                for start, end in _retain_audible_sections(normalized, rate):
                    uncertain.append(((position + start)/rate,
                                      min(duration, (position + end)/rate)))
            else:
                # Only bit-exact digital silence can be skipped with certainty.
                uncertain.append((position/rate, min(duration, (position+len(pcm))/rate)))
            if position + len(pcm) >= total:
                break
            position += block - overlap
    combined = sorted(speech + uncertain)
    merged = []
    for start, end in combined:
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged, uncertain
