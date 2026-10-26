"""Local/API transcription, checkpoints, timestamps and transcript export."""
import hashlib
import os
import re
import difflib
import json
import threading
import tempfile
import wave
from pathlib import Path
from recorder_settings import (
    API_CHUNK_BITRATE,
    API_CHUNK_SECONDS,
    API_CONVERSATION_CHUNK_SECONDS,
    API_DIARIZATION_OVERLAP_SECONDS,
    API_FALLBACK_CHUNK_SECONDS,
    API_JAPANESE_PROMPT_HINT,
    API_MIN_RETRY_CHUNK_SECONDS,
    API_OVERLAP_SECONDS,
    API_SPEECH_MERGE_GAP_SECONDS,
    API_SPEECH_MIN_SECONDS,
    API_SPEECH_SILENCE_DB,
    API_SPEECH_SILENCE_SECONDS,
    API_TRANSCRIBE_MODELS,
    API_UPLOAD_SAFETY_BYTES,
    API_VAD_PREFIX_PADDING_MS,
    API_VAD_SILENCE_DURATION_MS,
    API_VAD_THRESHOLD,
    BEAM_SIZE,
    COMPUTE_TYPE,
    LANGUAGE,
    LOCAL_MAX_OUTPUT_SECONDS,
    MODEL_SIZE,
    write_error_log,
)
from recorder_utils import run_hidden
from api_pipeline import ApiWindowPipeline
from speech_timing import align_api_text, detect_activity_windows
from transcript_store import publish_pair

