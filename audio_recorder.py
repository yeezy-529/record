"""Audio capture, microphone mute integration and durable audio writers."""
import math
import os
import re
import json
import struct
import threading
import time
import wave
import uuid
from pathlib import Path
from datetime import datetime
import pyaudiowpatch as pyaudio
from recording_safety import SegmentBackup, update_state, open_recovery_file
from recorder_settings import (
    APP_VERSION,
    BASE_DIR,
    CHUNK,
    MIC_MUTE_POLL_INTERVAL_SEC,
    RECORDING_CHECKPOINT_SECONDS,
    write_error_log,
)
from recorder_utils import get_open_teams_title, run_hidden
from silent_recording import is_record_only_device, is_virtual_cable
from recording_io import (BufferedAudioWriter, METER_RMS_GAIN, PCM16_FULL_SCALE, release_audio_session,
                          pcm16_to_mono, PcmIntegrityMonitor)
from recording_jobs import CaptureState
from transcript_store import atomic_json

# --- OSマイクミュート連携（任意・Windows/pycaw）: 未インストールでも起動できるようにする ---
try:
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    from pycaw.constants import EDataFlow
    from comtypes import CLSCTX_ALL
    PYCAW_AVAILABLE = True
except Exception:
    PYCAW_AVAILABLE = False

FORMAT = pyaudio.paInt16

