"""Local forced alignment of API text; no extra paid request or text replacement."""
import math
import os
import re
import threading
import time
import wave
from pathlib import Path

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


def detect_activity_windows(audio_path, duration, log=lambda *args: None):
    """Bounded-memory Silero VAD; uncertain nonzero audio is never silently dropped."""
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
                position += block - overlap
                continue
            normalized = pcm.astype(np.float32) / 32768
            peak = float(np.max(np.abs(normalized)))
            # Normalize a *detection copy* so a quiet voice is not rejected by absolute gain.
            detection = normalized / max(peak, 1e-8) * .8
            options = VadOptions(threshold=.35, min_speech_duration_ms=100,
                                 min_silence_duration_ms=250, speech_pad_ms=250)
            try:
                detected = get_speech_timestamps(detection, options)
            except Exception as exc:
                log(f'発話検出を保守的な全音声処理へ切り替えます: {exc}')
                detected = []
            if detected:
                for item in detected:
                    speech.append(((position + item['start'])/rate,
                                   min(duration, (position + item['end'])/rate)))
            else:
                # Only bit-exact digital silence can be skipped with certainty.
                uncertain.append((position/rate, min(duration, (position+len(pcm))/rate)))
            position += block - overlap
    combined = sorted(speech + uncertain)
    merged = []
    for start, end in combined:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged, uncertain