# =========================
# 文字起こし
# =========================
class Transcriber:
    def __init__(self, log_func):
        self.log = log_func
        self.model = None
        self.model_size = MODEL_SIZE
        self.compute_type = COMPUTE_TYPE
        self.beam_size = BEAM_SIZE
        self.openai_api_key = ""
        self.openai_api_key_from_env = False
        self.vocab_prompt = ""
        self.model_lock = threading.Lock()
        self._checkpoint_path = None
        self._checkpoint_source = ""
        self._api_client = None
        self._api_client_key = None
        self._checkpoint_identity = {}
        self._checkpoint_windows = {}
        self._uncertain_windows = []
        self.noise_reduction_enabled = False

    def resolve_api_key(self, user_api_key=""):
        env_key = (os.getenv("OPENAI_API_KEY", "") or "").strip()
        if env_key:
            self.openai_api_key_from_env = True
            self.openai_api_key = env_key
            return env_key
        self.openai_api_key_from_env = False
        self.openai_api_key = (user_api_key or "").strip()
        return self.openai_api_key

    def set_settings(self, settings):
        with self.model_lock:
            model_size = settings["model_size"]
            if model_size == "qwen3-asr-0.6b":
                model_size = "gpt-transcribe"
            compute_type = settings["compute_type"]
            self.resolve_api_key(settings.get("openai_api_key", ""))
            if model_size != self.model_size or compute_type != self.compute_type:
                self.model = None
            self.model_size = model_size
            self.compute_type = compute_type
            self.beam_size = int(settings["beam_size"])
            self.vocab_prompt = (settings.get("vocab_prompt", "") or "").strip()
            self.noise_reduction_enabled = bool(settings.get("noise_reduction", False))

    def preload_model(self):
        try:
            with self.model_lock:
                if self.model_size in API_TRANSCRIBE_MODELS:
                    return
                if self.model is not None:
                    return

                self.log(f"文字起こしモデルを読み込み中: {self.model_size}")

                # APIだけを使う場合、ローカルAI一式を起動時に読み込まない。
                from faster_whisper import WhisperModel
                self.model = WhisperModel(
                    self.model_size,
                    device="cpu",
                    compute_type=self.compute_type
                )

                self.log("文字起こしモデル読み込み完了。")

        except Exception as e:
            write_error_log("Transcriber.preload_model error", e)
            raise

    def use_model(self, model_size):
        with self.model_lock:
            if model_size != self.model_size:
                self.model = None
                self.model_size = model_size

    def transcribe_file(self, audio_path, speaker_label, source="unknown", model_size=None, diarized_prefix=None, checkpoint_source=None):
        selected_model = model_size or self.model_size
        if self.noise_reduction_enabled and selected_model not in API_TRANSCRIBE_MODELS:
            # 後処理は文字起こし時のみ。原音は上書きしない。
            with tempfile.TemporaryDirectory(prefix="record-denoise-") as scratch:
                prepared = Path(scratch) / "prepared.wav"
                self.log(f"文字起こし用のノイズ除去: {speaker_label}（原音は保持）")
                run_hidden(["ffmpeg", "-y", "-i", str(audio_path), "-af", "afftdn=nf=-25:nt=w",
                            "-c:a", "pcm_s16le", str(prepared)], check=True, capture_output=True)
                return self._transcribe_file_impl(prepared, speaker_label, source, model_size, diarized_prefix, checkpoint_source=checkpoint_source or audio_path)
        return self._transcribe_file_impl(audio_path, speaker_label, source, model_size, diarized_prefix, checkpoint_source=checkpoint_source)

    def _transcribe_file_impl(self, audio_path, speaker_label, source="unknown", model_size=None, diarized_prefix=None, checkpoint_source=None):
        try:
            if model_size:
                self.use_model(model_size)
            self.log(f"文字起こし開始: {speaker_label}")
            rows = []
            if self.model_size in API_TRANSCRIBE_MODELS:
                rows = self._transcribe_file_api(audio_path, speaker_label, diarized_prefix=diarized_prefix,
                                                 checkpoint_source=checkpoint_source)
            else:
                self.preload_model()
                # 辞書一覧そのものの生成を避ける。APIとローカルの両経路で送信しない。
                initial_prompt = None
                segments, info = self.model.transcribe(
                    str(audio_path),
                    language=LANGUAGE,
                    vad_filter=True,
                    vad_parameters=dict(
                        min_silence_duration_ms=500
                    ),
                    beam_size=self.beam_size,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    # 長い無音なし区間でも、実際の時刻順に細かく出力するため必須。
                    word_timestamps=True,
                    initial_prompt=initial_prompt,
                )

                for seg in segments:
                    rows.extend(self._split_local_segment(seg, speaker_label, source))

            for row in rows:
                if self._is_prompt_echo(row.get("text", "")):
                    raise RuntimeError("専門用語一覧の混入を検出したため、成功扱いにせず音声を保持しました。5分レコードを確認してください。")
                row.setdefault("source", source)
                row.setdefault("model", self.model_size)
            self._warn_possible_english(rows, speaker_label)
            self.log(f"文字起こし完了: {speaker_label}")
            return rows

        except Exception as e:
            write_error_log(f"Transcriber.transcribe_file error: {speaker_label}", e)
            raise

    def _split_local_segment(self, segment, speaker_label, source):
        """faster-whisper の単語時刻を使って、長い段落を時系列の発話へ分ける。"""
        text = (getattr(segment, "text", "") or "").strip()
        segment_start = float(getattr(segment, "start", 0.0) or 0.0)
        segment_end = float(getattr(segment, "end", segment_start) or segment_start)
        timed_words = []
        for word in list(getattr(segment, "words", None) or []):
            word_text = (getattr(word, "word", "") or "").strip()
            word_start = getattr(word, "start", None)
            word_end = getattr(word, "end", None)
            if word_text and word_start is not None and word_end is not None:
                timed_words.append((word_text, float(word_start), float(word_end)))
        if not timed_words:
            return ([{
                "start": segment_start,
                "end": segment_end,
                "speaker": speaker_label,
                "source": source,
                "model": self.model_size,
                "text": text,
            }] if text else [])

        rows, pieces = [], []
        piece_start = piece_end = None
        for word_text, word_start, word_end in timed_words:
            if piece_start is None:
                piece_start = word_start
            pieces.append(word_text)
            piece_end = word_end
            joined = "".join(pieces).strip()
            sentence_end = bool(re.search(r"[。！？!?]$", joined))
            max_duration_reached = piece_end - piece_start >= LOCAL_MAX_OUTPUT_SECONDS
            if sentence_end or max_duration_reached:
                if joined:
                    rows.append({
                        "start": piece_start,
                        "end": piece_end,
                        "speaker": speaker_label,
                        "source": source,
                        "model": self.model_size,
                        "text": joined,
                    })
                pieces, piece_start, piece_end = [], None, None
        if pieces:
            rows.append({
                "start": piece_start,
                "end": piece_end,
                "speaker": speaker_label,
                "source": source,
                "model": self.model_size,
                "text": "".join(pieces).strip(),
            })
        return [row for row in rows if row["text"]]

    def _transcribe_file_api(self, audio_path, speaker_label, diarized_prefix=None, checkpoint_source=None):
        api_key = self.resolve_api_key(self.openai_api_key)
        if not api_key:
            raise RuntimeError("APIモデル利用時はOpenAI APIキーを入力してください。")
        # WAV は数分でも 25MB を超えやすく、そのまま送ると API 側で
        # 「壊れている、または未対応」として拒否されることがある。長さに
        # 関係なく、送信前に API が扱いやすい軽量な m4a へ正規化する。
        source_path = Path(audio_path)
        self._begin_api_checkpoint(Path(checkpoint_source) if checkpoint_source else source_path)
        temp_path = self._prepare_api_audio(source_path)
        try:
            rows = self._transcribe_api_with_chunking(
                temp_path, speaker_label, diarized_prefix=diarized_prefix
            )
            # 会議のもう片側や出力が失敗しても成功済み区間を再利用する。
            return rows
        finally:
            if temp_path.exists():
                temp_path.unlink()
            self._checkpoint_path = None
            self._checkpoint_source = ""

    def _prepare_api_audio(self, audio_path):
        if not audio_path.exists():
            raise RuntimeError(f"文字起こし対象音声が見つかりません: {audio_path}")

        is_diarize = self.model_size == 'gpt-4o-transcribe-diarize'
        with tempfile.NamedTemporaryFile(delete=False, suffix=".m4a" if is_diarize else '.wav') as temp_file:
            temp_path = Path(temp_file.name)
        try:
            cmd = ['ffmpeg', '-y', '-i', str(audio_path), '-map', '0:a:0?', '-vn',
                   '-ac', '1', '-ar', '16000']
            cmd += (['-c:a', 'aac', '-b:a', API_CHUNK_BITRATE, '-movflags', '+faststart']
                    if is_diarize else ['-c:a', 'pcm_s16le'])
            cmd += [str(temp_path)]
            if self.noise_reduction_enabled:
                cmd[-1:-1] = ["-af", "afftdn=nf=-25:nt=w"]
                self.log("API送信用の音声だけノイズ除去します（録音原音は保持）。")
            run_hidden(
                cmd, check=True, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            duration = self._probe_duration_seconds(temp_path)
            if duration <= 0 or temp_path.stat().st_size == 0:
                raise RuntimeError("音声変換後のファイルが空です。")
            self.log(
                f"API送信用に音声を変換: {audio_path.name} → "
                f"{temp_path.stat().st_size / 1024 / 1024:.1f}MB"
            )
            return temp_path
        except Exception:
            if temp_path.exists():
                temp_path.unlink()
            raise

    def _begin_api_checkpoint(self, source_path):
        """API文字起こしの成功済みチャンクを、元音声と同じフォルダへ保存する。"""
        source_path = Path(source_path)
        self._checkpoint_source = str(source_path.resolve())
        stat = source_path.stat()
        self._checkpoint_identity = {
            "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "vocab": hashlib.sha256(self.vocab_prompt.encode("utf-8")).hexdigest(),
            "pipeline": "v126-vad-alignment-pcm",
            "noise_reduction": self.noise_reduction_enabled,
        }
        self._checkpoint_path = source_path.with_name(
            f"{source_path.stem}.{self.model_size}.partial.json"
        )
        self._checkpoint_windows = {}

    def _load_api_checkpoint(self, duration, chunk_seconds):
        """同じ元音声・モデルの中断データだけを安全に再利用する。"""
        path = self._checkpoint_path
        if not path or not path.exists():
            return [], 0.0
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                payload.get("format_version") != 5
                or
                payload.get("source") != self._checkpoint_source
                or payload.get("model") != self.model_size
                or abs(float(payload.get("duration", 0.0)) - float(duration)) > 1.0
                or int(payload.get("chunk_seconds", 0)) != int(chunk_seconds)
                or payload.get("identity") != self._checkpoint_identity
            ):
                return [], 0.0
            rows = payload.get("rows", [])
            next_start = max(0.0, min(float(payload.get("next_start", 0.0)), float(duration)))
            if not isinstance(rows, list):
                return [], 0.0
            windows = payload.get('completed_windows', {})
            if not isinstance(windows, dict) or any(not isinstance(v, dict) or not isinstance(v.get('rows'), list)
                                                    for v in windows.values()):
                return [], 0.0
            self._checkpoint_windows = windows
            self.log(f"前回中断したAPI文字起こしを {self.fmt(next_start)} から再開します。")
            return rows, next_start
        except Exception as e:
            write_error_log("Transcriber._load_api_checkpoint error", e)
            return [], 0.0

    def _save_api_checkpoint(self, rows, next_start, duration, chunk_seconds, completed_windows=None):
        path = self._checkpoint_path
        if not path:
            return
        payload = {
            "format_version": 5,
            "identity": self._checkpoint_identity,
            "source": self._checkpoint_source,
            "model": self.model_size,
            "duration": float(duration),
            "chunk_seconds": int(chunk_seconds),
            "next_start": float(next_start),
            "rows": rows,
            "completed_windows": completed_windows or {},
        }
        temporary_path = path.with_suffix(path.suffix + ".tmp")
        try:
            temporary_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary_path.replace(path)
        except Exception as e:
            write_error_log("Transcriber._save_api_checkpoint error", e)
            try:
                if temporary_path.exists():
                    temporary_path.unlink()
            except Exception:
                pass

    def _clear_api_checkpoint(self):
        path = self._checkpoint_path
        if not path:
            return
        try:
            if path.exists():
                path.unlink()
        except Exception as e:
            write_error_log("Transcriber._clear_api_checkpoint error", e)

    def _transcribe_api_with_chunking(self, audio_path, speaker_label, diarized_prefix=None):
        duration = self._probe_duration_seconds(audio_path)
        if self.model_size != "gpt-4o-transcribe-diarize":
            return self._transcribe_api_speech_windows(audio_path, speaker_label, duration)
        can_upload_as_single = (
            duration <= API_CHUNK_SECONDS
            and audio_path.stat().st_size <= API_UPLOAD_SAFETY_BYTES
        )
        if can_upload_as_single:
            # 話者分離は API 側の auto chunking を優先する。アプリ側で先に
            # 分割すると、チャンクごとに話者ラベルが振り直される可能性がある。
            try:
                return self._transcribe_api_single(
                    audio_path, speaker_label, offset_sec=0.0, diarized_prefix=diarized_prefix
                )
            except RuntimeError as e:
                if not self._is_api_input_too_large_error(e):
                    raise
                self.log(
                    "APIの音声コンテキスト上限に達したため、話者照合用の重複を付けて"
                    "安全な長さへ分割して再試行します。"
                )
                return self._transcribe_api_in_chunks(
                    audio_path,
                    speaker_label,
                    duration,
                    min(API_FALLBACK_CHUNK_SECONDS, duration),
                    diarized_prefix=diarized_prefix,
                )

        return self._transcribe_api_in_chunks(
            audio_path,
            speaker_label,
            duration,
            API_CHUNK_SECONDS,
            diarized_prefix=diarized_prefix,
        )

    def _transcribe_api_speech_windows(self, audio_path, speaker_label, duration):
        return ApiWindowPipeline(self).run(audio_path, speaker_label, duration,
                                          API_CONVERSATION_CHUNK_SECONDS)

    def _new_window_worker(self):
        worker = Transcriber(self.log)
        worker.model_size = self.model_size
        worker.openai_api_key = self.openai_api_key
        worker.vocab_prompt = self.vocab_prompt
        worker.noise_reduction_enabled = self.noise_reduction_enabled
        return worker

    def _detect_speech_windows(self, audio_path, duration):
        try:
            speech, self._uncertain_windows = detect_activity_windows(audio_path, duration, self.log)
        except Exception as exc:
            self.log(f'VAD unavailable; preserving all non-verified audio: {exc}')
            speech, self._uncertain_windows = [(0., duration)], [(0., duration)]
        return [window for start, end in speech for window in self._limit_speech_window(start, end)]

    @staticmethod
    def _limit_speech_window(start_sec, end_sec):
        windows = []
        cursor, end_sec = float(start_sec), float(end_sec)
        while cursor < end_sec:
            next_end = min(end_sec, cursor + API_CONVERSATION_CHUNK_SECONDS)
            if next_end - cursor < API_SPEECH_MIN_SECONDS and windows:
                windows[-1] = (windows[-1][0], next_end)
            else:
                windows.append((cursor, next_end))
            cursor = next_end
        return windows

    def _transcribe_api_in_chunks(
        self, audio_path, speaker_label, duration, chunk_seconds, diarized_prefix=None
    ):
        is_diarize = self.model_size == "gpt-4o-transcribe-diarize"
        overlap_seconds = API_DIARIZATION_OVERLAP_SECONDS if is_diarize else 0
        chunk_row_lists = []
        completed_rows = []
        start_sec = 0.0
        # 通常モデルはチャンクごとに独立しているため、中断後の再開が安全。
        # diarize はチャンク間の話者照合を最後に行うので、途中結果を混ぜない。
        if not is_diarize:
            completed_rows, start_sec = self._load_api_checkpoint(duration, chunk_seconds)
        chunk_index = max(1, int(start_sec / max(1, chunk_seconds)) + 1)
        while start_sec < duration:
            self.log(f"API {speaker_label}: 区間 {chunk_index} [{self.fmt(start_sec)} / {self.fmt(duration)}]")
            end_sec = min(duration, start_sec + chunk_seconds)
            if not is_diarize and end_sec < duration:
                end_sec = self._find_conversation_chunk_end(audio_path, start_sec, end_sec)
            clip_start = max(0.0, start_sec - overlap_seconds if chunk_index > 1 else 0.0)
            clip_end = min(duration, end_sec + overlap_seconds)
            chunk_rows = self._transcribe_api_chunk_with_retry(
                audio_path=audio_path,
                speaker_label=speaker_label,
                start_sec=clip_start,
                end_sec=clip_end,
                offset_sec=clip_start,
                diarized_prefix=diarized_prefix,
                diarized_chunk_index=chunk_index,
            )
            # 行の時刻は _transcribe_api_single で元音声基準に補正済み。
            # 重複した音声は話者照合に使いつつ、出力では各チャンクの担当範囲を
            # 明示して二重表示を防ぐ。
            for row in chunk_rows:
                row["_chunk_core_start"] = start_sec
                row["_chunk_core_end"] = end_sec
            if is_diarize:
                chunk_row_lists.append(chunk_rows)
            else:
                completed_rows = self._merge_api_chunk_rows(completed_rows, chunk_rows)
            start_sec = end_sec
            if not is_diarize:
                # API呼び出しが成功した単位で永続化する。次の送信が失敗・終了しても
                # この地点までは再課金せずに続きから再開できる。
                self._save_api_checkpoint(completed_rows, start_sec, duration, chunk_seconds)
            chunk_index += 1

        if not is_diarize:
            return completed_rows

        # 話者分離ではチャンクをまたいで同一話者をできるだけ同じラベルに統合する。
        if is_diarize:
            self._unify_diarized_speakers(
                chunk_row_lists,
                diarized_prefix or speaker_label or "話者",
            )

        rows = []
        for chunk_rows in chunk_row_lists:
            rows = self._merge_api_chunk_rows(rows, chunk_rows)
        return rows

    @staticmethod
    def _is_api_input_too_large_error(error):
        message = str(error).lower()
        return (
            "input too large" in message
            or "too large for this model" in message
            or "instructions + audio is too large" in message
            or ("audio duration" in message and "maximum for this model" in message)
        )

    def _unify_diarized_speakers(self, chunk_row_lists, prefix):
        # チャンク分割された diarize 結果で、チャンクをまたいで同一話者を
        # できるだけ同じラベルにまとめる。チャンク境界のオーバーラップ区間で
        # 同じ発話（テキスト一致）が現れることを手がかりにマッチングする。
        # 確実な同定はできないため、マッチしない話者には新しい番号を振る
        # （＝誤って別人を同一化しない安全側の割り当て）。
        global_map = {}
        next_global = [1]
        prev_rows = []

        def assign_new(key):
            gid = next_global[0]
            next_global[0] += 1
            global_map[key] = gid
            return gid

        for chunk_pos, chunk_rows in enumerate(chunk_row_lists):
            rows_by_key = {}
            for row in chunk_rows:
                raw = row.get("api_speaker")
                if raw is None:
                    continue
                ci = row.get("api_chunk_index", chunk_pos + 1)
                rows_by_key.setdefault((ci, raw), []).append(row)

            for (ci, raw), raw_rows in rows_by_key.items():
                key = (ci, raw)
                if key in global_map:
                    continue
                matched_gid = None
                if chunk_pos > 0:
                    # 重複区間にある全発話を照合し、最も多く・最も強く一致した
                    # 既存ラベルだけを引き継ぐ。最初の1文だけを見るより、長い
                    # オーバーラップでの話者対応を安定させられる。
                    scores = {}
                    for row in raw_rows:
                        normalized = self._normalized_text(row.get("text", ""))
                        if not normalized:
                            continue
                        r_start = float(row.get("start", 0.0))
                        r_end = float(row.get("end", r_start))
                        for old in prev_rows:
                            old_gid = old.get("_global_speaker")
                            if old_gid is None:
                                continue
                            o_start = float(old.get("start", 0.0))
                            o_end = float(old.get("end", o_start))
                            if r_start > o_end + 2.0 or o_start > r_end + 2.0:
                                continue
                            old_normalized = self._normalized_text(old.get("text", ""))
                            similarity = self._text_similarity(normalized, old_normalized)
                            if (
                                normalized == old_normalized
                                or similarity >= 0.82
                                or (len(normalized) >= 6 and (normalized in old_normalized or old_normalized in normalized))
                            ):
                                scores[old_gid] = scores.get(old_gid, 0.0) + max(similarity, 1.0)
                    if scores:
                        candidate, score = max(scores.items(), key=lambda item: item[1])
                        # 偶然の短い一致では別人を同一化しない。1件でもほぼ完全な
                        # 一致、または複数の一致がある場合だけ引き継ぐ。
                        if score >= 1.0:
                            matched_gid = candidate
                if matched_gid is not None:
                    global_map[key] = matched_gid
                else:
                    assign_new(key)

            for row in chunk_rows:
                raw = row.get("api_speaker")
                if raw is None:
                    continue
                ci = row.get("api_chunk_index", chunk_pos + 1)
                gid = global_map.get((ci, raw))
                if gid is None:
                    gid = assign_new((ci, raw))
                row["_global_speaker"] = gid
                row["speaker"] = f"{prefix}{gid}"

            prev_rows = chunk_rows

    @staticmethod
    def _probe_duration_seconds(audio_path):
        if Path(audio_path).suffix.lower() == '.wav':
            with wave.open(str(audio_path), 'rb') as stream:
                return stream.getnframes() / stream.getframerate()
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(audio_path)]
        result = run_hidden(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return float((result.stdout or "0").strip() or 0.0)

    def _transcribe_api_chunk_with_retry(
        self,
        audio_path,
        speaker_label,
        start_sec,
        end_sec,
        offset_sec,
        diarized_prefix=None,
        diarized_chunk_index=None,
    ):
        span = max(0.1, end_sec - start_sec)
        try:
            pcm = self.model_size != 'gpt-4o-transcribe-diarize' and Path(audio_path).suffix.lower() == '.wav'
            with tempfile.NamedTemporaryFile(delete=False, suffix='.wav' if pcm else '.m4a') as temp_file:
                temp_path = Path(temp_file.name)
            cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                str(start_sec),
                "-t",
                str(span),
                "-i",
                str(audio_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "aac",
                "-b:a",
                API_CHUNK_BITRATE,
                str(temp_path),
            ]
            if pcm:
                with wave.open(str(audio_path), 'rb') as source, wave.open(str(temp_path), 'wb') as target:
                    target.setparams(source.getparams())
                    source.setpos(min(source.getnframes(), int(start_sec * source.getframerate())))
                    target.writeframes(source.readframes(round(span * source.getframerate())))
            else:
                run_hidden(cmd, check=True, capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=600)
            try:
                return self._transcribe_api_single(
                    temp_path,
                    speaker_label,
                    offset_sec=offset_sec,
                    fallback_duration=span,
                    diarized_prefix=diarized_prefix,
                    diarized_chunk_index=diarized_chunk_index,
                )
            except Exception as e:
                if self._is_api_input_too_large_error(e) and span > API_MIN_RETRY_CHUNK_SECONDS:
                    mid = self._find_split_point_near_silence(audio_path, start_sec, end_sec)
                    left = self._transcribe_api_chunk_with_retry(
                        audio_path,
                        speaker_label,
                        start_sec,
                        mid,
                        start_sec,
                        diarized_prefix=diarized_prefix,
                        diarized_chunk_index=f"{start_sec:.3f}-{mid:.3f}",
                    )
                    right = self._transcribe_api_chunk_with_retry(
                        audio_path,
                        speaker_label,
                        mid,
                        end_sec,
                        mid,
                        diarized_prefix=diarized_prefix,
                        diarized_chunk_index=f"{mid:.3f}-{end_sec:.3f}",
                    )
                    return left + right
                raise
        finally:
            if 'temp_path' in locals() and temp_path.exists():
                temp_path.unlink()

    def _find_split_point_near_silence(self, audio_path, start_sec, end_sec):
        """分割による発話切断を減らすため、中央付近の無音を優先して選ぶ。"""
        midpoint = start_sec + ((end_sec - start_sec) / 2.0)
        search_start = max(start_sec, midpoint - 90.0)
        search_end = min(end_sec, midpoint + 90.0)
        if search_end - search_start < 2.0:
            return midpoint
        try:
            cmd = [
                "ffmpeg", "-hide_banner", "-ss", str(search_start),
                "-t", str(search_end - search_start), "-i", str(audio_path),
                "-af", "silencedetect=noise=-35dB:d=0.3", "-f", "null", "-",
            ]
            result = run_hidden(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            starts = [float(value) + search_start for value in re.findall(
                r"silence_start:\s*([0-9.]+)", result.stderr or ""
            )]
            ends = [float(value) + search_start for value in re.findall(
                r"silence_end:\s*([0-9.]+)", result.stderr or ""
            )]
            candidates = [
                (a + b) / 2.0 for a, b in zip(starts, ends)
                if start_sec + 1.0 < (a + b) / 2.0 < end_sec - 1.0
            ]
            if candidates:
                return min(candidates, key=lambda point: abs(point - midpoint))
        except Exception:
            pass
        return midpoint

    def _find_conversation_chunk_end(self, audio_path, start_sec, desired_end_sec):
        """通常モデル用に、指定した区切り時刻付近の無音で会話チャンクを終える。"""
        search_start = max(start_sec + 5.0, desired_end_sec - 6.0)
        search_end = desired_end_sec + 4.0
        if search_end <= search_start:
            return desired_end_sec
        try:
            cmd = [
                "ffmpeg", "-hide_banner", "-ss", str(search_start),
                "-t", str(search_end - search_start), "-i", str(audio_path),
                "-af", "silencedetect=noise=-35dB:d=0.45", "-f", "null", "-",
            ]
            result = run_hidden(
                cmd, check=False, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            starts = [float(value) + search_start for value in re.findall(
                r"silence_start:\s*([0-9.]+)", result.stderr or ""
            )]
            ends = [float(value) + search_start for value in re.findall(
                r"silence_end:\s*([0-9.]+)", result.stderr or ""
            )]
            candidates = [(a + b) / 2.0 for a, b in zip(starts, ends)]
            if candidates:
                return min(candidates, key=lambda point: abs(point - desired_end_sec))
        except Exception:
            pass
        return desired_end_sec

    def _build_api_prompt(self):
        # 言語ヒント（日本語）+ 固有名詞を結合したプロンプトを作る。
        # 英語混入・言語の取り違え・固有名詞の誤変換を減らすヒントになる。
        parts = [API_JAPANESE_PROMPT_HINT]
        vocab = (getattr(self, "vocab_prompt", "") or "").strip()
        if vocab:
            parts.append(vocab)
        return " ".join(p for p in parts if p).strip()

    def _call_openai_transcription(self, audio_path):
        # 公式 openai SDK 経由で文字起こしを実行する。
        # SDK が 429/5xx を Retry-After 付き指数バックオフで自動再試行するため、
        # 自前のHTTP実装・リトライループは不要になった。
        api_key = self.resolve_api_key(self.openai_api_key)
        if not api_key:
            raise RuntimeError("APIモデル利用時はOpenAI APIキーを入力してください。")
        try:
            from openai import OpenAI
            import openai as openai_mod
        except Exception as e:
            raise RuntimeError(
                "OpenAI APIモデルを使うには openai パッケージが必要です。"
                "`pip install openai` を実行してください。"
            ) from e

        if self._api_client is None or self._api_client_key != api_key:
            if self._api_client is not None:
                self._api_client.close()
            self._api_client = OpenAI(api_key=api_key, max_retries=5, timeout=120.0)
            self._api_client_key = api_key
        client = self._api_client
        kwargs = {"model": self.model_size}
        if self.model_size == "gpt-transcribe":
            # Older SDKs accept additional request fields through extra_body.
            # Do not send both language and languages; keep glossary echo protection.
            kwargs["extra_body"] = {"languages": [LANGUAGE]}
        else:
            kwargs["language"] = LANGUAGE
        if self.model_size == "gpt-4o-transcribe-diarize":
            # 話者分離モデルは prompt パラメータをサポートしない。
            kwargs["response_format"] = "diarized_json"
            # 固定秒数ではなく、OpenAI の server_vad で会話の発話終端ごとに
            # 区切る。連続した無音やTeams由来の小さなノイズを誤認識しにくい。
            kwargs["chunking_strategy"] = {
                "type": "server_vad",
                "threshold": API_VAD_THRESHOLD,
                "silence_duration_ms": API_VAD_SILENCE_DURATION_MS,
                "prefix_padding_ms": API_VAD_PREFIX_PADDING_MS,
            }
        else:
            # 短い音声で用語一覧がそのまま生成されるため、APIには辞書を送らない。
            # 辞書ファイルは保持し、ローカルモデルの補助と混入検出に使う。
            kwargs["response_format"] = "json"
            # 出力のブレを抑えるため温度を 0 にする（diarize は temperature 非対応）。
            if self.model_size != "gpt-transcribe":
                kwargs["temperature"] = 0

        try:
            with open(audio_path, "rb") as fh:
                result = client.audio.transcriptions.create(file=fh, **kwargs)
        except openai_mod.BadRequestError as e:
            # 「input too large」等はチャンク分割側が文字列で検知するため保持する。
            raise RuntimeError(str(e)) from e
        except openai_mod.APIStatusError as e:
            raise RuntimeError(f"OpenAI APIエラー (HTTP {e.status_code}): {e}") from e

        if hasattr(result, "model_dump"):
            return result.model_dump()
        if isinstance(result, dict):
            return result
        return {"text": str(result)}

    @staticmethod
    def _is_repetitive_filler_hallucination(text):
        """無音・ノイズで生じる『はい』等の異常な連続だけを除外する。"""
        units = [
            unit.strip()
            for unit in re.split(r"[、。！？!?\s]+", text or "")
            if unit.strip()
        ]
        if len(units) < 10:
            return False
        most_common = max(units, key=units.count)
        repeated = units.count(most_common)
        return len(most_common) <= 8 and repeated >= 10 and repeated / len(units) >= 0.75

    def _is_prompt_echo(self, text):
        """旧固定文と、長い辞書列挙の再出力のみ除外。単独の用語は残す。"""
        normalized = re.sub(r"[\s、。！？!?]", "", text or "")
        if normalized in {
            "以下は日本語の会議音声です",
            "日本語の会議音声です",
        }:
            return True
        compact = lambda value: re.sub(r"[\W_]+", "", value or "").casefold()
        candidate = compact(text)
        vocab = compact(self.vocab_prompt)
        if len(candidate) < 40 or not vocab:
            return False
        # 6語以上の辞書列挙の断片も検出するが、文章中の用語利用は除外しない。
        parts = [compact(part) for part in re.split(r"[,、;；\n]", text or "") if compact(part)]
        terms = {compact(part) for part in re.split(r"[,、;；\n]", self.vocab_prompt) if compact(part)}
        return (candidate == vocab or
                (len(parts) >= 6 and candidate in vocab) or
                (len(parts) >= 6 and len(set(parts)) >= 3 and
                 sum(part in terms for part in parts) / len(parts) >= 0.85) or
                (len(candidate) >= len(vocab) * 2 and candidate.replace(vocab, "") == ""))

    def _transcribe_api_single(
        self,
        audio_path,
        speaker_label,
        offset_sec=0.0,
        fallback_duration=0.0,
        diarized_prefix=None,
        diarized_chunk_index=None,
    ):
        payload = self._call_openai_transcription(audio_path)
        texts = [payload.get("text", "")] + [s.get("text", "") for s in payload.get("segments", []) or [] if isinstance(s, dict)]
        if any(self._is_prompt_echo(text) for text in texts):
            raise RuntimeError("専門用語一覧の混入を検出しました。5分バックアップを保持して処理を停止します。")

        # gpt-4o-transcribe は公式仕様上 json（本文のみ）が返る。segments が
        # 混在していても時刻付きの保証はないため、絶対に start=0 扱いしない。
        # このアプリで切り出した実音声区間を時刻の正とする。
        if self.model_size != "gpt-4o-transcribe-diarize":
            text = (payload.get("text", "") or "").strip()
            if not text:
                text = " ".join(
                    (seg.get("text", "") or "").strip()
                    for seg in (payload.get("segments", []) or [])
                    if isinstance(seg, dict)
                ).strip()
            text = self._remove_repetitive_filler_runs(text)
            if not text or self._is_repetitive_filler_hallucination(text) or self._is_prompt_echo(text):
                if text:
                    self.log("⚠ 無音・ノイズ由来とみられる反復発話を除外しました。")
                return []
            try:
                return align_api_text(audio_path, text, speaker_label, float(offset_sec),
                                      max(.1, float(fallback_duration)), self.log)
            except Exception as exc:
                self.log(f'⚠ 時刻補正を保留し、推定時刻として原音を保持します: {exc}')
            return self._split_untimed_api_text(
                text,
                speaker_label,
                float(offset_sec),
                max(0.1, float(fallback_duration)),
            )

        rows = []
        diarized_speakers = {}
        segments = payload.get("segments", []) or []
        for seg in segments:
            text = (seg.get("text", "") or "").strip()
            if not text:
                continue
            if self._is_repetitive_filler_hallucination(text) or self._is_prompt_echo(text):
                self.log("⚠ 無音・ノイズ由来とみられる短い反復発話を除外しました。")
                continue
            segment_speaker = speaker_label
            if self.model_size == "gpt-4o-transcribe-diarize":
                raw_speaker = str(seg.get("speaker", "") or "speaker").strip()
                if raw_speaker not in diarized_speakers:
                    diarized_speakers[raw_speaker] = len(diarized_speakers) + 1
                prefix = diarized_prefix or speaker_label or "話者"
                speaker_index = diarized_speakers[raw_speaker]
                # チャンク分割時も暫定的に {prefix}{n} を付け、後段の
                # _unify_diarized_speakers でチャンクをまたいだ話者ラベルを統合する。
                segment_speaker = f"{prefix}{speaker_index}"
            row = {
                "start": float(seg.get("start", 0.0)) + offset_sec,
                "end": float(seg.get("end", 0.0)) + offset_sec,
                "speaker": segment_speaker,
                "api_speaker": seg.get("speaker"),
                "text": text,
            }
            if diarized_chunk_index is not None:
                row["api_chunk_index"] = diarized_chunk_index
            rows.append(row)
        if not rows and self.model_size != "gpt-4o-transcribe-diarize":
            text = (payload.get("text", "") or "").strip()
            if text and not self._is_repetitive_filler_hallucination(text) and not self._is_prompt_echo(text):
                rows.append({
                    "start": float(offset_sec),
                    "end": float(offset_sec) + max(0.0, float(fallback_duration)),
                    "speaker": speaker_label,
                    "text": text,
                })
            elif text:
                self.log("⚠ 無音・ノイズ由来とみられる短い反復発話を除外しました。")
        return rows

    @staticmethod
    def _remove_repetitive_filler_runs(text):
        """無音で生じる「はい」の大量連続を、会話として残さない。"""
        return re.sub(
            r"(?:(?:はい|ええ|うん|はいはい)(?:[、。！？!?…\s]*)?){8,}",
            "",
            text or "",
            flags=re.IGNORECASE,
        ).strip()

    @staticmethod
    def _split_untimed_api_text(text, speaker_label, start_sec, duration):
        """本文のみのAPI結果を、実際のVAD発話区間へそのまま配置する。"""
        text = re.sub(r"\s+", " ", text or "").strip()
        return ([{
            "start": float(start_sec),
            "end": float(start_sec) + float(duration),
            "speaker": speaker_label,
            "text": text,
            "timing": "estimated_window",
        }] if text else [])

    @staticmethod
    def _normalized_text(text):
        return re.sub(r"\s+", "", (text or "")).strip().lower()

    @staticmethod
    def _text_similarity(a, b):
        if not a or not b:
            return 0.0
        return difflib.SequenceMatcher(None, a, b).ratio()

    @staticmethod
    def _looks_like_english(text):
        # 日本語文字を1つも含まず、ラテン文字だけがある程度続く行を
        # 「英語が混入した可能性が高い」とみなす（保守的判定）。
        t = (text or "").strip()
        if len(t) < 8:
            return False
        latin = sum(1 for ch in t if "a" <= ch.lower() <= "z")
        jp = sum(1 for ch in t if ("\u3040" <= ch <= "\u30ff") or ("\u4e00" <= ch <= "\u9fff"))
        return jp == 0 and latin >= 8

    def _warn_possible_english(self, rows, speaker_label):
        # 自動修正はせず、後で見直せるようにログへ警告を出すだけ。
        for r in rows:
            if self._looks_like_english(r.get("text", "")):
                ts = self.fmt(r.get("start", 0.0))
                snippet = (r.get("text", "") or "")[:40]
                self.log(f"⚠ 英語が混入している可能性 [{ts}] {speaker_label}: {snippet}")

    def _merge_api_chunk_rows(self, existing_rows, chunk_rows):
        if not existing_rows or not chunk_rows:
            return existing_rows + chunk_rows

        merged = list(existing_rows)
        for row in chunk_rows:
            if row.get("timing") in {"speech_window", "estimated_window", "forced_alignment"}:
                merged.append(row)
                continue
            # 前チャンクとの重複部分は照合には利用するが、出力の所有者は先行
            # チャンクに固定する。これにより元録音のタイムライン上で同じ発話が
            # 二重に並ぶことを防ぐ。
            core_start = row.get("_chunk_core_start")
            if core_start is not None and float(row.get("start", 0.0)) < float(core_start):
                continue
            normalized = self._normalized_text(row.get("text", ""))
            duplicate = False
            if normalized:
                r_start = float(row.get("start", 0.0))
                r_end = float(row.get("end", r_start))
                overlap_seconds = (
                    API_DIARIZATION_OVERLAP_SECONDS
                    if row.get("api_speaker") is not None else API_OVERLAP_SECONDS
                )
                for old in reversed(merged):
                    o_start = float(old.get("start", 0.0))
                    o_end = float(old.get("end", o_start))
                    if o_end < r_start - overlap_seconds:
                        break
                    # 時間帯が近接/重複している境界付近のみ重複候補とみなす。
                    near = (r_start <= o_end + overlap_seconds) and (o_start <= r_end + overlap_seconds)
                    if not near:
                        continue
                    old_norm = self._normalized_text(old.get("text", ""))
                    # 完全一致だけでなく、高い類似度や包含関係も重複とみなす。
                    # APIは同じ区間でも毎回わずかに違う書き起こしを返すため、
                    # 完全一致のみだと重複が二重に残りやすい。
                    if old_norm and (
                        normalized == old_norm
                        or self._text_similarity(normalized, old_norm) >= 0.82
                        or (len(normalized) >= 6 and (normalized in old_norm or old_norm in normalized))
                    ):
                        duplicate = True
                        break
            if not duplicate:
                merged.append(row)
        return merged

    @staticmethod
    def fmt(sec):
        sec = max(0, int(sec))
        h = sec // 3600
        m = (sec % 3600) // 60
        s = sec % 60
        return f"{h:02d}:{m:02d}:{s:02d}"

    def export_transcript(self, rows, txt_path, memo_text="", metadata=None):
        try:
            # 並列で処理した自分・相手の結果も、開始時刻・終了時刻・話者名で
            # 常に同じ順へ正規化する。
            rows = sorted(
                rows,
                key=lambda x: (
                    float(x.get("start", 0.0)),
                    float(x.get("end", 0.0)),
                    str(x.get("speaker", "")),
                ),
            )

            txt_path = Path(txt_path)
            saving_txt = txt_path.with_name(txt_path.stem + ".saving.txt")
            with open(saving_txt, "w", encoding="utf-8") as f:
                memo_text = (memo_text or "").strip()
                if memo_text:
                    f.write("メモ\n")
                    f.write("=" * 50 + "\n")
                    f.write(memo_text)
                    f.write("\n\n")

                f.write("文字起こし\n")
                f.write("=" * 50 + "\n\n")
                if any(r.get('timing') == 'estimated_window' for r in rows):
                    f.write('注意: 推定時刻の区間を含みます。原音は削除せず保持しています。\n\n')

                for r in rows:
                    start = self.fmt(r["start"])
                    end = self.fmt(r["end"])
                    mark_icon = "🟦" if r["speaker"] == "自分" else "🟧"
                    mark = f"{mark_icon} {r['speaker']}"

                    f.write(f"[{start} - {end}] {mark}: {r['text']}\n")
                f.flush()
                os.fsync(f.fileno())

            self.export_transcript_json(rows, saving_txt, memo_text=memo_text, metadata=metadata)
            publish_pair(txt_path, saving_txt, saving_txt.with_suffix('.json'))
            self.log(f"文字起こしtxt保存完了: {txt_path}")

        except Exception as e:
            write_error_log("Transcriber.export_transcript error", e)
            raise

    def export_transcript_json(self, rows, txt_path, memo_text="", metadata=None):
        json_path = Path(txt_path).with_suffix(".json")
        payload = {
            "memo": (memo_text or "").strip(),
            "metadata": metadata or {},
            "segments": rows,
        }
        with json_path.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