# =========================
# 録音
# =========================
class AudioRecorder:
    def __init__(self, log_func):
        self.log = log_func

        self.p = None

        self.system_stream = None
        self.mic_stream = None

        self.system_thread = None
        self.mic_thread = None

        self.is_recording = False
        self.state = CaptureState.IDLE
        self.capture_error = None
        self.capture_warning = None
        self._mic_integrity = None
        self._input_formats = {}
        self._capture_stop = threading.Event()

        self.system_level = 0
        self.system_audio_seen = False
        self.mic_level = 0

        # 長時間会議でもメモリを使い切らないよう、録音データは逐次WAVへ書き込む。
        self.system_writer = None
        self.mic_writer = None
        self.system_recording_wav = None
        self.mic_recording_wav = None
        self.system_recorded_bytes = 0
        self.mic_recorded_bytes = 0
        self._writer_checkpoint_at = {"system": 0.0, "mic": 0.0}
        self._backups = {}
        self._writer_locks = {"system": threading.Lock(), "mic": threading.Lock()}
        self._device_cleanup_running = False
        self._stop_result = None
        self._disk_writers = {}
        self._backup_failed = set()
        self._finalization_failed = set()
        self._mic_mute_stop = threading.Event()

        self.system_device = None
        self.mic_device = None

        self.system_rate = None
        self.mic_rate = None
        self.system_channels = None
        self.mic_channels = None
        self.mic_capture_channels = None

        self.output_dir = None
        self.system_wav = None
        self.mic_wav = None
        self.mixed_wav = None
        self.mixed_compressed = None
        self.txt_out = None
        self.teams_title_hint = ""
        self.record_only = False

        # ミュート・ノイズ関連
        self.mic_muted_by_os = False       # OS側マイクミュートと同期した状態（自動）
        self.mic_muted_by_user = False     # OS連携できない場合のアプリ内ミュート
        self.system_muted_by_user = False  # UIからのスピーカー（相手音声）録音ミュート（手動）
        self.noise_reduction_enabled = False
        self._mic_mute_poll_running = False
        self._mic_mute_poll_thread = None

    @staticmethod
    def _device_name_lower(device):
        return (device.get("name", "") or "").lower()

    @staticmethod
    def _is_headset_device(device):
        name = AudioRecorder._device_name_lower(device)
        keywords = [
            "ヘッドセット",
            "headset",
            "hands-free",
            "hands free",
            "hfp",
            "hsp",
            "soundpeats",
        ]
        return any(keyword in name for keyword in keywords)

    @staticmethod
    def _is_headphone_device(device):
        name = AudioRecorder._device_name_lower(device)
        keywords = [
            "ヘッドホン",
            "ヘッドフォン",
            "headphone",
            "headphones",
            "bluetooth",
        ]
        return any(keyword in name for keyword in keywords)

    @staticmethod
    def device_label(device, fallback_kind="デバイス"):
        raw_name = device.get("name", "") or "不明なデバイス"
        display_name = raw_name.replace("[Loopback]", "").replace("(Loopback)", "").strip()

        if AudioRecorder._is_headset_device(device):
            kind = "ヘッドセット"
        elif AudioRecorder._is_headphone_device(device):
            kind = "ヘッドホン"
        elif "スピーカー" in raw_name or "speaker" in raw_name.lower():
            kind = "スピーカー"
        elif "マイク" in raw_name or "microphone" in raw_name.lower() or "mic" in raw_name.lower():
            kind = "マイク"
        else:
            kind = fallback_kind

        display_name = re.sub(
            r"^(ヘッドセット|ヘッドホン|ヘッドフォン|headset|headphones?|hands-free|hands free|スピーカー|speaker|マイク|microphone|mic)\s*[\(（]?\s*\d*\s*[-:：]?\s*",
            "",
            display_name,
            flags=re.IGNORECASE,
        )
        display_name = re.sub(r"\s+", " ", display_name).strip(" )）(（")
        display_name = display_name or raw_name

        return f"{kind}: {display_name}"

    @staticmethod
    def list_devices():
        p = pyaudio.PyAudio()
        system_devices = []
        mic_devices = []

        try:
            # 相手音声: loopback
            for dev in p.get_loopback_device_info_generator():
                name = dev.get("name", "")
                rate = int(dev.get("defaultSampleRate", 0))
                ch = int(dev.get("maxInputChannels", 0))

                if ch <= 0:
                    continue
                if rate <= 0 or (rate < 44100 and not is_record_only_device(dev)):
                    continue

                system_devices.append({
                    "index": int(dev["index"]),
                    "name": name,
                    "rate": rate,
                    "channels": min(2, max(1, ch)),
                    "record_only": is_record_only_device(dev),
                })

            # 自分の声: マイク
            for i in range(p.get_device_count()):
                dev = p.get_device_info_by_index(i)

                name = dev.get("name", "")
                rate = int(dev.get("defaultSampleRate", 0))
                ch = int(dev.get("maxInputChannels", 0))

                if ch <= 0:
                    continue
                if dev.get("isLoopbackDevice", False):
                    continue
                # The virtual cable carries the other party, never the user's microphone.
                if is_virtual_cable(name):
                    continue
                if "Microsoft サウンド マッパー" in name:
                    continue
                if "プライマリ サウンド キャプチャ ドライバー" in name:
                    continue
                if rate < 44100:
                    continue
                # USB/Bluetoothのモノラルマイクも録音対象にする。
                if ch < 1:
                    continue

                mic_devices.append({
                    "index": int(dev["index"]),
                    "name": name,
                    "rate": rate,
                    "channels": min(2, max(1, ch)),
                })

        except Exception as e:
            write_error_log("AudioRecorder.list_devices error", e)
            raise

        finally:
            p.terminate()

        def system_priority(d):
            name = d["name"].lower()
            score = 0

            if AudioRecorder._is_headset_device(d):
                score += 300
            if AudioRecorder._is_headphone_device(d):
                score += 250
            if "スピーカー" in d["name"] or "speaker" in name:
                score += 80
            if d["rate"] == 48000:
                score += 60
            if d["rate"] == 44100:
                score += 40
            if "realtek" in name:
                score += 30

            return score

        def mic_priority(d):
            name = d["name"].lower()
            score = 0

            if AudioRecorder._is_headset_device(d):
                score += 300
            if AudioRecorder._is_headphone_device(d):
                score += 250
            if "マイク" in d["name"] or "microphone" in name or "mic" in name:
                score += 80
            if d["rate"] == 48000:
                score += 60
            if d["rate"] == 44100:
                score += 40
            if d["channels"] >= 2:
                score += 30
            if "realtek" in name:
                score += 20

            return score

        record_only_devices = [d for d in system_devices if d.get("record_only")]
        physical_devices = [d for d in system_devices if not d.get("record_only")]
        system_devices = sorted(physical_devices, key=system_priority, reverse=True)[:3] + record_only_devices[:1]
        mic_devices = sorted(mic_devices, key=mic_priority, reverse=True)[:3]

        return system_devices, mic_devices

    def start(self, system_device_index, mic_device_index, record_only=False):
        if self._device_cleanup_running:
            raise RuntimeError("録音は保存済みですが、前の音声デバイスを終了中です。少し待って再試行してください。")
        if self.system_writer is not None or self.mic_writer is not None:
            raise RuntimeError("前の録音ファイルの確定が未完了です。アプリを再起動して途中録音を復旧してください。")
        if any(t and t.is_alive() for t in (self.system_thread, self.mic_thread)):
            raise RuntimeError("前の録音デバイスがまだ停止していません。再起動してから録音してください。")
        try:
            if self.is_recording:
                return
            self._stop_result = None
            self.state = CaptureState.STARTING

            self.p = pyaudio.PyAudio()

            try:
                self.system_device = self.p.get_device_info_by_index(system_device_index)
                self.mic_device = self.p.get_device_info_by_index(mic_device_index)
                for kind, actual in (('system', self.system_device), ('mic', self.mic_device)):
                    expected = getattr(self, 'expected_devices', {}).get(kind)
                    if expected and expected != actual.get('name'):
                        raise RuntimeError('接続デバイスが変わりました。再読み込みして選び直してください。')
                if record_only and (not is_record_only_device(self.system_device)
                                    or not self.system_device.get("isLoopbackDevice", False)):
                    raise RuntimeError("選択デバイスが録音専用デバイスではありません。再読み込みしてください。")
            except Exception as e:
                write_error_log("AudioRecorder.start device lookup error", e)
                raise RuntimeError("選択デバイス情報の取得に失敗しました。デバイス再読み込み後に再実行してください。") from e

            self.system_rate = int(self.system_device["defaultSampleRate"])
            self.record_only = bool(record_only)
            self.mic_rate = int(self.mic_device["defaultSampleRate"])

            self.system_channels = min(
                2,
                max(1, int(self.system_device["maxInputChannels"]))
            )
            # 取得はデバイス本来のチャンネル数。WASAPIのステレオ→モノラル
            # blocking read経路を避け、保存側で完全なPCMフレームをモノラル化する。
            self.mic_capture_channels = max(1, int(self.mic_device['maxInputChannels']))
            self.mic_channels = 1
            self.capture_warning = None
            self._input_formats = {}

            now_prefix = datetime.now().strftime("%Y年%m月%d日%H時%M分")
            # Teamsが開いていれば会議/チャット名をフォルダ名へ使う。Graph APIは使わない。
            self.teams_title_hint = get_open_teams_title()
            folder_name = (
                f"{now_prefix}_{self.teams_title_hint}"
                if self.teams_title_hint else now_prefix
            )
            self.output_dir = BASE_DIR / folder_name
            duplicate_index = 2
            while self.output_dir.exists():
                self.output_dir = BASE_DIR / f"{folder_name}_{duplicate_index}"
                duplicate_index += 1
            self.output_dir.mkdir(parents=True, exist_ok=True)

            self.system_wav = self.output_dir / "system.wav"
            self.mic_wav = self.output_dir / "mic.wav"
            self.mixed_wav = self.output_dir / "mixed.wav"
            self.mixed_compressed = self.output_dir / "mixed.m4a"
            self.txt_out = self.output_dir / f"{self.output_dir.name}.txt"

            self.system_recorded_bytes = 0
            self.mic_recorded_bytes = 0
            self.system_level = 0
            self.system_audio_seen = False
            self.mic_level = 0

            self.log(
                f"相手音声 open: index={system_device_index}, "
                f"rate={self.system_rate}, ch={self.system_channels}, "
                f"name={self.system_device['name']}"
            )
            self.log(
                f"マイク open: index={mic_device_index}, "
                f"rate={self.mic_rate}, input_ch={self.mic_capture_channels}, save_ch=1, "
                f"name={self.mic_device['name']}"
            )

            self.system_stream = self._open_stream_with_fallback(
                device_index=system_device_index,
                rate=self.system_rate,
                channels=self.system_channels,
                label="相手音声"
            )

            self.mic_stream = self._open_stream_with_fallback(
                device_index=mic_device_index,
                rate=self.mic_rate,
                channels=self.mic_capture_channels,
                label="マイク"
            )

            self._open_recording_writers()
            self._mic_integrity = PcmIntegrityMonitor(self.mic_rate)

            self.capture_error = None
            self._capture_stop = threading.Event()
            self._backup_failed = set()
            self._finalization_failed = set()
            self._disk_writers = {
                kind: BufferedAudioWriter(
                    lambda data, k=kind: self._buffered_append(k, data),
                    lambda exc, k=kind: self._disk_error(k, exc))
                for kind in ('system', 'mic')
            }
            # 両方のデバイスと保存先の準備後に開始し、openの待ち時間を録音へ混ぜない。
            self.capture_started_at = time.monotonic()
            offsets = {}
            for kind, stream, rate, channels in (
                ("system", self.system_stream, self.system_rate, self.system_channels),
                ("mic", self.mic_stream, self.mic_rate, self.mic_capture_channels),
            ):
                offset = time.monotonic() - self.capture_started_at
                stream.start_stream()
                offsets[kind] = offset
                padding = int(offset * rate) * channels * 2
                if padding:
                    self._write_recording_frame(kind, bytes(padding))
            atomic_json(self.output_dir / "recording_info.json", {
                "version": APP_VERSION, "start_offsets_seconds": offsets,
                "system_rate": self.system_rate, "mic_rate": self.mic_rate,
                "timing": "shared_monotonic_start_with_padding",
                "record_only": self.record_only,
                "system_device_name": self.system_device.get("name", ""),
                "mic_device_name": self.mic_device.get("name", ""),
                "input_formats": self._input_formats,
                "mic_saved_channels": self.mic_channels,
                "quality_warnings": [],
            })
            self.is_recording = True
            self.state = CaptureState.RECORDING

            self.system_thread = threading.Thread(
                target=self._system_loop,
                daemon=True
            )
            self.mic_thread = threading.Thread(
                target=self._mic_loop,
                daemon=True
            )

            self.system_thread.start()
            self.mic_thread.start()

            self._start_mic_mute_watch(self.mic_device.get("name", ""))

            self.log(f"録音保存先: {self.output_dir}")
            if self.teams_title_hint:
                self.log(f"Teamsのウィンドウ名をフォルダ名に使用: {self.teams_title_hint}")
            else:
                self.log("Teamsの会議名は取得できなかったため、文字起こし後に本文から名前を補完します。")
            self.log("録音を開始しました。")
            if self.record_only:
                self.log("録音専用モード: CABLE Inputに送られた音声を保存します（スピーカーへの再生は行いません）。")
            if not PYCAW_AVAILABLE:
                self.log("pycawが利用できないため、OSマイクミュートとの同期は無効です。")

        except Exception as e:
            write_error_log("AudioRecorder.start error", e)
            self.stop()
            if not self.output_dir:
                self.state = CaptureState.IDLE
            raise

    def _open_stream_with_fallback(self, device_index, rate, channels, label):
        dev = self.p.get_device_info_by_index(device_index)
        max_ch = max(1, int(dev.get("maxInputChannels", 1)))
        default_rate = int(dev.get("defaultSampleRate", rate))

        channel_candidates = []
        # マイクは常に本来のチャンネル数で取得する。2chデバイスを1ch指定で
        # 開くと、同梱PortAudioのWASAPI blocking readで音が崩れる場合がある。
        # 本来の形式で開けなければ、危険な1ch指定へ黙って戻さず開始を拒否する。
        preferred_channels = (
            [channels, min(2, max_ch), 1]
            if label == "相手音声"
            else [max_ch]
        )
        for ch in preferred_channels:
            if ch and ch not in channel_candidates:
                channel_candidates.append(ch)

        rate_candidates = []
        for r in [rate, default_rate, 48000, 44100, 32000, 16000]:
            if r and r not in rate_candidates:
                rate_candidates.append(r)

        last_error = None
        # プレビュー用ストリームを閉じた直後などは、WASAPI 側でデバイスの
        # 解放が完了しておらず open が一時的に失敗することがある。
        # 少し待って数回リトライすることで「録音がエラーで始まらない」現象を防ぐ。
        for stream_attempt in range(3):
            for ch in channel_candidates:
                for r in rate_candidates:
                    try:
                        stream = self.p.open(
                            format=FORMAT,
                            channels=ch,
                            rate=int(r),
                            input=True,
                            input_device_index=device_index,
                            frames_per_buffer=CHUNK,
                            start=False,
                        )
                        if label == "相手音声":
                            self.system_channels = ch
                            self.system_rate = int(r)
                        else:
                            self.mic_capture_channels = ch
                            self.mic_channels = 1
                            self.mic_rate = int(r)
                        kind = 'system' if label == '相手音声' else 'mic'
                        try:
                            host_name = self.p.get_host_api_info_by_index(dev['hostApi'])['name']
                        except (KeyError, TypeError, AttributeError):
                            host_name = 'unknown'
                        details = {'device_index': int(device_index), 'device_name': dev.get('name', ''),
                                   'host_api': str(host_name), 'sample_rate': int(r),
                                   'capture_channels': ch,
                                   'saved_channels': ch if kind == 'system' else 1,
                                   'sample_format': 'pcm_s16le', 'frames_per_read': CHUNK}
                        self._input_formats[kind] = details
                        self.log(f"{label} 接続確定: {details['device_name']} / {details['host_api']} / "
                                 f"{r}Hz / 入力{ch}ch → 保存{details['saved_channels']}ch")
                        return stream
                    except Exception as e:
                        last_error = e
            if stream_attempt < 2:
                self.log(
                    f"{label} のデバイスがまだ使用中の可能性があります。"
                    f"少し待って再試行します（{stream_attempt + 1}/3）。"
                )
                time.sleep(0.4)

        write_error_log(f"{label} open failed all candidates", last_error)
        raise RuntimeError(f"{label} の録音開始に失敗しました: {last_error}")

    def _capture_loop(self, stream, level_attr, log_title, log_message, kind):
        stop_event = self._capture_stop
        while not stop_event.is_set():
            try:
                data = stream.read(CHUNK, exception_on_overflow=True)
                if stop_event.is_set():
                    break
                # 入力間隔だけでは停止しない。一時的なデバイス待ちから戻ったら継続する。
                # 実際のスリープは電源通知、デバイス障害は例外処理で扱う。
                level = self._calc_level(data)
                data, level = self._apply_mute_and_gate(kind, data, level)
                if kind == "system" and level > 0:
                    self.system_audio_seen = True
                setattr(self, level_attr, level)

                self._write_recording_frame(kind, data)

            except Exception as e:
                write_error_log(log_title, e)
                self.log(f"{log_message}: {e}")
                self.capture_error = f"{log_message}: {e}"
                stop_event.set()
                self.is_recording = False
                break

    def _apply_mute_and_gate(self, kind, data, level):
        # OS側/アプリ側マイクミュート・UIからのスピーカーミュートだけを反映する。
        # 音量だけで録音を切ると小声や語尾を失うため、ノイズ除去は停止後に行う。
        muted = False
        if kind == "mic" and (self.mic_muted_by_os or self.mic_muted_by_user):
            muted = True
        elif kind == "system" and self.system_muted_by_user:
            muted = True
        if muted:
            return b"\x00" * len(data), 0
        return data, level

    def _system_loop(self):
        self._capture_loop(
            stream=self.system_stream,
            level_attr="system_level",
            log_title="AudioRecorder._system_loop error",
            log_message="相手音声読み取りエラー",
            kind="system",
        )

    def _mic_loop(self):
        self._capture_loop(
            stream=self.mic_stream,
            level_attr="mic_level",
            log_title="AudioRecorder._mic_loop error",
            log_message="マイク読み取りエラー",
            kind="mic",
        )

    def _open_recording_writers(self):
        """録音開始時に一時WAVを開き、キャプチャスレッドから逐次書き込む。"""
        self.system_recording_wav = self.output_dir / "system.recording.wav"
        self.mic_recording_wav = self.output_dir / "mic.recording.wav"
        self.system_writer = wave.open(str(self.system_recording_wav), "wb")
        self.system_writer.setnchannels(self.system_channels)
        self.system_writer.setsampwidth(2)
        self.system_writer.setframerate(self.system_rate)
        try:
            self.mic_writer = wave.open(str(self.mic_recording_wav), "wb")
            self.mic_writer.setnchannels(self.mic_channels)
            self.mic_writer.setsampwidth(2)
            self.mic_writer.setframerate(self.mic_rate)
            now = time.monotonic()
            self._writer_checkpoint_at = {"system": now, "mic": now}
            self._backups = {
                "system": SegmentBackup(self.output_dir, "system", self.system_rate, self.system_channels, log=self.log),
                "mic": SegmentBackup(self.output_dir, "mic", self.mic_rate, self.mic_channels, log=self.log),
            }
            update_state(self.output_dir, schema=1, started_at=time.time(), status="recording",
                         capture_issue=False, quality_warning=False)
            self.log("5分ごとの独立バックアップを有効化しました（5分レコード フォルダ）。")
        except Exception:
            self.system_writer.close()
            self.system_writer = None
            raise

    def _write_recording_frame(self, kind, data):
        buffered = self._disk_writers.get(kind)
        if buffered is not None:
            if not self._capture_stop.is_set():
                buffered.submit(data)
            return
        with self._writer_locks[kind]:
            # read()から遅れて戻ったスレッドも、停止確定後は保存先へ触れない。
            if self._capture_stop.is_set():
                return
            data = self._prepare_recording_frame(kind, data)
            self._append_recording_frame(kind, data)

    def _buffered_append(self, kind, data):
        with self._writer_locks[kind]:
            data = self._prepare_recording_frame(kind, data)
            self._append_recording_frame(kind, data)

    def _prepare_recording_frame(self, kind, data):
        if kind != 'mic':
            return data
        channels = self.mic_capture_channels or self.mic_channels or 1
        data = pcm16_to_mono(data, channels)
        if self._mic_integrity is not None:
            issue = self._mic_integrity.feed(data)
            if issue:
                self._mark_capture_warning(issue)
        return data

    def _mark_capture_warning(self, issue):
        self.capture_warning = 'マイク音声に不連続を検出しました。入力機器・形式を確認してください。'
        self.log(self.capture_warning + ' 録音は継続し、原音・5分バックアップを保持します。')
        try:
            path = self.output_dir / 'recording_info.json'
            info = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            info.setdefault('quality_warnings', []).append(issue)
            atomic_json(path, info)
            update_state(self.output_dir, quality_warning=True)
        except (OSError, ValueError, TypeError) as exc:
            self.log(f'音声点検結果の保存に失敗しました（録音は継続）: {exc}')

    def _disk_error(self, kind, error):
        self.capture_error = f'{kind}: 音声保存に失敗しました: {error}'
        self._capture_stop.set()
        self.is_recording = False
        self.log(self.capture_error)

    def _append_recording_frame(self, kind, data):
        writer = self.system_writer if kind == "system" else self.mic_writer
        if writer is None:
            return
        byte_count = self.system_recorded_bytes if kind == "system" else self.mic_recorded_bytes
        if byte_count + len(data) > 0xFFFFFFFF - 1024 * 1024:
            raise RuntimeError("WAVの保存上限に近づいたため録音を停止します。ここまでの音声は保存されます。")
        writer.writeframesraw(data)
        if kind == "system":
            self.system_recorded_bytes += len(data)
        else:
            self.mic_recorded_bytes += len(data)
        backup = self._backups.get(kind)
        if backup is not None and kind not in self._backup_failed:
            try:
                backup.write(data)
            except Exception as exc:
                self._backup_failed.add(kind)
                self.log(f'{kind}: 5分バックアップに失敗しました。主音声の保存は続け、原音は削除しません: {exc}')
                write_error_log('segment backup error', exc)
        self._checkpoint_recording_writer(kind)

    def _checkpoint_recording_writer(self, kind, force=False):
        """約1秒ごとにWAVを再生可能な状態へ確定し、ディスクへ同期する。"""
        now = time.monotonic()
        if not force and now - self._writer_checkpoint_at.get(kind, 0.0) < RECORDING_CHECKPOINT_SECONDS:
            return
        writer = self.system_writer if kind == "system" else self.mic_writer
        if writer is None:
            return
        self._writer_checkpoint_at[kind] = now
        try:
            # writeframes(b"") は追加データなしでWAVヘッダーだけを最新の長さへ更新する。
            writer.writeframes(b"")
            file_obj = getattr(writer, "_file", None)
            if file_obj is not None:
                file_obj.flush()
                os.fsync(file_obj.fileno())
            self._writer_checkpoint_at[kind] = now
        except Exception as e:
            write_error_log(f"AudioRecorder._checkpoint_recording_writer ({kind}) error", e)
            self.log(f"{kind}: 定期保存に失敗しました。空き容量や保存先を確認してください。")
            raise

    @staticmethod
    def _repair_incomplete_wav(path):
        """強制終了でヘッダーが未更新のPCM WAVを、実ファイル長から修復する。"""
        path = Path(path)
        try:
            file_size = path.stat().st_size
            if file_size < 44:
                return False
            with open_recovery_file(path) as audio_file:
                if audio_file.read(4) != b"RIFF":
                    return False
                audio_file.seek(8)
                if audio_file.read(4) != b"WAVE":
                    return False
                offset = 12
                block_align = 2
                while offset + 8 <= file_size:
                    audio_file.seek(offset)
                    chunk_id = audio_file.read(4)
                    chunk_size_bytes = audio_file.read(4)
                    if len(chunk_size_bytes) != 4:
                        return False
                    chunk_size = struct.unpack("<I", chunk_size_bytes)[0]
                    data_offset = offset + 8
                    if chunk_id == b"fmt " and chunk_size >= 14:
                        audio_file.seek(data_offset + 12)
                        block_align_bytes = audio_file.read(2)
                        if len(block_align_bytes) == 2:
                            block_align = max(1, struct.unpack("<H", block_align_bytes)[0])
                    if chunk_id == b"data":
                        payload_size = max(0, file_size - data_offset)
                        # 破損末尾の半端なサンプルは除き、完全なフレームだけを残す。
                        payload_size -= payload_size % block_align
                        if payload_size <= 0:
                            return False
                        final_size = data_offset + payload_size
                        audio_file.truncate(final_size)
                        audio_file.seek(offset + 4)
                        audio_file.write(struct.pack("<I", payload_size))
                        audio_file.seek(4)
                        audio_file.write(struct.pack("<I", final_size - 8))
                        audio_file.flush()
                        os.fsync(audio_file.fileno())
                        return True
                    offset = data_offset + chunk_size + (chunk_size % 2)
        except Exception as e:
            write_error_log(f"AudioRecorder._repair_incomplete_wav error: {path}", e)
        return False

    @classmethod
    def recover_interrupted_recordings(cls, excluded=None):
        """前回の強制終了で残った一時録音を、次回起動時に通常WAVへ復旧する。"""
        recovered = []
        try:
            candidates = list(BASE_DIR.rglob("*.recording.wav"))
        except Exception as e:
            write_error_log("AudioRecorder.recover_interrupted_recordings scan error", e)
            return recovered
        for temporary_path in candidates:
            if excluded and Path(excluded()).resolve() in temporary_path.resolve().parents:
                continue
            # 修復時は排他オープンし、他プロセスで録音中のファイルには触らない。
            if not cls._repair_incomplete_wav(temporary_path):
                continue
            final_name = temporary_path.name.replace(".recording.wav", ".wav")
            final_path = temporary_path.with_name(final_name)
            if final_path.exists():
                final_path = temporary_path.with_name(
                    temporary_path.name.replace(".recording.wav", f".{uuid.uuid4().hex[:8]}.recovered.wav")
                )
            try:
                temporary_path.replace(final_path)
                recovered.append(final_path)
            except Exception as e:
                write_error_log(f"AudioRecorder.recover_interrupted_recordings move error: {temporary_path}", e)
        return recovered

    def _finalize_recording_writer(self, kind, thread_alive=False):
        if thread_alive:
            return False
        lock = self._writer_locks[kind]
        if not lock.acquire(timeout=0.25):
            self.log(f"{kind}: ディスク書き込み中のため確定を保留。途中WAVと5分バックアップを保持します。")
            return False
        try:
            return self._finalize_recording_writer_locked(kind)
        finally:
            lock.release()

    def _finalize_recording_writer_locked(self, kind):
        writer = getattr(self, f'{kind}_writer')
        if writer is None:
            return False
        temporary = getattr(self, f'{kind}_recording_wav')
        final = self.system_wav if kind == 'system' else self.mic_wav
        count = getattr(self, f'{kind}_recorded_bytes')
        errors = []
        try:
            self._checkpoint_recording_writer(kind, force=True)
        except Exception as exc:
            errors.append(exc)
        backup = self._backups.get(kind)
        if backup is not None:
            try:
                backup.close()
            except Exception as exc:
                self._backup_failed.add(kind)
                self.log(f'{kind}: backup retained for recovery: {exc}')
        try:
            writer.close()
        except Exception as exc:
            errors.append(exc)
        finally:
            setattr(self, f'{kind}_writer', None)
        if not errors:
            try:
                if temporary and Path(temporary).exists():
                    if count > 0:
                        Path(temporary).replace(final)
                        return True
                    Path(temporary).unlink()
            except OSError as exc:
                errors.append(exc)
        if errors:
            self._finalization_failed.add(kind)
            self.log(f'{kind}: WAV finalization deferred; partial file retained: {errors[0]}')
        return False

    def _discard_unfinished_writer(self, kind):
        """開始失敗などで残った一時WAVを安全に閉じる。"""
        writer_attr = f"{kind}_writer"
        temporary_attr = f"{kind}_recording_wav"
        writer = getattr(self, writer_attr, None)
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
            setattr(self, writer_attr, None)
        temporary_path = getattr(self, temporary_attr, None)
        final_path = self.system_wav if kind == "system" else self.mic_wav
        if temporary_path and Path(temporary_path).exists() and not Path(final_path).exists():
            try:
                Path(temporary_path).unlink()
            except Exception:
                pass

    def set_system_muted(self, muted):
        self.system_muted_by_user = bool(muted)

    def is_mic_muted(self):
        return self.mic_muted_by_os or self.mic_muted_by_user

    def set_mic_muted(self, muted):
        """アプリ操作をWindowsの選択中マイクへ反映し、録音側も同期する。"""
        muted = bool(muted)
        device_name = (self.mic_device or {}).get("name", "")
        updated_os = self._set_capture_mute(device_name, muted)
        if updated_os:
            # OS側の監視結果を正として扱うため、アプリ内の代替ミュートは解除する。
            self.mic_muted_by_os = muted
            self.mic_muted_by_user = False
        else:
            # pycaw未導入・デバイス名不一致でも、少なくとも録音には反映する。
            self.mic_muted_by_user = muted
        return updated_os

    def set_noise_reduction(self, enabled):
        self.noise_reduction_enabled = bool(enabled)

    def _start_mic_mute_watch(self, device_name):
        self._stop_mic_mute_watch()
        if not PYCAW_AVAILABLE:
            return
        self._mic_mute_poll_running = True
        self._mic_mute_stop = threading.Event()
        self._mic_mute_poll_thread = threading.Thread(
            target=self._mic_mute_poll_loop, args=(device_name, self._mic_mute_stop), daemon=True
        )
        self._mic_mute_poll_thread.start()

    def _stop_mic_mute_watch(self):
        self._mic_mute_poll_running = False
        self._mic_mute_stop.set()
        if self._mic_mute_poll_thread:
            self._mic_mute_poll_thread.join(timeout=1)
            self._mic_mute_poll_thread = None
        self.mic_muted_by_os = False

    def _mic_mute_poll_loop(self, device_name, stop_event=None):
        stop_event = stop_event or self._mic_mute_stop
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        try:
            while not stop_event.is_set():
                muted = self._query_capture_mute(device_name)
                if muted is not None and not stop_event.is_set():
                    self.mic_muted_by_os = muted
                stop_event.wait(MIC_MUTE_POLL_INTERVAL_SEC)
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass

    @staticmethod
    def _query_capture_mute(device_name):
        # pyaudiowpatch(WASAPI)のマイク名とWindows Core Audioのエンドポイント名を
        # 部分一致でマッチングし、そのエンドポイントのミュート状態を返す。
        # 一致しない/エラー時はNone（呼び出し側は既存の状態を維持する）。
        if not PYCAW_AVAILABLE or not device_name:
            return None
        target = str(device_name).strip().lower()
        try:
            enumerator = AudioUtilities.GetDeviceEnumerator()
            collection = enumerator.EnumAudioEndpoints(EDataFlow.eCapture.value, 1)
            for i in range(collection.GetCount()):
                dev = collection.Item(i)
                try:
                    friendly = (AudioUtilities.CreateDevice(dev).FriendlyName or "").strip().lower()
                except Exception:
                    friendly = ""
                if friendly and (friendly in target or target in friendly):
                    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                    vol = iface.QueryInterface(IAudioEndpointVolume)
                    return bool(vol.GetMute())
        except Exception as e:
            write_error_log("AudioRecorder._query_capture_mute error", e)
        return None

    @staticmethod
    def _set_capture_mute(device_name, muted):
        """Windowsのキャプチャエンドポイントをミュート/解除できたか返す。"""
        if not PYCAW_AVAILABLE or not device_name:
            return False
        target = str(device_name).strip().lower()
        try:
            enumerator = AudioUtilities.GetDeviceEnumerator()
            collection = enumerator.EnumAudioEndpoints(EDataFlow.eCapture.value, 1)
            for i in range(collection.GetCount()):
                dev = collection.Item(i)
                try:
                    friendly = (AudioUtilities.CreateDevice(dev).FriendlyName or "").strip().lower()
                except Exception:
                    friendly = ""
                if friendly and (friendly in target or target in friendly):
                    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                    vol = iface.QueryInterface(IAudioEndpointVolume)
                    vol.SetMute(bool(muted), None)
                    return True
        except Exception as e:
            write_error_log("AudioRecorder._set_capture_mute error", e)
        return False

    def stop(self):
        if self._device_cleanup_running:
            return self._stop_result
        if not self.is_recording and not self.p:
            return None
        started = time.monotonic()
        self.is_recording = False
        self.state = CaptureState.SAVING
        self._capture_stop.set()
        self._mic_mute_poll_running = False
        self._mic_mute_stop.set()
        self.mic_muted_by_os = False
        result = None
        try:
            if self.output_dir:
                # 保存用ロックと停止フラグで書き込みを止める。デバイスread()の終了は待たない。
                finished = {}
                deadline = time.monotonic() + 2
                for kind, buffered in self._disk_writers.items():
                    finished[kind] = buffered.finish(max(0, deadline-time.monotonic()))
                has_system_audio = self._finalize_recording_writer("system", thread_alive=not finished.get('system', True))
                has_mic_audio = self._finalize_recording_writer("mic", thread_alive=not finished.get('mic', True))
                pending = (bool(self._finalization_failed) or
                           any(getattr(self, f"{kind}_writer") is not None for kind in ("system", "mic")))
                update_state(self.output_dir, ended_at=time.time(), status="pending",
                             capture_issue=bool(self.capture_error or pending),
                             quality_warning=bool(self.capture_warning or self._backup_failed))
                self.state = CaptureState.RECOVERY_REQUIRED if pending else CaptureState.IDLE
                if not pending:
                    info_path = self.output_dir / 'recording_info.json'
                    try:
                        info = json.loads(info_path.read_text(encoding='utf-8')) if info_path.exists() else {}
                        info['duration_seconds'] = max(
                            self.system_recorded_bytes / max(1, self.system_rate * self.system_channels * 2),
                            self.mic_recorded_bytes / max(1, self.mic_rate * self.mic_channels * 2))
                        atomic_json(info_path, info)
                    except Exception as exc:
                        self.log(f'録音時間の索引保存を省略しました: {exc}')
                if has_system_audio:
                    self.log(f"相手音声保存: {self.system_wav}")
                if has_mic_audio:
                    self.log(f"マイク音声保存: {self.mic_wav}")
                if has_system_audio or has_mic_audio or pending:
                    result = {
                        "output_dir": self.output_dir,
                        "system_wav": self.system_wav,
                        "mic_wav": self.mic_wav,
                        "mixed_wav": None,
                        "txt_out": self.txt_out,
                        "teams_title_hint": self.teams_title_hint,
                        "auto_title_from_transcript": not bool(self.teams_title_hint),
                        "needs_recovery": pending,
                    }
                self._stop_result = result
                self.log(f"録音ファイルの確定: {time.monotonic() - started:.3f}秒。MIX作成・ノイズ除去は文字起こし時に実施します。")
        except Exception as e:
            write_error_log("AudioRecorder.stop save error", e)
            raise
        finally:
            if self.state == CaptureState.SAVING:
                self.state = CaptureState.IDLE
            self.system_level = 0
            self.mic_level = 0
            self._release_audio_devices_later()
        return result

    def _release_audio_devices_later(self):
        audio, self.p = self.p, None
        tracks = [(kind, getattr(self, f'{kind}_thread'), getattr(self, f'{kind}_stream'))
                  for kind in ('system', 'mic')]
        self.system_stream = self.mic_stream = None
        self.system_thread = self.mic_thread = None
        mute_thread, self._mic_mute_poll_thread = self._mic_mute_poll_thread, None
        self._device_cleanup_running = True
        disk_writers = dict(self._disk_writers)
        pending_writers = {kind: getattr(self, f'{kind}_writer') for kind in disk_writers}
        def release():
            try:
                release_audio_session(audio, tracks, mute_thread, self.log)
            finally:
                self._device_cleanup_running = False
            # Disk writers have their own bounded buffers. Never close a WAV
            # underneath one; deferred finalization does not hold device controls.
            for kind, buffered in disk_writers.items():
                while not buffered.finish(.25):
                    pass
                try:
                    if (pending_writers[kind] is not None and
                            getattr(self, f'{kind}_writer') is pending_writers[kind]):
                        self._finalize_recording_writer(kind)
                except Exception as exc:
                    self.log(f'{kind}: partial audio retained for recovery: {exc}')
        threading.Thread(target=release, daemon=True, name='record-session-cleanup').start()



    def _calc_level(self, data):
        if not data:
            return 0

        count = len(data) // 2
        if count <= 0:
            return 0

        try:
            samples = struct.unpack("<" + "h" * count, data[:count * 2])
            rms = math.sqrt(sum(s * s for s in samples) / count)
            return int(min(100, (rms / PCM16_FULL_SCALE) * METER_RMS_GAIN))

        except Exception:
            return 0


    def _create_mixed_audio(self, system_path=None, mic_path=None):
        """高音質のMIX音声を直接m4aへ作成し、大きなPCMをメモリへ展開しない。"""
        input_paths = [Path(path) for path in (system_path, mic_path) if path and Path(path).exists()]
        if not input_paths:
            return None
        try:
            if len(input_paths) == 1:
                # 相手側のloopbackはステレオを維持する。マイク単体はモノラルで十分。
                output_channels = "2" if system_path and Path(system_path).exists() else "1"
                bitrate = "192k" if output_channels == "2" else "96k"
                command = [
                    "ffmpeg", "-y", "-i", str(input_paths[0]), "-vn",
                    "-ac", output_channels, "-ar", "48000",
                    "-c:a", "aac", "-b:a", bitrate, str(self.mixed_compressed),
                ]
            else:
                command = [
                    "ffmpeg", "-y", "-i", str(input_paths[0]), "-i", str(input_paths[1]),
                    "-filter_complex", (
                        "[0:a]aformat=channel_layouts=stereo,aresample=48000[system];"
                        "[1:a]aformat=channel_layouts=mono,aresample=48000,"
                        "pan=stereo|c0=c0|c1=c0[mic];"
                        "[system][mic]amix=inputs=2:normalize=0,volume=0.75[mix]"
                    ),
                    "-map", "[mix]", "-ac", "2", "-ar", "48000",
                    "-c:a", "aac", "-b:a", "192k",
                    str(self.mixed_compressed),
                ]
            run_hidden(
                command, check=True, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            return self.mixed_compressed if self.mixed_compressed.exists() else None
        except Exception as e:
            write_error_log("AudioRecorder._create_mixed_audio error", e)
            self.log(f"MIX音声保存失敗: {e}")
            return None
