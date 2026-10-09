import math
import hashlib
import queue
import os
import sys
import re
import difflib
import json
import struct
import threading
import time
_PROCESS_STARTED = time.monotonic()
import subprocess
import traceback
import wave
import ctypes
from ctypes import wintypes
import mimetypes
import uuid
import urllib.request
import urllib.error
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk

import pyaudiowpatch as pyaudio
from recording_safety import (SegmentBackup, BACKUP_DIR, update_state, cleanup_expired_backups,
                              open_recovery_file, find_month_old_backups, delete_month_old_backups)

# PyInstaller の onedir/onefile 実行時は、同梱ファイルが _MEIPASS に展開される。
# 開発時はこのスクリプトと同じフォルダを使う。
ASSET_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

def run_hidden(*args, **kwargs):
    """Run child commands without flashing a console window on Windows."""
    if args and isinstance(args[0], (list, tuple)) and args[0]:
        command = list(args[0])
        executable_name = str(command[0]).lower()
        if executable_name in {"ffmpeg", "ffmpeg.exe", "ffprobe", "ffprobe.exe"}:
            bundled_tool = ASSET_DIR / ("ffprobe.exe" if "ffprobe" in executable_name else "ffmpeg.exe")
            if bundled_tool.exists():
                command[0] = str(bundled_tool)
        args = (command, *args[1:])
    if os.name == "nt":
        kwargs.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return subprocess.run(*args, **kwargs)

# --- OSマイクミュート連携（任意・Windows/pycaw）: 未インストールでも起動できるようにする ---
try:
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    from pycaw.constants import EDataFlow
    from comtypes import CLSCTX_ALL
    PYCAW_AVAILABLE = True
except Exception:
    PYCAW_AVAILABLE = False


# =========================
# 設定
# =========================
APP_TITLE = "レコードApp"
# PRごとにこのバージョンを更新し、PRタイトルにも同じバージョンを含める。
APP_VERSION = "1.23"

# 実行場所に左右されないよう、Windowsユーザーのホーム直下へ固定する。
# 例: C:\Users\<ユーザー名>\mtg_records
BASE_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "mtg_records"
BASE_DIR.mkdir(parents=True, exist_ok=True)

ERROR_LOG = BASE_DIR / "error_log.txt"
VOCABULARY_FILE = BASE_DIR / "固有名詞・専門用語.txt"
SETTINGS_FILE = BASE_DIR / "settings.json"


def load_vocabulary_file():
    """固有名詞・専門用語は録音データと同じ固定フォルダの TXT を正とする。"""
    try:
        if VOCABULARY_FILE.exists():
            return VOCABULARY_FILE.read_text(encoding="utf-8-sig").strip()
    except Exception as e:
        write_error_log("load_vocabulary_file error", e)
    return ""


def save_vocabulary_file(vocabulary):
    try:
        VOCABULARY_FILE.write_text((vocabulary or "").strip(), encoding="utf-8")
        return True
    except Exception as e:
        write_error_log("save_vocabulary_file error", e)
        return False


def load_user_settings():
    """APIキー以外の利用者設定を読み込む。秘密情報は平文保存しない。"""
    try:
        if SETTINGS_FILE.exists():
            payload = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
    except Exception as e:
        write_error_log("load_user_settings error", e)
    return {}


def save_user_settings(settings):
    """設定を一時ファイル経由で保存し、途中終了による破損を避ける。"""
    safe_settings = {
        "model_size": settings.get("model_size", MODEL_SIZE),
        "mode": settings.get("mode", "標準"),
        "beam_size": int(settings.get("beam_size", BEAM_SIZE)),
        "compute_type": settings.get("compute_type", COMPUTE_TYPE),
        "noise_reduction": bool(settings.get("noise_reduction", False)),
    }
    try:
        temporary_path = SETTINGS_FILE.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(safe_settings, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary_path.replace(SETTINGS_FILE)
        return True
    except Exception as e:
        write_error_log("save_user_settings error", e)
        return False

FORMAT = pyaudio.paInt16
CHUNK = 2048
LANGUAGE = "ja"
# 音声本体は常時追記し、約1秒ごとにヘッダーとディスクキャッシュも確定する。
# 別保存の5分バックアップと併用し、スリープ直前の長い保存処理に依存しない。
RECORDING_CHECKPOINT_SECONDS = 1

MIC_MUTE_POLL_INTERVAL_SEC = 0.4  # OS側マイクミュート状態を確認する間隔(秒)

MODEL_SIZE = "gpt-transcribe"
COMPUTE_TYPE = "int8"
BEAM_SIZE = 5
LIDCLOSE_GUID = "5ca83367-6e45-459f-a27b-476b1d01c936"

MODEL_CHOICES = {
    "gpt-transcribe": "gpt-transcribe（API・推奨）",
    "medium": "medium（標準・軽め）",
    "large-v3": "large-v3（高精度・推奨）",
    "large-v3-turbo": "large-v3-turbo（高速）",
    "gpt-4o-mini-transcribe": "gpt-4o-mini-transcribe（API）",
    "gpt-4o-transcribe": "gpt-4o-transcribe（API・高精度）",
    "gpt-4o-transcribe-diarize": "gpt-4o-transcribe-diarize（API・話者分離）",
}

MODEL_FILENAME_CODES = {
    "gpt-transcribe": "gt",
    "medium": "m",
    "large-v3": "la3",
    "large-v3-turbo": "la3t",
    "gpt-4o-mini-transcribe": "4ominit",
    "gpt-4o-transcribe": "4ot",
    "gpt-4o-transcribe-diarize": "4otd",
}

MODE_CHOICES = {
    "高速": 1,
    "標準": 5,
    "高精度": 10,
}

DEFAULT_SETTINGS = {
    "model_size": MODEL_SIZE,
    "mode": "標準",
    "beam_size": BEAM_SIZE,
    "compute_type": COMPUTE_TYPE,
    "openai_api_key": "",
    "vocab_prompt": "",
    "noise_reduction": False,
}

API_TRANSCRIBE_MODELS = {"gpt-transcribe", "gpt-4o-mini-transcribe", "gpt-4o-transcribe", "gpt-4o-transcribe-diarize"}

# OpenAI 音声文字起こしAPIは 1リクエストあたり 25MB まで。
# 25MB の上限に対して安全マージンを取ったサイズを分割の基準にする。
API_UPLOAD_LIMIT_BYTES = 25 * 1024 * 1024
API_UPLOAD_SAFETY_BYTES = 24 * 1024 * 1024
# 送信音声のビットレート。話者分離の精度を確保するため 32k から引き上げる。
API_CHUNK_BITRATE = "64k"
API_CHUNK_BITRATE_BPS = 64000
# ビットレートとサイズ上限からチャンクの最大秒数を逆算する。
# コンテナ等のオーバーヘッド分を割り引く。約48分となり、大半の会議は
# 分割不要（＝話者分離がチャンクをまたがない）になる。
API_CHUNK_SECONDS = int(API_UPLOAD_SAFETY_BYTES * 8 / API_CHUNK_BITRATE_BPS * 0.92)
# 通常モデルの分割境界は、重複を最小限にする。
API_OVERLAP_SECONDS = 3
# 話者分離モデルが入力上限で外部分割へフォールバックした場合だけ使う。
# 同じ発話を十分に照合できるよう、境界前後を長く重ねる。
API_DIARIZATION_OVERLAP_SECONDS = 60
# まずは API 側の会話ベースの VAD 分割に任せる。失敗した場合だけ、
# この長さから外部分割を開始する（必要ならさらに二分割）。
API_FALLBACK_CHUNK_SECONDS = 10 * 60
API_MIN_RETRY_CHUNK_SECONDS = 60
# OpenAI の話者分離用サーバーVAD。Teams の無音・環境ノイズを会話として
# 誤検出しにくいよう、標準より少し厳しめにする。
API_VAD_THRESHOLD = 0.65
API_VAD_SILENCE_DURATION_MS = 700
API_VAD_PREFIX_PADDING_MS = 300
# 通常の gpt-4o-transcribe は本文だけを返すため、音声側の無音検出で
# 発話窓を作り、その窓を時刻の正とする。
API_CONVERSATION_CHUNK_SECONDS = 20
API_SPEECH_SILENCE_DB = -38
API_SPEECH_SILENCE_SECONDS = 0.55
API_SPEECH_MERGE_GAP_SECONDS = 0.8
API_SPEECH_MIN_SECONDS = 0.35
# ローカルモデルの長い無音なし区間も、単語時刻を使って読みやすい発話へ分割する。
LOCAL_MAX_OUTPUT_SECONDS = 20
API_KEY_MASK = "******************"
MIN_HISTORY_RECORDING_SECONDS = 30  # これ以下のテスト録音は保存済み一覧に表示しない
# 固定の文章を prompt に渡すと、無音・短い音声でその文章自体が文字起こし
# 結果へ混入することがある。言語は API の language="ja" 指定で制御し、
# prompt は固有名詞・専門用語の補正だけに限定する。
API_JAPANESE_PROMPT_HINT = ""

TRANSCRIPTION_PATTERNS = {
    "online_one_to_one": "オンラインMTG: 自分 + 相手1人",
    "online_multi": "オンラインMTG: 自分 + 相手複数",
    "offline_mic_only": "オフラインMTG: 自分マイクのみ",
    "manual": "マニュアル: 文字起こし設定を使う",
}
DEFAULT_TRANSCRIPTION_PATTERN = "online_one_to_one"
PARALLEL_TRANSCRIPTION_PATTERNS = {"online_one_to_one", "online_multi"}

PATTERN_ROUTES = {
    "online_one_to_one": (
        # 自分・相手とも同じ高精度APIで文字起こしし、音声トラックで話者を確定する。
        {"audio_key": "mic_wav", "speaker": "自分", "source": "mic", "model": "gpt-transcribe"},
        # 日本語精度を優先し通常モデルを使用。アプリ側で会話ごとに短く分けて
        # 送るため、1行に連結されず元の時刻も保持する。
        {
            "audio_key": "system_wav",
            "speaker": "相手",
            "source": "system",
            "model": "gpt-transcribe",
        },
    ),
    "online_multi": (
        {"audio_key": "mic_wav", "speaker": "自分", "source": "mic", "model": "gpt-transcribe"},
        {
            "audio_key": "system_wav",
            "speaker": "相手",
            "source": "system",
            # 日本語の安定性を優先し、話者分離モデルは自動パターンでは使わない。
            # 会話単位の短いチャンクで通常の gpt-transcribe へ送る。
            "model": "gpt-transcribe",
        },
    ),
    "offline_mic_only": (
        {
            "audio_key": "mic_wav",
            "speaker": "話者",
            "source": "mic",
            "model": "gpt-transcribe",
        },
    ),
}


def ensure_error_log():
    try:
        if not ERROR_LOG.exists():
            ERROR_LOG.write_text("error log initialized\n", encoding="utf-8")
    except Exception:
        pass


def write_error_log(title, error):
    try:
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - {title}\n")
            f.write("=" * 80 + "\n")
            f.write(f"{repr(error)}\n\n")
            f.write(traceback.format_exc())
            f.write("\n")
    except Exception:
        pass


def filename_component(text, max_length=36):
    """Windowsで安全な、短いフォルダ/ファイル名の一部を作る。"""
    text = re.sub(r'[\\/:*?"<>|\r\n]+', " ", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip(" ._-")
    return text[:max_length].rstrip(" .")


def _teams_title_from_window_caption(caption):
    caption = str(caption or "").strip()
    # Teamsのウィンドウ末尾・先頭に付くアプリ名を取り除く。
    caption = re.sub(r"\s*[|｜\-–—]\s*(new )?(microsoft )?teams\s*$", "", caption, flags=re.I)
    caption = re.sub(r"^(new )?(microsoft )?teams\s*[|｜\-–—]\s*", "", caption, flags=re.I)
    caption = filename_component(caption)
    if caption.lower() in {"teams", "microsoft teams", "new teams"}:
        return ""
    return caption


def get_open_teams_title():
    """開いているTeamsウィンドウの見出しを、追加APIなしで可能な範囲で取得する。"""
    if os.name != "nt":
        return ""
    candidates = []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        query_limited_information = 0x1000

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            title_buffer = ctypes.create_unicode_buffer(512)
            if user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer)) <= 0:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = kernel32.OpenProcess(query_limited_information, False, pid.value)
            if not process:
                return True
            try:
                image_path = ctypes.create_unicode_buffer(1024)
                path_size = wintypes.DWORD(len(image_path))
                if not kernel32.QueryFullProcessImageNameW(process, 0, image_path, ctypes.byref(path_size)):
                    return True
                if "teams" not in Path(image_path.value).name.lower():
                    return True
            finally:
                kernel32.CloseHandle(process)
            title = _teams_title_from_window_caption(title_buffer.value)
            if title:
                candidates.append(title)
            return True

        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(callback)
        user32.EnumWindows(enum_proc, 0)
    except Exception:
        return ""
    # 会議名・チャット名は一般に短いTeams本体タイトルより長いため、最長の候補を優先する。
    return max(candidates, key=len) if candidates else ""




def _safe_messagebox(method, title, message):
    try:
        method(title, message)
    except Exception:
        pass


def safe_messagebox_info(title, message):
    _safe_messagebox(messagebox.showinfo, title, message)


def safe_messagebox_error(title, message):
    _safe_messagebox(messagebox.showerror, title, message)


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
        self.capture_error = None
        self._capture_stop = threading.Event()

        self.system_level = 0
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

        self.system_device = None
        self.mic_device = None

        self.system_rate = None
        self.mic_rate = None
        self.system_channels = None
        self.mic_channels = None

        self.output_dir = None
        self.system_wav = None
        self.mic_wav = None
        self.mixed_wav = None
        self.mixed_compressed = None
        self.txt_out = None
        self.teams_title_hint = ""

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
                if rate < 44100:
                    continue

                system_devices.append({
                    "index": int(dev["index"]),
                    "name": name,
                    "rate": rate,
                    "channels": min(2, max(1, ch)),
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

        system_devices = sorted(system_devices, key=system_priority, reverse=True)[:3]
        mic_devices = sorted(mic_devices, key=mic_priority, reverse=True)[:3]

        return system_devices, mic_devices

    def start(self, system_device_index, mic_device_index):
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

            self.p = pyaudio.PyAudio()

            try:
                self.system_device = self.p.get_device_info_by_index(system_device_index)
                self.mic_device = self.p.get_device_info_by_index(mic_device_index)
            except Exception as e:
                write_error_log("AudioRecorder.start device lookup error", e)
                raise RuntimeError("選択デバイス情報の取得に失敗しました。デバイス再読み込み後に再実行してください。") from e

            self.system_rate = int(self.system_device["defaultSampleRate"])
            self.mic_rate = int(self.mic_device["defaultSampleRate"])

            self.system_channels = min(
                2,
                max(1, int(self.system_device["maxInputChannels"]))
            )
            # マイクは通常1話者・1マイクなのでモノラルを優先する。ヘッドセットや
            # USBマイクの疑似ステレオを保存せず、片チャンネル欠落も避けられる。
            self.mic_channels = 1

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
            self.mic_level = 0

            self.log(
                f"相手音声 open: index={system_device_index}, "
                f"rate={self.system_rate}, ch={self.system_channels}, "
                f"name={self.system_device['name']}"
            )
            self.log(
                f"マイク open: index={mic_device_index}, "
                f"rate={self.mic_rate}, ch={self.mic_channels}, "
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
                channels=self.mic_channels,
                label="マイク"
            )

            self._open_recording_writers()

            self.capture_error = None
            self._capture_stop = threading.Event()
            # 両方のデバイスと保存先の準備後に開始し、openの待ち時間を録音へ混ぜない。
            self.capture_started_at = time.monotonic()
            offsets = {}
            for kind, stream, rate, channels in (
                ("system", self.system_stream, self.system_rate, self.system_channels),
                ("mic", self.mic_stream, self.mic_rate, self.mic_channels),
            ):
                offset = time.monotonic() - self.capture_started_at
                stream.start_stream()
                offsets[kind] = offset
                padding = int(offset * rate) * channels * 2
                if padding:
                    self._write_recording_frame(kind, bytes(padding))
            (self.output_dir / "recording_info.json").write_text(json.dumps({
                "version": APP_VERSION, "start_offsets_seconds": offsets,
                "system_rate": self.system_rate, "mic_rate": self.mic_rate,
                "timing": "shared_monotonic_start_with_padding",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            self.is_recording = True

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
            if not PYCAW_AVAILABLE:
                self.log("pycawが利用できないため、OSマイクミュートとの同期は無効です。")

        except Exception as e:
            write_error_log("AudioRecorder.start error", e)
            self.stop()
            raise

    def _open_stream_with_fallback(self, device_index, rate, channels, label):
        dev = self.p.get_device_info_by_index(device_index)
        max_ch = max(1, int(dev.get("maxInputChannels", 1)))
        default_rate = int(dev.get("defaultSampleRate", rate))

        channel_candidates = []
        # 相手（loopback）は通話音質を保つためステレオを優先し、マイクは
        # 文字起こしにも適したモノラルを優先する。
        preferred_channels = (
            [channels, min(2, max_ch), 1]
            if label == "相手音声"
            else [1, channels, min(2, max_ch)]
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
                            self.mic_channels = ch
                            self.mic_rate = int(r)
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
        with self._writer_locks[kind]:
            # read()から遅れて戻ったスレッドも、停止確定後は保存先へ触れない。
            if self._capture_stop.is_set():
                return
            self._append_recording_frame(kind, data)

    def _append_recording_frame(self, kind, data):
        writer = self.system_writer if kind == "system" else self.mic_writer
        if writer is None:
            return
        byte_count = self.system_recorded_bytes if kind == "system" else self.mic_recorded_bytes
        if byte_count + len(data) > 0xFFFFFFFF - 1024 * 1024:
            raise RuntimeError("WAVの保存上限に近づいたため録音を停止します。ここまでの音声は保存されます。")
        backup = self._backups.get(kind)
        if backup is not None:
            backup.write(data)
        writer.writeframesraw(data)
        if kind == "system":
            self.system_recorded_bytes += len(data)
        else:
            self.mic_recorded_bytes += len(data)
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
        """停止済みのキャプチャWAVを確定し、完成ファイルへ原子的に移動する。"""
        writer_attr = f"{kind}_writer"
        temporary_attr = f"{kind}_recording_wav"
        final_path = self.system_wav if kind == "system" else self.mic_wav
        byte_count = self.system_recorded_bytes if kind == "system" else self.mic_recorded_bytes
        writer = getattr(self, writer_attr)
        temporary_path = getattr(self, temporary_attr)
        try:
            self._checkpoint_recording_writer(kind, force=True)
            backup = self._backups.get(kind)
            if backup is not None:
                backup.close()
            if writer is not None:
                writer.close()
            setattr(self, writer_attr, None)
            if temporary_path and Path(temporary_path).exists() and byte_count > 0:
                Path(temporary_path).replace(final_path)
                return True
            if temporary_path and Path(temporary_path).exists():
                Path(temporary_path).unlink()
        finally:
            if writer is not None:
                setattr(self, writer_attr, None)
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
        self._mic_mute_poll_thread = threading.Thread(
            target=self._mic_mute_poll_loop, args=(device_name,), daemon=True
        )
        self._mic_mute_poll_thread.start()

    def _stop_mic_mute_watch(self):
        self._mic_mute_poll_running = False
        if self._mic_mute_poll_thread:
            self._mic_mute_poll_thread.join(timeout=1)
            self._mic_mute_poll_thread = None
        self.mic_muted_by_os = False

    def _mic_mute_poll_loop(self, device_name):
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        try:
            while self._mic_mute_poll_running:
                muted = self._query_capture_mute(device_name)
                if muted is not None:
                    self.mic_muted_by_os = muted
                time.sleep(MIC_MUTE_POLL_INTERVAL_SEC)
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
        self._capture_stop.set()
        self._mic_mute_poll_running = False
        self.mic_muted_by_os = False
        result = None
        try:
            if self.output_dir:
                # 保存用ロックと停止フラグで書き込みを止める。デバイスread()の終了は待たない。
                has_system_audio = self._finalize_recording_writer("system")
                has_mic_audio = self._finalize_recording_writer("mic")
                pending = any(getattr(self, f"{kind}_writer") is not None for kind in ("system", "mic"))
                update_state(self.output_dir, ended_at=time.time(), status="pending",
                             capture_issue=bool(self.capture_error or pending))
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
            self.system_level = 0
            self.mic_level = 0
            self._release_audio_devices_later()
        return result

    def _release_audio_devices_later(self):
        """保存確定後に、終了した読み取りスレッドのデバイスだけを閉じる。"""
        audio = self.p
        self.p = None
        tracks = [(kind, getattr(self, f"{kind}_thread"), getattr(self, f"{kind}_stream")) for kind in ("system", "mic")]
        self.system_stream = self.mic_stream = None
        mute_thread = self._mic_mute_poll_thread
        self._device_cleanup_running = True
        def release():
            try:
                for kind, thread, stream in tracks:
                    if thread:
                        thread.join()
                    # 確定を保留したファイルがあれば、スレッド終了後に再試行。
                    if getattr(self, f"{kind}_writer") is not None:
                        self._finalize_recording_writer(kind)
                    if stream:
                        try:
                            stream.stop_stream()
                            stream.close()
                        except Exception as exc:
                            write_error_log(f"release {kind} stream", exc)
                if mute_thread:
                    mute_thread.join()
                if audio:
                    audio.terminate()
            except Exception as exc:
                write_error_log("background device release", exc)
            finally:
                self._device_cleanup_running = False
        threading.Thread(target=release, daemon=True).start()

    def _join_capture_thread(self, kind):
        thread = getattr(self, f"{kind}_thread")
        if not thread:
            return False
        # 通常 read() は数十msで返るため、十分な猶予をとって待つ。
        thread.join(timeout=5)
        alive = thread.is_alive()
        if not alive:
            setattr(self, f"{kind}_thread", None)
        else:
            write_error_log(
                f"stop {kind} thread still alive",
                RuntimeError(f"{kind} capture thread did not stop in time"),
            )
        return alive

    def _safe_close_stream(self, kind, thread_alive):
        stream = getattr(self, f"{kind}_stream")
        if not stream:
            return
        if thread_alive:
            # スレッドが read() でブロック中の可能性があるため close しない。
            # ハンドルはリークするが、次回録音時に PyAudio を作り直すため許容する。
            self.log(f"{kind} のキャプチャが停止しないため、ストリームを安全に閉じられませんでした。")
            setattr(self, f"{kind}_stream", None)
            return
        try:
            stream.stop_stream()
            stream.close()
        except Exception as e:
            write_error_log(f"stop {kind}_stream error", e)
        finally:
            setattr(self, f"{kind}_stream", None)

    def _calc_level(self, data):
        if not data:
            return 0

        count = len(data) // 2
        if count <= 0:
            return 0

        try:
            samples = struct.unpack("<" + "h" * count, data[:count * 2])
            rms = math.sqrt(sum(s * s for s in samples) / count)
            return int(min(100, (rms / 32768) * 800))

        except Exception:
            return 0

    def _maybe_reduce_noise_file(self, audio_path, label):
        """録音済みWAVを一時ファイルでノイズ除去し、メモリを圧迫しない。"""
        audio_path = Path(audio_path)
        if not audio_path.exists():
            return False
        temp_path = audio_path.with_name(f"{audio_path.stem}.denoise.tmp.wav")
        try:
            # ffmpegのafftdnはストリーム処理できるため、長時間音声でも安全。
            run_hidden(
                [
                    "ffmpeg", "-y", "-i", str(audio_path),
                    "-af", "afftdn=nf=-25:nt=w", "-c:a", "pcm_s16le", str(temp_path),
                ],
                check=True, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
            if temp_path.exists() and temp_path.stat().st_size > 44:
                temp_path.replace(audio_path)
                self.log(f"{label}: ノイズ除去を適用しました。")
                return True
        except Exception as e:
            write_error_log(f"AudioRecorder._maybe_reduce_noise_file error: {label}", e)
            self.log(f"{label}: ノイズ除去に失敗しました（元の音声のまま保存します）: {e}")
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    pass
        return False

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

    def transcribe_file(self, audio_path, speaker_label, source="unknown", model_size=None, diarized_prefix=None):
        selected_model = model_size or self.model_size
        if self.noise_reduction_enabled and selected_model not in API_TRANSCRIBE_MODELS:
            # 後処理は文字起こし時のみ。原音は上書きしない。
            with tempfile.TemporaryDirectory(prefix="record-denoise-") as scratch:
                prepared = Path(scratch) / "prepared.wav"
                self.log(f"文字起こし用のノイズ除去: {speaker_label}（原音は保持）")
                run_hidden(["ffmpeg", "-y", "-i", str(audio_path), "-af", "afftdn=nf=-25:nt=w",
                            "-c:a", "pcm_s16le", str(prepared)], check=True, capture_output=True)
                return self._transcribe_file_impl(prepared, speaker_label, source, model_size, diarized_prefix, checkpoint_source=audio_path)
        return self._transcribe_file_impl(audio_path, speaker_label, source, model_size, diarized_prefix)

    def _transcribe_file_impl(self, audio_path, speaker_label, source="unknown", model_size=None, diarized_prefix=None, checkpoint_source=None):
        try:
            if model_size:
                self.use_model(model_size)
            self.log(f"文字起こし開始: {speaker_label}")
            rows = []
            if self.model_size in API_TRANSCRIBE_MODELS:
                rows = self._transcribe_file_api(audio_path, speaker_label, diarized_prefix=diarized_prefix)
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

    def _transcribe_file_api(self, audio_path, speaker_label, diarized_prefix=None):
        api_key = self.resolve_api_key(self.openai_api_key)
        if not api_key:
            raise RuntimeError("APIモデル利用時はOpenAI APIキーを入力してください。")
        # WAV は数分でも 25MB を超えやすく、そのまま送ると API 側で
        # 「壊れている、または未対応」として拒否されることがある。長さに
        # 関係なく、送信前に API が扱いやすい軽量な m4a へ正規化する。
        source_path = Path(audio_path)
        self._begin_api_checkpoint(source_path)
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

        with tempfile.NamedTemporaryFile(delete=False, suffix=".m4a") as temp_file:
            temp_path = Path(temp_file.name)
        try:
            cmd = [
                "ffmpeg", "-y", "-i", str(audio_path),
                "-map", "0:a:0?", "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "aac", "-b:a", API_CHUNK_BITRATE,
                "-movflags", "+faststart", str(temp_path),
            ]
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
            "pipeline": "v118-deferred-postprocess",
            "noise_reduction": self.noise_reduction_enabled,
        }
        self._checkpoint_path = source_path.with_name(
            f"{source_path.stem}.{self.model_size}.partial.json"
        )

    def _load_api_checkpoint(self, duration, chunk_seconds):
        """同じ元音声・モデルの中断データだけを安全に再利用する。"""
        path = self._checkpoint_path
        if not path or not path.exists():
            return [], 0.0
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                payload.get("format_version") != 4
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
            self.log(f"前回中断したAPI文字起こしを {self.fmt(next_start)} から再開します。")
            return rows, next_start
        except Exception as e:
            write_error_log("Transcriber._load_api_checkpoint error", e)
            return [], 0.0

    def _save_api_checkpoint(self, rows, next_start, duration, chunk_seconds):
        path = self._checkpoint_path
        if not path:
            return
        payload = {
            "format_version": 4,
            "identity": self._checkpoint_identity,
            "source": self._checkpoint_source,
            "model": self.model_size,
            "duration": float(duration),
            "chunk_seconds": int(chunk_seconds),
            "next_start": float(next_start),
            "rows": rows,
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
        """通常APIを、音声の実発話区間ごとに送信して時刻を保つ。"""
        windows = self._detect_speech_windows(audio_path, duration)
        if not windows:
            self.log(f"{speaker_label}: 発話区間を検出できなかったためAPI送信をスキップしました。")
            return []

        completed_rows, resume_from = self._load_api_checkpoint(
            duration, API_CONVERSATION_CHUNK_SECONDS
        )
        for index, (start_sec, end_sec) in enumerate(windows, 1):
            if end_sec <= resume_from + 0.01:
                continue
            self.log(f"API {speaker_label}: {index}/{len(windows)} 区間 [{self.fmt(start_sec)} / {self.fmt(duration)}]")
            chunk_rows = self._transcribe_api_chunk_with_retry(
                audio_path=audio_path,
                speaker_label=speaker_label,
                start_sec=start_sec,
                end_sec=end_sec,
                offset_sec=start_sec,
            )
            for row in chunk_rows:
                row["_chunk_core_start"] = start_sec
                row["_chunk_core_end"] = end_sec
            completed_rows = self._merge_api_chunk_rows(completed_rows, chunk_rows)
            self._save_api_checkpoint(
                completed_rows, end_sec, duration, API_CONVERSATION_CHUNK_SECONDS
            )
        return completed_rows

    def _detect_speech_windows(self, audio_path, duration):
        """無音検出から、APIへ送る会話単位の音声窓を作る。"""
        detection_failed = False
        try:
            result = run_hidden(
                [
                    "ffmpeg", "-hide_banner", "-i", str(audio_path),
                    "-af", (
                        f"silencedetect=noise={API_SPEECH_SILENCE_DB}dB:"
                        f"d={API_SPEECH_SILENCE_SECONDS}"
                    ),
                    "-f", "null", "-",
                ],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            starts = [float(value) for value in re.findall(
                r"silence_start:\s*([0-9.]+)", result.stderr or ""
            )]
            ends = [float(value) for value in re.findall(
                r"silence_end:\s*([0-9.]+)", result.stderr or ""
            )]
            silences = []
            for index, start in enumerate(starts):
                end = ends[index] if index < len(ends) else duration
                if end > start:
                    silences.append((max(0.0, start), min(float(duration), end)))
            silences.sort()

            speech = []
            cursor = 0.0
            for silence_start, silence_end in silences:
                if silence_start - cursor >= API_SPEECH_MIN_SECONDS:
                    speech.append((cursor, silence_start))
                cursor = max(cursor, silence_end)
            if duration - cursor >= API_SPEECH_MIN_SECONDS:
                speech.append((cursor, float(duration)))
        except Exception as e:
            write_error_log("Transcriber._detect_speech_windows error", e)
            speech = []
            detection_failed = True

        # VADが無音を取れない環境でも時系列を失わないよう、安全な固定長へ退避する。
        if detection_failed and duration >= API_SPEECH_MIN_SECONDS:
            speech = [(0.0, float(duration))]

        windows = []
        current_start = current_end = None
        for speech_start, speech_end in speech:
            if current_start is None:
                current_start, current_end = speech_start, speech_end
                continue
            joined_duration = speech_end - current_start
            gap = speech_start - current_end
            if gap <= API_SPEECH_MERGE_GAP_SECONDS and joined_duration <= API_CONVERSATION_CHUNK_SECONDS:
                current_end = speech_end
            else:
                windows.extend(self._limit_speech_window(current_start, current_end))
                current_start, current_end = speech_start, speech_end
        if current_start is not None:
            windows.extend(self._limit_speech_window(current_start, current_end))
        return windows

    @staticmethod
    def _limit_speech_window(start_sec, end_sec):
        """VADで長く連結された発話もAPIの会話窓以下へ安全に切る。"""
        windows = []
        cursor = float(start_sec)
        end_sec = float(end_sec)
        while cursor < end_sec:
            next_end = min(end_sec, cursor + API_CONVERSATION_CHUNK_SECONDS)
            if next_end - cursor >= API_SPEECH_MIN_SECONDS:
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
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(audio_path)]
        result = run_hidden(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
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
            with tempfile.NamedTemporaryFile(delete=False, suffix=".m4a") as temp_file:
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
            run_hidden(
                cmd,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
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
            "timing": "speech_window",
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
            if row.get("timing") == "speech_window":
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
            pending = txt_path.with_suffix('.pending')
            pending.write_text("出力保存中", encoding="utf-8")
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

                for r in rows:
                    start = self.fmt(r["start"])
                    end = self.fmt(r["end"])
                    mark_icon = "🟦" if r["speaker"] == "自分" else "🟧"
                    mark = f"{mark_icon} {r['speaker']}"

                    f.write(f"[{start} - {end}] {mark}: {r['text']}\n")
                f.flush()
                os.fsync(f.fileno())

            self.export_transcript_json(rows, saving_txt, memo_text=memo_text, metadata=metadata)
            # 前回成功版は残し、両ファイルを書き終わってから置き換える。
            for final, temporary in ((txt_path, saving_txt), (txt_path.with_suffix('.json'), saving_txt.with_suffix('.json'))):
                if final.exists():
                    import shutil
                    shutil.copy2(final, final.with_suffix(final.suffix + '.previous'))
                temporary.replace(final)
            pending.unlink()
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


# =========================
# UI
# =========================


def _hex_to_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _make_gradient_image(width, height, color_left, color_right, radius, bg_color):
    width = max(1, int(width))
    height = max(1, int(height))
    c1 = _hex_to_rgb(color_left)
    c2 = _hex_to_rgb(color_right)
    row = Image.new("RGB", (width, 1))
    for x in range(width):
        t = x / max(1, width - 1)
        row.putpixel((x, 0), (
            int(c1[0] + (c2[0] - c1[0]) * t),
            int(c1[1] + (c2[1] - c1[1]) * t),
            int(c1[2] + (c2[2] - c1[2]) * t),
        ))
    grad = row.resize((width, height))
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
    out = Image.new("RGB", (width, height), _hex_to_rgb(bg_color))
    out.paste(grad, (0, 0), mask)
    return out


class GradientButton(tk.Canvas):
    """PIL でグラデーションを描いた角丸ボタン（CustomTkinter はグラデ非対応のため自作）。"""

    def __init__(self, parent, text="", command=None, width=200, height=48,
                 colors=("#3a5bf0", "#7b45f5"), hover_colors=("#4f6dff", "#9160ff"),
                 disabled_colors=("#2a2d40", "#2a2d40"), radius=16,
                 font=("Yu Gothic UI", 15, "bold"), text_color="#ffffff",
                 disabled_text="#6b7086", bg="#0b0c14"):
        super().__init__(parent, width=width, height=height, highlightthickness=0, bd=0, bg=bg)
        self._text = text
        self._command = command
        self._colors = colors
        self._hover = hover_colors
        self._disabled = disabled_colors
        self._radius = radius
        self._font = font
        self._text_color = text_color
        self._disabled_text = disabled_text
        self._state = "normal"
        self._hovering = False
        self._photo = None
        self.bind("<Configure>", lambda _e: self._render())
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _colors_now(self):
        if self._state == "disabled":
            return self._disabled
        return self._hover if self._hovering else self._colors

    def _render(self):
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1 or h <= 1:
            return
        c1, c2 = self._colors_now()
        img = _make_gradient_image(w, h, c1, c2, self._radius, self["bg"])
        self._photo = ImageTk.PhotoImage(img)
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=self._photo)
        fill = self._text_color if self._state == "normal" else self._disabled_text
        self.create_text(w // 2, h // 2, text=self._text, fill=fill, font=self._font)

    def _on_click(self, _e):
        if self._state == "normal" and self._command:
            self._command()

    def _on_enter(self, _e):
        if self._state == "normal":
            self._hovering = True
            super().configure(cursor="hand2")
            self._render()

    def _on_leave(self, _e):
        self._hovering = False
        self._render()

    def configure(self, **kwargs):
        rerender = False
        if "state" in kwargs:
            self._state = kwargs.pop("state")
            rerender = True
        if "text" in kwargs:
            self._text = kwargs.pop("text")
            rerender = True
        if "command" in kwargs:
            self._command = kwargs.pop("command")
        if kwargs:
            super().configure(**kwargs)
        if rerender:
            self._render()

    config = configure


class App:
    def __init__(self, root):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("470x600")
        self.root.minsize(440, 560)
        try:
            _ico = ASSET_DIR / "icon.ico"
            if _ico.exists():
                self.root.iconbitmap(default=str(_ico))
        except Exception:
            pass

        # 配色（モックアップに合わせたダークネイビー + ブルー〜パープル）
        self.bg_color = "#0b0c14"
        self.bg_hex = "#0b0c14"
        self.card_color = "#141621"
        self.border_color = "#272b3d"
        self.accent_color = "#5566f5"
        self.accent_hover = "#4353e8"
        self.accent_soft = "#20233a"
        self.text_color = "#eef0f8"
        self.muted_color = "#8b90ab"
        self.purple = "#8b5cf6"
        self.diamond = "#6b7bff"
        self.grad_left = "#3a5bf0"
        self.grad_right = "#7b45f5"
        self.grad_left_h = "#4f6dff"
        self.grad_right_h = "#9160ff"

        self.font_body = ("Yu Gothic UI", 13)
        self.font_small = ("Yu Gothic UI", 12)
        self.font_section = ("Yu Gothic UI", 15, "bold")
        self.font_title = ("Yu Gothic UI", 22, "bold")
        self.font_status = ("Yu Gothic UI", 26, "bold")

        self.logo_image = None
        try:
            _logo = ASSET_DIR / "logo.png"
            if _logo.exists():
                _img = Image.open(_logo)
                self.logo_image = ctk.CTkImage(light_image=_img, dark_image=_img, size=(58, 58))
        except Exception:
            self.logo_image = None

        self.root.configure(fg_color=self.bg_color)

        self.main_thread_id = threading.get_ident()
        self._ui_events = queue.Queue()

        self.recorder = AudioRecorder(self.add_log)
        self.transcriber = Transcriber(self.add_log)
        self.app_settings = DEFAULT_SETTINGS.copy()
        self.app_settings.update(load_user_settings())
        if self.app_settings.get("model_size") in ("qwen3-asr-0.6b", "gpt-4o-transcribe"):
            self.app_settings["model_size"] = "gpt-transcribe"
        elif self.app_settings.get("model_size") not in MODEL_CHOICES:
            self.app_settings["model_size"] = MODEL_SIZE
        # APIキーはsettings.jsonへ保存しない。環境変数または毎回の入力を使う。
        self.app_settings["openai_api_key"] = ""
        # 固有名詞・専門用語はユーザー名に依存しない固定の録音フォルダで管理する。
        if VOCABULARY_FILE.exists():
            self.app_settings["vocab_prompt"] = load_vocabulary_file()
        else:
            save_vocabulary_file(self.app_settings["vocab_prompt"])
        self.transcriber.set_settings(self.app_settings)
        self.recorder.set_noise_reduction(self.app_settings.get("noise_reduction", False))

        self.system_devices = []
        self.mic_devices = []
        self._system_values = []
        self._mic_values = []

        self.status_var = tk.StringVar(value="起動中")
        self.timer_var = tk.StringVar(value="録音時間: 00:00")
        self.status_title_var = tk.StringVar(value="停止中")
        self.status_detail_var = tk.StringVar(value="録音は開始されていません")
        self.current_transcription_var = tk.StringVar(value="文字起こし: 待機中")
        self.analysis_status_var = tk.StringVar(value="文字起こし: 待機中")
        self.analysis_detail_var = tk.StringVar(value="開始すると、ここに処理状況と経過時間を表示します")
        self.backup_cleanup_var = tk.StringVar(value="")
        self.model_var = tk.StringVar(value=MODEL_CHOICES[self.app_settings["model_size"]])
        self.mode_var = tk.StringVar(value=self.app_settings["mode"])
        self.api_key_var = tk.StringVar(value=self.app_settings["openai_api_key"])
        self.vocab_prompt_var = tk.StringVar(value=self.app_settings.get("vocab_prompt", ""))
        self.noise_reduction_var = tk.BooleanVar(value=self.app_settings.get("noise_reduction", False))
        self.system_muted_var = tk.BooleanVar(value=False)
        self.mic_muted_var = tk.BooleanVar(value=False)
        self.system_device_var = tk.StringVar()
        self.mic_device_var = tk.StringVar()
        self.settings_summary_var = tk.StringVar()
        self.recording_system_device_var = tk.StringVar(value="相手音声")
        self.recording_mic_device_var = tk.StringVar(value="マイク")
        self.recording_system_percent_var = tk.StringVar(value="0%")
        self.recording_mic_percent_var = tk.StringVar(value="0%")

        self.elapsed_seconds = 0
        self.timer_job = None
        self.level_job = None
        self.preview_streams = []
        self.preview_audio = None
        self.preview_thread = None
        self.preview_running = False
        self.preview_start_job = None
        self.preview_delay_ms = 1500

        self.last_output_dir = None
        self.original_lid_action = None
        self.lid_action_available = False
        self.lid_action_changed = False
        self.transcription_queue = []
        self.transcription_running = False
        self.is_closing = False
        self._saving_recording = False
        self._close_after_save = False
        self._history_busy = False
        self._history_again = False
        self._history_cache = {}
        self._devices_loading = False
        self._maintenance_busy = False
        self._backup_cleanup_busy = False
        self._analysis_timer_job = None
        self._transcription_started_at = None
        self._transcription_phase = ""
        self._queue_position = 0
        self._queue_total = 0
        self._queue_succeeded = 0
        self._queue_failed = 0
        self._starting_recording = False
        self._startup_at = time.monotonic()
        self._ui_ready_seconds = None
        self._queue_file = BASE_DIR / "transcription_queue.json"
        try:
            if self._queue_file.exists():
                jobs = json.loads(self._queue_file.read_text(encoding="utf-8"))
                if isinstance(jobs, list):
                    self.transcription_queue = [job for job in jobs if isinstance(job, dict) and job.get("output_dir")]
        except Exception as exc:
            write_error_log("load queue error", exc)
        self.status_var.trace_add("write", lambda *_: self.refresh_status_banner())

        self.build_ui()
        self.refresh_queue_listbox()
        self.update_recording_visual_state(is_recording=False)
        # 画面表示とデバイス準備を優先。過去録音の調査・復旧は後から実行する。
        self.root.after(1, self.load_devices)
        self.root.after(3000, self._background_maintenance)
        self._install_power_notifications()
        self.root.after(50, self._drain_ui_events)
        self.root.after_idle(self._mark_ui_ready)

    def _mark_ui_ready(self):
        self._ui_ready_seconds = time.monotonic() - _PROCESS_STARTED

    def _write_startup_metrics(self):
        try:
            (BASE_DIR / "startup_metrics.json").write_text(json.dumps({
                "version": APP_VERSION, "ui_ready_seconds": self._ui_ready_seconds,
                "devices_ready_seconds": time.monotonic() - _PROCESS_STARTED,
            }), encoding="utf-8")
        except OSError:
            pass

    def _background_maintenance(self):
        if self.is_closing:
            return
        if self._maintenance_busy or self._backup_cleanup_busy or self.recorder.is_recording or self._starting_recording or self._saving_recording:
            self.root.after(60000, self._background_maintenance)
            return
        self._maintenance_busy = True
        excluded = [j["output_dir"] for j in self.transcription_queue if j.get("output_dir")]
        def work():
            try:
                recovered = AudioRecorder.recover_interrupted_recordings(
                    excluded=lambda: self.recorder.output_dir or BASE_DIR / "__no_active_recording__")
                for path in recovered:
                    self.add_log(f"途中録音を復旧: {path}")
                cleanup_expired_backups(BASE_DIR, excluded=excluded, log=self.add_log)
            except Exception as exc:
                self.add_log(f"バックアップの点検を延期しました: {exc}")
            finally:
                self._maintenance_busy = False
        threading.Thread(target=work, daemon=True).start()
        self.root.after(60 * 60 * 1000, self._background_maintenance)

    def _install_power_notifications(self):
        self._power_proc = None
        if os.name != "nt":
            return
        try:
            user = ctypes.WinDLL("user32", use_last_error=True)
            proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
            user.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            user.SetWindowLongPtrW.restype = ctypes.c_void_p
            user.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user.CallWindowProcW.restype = ctypes.c_ssize_t
            user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user.GetAncestor.restype = wintypes.HWND
            self._power_hwnd = user.GetAncestor(self.root.winfo_id(), 2)
            def callback(hwnd, message, wparam, lparam):
                if message == 0x218 and wparam in (4, 7, 18):
                    # ネイティブ通知内でデバイスを閉じない。次のUI処理で安全に保存。
                    if self.recorder.is_recording:
                        self.recorder.capture_error = "スリープ・復帰を検出しました。録音を保存し、デバイスを再接続します。"
                        self.recorder._capture_stop.set()
                        self._ui_events.put((self._handle_power_interrupt, (), {}))
                return user.CallWindowProcW(self._old_power_proc, hwnd, message, wparam, lparam)
            self._power_proc = proc_type(callback)
            self._old_power_proc = user.SetWindowLongPtrW(self._power_hwnd, -4, ctypes.cast(self._power_proc, ctypes.c_void_p))
            if not self._old_power_proc:
                raise ctypes.WinError(ctypes.get_last_error())
            self._power_user = user
        except Exception as exc:
            self.add_log(f"電源通知の登録を省略しました（入力中断検知は有効）: {exc}")

    def _handle_power_interrupt(self):
        if not self.is_closing and not self._saving_recording:
            self.add_log(self.recorder.capture_error or "電源状態が変わったため録音を保存します。")
            self.stop_recording()

    def _prevent_idle_sleep(self, enabled):
        if os.name == "nt":
            # 明示的なスリープ・カバー閉じは妨げず、録音中の自動スリープだけ抑制。
            if not ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if enabled else 0x80000000):
                self.add_log("自動スリープ抑制を設定できませんでした。5分バックアップと中断検知は継続します。")

    def _drain_ui_events(self):
        if self.is_closing:
            return
        for _ in range(150):
            try:
                callback, args, kwargs = self._ui_events.get_nowait()
            except queue.Empty:
                break
            try:
                callback(*args, **kwargs)
            except Exception as exc:
                write_error_log("UI event error", exc)
        self.root.after(50, self._drain_ui_events)

    def _mode_color(self, light, dark):
        return dark if ctk.get_appearance_mode() == "Dark" else light

    def _option_index(self, value, values):
        try:
            return list(values).index(value)
        except (ValueError, TypeError):
            return -1

    def _card(self, parent):
        return ctk.CTkFrame(
            parent, fg_color=self.card_color, corner_radius=16,
            border_width=1, border_color=self.border_color,
        )

    def _gradient_button(self, parent, text, command, height=48, width=200,
                         font=("Yu Gothic UI", 15, "bold"), radius=16):
        return GradientButton(
            parent, text=text, command=command, height=height, width=width,
            font=font, radius=radius, bg=self.bg_hex,
            colors=(self.grad_left, self.grad_right),
            hover_colors=(self.grad_left_h, self.grad_right_h),
        )

    def _ghost_button(self, parent, text, command, border=None, text_color=None, **kwargs):
        return ctk.CTkButton(
            parent, text=text, command=command, fg_color="transparent",
            text_color=text_color or self.accent_color, hover_color=self.accent_soft,
            border_width=1, border_color=border or self.accent_color,
            corner_radius=10, **kwargs
        )

    def _option_menu(self, parent, variable, values, command):
        return ctk.CTkOptionMenu(
            parent, variable=variable, values=values, command=command,
            fg_color="#1b1e2e", button_color=self.accent_color,
            button_hover_color=self.accent_hover, text_color=self.text_color,
            dropdown_fg_color=self.card_color, dropdown_hover_color=self.accent_color,
            dropdown_text_color=self.text_color, corner_radius=10, height=40,
            font=self.font_small,
        )

    def _section_header(self, parent, text):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        ctk.CTkLabel(row, text="◆", font=("Yu Gothic UI", 12),
                     text_color=self.diamond).pack(side="left")
        ctk.CTkLabel(row, text=text, font=self.font_section,
                     text_color=self.text_color).pack(side="left", padx=(8, 0))
        return row

    def _mute_toggle_button(self, parent):
        return ctk.CTkButton(
            parent, text="🔊", width=30, height=26, corner_radius=8,
            fg_color="transparent", hover_color=self.accent_soft,
            border_width=1, border_color=self.border_color,
            text_color=self.text_color, font=self.font_small,
            command=self.toggle_system_mute,
        )

    def _mic_mute_toggle_button(self, parent):
        return ctk.CTkButton(
            parent, text="🎙", width=30, height=26, corner_radius=8,
            fg_color="transparent", hover_color=self.accent_soft,
            border_width=1, border_color=self.border_color,
            text_color=self.text_color, font=self.font_small,
            command=self.toggle_mic_mute,
        )

    def toggle_system_mute(self):
        muted = not self.system_muted_var.get()
        self.system_muted_var.set(muted)
        self.recorder.set_system_muted(muted)
        icon = "🔇" if muted else "🔊"
        color = "#fb7185" if muted else self.text_color
        for btn in (getattr(self, "system_mute_btn", None), getattr(self, "system_mute_btn_record", None)):
            if btn is not None:
                btn.configure(text=icon, text_color=color)
        self.add_log(
            "スピーカー（相手音声）の録音をミュートにしました。" if muted
            else "スピーカー（相手音声）の録音のミュートを解除しました。"
        )

    def refresh_mic_mute_ui(self):
        muted = bool(self.recorder.is_mic_muted())
        self.mic_muted_var.set(muted)
        icon = "🔇" if muted else "🎙"
        color = "#fb7185" if muted else self.text_color
        for btn in (getattr(self, "mic_mute_btn", None), getattr(self, "mic_mute_btn_record", None)):
            if btn is not None:
                btn.configure(text=icon, text_color=color)

    def toggle_mic_mute(self):
        muted = not self.recorder.is_mic_muted()
        updated_os = self.recorder.set_mic_muted(muted)
        self.refresh_mic_mute_ui()
        if updated_os:
            self.add_log(
                "マイクをWindowsと同期してミュートにしました。" if muted
                else "マイクをWindowsと同期してミュート解除しました。"
            )
        else:
            self.add_log(
                "マイク録音をアプリ内でミュートにしました（Windows側には反映できません）。" if muted
                else "マイク録音のアプリ内ミュートを解除しました。"
            )

    def on_noise_reduction_changed(self):
        enabled = self.noise_reduction_var.get()
        self.app_settings["noise_reduction"] = enabled
        self.recorder.set_noise_reduction(enabled)
        save_user_settings(self.app_settings)
        self.add_log("ノイズ除去を有効にしました。" if enabled else "ノイズ除去を無効にしました。")

    def build_ui(self):
        self.tabview = ctk.CTkTabview(
            self.root,
            fg_color=self.bg_color,
            segmented_button_fg_color=self.card_color,
            segmented_button_selected_color=self.accent_color,
            segmented_button_selected_hover_color=self.accent_hover,
            segmented_button_unselected_color=self.card_color,
            text_color=self.text_color,
            corner_radius=12,
        )
        self.tabview.pack(fill="both", expand=True, padx=14, pady=(6, 14))

        home_tab = self.tabview.add("ホーム")
        analysis_page = self.tabview.add("分析")
        analysis_tab = ctk.CTkFrame(analysis_page, fg_color="transparent")
        analysis_tab.pack(fill="both", expand=True)
        settings_tab = self.tabview.add("設定")

        # ---- ホーム ----
        self.status_banner = ctk.CTkFrame(
            home_tab, fg_color=self.card_color, corner_radius=16,
            border_width=1, border_color=self.border_color,
        )
        self.status_banner.pack(fill="x", pady=(4, 12))
        badge = ctk.CTkFrame(self.status_banner, fg_color=self.accent_soft,
                             corner_radius=18, width=88, height=88)
        badge.pack(side="left", padx=16, pady=16)
        badge.pack_propagate(False)
        if self.logo_image is not None:
            ctk.CTkLabel(badge, text="", image=self.logo_image).pack(expand=True)
        else:
            ctk.CTkLabel(badge, text="◆", font=("Yu Gothic UI", 36),
                         text_color=self.accent_color).pack(expand=True)
        text_col = ctk.CTkFrame(self.status_banner, fg_color="transparent")
        text_col.pack(side="left", fill="both", expand=True, padx=(4, 16), pady=16)
        self.status_title_label = ctk.CTkLabel(
            text_col, textvariable=self.status_title_var, font=self.font_status,
            text_color=self.text_color, anchor="w")
        self.status_title_label.pack(fill="x")
        self.status_detail_label = ctk.CTkLabel(
            text_col, textvariable=self.status_detail_var, font=self.font_body,
            text_color=self.muted_color, anchor="w")
        self.status_detail_label.pack(fill="x", pady=(2, 0))
        self.current_transcription_label = ctk.CTkLabel(
            text_col, textvariable=self.current_transcription_var, font=self.font_small,
            text_color=self.accent_color, anchor="w")
        self.current_transcription_label.pack(fill="x", pady=(8, 0))
        self.refresh_status_banner()

        device_card = self._card(home_tab)
        device_card.pack(fill="x", pady=(0, 12))
        self._section_header(device_card, "録音デバイス選択").pack(fill="x", padx=16, pady=(14, 10))
        system_label_row = ctk.CTkFrame(device_card, fg_color="transparent")
        system_label_row.pack(fill="x", padx=16)
        ctk.CTkLabel(system_label_row, text="スピーカー / 相手音声", font=self.font_small,
                     text_color=self.muted_color, anchor="w").pack(side="left")
        self.system_mute_btn = self._mute_toggle_button(system_label_row)
        self.system_mute_btn.pack(side="right")
        self.system_combo = self._option_menu(device_card, self.system_device_var,
                                               ["(読み込み中)"], self.on_device_changed)
        self.system_combo.pack(fill="x", padx=16, pady=(4, 12))
        mic_label_row = ctk.CTkFrame(device_card, fg_color="transparent")
        mic_label_row.pack(fill="x", padx=16)
        ctk.CTkLabel(mic_label_row, text="マイク / 自分の声", font=self.font_small,
                     text_color=self.muted_color, anchor="w").pack(side="left")
        self.mic_mute_btn = self._mic_mute_toggle_button(mic_label_row)
        self.mic_mute_btn.pack(side="right")
        self.mic_combo = self._option_menu(device_card, self.mic_device_var,
                                            ["(読み込み中)"], self.on_device_changed)
        self.mic_combo.pack(fill="x", padx=16, pady=(4, 12))
        self.reload_btn = self._ghost_button(device_card, "⟳  デバイス再読み込み",
                                             self.load_devices, font=self.font_small, height=34)
        self.reload_btn.pack(anchor="e", padx=16, pady=(2, 14))

        self.start_btn = self._gradient_button(home_tab, "●  録音開始", self.start_recording,
                                               height=52, font=("Yu Gothic UI", 16, "bold"))
        self.start_btn.pack(fill="x", pady=(2, 4))
        self.start_btn.configure(state="disabled")

        self.build_recording_view()

        # ---- 分析 ----
        analysis_top = ctk.CTkFrame(analysis_tab, fg_color="transparent")
        analysis_top.pack(fill="x", pady=(8, 8))
        self.start_transcribe_btn = self._gradient_button(
            analysis_top, "✐  文字起こし開始", self.start_transcription_queue,
            height=44, width=220, font=self.font_section)
        self.start_transcribe_btn.pack(side="left")

        analysis_status_card = self._card(analysis_tab)
        analysis_status_card.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(analysis_status_card, textvariable=self.analysis_status_var,
                     font=self.font_small, text_color=self.accent_color, anchor="w",
                     wraplength=350, justify="left").pack(fill="x", padx=10, pady=(4, 0))
        ctk.CTkLabel(analysis_status_card, textvariable=self.analysis_detail_var,
                     font=self.font_small, text_color=self.muted_color, anchor="w",
                     wraplength=350, justify="left").pack(fill="x", padx=10, pady=(0, 2))
        self.analysis_progress = ctk.CTkProgressBar(analysis_status_card, mode="determinate", height=5)
        self.analysis_progress.set(0)
        self.analysis_progress.pack(fill="x", padx=10, pady=(0, 4))

        count_row = ctk.CTkFrame(analysis_tab, fg_color="transparent")
        count_row.pack(fill="x", padx=4, pady=(0, 8))
        ctk.CTkLabel(count_row, text="◆", font=("Yu Gothic UI", 12),
                     text_color=self.diamond).pack(side="left")
        self.queue_count_label = ctk.CTkLabel(count_row, text="追加済みファイル（0 件）",
                                              font=self.font_section, text_color=self.text_color)
        self.queue_count_label.pack(side="left", padx=(8, 0))

        list_card = self._card(analysis_tab)
        list_card.pack(fill="x", pady=(0, 8))
        list_card.configure(height=90)
        list_card.pack_propagate(False)
        self.queue_placeholder = ctk.CTkFrame(list_card, fg_color="transparent")
        ctk.CTkLabel(self.queue_placeholder, text="追加されたファイルはここに表示されます",
                     font=self.font_small, text_color=self.muted_color).pack(expand=True)
        self.queue_listbox = tk.Listbox(
            list_card, height=3, relief="flat", borderwidth=0, highlightthickness=0,
            bg=self.card_color, fg=self.text_color,
            selectbackground=self.accent_color, selectforeground="#ffffff",
            font=("Yu Gothic UI", 12), activestyle="none",
        )
        self.queue_listbox.bind("<Double-Button-1>", self.remove_queue_on_double_click)
        self.queue_placeholder.pack(fill="both", expand=True, padx=12, pady=12)

        history_header = ctk.CTkFrame(analysis_tab, fg_color="transparent")
        history_header.pack(fill="x", padx=4, pady=(0, 8))
        ctk.CTkLabel(history_header, text="◆", font=("Yu Gothic UI", 12),
                     text_color=self.diamond).pack(side="left")
        ctk.CTkLabel(history_header, text="保存済み録音フォルダ", font=self.font_section,
                     text_color=self.text_color).pack(side="left", padx=(8, 0))
        self._ghost_button(history_header, "⟳ 更新", self.refresh_recording_history,
                           font=self.font_small, height=30, width=72).pack(side="right")

        history_actions = ctk.CTkFrame(analysis_tab, fg_color="transparent")
        history_actions.pack(fill="x", pady=(0, 6))
        for column in range(3):
            history_actions.columnconfigure(column, weight=1, uniform="history_actions")
        self.txt_copy_btn = self._ghost_button(history_actions, "TXTをコピー", lambda: self.copy_selected_transcript(".txt"),
                                               font=self.font_small, height=32, width=100)
        self.txt_copy_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.json_copy_btn = self._ghost_button(history_actions, "JSONをコピー", lambda: self.copy_selected_transcript(".json"),
                                                font=self.font_small, height=32, width=100)
        self.json_copy_btn.grid(row=0, column=1, sticky="ew", padx=4)
        self._copy_feedback_jobs = {}
        self.open_folder_btn = self._ghost_button(history_actions, "フォルダを開く",
                                                  self.open_selected_history_folder, font=self.font_small,
                                                  height=32, width=100)
        self.open_folder_btn.grid(row=0, column=2, sticky="ew", padx=(4, 0))

        # Pack the rare actions at the bottom before the expanding recording list.
        analysis_footer = ctk.CTkFrame(analysis_tab, fg_color="transparent")
        analysis_footer.pack(side="bottom", fill="x", pady=(6, 0))
        self._ghost_button(analysis_footer, "動画追加", self.add_video_queue_from_dialog,
                           font=self.font_small, height=30, width=90).pack(side="right")
        self.backup_cleanup_btn = self._ghost_button(
            analysis_footer, "古い5分データを整理", self.cleanup_old_backups_from_ui,
            font=self.font_small, height=30, width=165)
        self.backup_cleanup_btn.pack(side="left")
        ctk.CTkLabel(analysis_tab, textvariable=self.backup_cleanup_var, font=self.font_small,
                     text_color=self.muted_color, wraplength=350, justify="left").pack(side="bottom", fill="x")

        history_card = self._card(analysis_tab)
        history_card.pack(fill="both", expand=True, pady=(0, 8))
        self.recording_history_listbox = tk.Listbox(
            history_card, height=5, relief="flat", borderwidth=0, highlightthickness=0,
            bg=self.card_color, fg=self.text_color,
            selectbackground=self.accent_color, selectforeground="#ffffff",
            font=("Yu Gothic UI", 12), activestyle="none",
        )
        self.recording_history_listbox.pack(fill="both", expand=True, padx=12, pady=12)
        self.recording_history_listbox.bind("<Double-Button-1>", self.add_history_on_double_click)
        self.recording_history_dirs = []
        self.copy_status_var = tk.StringVar(value="")
        self.refresh_recording_history()

        # ---- 設定 ----
        settings_top = ctk.CTkFrame(settings_tab, fg_color="transparent")
        settings_top.pack(fill="x", pady=(8, 12))
        self.open_error_btn = self._ghost_button(settings_top, "▤  エラーログを開く",
                                                 self.open_error_log, font=self.font_small, height=34)
        self.open_error_btn.pack(side="left")
        settings_right = ctk.CTkFrame(settings_top, fg_color="transparent")
        settings_right.pack(side="right")
        ctk.CTkLabel(settings_right, text=f"v{APP_VERSION}", font=self.font_small,
                     text_color=self.muted_color).pack(anchor="e")
        self._ghost_button(settings_right, "ⓘ アプリ説明", self.show_app_description,
                           border=self.border_color, text_color=self.muted_color,
                           font=self.font_small, width=110, height=30).pack(anchor="e", pady=(6, 0))

        settings_card = self._card(settings_tab)
        settings_card.pack(fill="x", pady=(0, 12))
        self._section_header(settings_card, "文字起こし設定").pack(fill="x", padx=16, pady=(14, 6))
        settings_frame = ctk.CTkFrame(settings_card, fg_color="transparent")
        settings_frame.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkLabel(settings_frame, text="モデル", font=self.font_body,
                     text_color=self.text_color).grid(row=0, column=0, sticky="w", pady=6)
        self.model_combo = self._option_menu(settings_frame, self.model_var,
                                              list(MODEL_CHOICES.values()), self.on_transcription_setting_changed)
        self.model_combo.grid(row=0, column=1, sticky="ew", padx=(12, 0), pady=6)
        ctk.CTkLabel(settings_frame, text="処理モード", font=self.font_body,
                     text_color=self.text_color).grid(row=1, column=0, sticky="w", pady=6)
        self.mode_combo = self._option_menu(settings_frame, self.mode_var,
                                             list(MODE_CHOICES.keys()), self.on_transcription_setting_changed)
        self.mode_combo.grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=6)
        ctk.CTkLabel(settings_frame, text="OpenAI APIキー", font=self.font_body,
                     text_color=self.text_color).grid(row=2, column=0, sticky="w", pady=6)
        self.api_key_entry = ctk.CTkEntry(settings_frame, textvariable=self.api_key_var,
                                           show="*", font=self.font_small, height=38,
                                           fg_color="#1b1e2e", border_color=self.border_color)
        self.api_key_entry.grid(row=2, column=1, sticky="ew", padx=(12, 0), pady=6)
        self.api_key_entry.bind("<FocusOut>", self.on_transcription_setting_changed)
        self.api_key_note_var = tk.StringVar()
        self.api_key_note_label = ctk.CTkLabel(settings_frame, textvariable=self.api_key_note_var,
                                               font=self.font_small, text_color=self.muted_color,
                                               wraplength=360, justify="left", anchor="w")
        self.api_key_note_label.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ctk.CTkLabel(settings_frame, text="固有名詞・専門用語", font=self.font_body,
                     text_color=self.text_color).grid(row=4, column=0, sticky="nw", pady=6)
        self.vocab_prompt_entry = ctk.CTkEntry(settings_frame, textvariable=self.vocab_prompt_var,
                                               font=self.font_small, height=38,
                                               fg_color="#1b1e2e", border_color=self.border_color)
        self.vocab_prompt_entry.grid(row=4, column=1, sticky="ew", padx=(12, 0), pady=6)
        self.vocab_prompt_entry.bind("<FocusOut>", self.on_transcription_setting_changed)
        ctk.CTkLabel(settings_frame,
                     text="会議でよく出る固有名詞・専門用語をカンマ区切りで入力すると、"
                          "文字起こしの誤変換や言語の取り違えを減らせます"
                          "（例: 伴走型DX相談, IPA, 西端, ハピネス社）。"
                          "入力内容は録音フォルダ内の『固有名詞・専門用語.txt』に保存されます。",
                     font=self.font_small, text_color=self.muted_color, wraplength=360,
                     justify="left", anchor="w").grid(row=5, column=0, columnspan=2, sticky="ew", pady=(2, 4))
        ctk.CTkLabel(settings_frame, text="ノイズ除去", font=self.font_body,
                     text_color=self.text_color).grid(row=6, column=0, sticky="w", pady=6)
        self.noise_reduction_switch = ctk.CTkSwitch(
            settings_frame, text="", variable=self.noise_reduction_var,
            command=self.on_noise_reduction_changed,
            fg_color=self.border_color, progress_color=self.accent_color,
        )
        self.noise_reduction_switch.grid(row=6, column=1, sticky="w", padx=(12, 0), pady=6)
        ctk.CTkLabel(settings_frame,
                     text="録音停止時に背景ノイズを軽減します（5%未満の小さな音は常にカットされます）。"
                          "録音が長いと停止処理に数秒〜数十秒余分にかかる場合があります。",
                     font=self.font_small, text_color=self.muted_color, wraplength=360,
                     justify="left", anchor="w").grid(row=7, column=0, columnspan=2, sticky="ew", pady=(2, 4))
        settings_frame.columnconfigure(1, weight=1)
        self.refresh_api_key_entry_state()
        self.refresh_settings_summary()

        self._section_header(settings_tab, "ログ").pack(anchor="w", padx=4, pady=(0, 6))
        log_card = self._card(settings_tab)
        log_card.pack(fill="both", expand=True)
        self.log_text = ctk.CTkTextbox(log_card, wrap="word", font=("Yu Gothic UI", 12),
                                       fg_color="transparent", text_color=self.text_color)
        self.log_text.pack(fill="both", expand=True, padx=12, pady=12)

        self.add_log("アプリを起動しました。")
        self.add_log(f"録音フォルダ: {BASE_DIR}")
        self.add_log(f"エラーログ: {ERROR_LOG}")
        self.add_log(
            f"文字起こし設定: model={self.app_settings['model_size']}, "
            f"mode={self.app_settings['mode']}, beam_size={self.app_settings['beam_size']}, "
            f"compute_type={self.app_settings['compute_type']}"
        )
        if not PYCAW_AVAILABLE:
            self.add_log("pycawが利用できないため、OSマイクミュートとの同期は無効です（pip install pycaw comtypes）。")

    def build_recording_view(self):
        self.recording_frame = ctk.CTkFrame(self.root, fg_color=self.bg_color)

        self.recording_stop_btn = self._gradient_button(self.recording_frame, "■  停止",
                                                        self.stop_recording,
                                                        font=("Yu Gothic UI", 16, "bold"), height=52)
        self.recording_stop_btn.pack(fill="x", pady=(0, 12))
        ctk.CTkLabel(self.recording_frame, text="5分レコードに分割バックアップ中（最後の5分未満も保存）",
                     font=self.font_small, text_color=self.muted_color, wraplength=410).pack(fill="x", pady=(0, 8))

        levels_frame = ctk.CTkFrame(self.recording_frame, fg_color="transparent")
        levels_frame.pack(fill="x", pady=(0, 12))

        system_card = self._card(levels_frame)
        system_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        sys_header = ctk.CTkFrame(system_card, fg_color="transparent")
        sys_header.pack(fill="x", padx=12, pady=(10, 2))
        ctk.CTkLabel(sys_header, text="相手音声", font=self.font_section,
                     text_color=self.text_color, anchor="w").pack(side="left")
        self.system_mute_btn_record = self._mute_toggle_button(sys_header)
        self.system_mute_btn_record.pack(side="right")
        self.recording_system_device_label = ctk.CTkLabel(
            system_card, textvariable=self.recording_system_device_var,
            font=self.font_small, text_color=self.muted_color, wraplength=180,
            justify="left", anchor="w",
        )
        self.recording_system_device_label.pack(fill="x", padx=12, pady=(0, 6))
        sys_meter = ctk.CTkFrame(system_card, fg_color="transparent")
        sys_meter.pack(fill="x", padx=12, pady=(0, 12))
        self.recording_system_bar = ctk.CTkProgressBar(sys_meter, progress_color=self.accent_color, height=14)
        self.recording_system_bar.set(0)
        self.recording_system_bar.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ctk.CTkLabel(sys_meter, textvariable=self.recording_system_percent_var, font=self.font_small,
                     text_color=self.text_color, width=44, anchor="e").pack(side="right")

        mic_card = self._card(levels_frame)
        mic_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        mic_header = ctk.CTkFrame(mic_card, fg_color="transparent")
        mic_header.pack(fill="x", padx=12, pady=(10, 2))
        ctk.CTkLabel(mic_header, text="マイク", font=self.font_section,
                     text_color=self.text_color, anchor="w").pack(side="left")
        self.mic_mute_btn_record = self._mic_mute_toggle_button(mic_header)
        self.mic_mute_btn_record.pack(side="right")
        self.recording_mic_device_label = ctk.CTkLabel(
            mic_card, textvariable=self.recording_mic_device_var,
            font=self.font_small, text_color=self.muted_color, wraplength=180,
            justify="left", anchor="w",
        )
        self.recording_mic_device_label.pack(fill="x", padx=12, pady=(0, 6))
        self.mic_os_mute_label = ctk.CTkLabel(
            mic_card, text="", font=self.font_small, text_color="#fb7185",
            wraplength=180, justify="left", anchor="w",
        )
        self.mic_os_mute_label.pack(fill="x", padx=12, pady=(0, 4))
        mic_meter = ctk.CTkFrame(mic_card, fg_color="transparent")
        mic_meter.pack(fill="x", padx=12, pady=(0, 12))
        self.recording_mic_bar = ctk.CTkProgressBar(mic_meter, progress_color=self.accent_color, height=14)
        self.recording_mic_bar.set(0)
        self.recording_mic_bar.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ctk.CTkLabel(mic_meter, textvariable=self.recording_mic_percent_var, font=self.font_small,
                     text_color=self.text_color, width=44, anchor="e").pack(side="right")

        levels_frame.columnconfigure(0, weight=1)
        levels_frame.columnconfigure(1, weight=1)

        memo_card = self._card(self.recording_frame)
        memo_card.pack(fill="both", expand=True)
        self.memo_text = ctk.CTkTextbox(memo_card, wrap="word", font=("Yu Gothic UI", 13),
                                        fg_color="transparent", text_color=self.text_color)
        self.memo_text.pack(fill="both", expand=True, padx=12, pady=12)

    def show_recording_view(self):
        self.tabview.pack_forget()
        self.recording_frame.pack(fill="both", expand=True, padx=14, pady=(6, 14))

    def show_main_view(self):
        self.recording_frame.pack_forget()
        self.tabview.pack(fill="both", expand=True, padx=14, pady=(6, 14))

    def update_recording_device_labels(self):
        system_name = self.system_device_var.get() or "相手音声"
        mic_name = self.mic_device_var.get() or "マイク"
        self.recording_system_device_var.set(system_name)
        self.recording_mic_device_var.set(mic_name)
        self.update_recording_level_values(self.recorder.system_level, self.recorder.mic_level)

    def update_recording_level_values(self, system_level, mic_level):
        self.recording_system_percent_var.set(f"{system_level}%")
        self.recording_mic_percent_var.set(f"{mic_level}%")
        if hasattr(self, "recording_system_bar"):
            self.recording_system_bar.set(max(0, min(100, system_level)) / 100)
        if hasattr(self, "recording_mic_bar"):
            self.recording_mic_bar.set(max(0, min(100, mic_level)) / 100)
        if hasattr(self, "mic_os_mute_label"):
            muted = bool(self.recorder.is_recording and self.recorder.is_mic_muted())
            self.mic_os_mute_label.configure(text="🔇 マイクはミュート中です" if muted else "")
        self.refresh_mic_mute_ui()

    def save_recording_memo(self, output_dir):
        memo = self.memo_text.get("1.0", "end").strip()
        if not memo:
            return None

        memo_path = Path(output_dir) / "memo.txt"
        memo_path.write_text(memo, encoding="utf-8")
        self.add_log(f"メモ保存: {memo_path}")
        return memo_path

    def transcript_txt_path(self, output_dir, settings=None, transcription_pattern=None):
        settings = settings or self.app_settings
        output_dir = Path(output_dir)
        model_size = settings.get("model_size", DEFAULT_SETTINGS["model_size"])
        model_code = MODEL_FILENAME_CODES.get(model_size, model_size.replace("-", ""))
        beam_size = int(settings.get("beam_size", DEFAULT_SETTINGS["beam_size"]))
        routes = PATTERN_ROUTES.get(transcription_pattern)
        if routes:
            route_model_codes = [
                MODEL_FILENAME_CODES.get(route["model"], route["model"].replace("-", ""))
                for route in routes
            ]
            model_code = "_".join(route_model_codes)
            return output_dir / f"{output_dir.name}_{transcription_pattern}_{model_code}_{beam_size}.txt"
        return output_dir / f"{output_dir.name}_{model_code}_{beam_size}.txt"

    @staticmethod
    def _title_from_transcript(rows):
        # 要約APIは呼ばず、冒頭の比較的長い発話から20文字以内の見出しを作る。
        candidates = []
        for row in sorted(rows, key=lambda row: float(row.get("start", 0.0)))[:20]:
            text = re.sub(r"\s+", " ", (row.get("text", "") or "")).strip()
            if len(text) >= 4:
                candidates.append(text)
        if not candidates:
            return ""
        return filename_component(max(candidates, key=len), max_length=20)

    def rename_recording_from_transcript(self, result, rows):
        """Teams名が取れなかった録音だけを、文字起こし本文由来の名前へ変更する。"""
        if not result.get("auto_title_from_transcript"):
            return False
        old_dir = Path(result["output_dir"])
        title = self._title_from_transcript(rows)
        if not old_dir.is_dir() or not title:
            return False

        prefix_match = re.match(r"^(\d{4}年\d{2}月\d{2}日\d{2}時\d{2}分)", old_dir.name)
        prefix = prefix_match.group(1) if prefix_match else datetime.now().strftime("%Y年%m月%d日%H時%M分")
        base_name = f"{prefix}_{title}"
        new_dir = old_dir.parent / base_name
        suffix = 2
        while new_dir.exists() and new_dir != old_dir:
            new_dir = old_dir.parent / f"{base_name}_{suffix}"
            suffix += 1
        if new_dir == old_dir:
            return False

        old_txt = Path(result["txt_out"])
        old_json = old_txt.with_suffix(".json")
        old_dir.rename(new_dir)
        moved_txt = new_dir / old_txt.name
        moved_json = new_dir / old_json.name
        new_txt = new_dir / f"{new_dir.name}.txt"
        new_json = new_txt.with_suffix(".json")
        if moved_txt.exists():
            moved_txt.rename(new_txt)
        if moved_json.exists():
            moved_json.rename(new_json)
            try:
                payload = json.loads(new_json.read_text(encoding="utf-8"))
                payload.setdefault("metadata", {})["output_dir"] = str(new_dir)
                payload["metadata"]["recording_title"] = title
                new_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                write_error_log("App.rename_recording_from_transcript metadata warning", e)

        result["output_dir"] = new_dir
        result["txt_out"] = new_txt
        self.last_output_dir = new_dir
        self.add_log(f"文字起こし本文からフォルダ名を設定: {new_dir.name}")
        return True

    def cleanup_non_mixed_audio(self, result):
        """文字起こし済みの分離音声を削除し、MIX音声と結果だけを残す。"""
        if result.get("video_path"):
            return
        output_dir = Path(result.get("output_dir", ""))
        # 原音削除は両トラックの処理と、検証済みMIX・出力確定が揃った場合のみ。
        if not result.get("safe_to_cleanup"):
            self.add_log("原音を保持しました（MIXまたは文字起こし結果の安全確認が未完了）。")
            return
        deleted = []
        for filename in ("system.wav", "mic.wav"):
            audio_path = output_dir / filename
            try:
                if audio_path.exists():
                    audio_path.unlink()
                    deleted.append(filename)
            except Exception as e:
                write_error_log(f"App.cleanup_non_mixed_audio warning: {audio_path}", e)
                self.add_log(f"不要な分離音声を削除できませんでした: {audio_path.name} ({e})")
        if deleted:
            self.add_log(f"文字起こし済みの分離音声を削除: {', '.join(deleted)}（MIX音声は保持）")

    def selected_model_size(self):
        selected = self.model_var.get()
        for model_size, label in MODEL_CHOICES.items():
            if label == selected:
                return model_size
        return DEFAULT_SETTINGS["model_size"]

    def run_on_ui_thread(self, func, *args, **kwargs):
        if self.is_closing:
            return
        if threading.get_ident() == self.main_thread_id:
            func(*args, **kwargs)
        else:
            self._ui_events.put((func, args, kwargs))

    def refresh_settings_summary(self):
        if not hasattr(self, "settings_summary_var"):
            return
        model_size = self.selected_model_size()
        mode = self.mode_var.get() if self.mode_var.get() in MODE_CHOICES else DEFAULT_SETTINGS["mode"]
        beam_size = MODE_CHOICES[mode]
        self.settings_summary_var.set(
            f"録音フォルダはキュー追加時のパターンでモデルを自動選択します。"
            f"マニュアルパターンと動画文字起こしはここで選ぶ model={model_size} を使います。"
            f"large-v3 の beam_size={beam_size}, compute_type={COMPUTE_TYPE}。"
            "初回利用時はモデルのダウンロードに時間がかかります。"
        )

    def show_app_description(self):
        safe_messagebox_info(
            "アプリ説明",
            "【ホーム画面】\n"
            "録音に使う相手音声デバイスとマイクを選択し、録音を開始する画面です。\n"
            "録音中は相手音声とマイクの音量レベルを確認できます。\n\n"
            "録音中にメモを入力できます。\n"
            "入力したメモは、文字起こし完了後に出力されるテキストファイルへ追加されます。\n"
            "会議中の補足、確認したい点、文字起こしだけでは残しにくい情報を記録したい場合に使えます。\n\n"
            "録音を停止すると録音データが保存され、文字起こしキューへ追加できます。\n\n\n"
            "【分析画面】\n"
            "録音フォルダや動画を文字起こしキューに追加し、文字起こしを実行する画面です。\n"
            "保存済み録音をダブルクリックするとキューに追加します。\n"
            "追加済みファイルをダブルクリックするとキューから解除します（音声は削除しません）。\n"
            "録音フォルダを開いて、保存済みの音声や文字起こし結果を確認することもできます。\n\n"
            "動画ファイルも追加できます。\n"
            "動画追加では、動画から音声を取り出して文字起こしを行います。\n\n"
            "フォルダ追加では、録音内容に合う文字起こしパターンを選びます。\n\n"
            "・オンラインMTG: 自分 + 相手1人\n"
            "  自分のマイク音声と相手音声を分けて文字起こしします。\n"
            "  1対1のオンライン会議向けです。\n"
            "  使用モデル\n"
            "    自分: gpt-transcribe\n"
            "    相手: gpt-transcribe（無音区間ベースの発話単位・時刻付き）\n\n"
            "・オンラインMTG: 自分 + 相手複数\n"
            "  自分のマイク音声と相手側の音声を使って文字起こしします。\n"
            "  相手側は会話ごとの短い区間に分けて、日本語の安定性を優先します。\n"
            "  使用モデル\n"
            "    自分: gpt-transcribe\n"
            "    相手: gpt-transcribe（無音区間ベースの発話単位・時刻付き）\n\n"
            "・オフラインMTG: 自分マイクのみ\n"
            "  マイクで録音した音声だけを使って文字起こしします。\n"
            "  対面会議など、1本のマイク音声に複数人の声が入る場合向けです。\n"
            "  使用モデル\n"
            "    マイク音声: gpt-transcribe（無音区間ベースの発話単位・時刻付き）\n\n"
            "・マニュアル\n"
            "  設定画面で選択したモデルを使って文字起こしします。\n\n"
            "上記パターンでは、OpenAI APIモデルを使う経路があります。\n"
            "APIモデルを使う場合は、設定画面でOpenAI APIキーを設定してください。\n\n\n"
            "【設定画面】\n"
            "文字起こしに使うモデル、処理モード、OpenAI APIキーを設定する画面です。\n\n"
            "モデルは、文字起こしに使う方式を選びます。\n"
            "ローカルモデルはPC上で処理します。\n"
            "精度を重視する場合は large-v3 がおすすめです。\n"
            "ただし会社PCはスペックが低いため、large-v3 では録音時間と同程度の処理時間がかかる場合があります。\n\n"
            "・medium\n"
            "  標準的で比較的軽いローカルモデルです。\n\n"
            "・large-v3\n"
            "  精度重視のローカルモデルです。\n\n"
            "・large-v3-turbo\n"
            "  large-v3 より速度を重視したローカルモデルです。\n\n"
            "・gpt-4o-mini-transcribe\n"
            "  OpenAI APIを使う文字起こしモデルです。\n\n"
            "・gpt-transcribe\n"
            "  既定のOpenAI API文字起こしモデルです。自分・相手は音声トラックで区別します。\n\n"
            "・gpt-4o-transcribe\n"
            "  OpenAI APIを使う高精度な文字起こしモデルです。\n\n"
            "・gpt-4o-transcribe-diarize\n"
            "  OpenAI APIを使い、話者分離を行う文字起こしモデルです。\n\n"
            "処理モードは、ローカル文字起こしの速度と精度のバランスを選びます。\n\n"
            "・高速\n"
            "  処理速度を優先します。\n\n"
            "・標準\n"
            "  速度と精度のバランスを取ります。\n\n"
            "・高精度\n"
            "  精度を優先しますが、処理時間は長くなります。\n\n"
            "録音フォルダの文字起こしでは、追加時に選んだパターンに応じてモデルが自動選択されます。\n"
            "マニュアルパターンや動画文字起こしでは、ここで選んだモデル設定を使います。\n\n"
            "OpenAI APIモデルを使う場合はAPIキーが必要です。\n"
            "OPENAI_API_KEY 環境変数が設定されている場合は、そのキーを優先して使います。",
        )

    def refresh_api_key_entry_state(self):
        env_key = (os.getenv("OPENAI_API_KEY", "") or "").strip()
        if env_key:
            self.api_key_var.set(API_KEY_MASK)
            self.api_key_entry.configure(state="disabled")
            self.api_key_note_var.set("OPENAI_API_KEY環境変数が設定されているため、そのキーを使用します。")
        else:
            if self.api_key_var.get() == API_KEY_MASK:
                self.api_key_var.set("")
            self.api_key_entry.configure(state="normal")
            self.api_key_note_var.set("OPENAI_API_KEY環境変数が未設定のため、ここにAPIキーを入力してください。")

    def on_transcription_setting_changed(self, event=None):
        self.refresh_api_key_entry_state()
        if self.transcription_running:
            self.model_var.set(MODEL_CHOICES[self.app_settings["model_size"]])
            self.mode_var.set(self.app_settings["mode"])
            self.api_key_var.set(self.app_settings.get("openai_api_key", ""))
            self.vocab_prompt_var.set(self.app_settings.get("vocab_prompt", ""))
            self.refresh_settings_summary()
            safe_messagebox_error("エラー", "文字起こし中は設定を変更できません。完了後に変更してください。")
            return

        mode = self.mode_var.get() if self.mode_var.get() in MODE_CHOICES else DEFAULT_SETTINGS["mode"]
        settings = self.app_settings.copy()
        settings.update({
            "model_size": self.selected_model_size(),
            "mode": mode,
            "beam_size": MODE_CHOICES[mode],
            "compute_type": COMPUTE_TYPE,
            "openai_api_key": "" if self.api_key_var.get() == API_KEY_MASK else self.api_key_var.get().strip(),
            "vocab_prompt": self.vocab_prompt_var.get().strip(),
        })

        self.app_settings = settings
        self.transcriber.set_settings(settings)
        if not save_vocabulary_file(settings["vocab_prompt"]):
            self.add_log(f"固有名詞・専門用語 TXT の保存に失敗しました: {VOCABULARY_FILE}")
        if not save_user_settings(settings):
            self.add_log(f"設定ファイルの保存に失敗しました: {SETTINGS_FILE}")
        self.refresh_settings_summary()
        self.add_log(
            f"文字起こし設定を変更: model={settings['model_size']}, "
            f"mode={settings['mode']}, beam_size={settings['beam_size']}"
        )

    def load_devices(self):
        if self.recorder._device_cleanup_running:
            return
        if self._devices_loading or self.recorder.is_recording or self._starting_recording:
            return
        self._devices_loading = True
        self.start_btn.configure(state="disabled")
        self.status_var.set("デバイス読み込み中")
        def work():
            try:
                system, mic = AudioRecorder.list_devices()
                self.run_on_ui_thread(self._finish_device_load, system, mic, None)
            except Exception as exc:
                self.run_on_ui_thread(self._finish_device_load, [], [], exc)
        threading.Thread(target=work, daemon=True).start()

    def _finish_device_load(self, system, mic, error):
        self._devices_loading = False
        try:
            if error:
                raise error
            self.system_devices, self.mic_devices = system, mic

            system_names = [
                AudioRecorder.device_label(d, fallback_kind="スピーカー")
                for d in self.system_devices
            ]

            mic_names = [
                AudioRecorder.device_label(d, fallback_kind="マイク")
                for d in self.mic_devices
            ]

            self._system_values = system_names
            self._mic_values = mic_names
            self.system_combo.configure(values=system_names or ["loopbackデバイスが見つかりません"])
            self.mic_combo.configure(values=mic_names or ["おすすめマイクが見つかりません"])

            if system_names:
                self.system_device_var.set(system_names[0])
            else:
                self.system_device_var.set("loopbackデバイスが見つかりません")

            if mic_names:
                self.mic_device_var.set(mic_names[0])
            else:
                self.mic_device_var.set("おすすめマイクが見つかりません")

            self.add_log("録音デバイスを読み込みました。")
            self.add_log(f"相手音声候補: {len(self.system_devices)} 件")
            self.add_log(f"おすすめマイク候補: {len(self.mic_devices)} 件")

            if self.system_devices and self.mic_devices:
                self.start_btn.configure(state="normal")
                self.status_var.set("待機中")
                self.schedule_preview_level_meter()
                self.add_log(f"起動後、録音準備完了まで {time.monotonic() - self._startup_at:.2f}秒")
                self._write_startup_metrics()
            else:
                self.start_btn.configure(state="disabled")
                self.status_var.set("デバイス未検出")

        except Exception as e:
            write_error_log("App.load_devices error", e)
            self.status_var.set("エラー")
            self.add_log(f"デバイス取得失敗: {e}")
            safe_messagebox_error(
                "エラー",
                f"デバイス一覧の取得に失敗しました。\n\n{e}\n\n詳細は {ERROR_LOG} を確認してください。"
            )

    def on_device_changed(self, event=None):
        if self.recorder.is_recording:
            return

        self.status_var.set("待機中")
        self.add_log("デバイスを変更しました。録音開始時に反映します。")
        self.schedule_preview_level_meter()

    def start_recording(self):
        if self._starting_recording or self._saving_recording or self.recorder.is_recording:
            return
        try:
            self.stop_preview_level_meter()
            system_pos = self._option_index(self.system_device_var.get(), self._system_values)
            mic_pos = self._option_index(self.mic_device_var.get(), self._mic_values)

            if system_pos < 0 or not self.system_devices:
                raise RuntimeError("相手音声デバイスが選択されていません。")

            if mic_pos < 0 or not self.mic_devices:
                raise RuntimeError("マイクデバイスが選択されていません。")

            system_device_index = self.system_devices[system_pos]["index"]
            mic_device_index = self.mic_devices[mic_pos]["index"]

            self.memo_text.delete("1.0", "end")
            self._starting_recording = True
            self.status_var.set("録音デバイス接続中")
            self.start_btn.configure(state="disabled")
            self.reload_btn.configure(state="disabled")
            self.system_combo.configure(state="disabled")
            self.mic_combo.configure(state="disabled")
            def work():
                try:
                    self.recorder.start(system_device_index, mic_device_index)
                    self.run_on_ui_thread(self._finish_recording_start, None)
                except Exception as exc:
                    self.run_on_ui_thread(self._finish_recording_start, exc)
            threading.Thread(target=work, daemon=True).start()
        except Exception as exc:
            self._finish_recording_start(exc)

    def _finish_recording_start(self, error):
        self._starting_recording = False
        try:
            if error:
                raise error
            self._prevent_idle_sleep(True)

            self.status_var.set("録音中")
            self.current_transcription_var.set("文字起こし: 待機中")
            self.update_recording_device_labels()
            self.show_recording_view()
            self.update_recording_visual_state(is_recording=True)
            self.elapsed_seconds = 0
            self._recording_started_at = time.monotonic()
            self.update_timer()
            self.update_level_meter()

            self.start_btn.configure(state="disabled")
            self.recording_stop_btn.configure(state="normal")
            self.reload_btn.configure(state="disabled")
            self.system_combo.configure(state="disabled")
            self.mic_combo.configure(state="disabled")
            self.add_log("5分バックアップ中。PCがスリープした場合は保存して停止します。")

        except Exception as e:
            write_error_log("App.start_recording error", e)
            self.restore_lid_action()
            self.status_var.set("エラー")
            self.enable_controls()
            self.add_log(f"録音開始失敗: {e}")
            if "デバイス情報の取得に失敗" in str(e):
                self.add_log("デバイス構成が変化した可能性があります。デバイスを再読み込みします。")
                self.load_devices()
            safe_messagebox_error(
                "エラー",
                f"録音開始に失敗しました。\n\n{e}\n\n詳細は {ERROR_LOG} を確認してください。"
            )

    def stop_recording(self):
        if self._saving_recording:
            return
        self._saving_recording = True
        self._prevent_idle_sleep(False)
        self.status_var.set("録音停止・保存中")
        self.recording_stop_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        if self.timer_job:
            self.root.after_cancel(self.timer_job)
            self.timer_job = None
        if self.level_job:
            self.root.after_cancel(self.level_job)
            self.level_job = None
        # メモの取得はUIで行い、重い音声保存だけをワーカーへ渡す。
        if self.recorder.output_dir:
            try:
                self.save_recording_memo(self.recorder.output_dir)
            except Exception as exc:
                self.add_log(f"メモ保存に失敗しました。音声の保存は続行します: {exc}")
        def save():
            try:
                result = self.recorder.stop()
                self.run_on_ui_thread(self._finish_recording_save, result, None)
            except Exception as exc:
                self.run_on_ui_thread(self._finish_recording_save, None, exc)
        threading.Thread(target=save, daemon=True).start()

    def _finish_recording_save(self, result, error):
        self._saving_recording = False
        try:
            if error is not None:
                raise error
            self.restore_lid_action()
            self.update_recording_visual_state(is_recording=False)
            self.show_main_view()

            self.reset_level_meter()

            if not result:
                if self._close_after_save:
                    self.on_close()
                    return
                self.status_var.set("待機中")
                self.enable_controls()
                self.schedule_preview_level_meter()
                self._wait_for_audio_release()
                return

            self.last_output_dir = result["output_dir"]
            result["memo_path"] = self.save_recording_memo(result["output_dir"])

            if self._close_after_save:
                self.on_close()
                return

            queued = False if result.get("needs_recovery") else self.enqueue_transcription_job(result)
            if queued:
                self.add_log("録音停止後に文字起こしキューへ追加しました。文字起こし開始ボタンを押してください。")
            else:
                self.add_log("録音は保存しました。文字起こしキューには追加していません。")
            self.status_var.set("録音保存済み" if not result.get("needs_recovery") else "途中音声を保持・確定待ち")
            self.enable_controls()
            self.schedule_preview_level_meter()
            self.add_log("MIX作成は文字起こし時まで行いません。保存済みの原音と5分バックアップを利用できます。")
            if self.recorder.capture_error:
                self.status_var.set("中断した録音を保存しました")
                self.add_log("中断後の録音は自動再開しません。デバイス再読み込み後に録音開始してください。")
            self._wait_for_audio_release()

        except Exception as e:
            write_error_log("App.stop_recording error", e)
            self.status_var.set("エラー")
            self.add_log(f"録音停止失敗: {e}")
            self.enable_controls()
            safe_messagebox_error(
                "エラー",
                f"録音停止に失敗しました。\n\n{e}\n\n詳細は {ERROR_LOG} を確認してください。"
            )
            self.update_recording_visual_state(is_recording=False)
            self.show_main_view()
            self.restore_lid_action()

    def _wait_for_audio_release(self):
        if self.is_closing or self.recorder.is_recording or self._starting_recording:
            return
        if self.recorder._device_cleanup_running:
            self.start_btn.configure(state="disabled")
            self.reload_btn.configure(state="disabled")
            self.root.after(200, self._wait_for_audio_release)
            return
        self.enable_controls()
        if self.recorder.capture_error:
            self.load_devices()

    def run_transcription(self, result, notify=True):
        try:
            update_state(result["output_dir"], status="transcribing")
            job_name = Path(result["output_dir"]).name
            self.run_on_ui_thread(self.set_transcription_status, job_name)
            if result.get("video_path"):
                self.transcriber.set_settings(self.app_settings)
                self.add_log(f"動画から音声抽出: {result['video_path']}")
                with tempfile.NamedTemporaryFile(delete=False, suffix=".m4a") as tmp_audio:
                    temp_audio_path = Path(tmp_audio.name)
                try:
                    cmd = [
                        "ffmpeg", "-y", "-i", str(result["video_path"]), "-vn", "-ac", "1", "-ar", "16000", str(temp_audio_path)
                    ]
                    run_hidden(
                        cmd,
                        check=True,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    all_rows = self.transcriber.transcribe_file(temp_audio_path, "動画")
                finally:
                    if temp_audio_path.exists():
                        temp_audio_path.unlink()
                        self.add_log(f"一時音声ファイル削除: {temp_audio_path}")
            else:
                result["txt_out"] = self.transcript_txt_path(
                    result["output_dir"],
                    self.app_settings,
                    result.get("transcription_pattern"),
                )
                all_rows = self.transcribe_pattern_job(result)
            if not all_rows:
                raise RuntimeError("文字起こし結果が空です。音声と5分バックアップを保持しました。")
            if any(self.transcriber._is_prompt_echo(row.get("text", "")) for row in all_rows):
                raise RuntimeError("専門用語一覧の混入を検出しました。音声と5分バックアップを保持しました。")
            memo_path = result.get("memo_path")
            memo_text = ""
            if memo_path and Path(memo_path).exists():
                memo_text = Path(memo_path).read_text(encoding="utf-8")

            metadata = {
                "transcription_pattern": result.get("transcription_pattern"),
                "transcription_pattern_label": self.transcription_pattern_label(result.get("transcription_pattern")),
                "output_dir": str(result.get("output_dir", "")),
                "recording_title": result.get("teams_title_hint", ""),
            }
            self.transcriber.export_transcript(all_rows, result["txt_out"], memo_text=memo_text, metadata=metadata)
            if not result.get("video_path"):
                self.prepare_safe_audio_cleanup(result, all_rows)
            if memo_path and Path(memo_path).exists():
                Path(memo_path).unlink()
                self.add_log(f"メモ一時ファイル削除: {memo_path}")

            self.cleanup_non_mixed_audio(result)
            self.rename_recording_from_transcript(result, all_rows)
            update_state(result["output_dir"], status="succeeded" if result.get("safe_to_cleanup") else "needs_review",
                         outputs=[Path(result["txt_out"]).name, Path(result["txt_out"]).with_suffix(".json").name])
            self.run_on_ui_thread(self.refresh_recording_history)

            self.add_log("文字起こしが完了しました。")
            self.add_log(f"保存フォルダ: {result['output_dir']}")

            self.run_on_ui_thread(self.status_var.set, "完了")
            self.run_on_ui_thread(self.current_transcription_var.set, "文字起こし: 完了")
            if notify:
                self.run_on_ui_thread(
                    safe_messagebox_info,
                    "完了",
                    f"文字起こしが完了しました。\n\n保存先:\n{result['txt_out']}"
                )
            return True

        except Exception as e:
            try:
                update_state(result["output_dir"], status="failed")
            except Exception:
                pass
            write_error_log("App.run_transcription error", e)
            self.run_on_ui_thread(self.status_var.set, "エラー")
            self.run_on_ui_thread(self.current_transcription_var.set, "文字起こし: エラー")
            self.add_log(f"文字起こしエラー: {e}")
            self.run_on_ui_thread(
                safe_messagebox_error,
                "エラー",
                f"文字起こしに失敗しました。\n\n{e}\n\n詳細は {ERROR_LOG} を確認してください。"
            )
            return False

    def prepare_safe_audio_cleanup(self, result, rows):
        """再生可能で全長を持つMIXと、実際に処理したトラックを確認する。"""
        result["safe_to_cleanup"] = False
        if not rows:
            return
        folder = Path(result["output_dir"])
        existing = {kind: folder / f"{kind}.wav" for kind in ("system", "mic")
                    if (folder / f"{kind}.wav").exists()}
        sources = {row.get("source") for row in rows}
        if not existing or not set(existing).issubset(sources):
            return
        mixed = folder / "mixed.m4a"
        try:
            expected = max(Transcriber._probe_duration_seconds(path) for path in existing.values())
            valid = mixed.exists() and Transcriber._probe_duration_seconds(mixed) >= expected - 0.25
            if not valid:
                helper = AudioRecorder(self.add_log)
                helper.mixed_compressed = folder / "mixed.saving.m4a"
                generated = helper._create_mixed_audio(existing.get("system"), existing.get("mic"))
                if not generated or Transcriber._probe_duration_seconds(generated) < expected - 0.25:
                    return
                Path(generated).replace(mixed)
            result["mixed_wav"] = mixed
            result["safe_to_cleanup"] = True
        except Exception as exc:
            self.add_log(f"MIXの確認に失敗したため原音を保持します: {exc}")

    def transcribe_pattern_job(self, result):
        pattern = result.get("transcription_pattern") or DEFAULT_TRANSCRIPTION_PATTERN
        if pattern == "manual":
            return self.transcribe_manual_job(result)
        routes = PATTERN_ROUTES.get(pattern)
        if not routes:
            raise RuntimeError(f"未対応の文字起こしパターンです: {pattern}")

        self.add_log(f"文字起こしパターン: {self.transcription_pattern_label(pattern)}")
        self.validate_pattern_routes(result, routes)
        if any(route["model"] in API_TRANSCRIBE_MODELS for route in routes):
            api_key = self.transcriber.resolve_api_key(self.transcriber.openai_api_key)
            if not api_key:
                raise RuntimeError(
                    "この文字起こしパターンはOpenAI APIを使います。"
                    "OpenAI APIキーを設定してから再実行してください。"
                )
        if pattern in PARALLEL_TRANSCRIPTION_PATTERNS:
            return self.transcribe_pattern_routes_parallel(result, routes)

        all_rows = []
        for route in routes:
            all_rows.extend(self.transcribe_pattern_route(result, route))
        return all_rows

    def validate_pattern_routes(self, result, routes):
        for route in routes:
            audio_path = Path(result[route["audio_key"]])
            if not audio_path.exists():
                raise RuntimeError(f"文字起こし対象音声が見つかりません: {audio_path}")

    def transcribe_pattern_routes_parallel(self, result, routes):
        route_transcribers = [
            self.new_api_route_transcriber(route["model"])
            if route["model"] in API_TRANSCRIBE_MODELS
            else self.transcriber
            for route in routes
        ]

        all_rows = []
        with ThreadPoolExecutor(max_workers=len(routes)) as executor:
            futures = [
                executor.submit(self.transcribe_pattern_route, result, route, transcriber)
                for route, transcriber in zip(routes, route_transcribers)
            ]
            for future in futures:
                all_rows.extend(future.result())
        return all_rows

    def new_api_route_transcriber(self, model_size):
        route_settings = self.app_settings.copy()
        route_settings["model_size"] = model_size
        transcriber = Transcriber(self.add_log)
        transcriber.set_settings(route_settings)
        return transcriber

    def transcribe_pattern_route(self, result, route, transcriber=None):
        audio_path = Path(result[route["audio_key"]])
        if not audio_path.exists():
            raise RuntimeError(f"文字起こし対象音声が見つかりません: {audio_path}")
        self.add_log(
            f"文字起こし経路: {route['source']} / model={route['model']} / speaker={route['speaker']}"
        )
        transcriber = transcriber or self.transcriber
        return transcriber.transcribe_file(
            audio_path,
            route["speaker"],
            source=route["source"],
            model_size=route["model"],
            diarized_prefix=route.get("diarized_prefix"),
        )

    def transcribe_manual_job(self, result):
        model_size = self.app_settings.get("model_size", DEFAULT_SETTINGS["model_size"])
        self.transcriber.set_settings(self.app_settings)
        self.add_log(f"文字起こしパターン: {self.transcription_pattern_label('manual')}")
        self.add_log(f"マニュアル文字起こしモデル: {model_size}")

        mixed_wav = result.get("mixed_wav")
        mixed_path = Path(mixed_wav) if mixed_wav else None
        if result.get("force_mixed") and mixed_path and mixed_path.exists():
            self.add_log(f"保存済みMIX音声を再文字起こし: model={model_size}")
            return self.transcriber.transcribe_file(mixed_path, "MIX", source="mixed")

        # 新規録音では、APIモデルであっても必ず分離トラックを優先する。
        # ここで mixed.m4a を送ると、自分と相手が混ざった状態で文字起こしされ、
        # 話者ラベルも正しく付けられない。
        split_routes = []
        for audio_key, speaker, source in (
            ("system_wav", "相手", "system"),
            ("mic_wav", "自分", "mic"),
        ):
            audio_value = result.get(audio_key)
            audio_path = Path(audio_value) if audio_value else None
            if audio_path and audio_path.exists():
                split_routes.append((audio_path, speaker, source))

        if model_size in API_TRANSCRIBE_MODELS:
            api_key = self.transcriber.resolve_api_key(self.transcriber.openai_api_key)
            if not api_key:
                raise RuntimeError(
                    "マニュアル文字起こしで選択したモデルはOpenAI APIを使います。"
                    "OpenAI APIキーを設定してから再実行してください。"
                )

        all_rows = []
        for audio_path, speaker, source in split_routes:
            self.add_log(f"文字起こし経路: {source} / model={model_size} / speaker={speaker}")
            all_rows.extend(self.transcriber.transcribe_file(audio_path, speaker, source=source))
        if split_routes:
            return all_rows

        # 過去の録音は文字起こし後に分離音声を削除しているため、MIXだけを対象にする。
        # このケースだけは話者を再分離できない。
        if mixed_path and mixed_path.exists():
            self.add_log(f"分離音声がないためMIX音声を再文字起こし: model={model_size}")
            return self.transcriber.transcribe_file(mixed_path, "MIX", source="mixed")
        raise RuntimeError("文字起こし対象の分離音声またはMIX音声が見つかりません。")

    def enqueue_transcription_job(self, result):
        if not self._queue_changes_allowed():
            return False
        if not result.get("video_path") and not result.get("transcription_pattern"):
            pattern = self.ask_transcription_pattern()
            if not pattern:
                self.add_log(f"文字起こしキュー追加を中止: {result.get('output_dir')}")
                return False
            result["transcription_pattern"] = pattern
        update_state(result["output_dir"], status="queued")
        self.transcription_queue.append(result)
        self._save_transcription_queue()
        self.refresh_queue_listbox()
        pattern_label = self.transcription_pattern_label(result.get("transcription_pattern"))
        suffix = f" ({pattern_label})" if pattern_label else ""
        self.add_log(f"文字起こしキュー追加: {result['output_dir']}{suffix}")
        return True

    def _save_transcription_queue(self):
        try:
            temporary = self._queue_file.with_suffix(".saving")
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(self.transcription_queue, stream, ensure_ascii=False, indent=2, default=str)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self._queue_file)
        except Exception as exc:
            self.add_log(f"キューを保存できませんでした: {exc}")

    def refresh_recording_history(self):
        """調査はバックグラウンドで行い、表示だけをUIで更新する。"""
        if not hasattr(self, "recording_history_listbox"):
            return
        if self._history_busy:
            self._history_again = True
            return
        self._history_busy = True
        extras = [Path(item["output_dir"]) for item in list(self.transcription_queue) if item.get("output_dir")]
        if self.last_output_dir:
            extras.append(Path(self.last_output_dir))
        def scan():
            try:
                items = self._scan_recording_history(extras)
                self.run_on_ui_thread(self._display_recording_history, items)
            except Exception as exc:
                self.add_log(f"録音一覧の更新に失敗しました: {exc}")
                self.run_on_ui_thread(self._display_recording_history, [])
        threading.Thread(target=scan, daemon=True).start()

    def _scan_recording_history(self, extras):
        folders = []
        try:
            folders.extend(path for path in BASE_DIR.iterdir() if path.is_dir())
        except Exception as e:
            self.add_log(f"録音フォルダ一覧の更新に失敗しました: {e}")

        # 分析タブから別の保存場所を追加した場合も、コピー対象に含める。
        for path in extras:
            if path.is_dir():
                folders.append(path)

        unique_folders = {}
        for path in folders:
            try:
                unique_folders[str(path.resolve()).lower()] = path
            except Exception:
                unique_folders[str(path).lower()] = path
        # 数秒だけ録音されたテスト・失敗フォルダは、通常の操作対象から除外する。
        unique_folders = {
            key: path for key, path in unique_folders.items()
            if self._cached_recording_duration(path) > MIN_HISTORY_RECORDING_SECONDS
        }
        folders = sorted(
            unique_folders.values(),
            key=lambda path: path.name.casefold(),
            reverse=True,
        )

        return [(folder, self._find_transcript_file(folder, ".txt") is not None
                 and self._find_transcript_file(folder, ".json") is not None) for folder in folders]

    def _cached_recording_duration(self, folder):
        signature = []
        for name in ("system.wav", "mic.wav", "mixed.wav", "mixed.m4a"):
            path = folder / name
            try:
                stat = path.stat()
                signature.append((name, stat.st_size, stat.st_mtime_ns))
            except OSError:
                pass
        signature = tuple(signature)
        cached = self._history_cache.get(str(folder))
        if cached and cached[0] == signature:
            return cached[1]
        duration = self._recording_folder_duration(folder)
        if duration > 0:
            self._history_cache[str(folder)] = (signature, duration)
        return duration

    def _display_recording_history(self, items):
        self._history_busy = False
        selection = self.recording_history_listbox.curselection()
        previous_dirs = getattr(self, "recording_history_dirs", [])
        selected = previous_dirs[selection[0]] if selection and selection[0] < len(previous_dirs) else None
        folders = [folder for folder, completed in items]
        self.recording_history_dirs = folders
        self.recording_history_listbox.delete(0, "end")
        for folder, completed in items:
            label = f"✓ {folder.name}  （文字起こし済み）" if completed else f"○ {folder.name}"
            self.recording_history_listbox.insert("end", label)
            index = self.recording_history_listbox.size() - 1
            self.recording_history_listbox.itemconfig(
                index, fg="#34d399" if completed else self.text_color
            )
        if not folders:
            self.recording_history_listbox.insert("end", "保存済みの録音フォルダはありません")
        if selected in folders:
            self.recording_history_listbox.selection_set(folders.index(selected))
        if self._history_again:
            self._history_again = False
            self.refresh_recording_history()

    @staticmethod
    def _recording_folder_duration(folder):
        """録音フォルダ内で最も長い音声の秒数を返す（取得不能なら0）。"""
        folder = Path(folder)
        durations = []
        for filename in ("system.wav", "mic.wav", "mixed.wav", "mixed.m4a"):
            audio_path = folder / filename
            if not audio_path.exists():
                continue
            try:
                if audio_path.suffix.lower() == ".wav":
                    with wave.open(str(audio_path), "rb") as wav_file:
                        rate = wav_file.getframerate()
                        if rate:
                            durations.append(wav_file.getnframes() / rate)
                else:
                    result = run_hidden(
                        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                         "-of", "default=nk=1:nw=1", str(audio_path)],
                        check=True, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=10,
                    )
                    durations.append(float((result.stdout or "0").strip() or 0))
            except Exception:
                continue
        return max(durations, default=0.0)

    @staticmethod
    def _find_transcript_file(folder, suffix):
        """結果ファイル名の設定変更にも対応して、最新のTXT/JSONを見つける。"""
        folder = Path(folder)
        candidates = [
            path for path in folder.glob(f"{folder.name}*{suffix}")
            if path.is_file() and ".saving." not in path.name and not path.with_suffix('.pending').exists()
        ]
        return max(candidates, key=lambda path: path.stat().st_mtime) if candidates else None

    def copy_selected_transcript(self, suffix):
        selection = self.recording_history_listbox.curselection()
        if not selection or not self.recording_history_dirs:
            safe_messagebox_error("コピーできません", "保存済み録音フォルダを選択してください。")
            return
        index = selection[0]
        if index >= len(self.recording_history_dirs):
            safe_messagebox_error("コピーできません", "選択したフォルダが見つかりません。")
            return
        folder = self.recording_history_dirs[index]
        transcript_path = self._find_transcript_file(folder, suffix)
        if transcript_path is None:
            kind = "TXT" if suffix == ".txt" else "JSON"
            safe_messagebox_error("コピーできません", f"{folder.name} に {kind} の文字起こし結果がありません。")
            return
        try:
            content = transcript_path.read_text(encoding="utf-8")
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            self.root.update_idletasks()
            kind = "TXT" if suffix == ".txt" else "JSON"
            self.copy_status_var.set(f"{folder.name} の {kind} をコピーしました")
            self._show_copy_feedback(kind)
            self.add_log(f"文字起こし{kind}をクリップボードへコピー: {transcript_path}")
        except Exception as e:
            write_error_log("App.copy_selected_transcript error", e)
            safe_messagebox_error("コピーできません", f"ファイルのコピーに失敗しました。\n\n{e}")

    def _show_copy_feedback(self, kind):
        button = self.txt_copy_btn if kind == "TXT" else self.json_copy_btn
        previous = self._copy_feedback_jobs.pop(kind, None)
        if previous:
            self.root.after_cancel(previous)
        button.configure(text="コピーしました")
        def restore():
            self._copy_feedback_jobs.pop(kind, None)
            if not self.is_closing:
                button.configure(text=f"{kind}をコピー")
        self._copy_feedback_jobs[kind] = self.root.after(1800, restore)

    def _queue_changes_allowed(self):
        if self.transcription_running:
            self.add_log("文字起こし中はキューを変更できません。")
            safe_messagebox_info("文字起こし中", "文字起こし中です。キューへの追加・解除は処理が終わってから行ってください。")
            return False
        return True

    @staticmethod
    def _select_clicked_listbox_row(listbox, event):
        if not listbox.size():
            return None
        index = listbox.nearest(event.y)
        bounds = listbox.bbox(index)
        # nearest() selects the last item even when the user clicks blank space.
        if not bounds or not bounds[1] <= event.y < bounds[1] + bounds[3]:
            return None
        listbox.selection_clear(0, "end")
        listbox.selection_set(index)
        return index

    def remove_queue_on_double_click(self, event):
        index = self._select_clicked_listbox_row(self.queue_listbox, event)
        if index is not None:
            self.remove_selected_queue()
        return "break"

    def add_history_on_double_click(self, event):
        index = self._select_clicked_listbox_row(self.recording_history_listbox, event)
        if index is not None:
            self.add_selected_history_to_queue()
        return "break"

    def add_selected_history_to_queue(self):
        """下の保存済みフォルダ一覧で選んだ録音を、上のキューへ追加する。"""
        if not self._queue_changes_allowed():
            return False
        selection = self.recording_history_listbox.curselection()
        if not selection or not self.recording_history_dirs:
            safe_messagebox_error("キューへ追加できません", "保存済み録音フォルダを選択してください。")
            return False
        index = selection[0]
        if index >= len(self.recording_history_dirs):
            safe_messagebox_error("キューへ追加できません", "選択したフォルダが見つかりません。")
            return False
        return self._enqueue_recording_folder(self.recording_history_dirs[index])

    def _enqueue_recording_folder(self, folder):
        if not self._queue_changes_allowed():
            return False
        folder = Path(folder)
        try:
            folder_key = str(folder.resolve()).lower()
        except Exception:
            folder_key = str(folder).lower()
        for item in self.transcription_queue:
            output_dir = item.get("output_dir")
            if not output_dir:
                continue
            try:
                queued_key = str(Path(output_dir).resolve()).lower()
            except Exception:
                queued_key = str(output_dir).lower()
            if queued_key == folder_key:
                self.copy_status_var.set(f"{folder.name} はすでに上のキューに追加されています")
                return True

        mixed_m4a = folder / "mixed.m4a"
        mixed_wav = folder / "mixed.wav"
        job = {
            "output_dir": folder,
            "system_wav": folder / "system.wav",
            "mic_wav": folder / "mic.wav",
            "mixed_wav": mixed_m4a if mixed_m4a.exists() else mixed_wav,
            "txt_out": self.transcript_txt_path(folder),
            "memo_path": folder / "memo.txt",
        }
        has_mixed = job["mixed_wav"].exists()
        has_system_audio = job["system_wav"].exists()
        has_mic_audio = job["mic_wav"].exists()
        has_split_audio = has_system_audio or has_mic_audio
        if not has_mixed and not has_split_audio:
            safe_messagebox_error("キューへ追加できません", "mixed.m4a、system.wav、mic.wav のいずれも見つかりません。")
            return False
        if has_mixed and not has_split_audio:
            # 文字起こし後は分離音声を削除する仕様のため、保存済みフォルダは
            # MIXのみで安全に再実行する。自分/相手の再分離はできない。
            job["transcription_pattern"] = "manual"
            job["force_mixed"] = True
            self.add_log(f"{folder.name}: 分離音声がないためMIX音声で再文字起こしします。")
        elif has_split_audio and not (has_system_audio and has_mic_audio):
            job["transcription_pattern"] = "manual"
            self.add_log(f"{folder.name}: 残っている分離音声を文字起こしします。")
        queued = self.enqueue_transcription_job(job)
        if queued:
            self.copy_status_var.set(f"{folder.name} を上のキューへ追加しました")
        return queued

    def refresh_queue_listbox(self):
        self.queue_listbox.delete(0, "end")
        for idx, item in enumerate(self.transcription_queue, start=1):
            label = item.get("video_path") or item.get("output_dir")
            pattern_label = self.transcription_pattern_label(item.get("transcription_pattern"))
            suffix = f" / {pattern_label}" if pattern_label else ""
            name = Path(label).name if label else "録音"
            self.queue_listbox.insert("end", f"{idx}. {name}{suffix}")
        if hasattr(self, "queue_count_label"):
            self.queue_count_label.configure(text=f"追加済みファイル（{len(self.transcription_queue)} 件）")
        if hasattr(self, "queue_placeholder"):
            if self.transcription_queue:
                self.queue_placeholder.pack_forget()
                self.queue_listbox.pack(fill="both", expand=True, padx=12, pady=12)
            else:
                self.queue_listbox.pack_forget()
                self.queue_placeholder.pack(fill="both", expand=True, padx=12, pady=12)
        self.refresh_recording_history()

    def set_transcription_status(self, job_name):
        self.current_transcription_var.set(f"文字起こし: {job_name}")
        self.analysis_status_var.set(f"実行中 ({self._queue_position}/{self._queue_total}): {job_name}")
        self._transcription_phase = "音声を準備しています"
        self._update_analysis_elapsed()
        self.status_var.set(f"文字起こし中: {job_name}")
        self.refresh_status_banner()

    def add_queue_from_dialog(self):
        folder = filedialog.askdirectory(title="文字起こし対象フォルダを選択")
        if not folder:
            return
        self._enqueue_recording_folder(folder)

    def transcription_pattern_label(self, pattern):
        return TRANSCRIPTION_PATTERNS.get(pattern, "")

    def ask_transcription_pattern(self):
        selected_pattern = {"value": None}
        dialog = ctk.CTkToplevel(self.root)
        dialog.withdraw()
        dialog.title("文字起こしパターン")
        dialog.transient(self.root)
        dialog.geometry("500x350")
        dialog.minsize(500, 350)
        dialog.resizable(True, True)
        dialog.configure(fg_color=self.bg_color)

        frame = ctk.CTkFrame(dialog, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=16, pady=16)
        ctk.CTkLabel(frame, text="この録音の文字起こしパターンを選択してください。",
                     font=self.font_body, text_color=self.text_color,
                     wraplength=460, justify="left").pack(anchor="w", pady=(0, 10))

        label_to_pattern = {label: pattern for pattern, label in TRANSCRIPTION_PATTERNS.items()}
        pattern_var = tk.StringVar(value=TRANSCRIPTION_PATTERNS[DEFAULT_TRANSCRIPTION_PATTERN])
        # 全パターンを常時表示し、DPI変更や自動サイズ調整で選択欄が隠れないようにする。
        for label in label_to_pattern:
            ctk.CTkRadioButton(frame, text=label, variable=pattern_var, value=label,
                               font=self.font_body, text_color=self.text_color,
                               fg_color=self.accent_color, hover_color=self.accent_hover,
                               height=30).pack(anchor="w", fill="x", pady=4)
        model_label = MODEL_CHOICES.get(self.selected_model_size(), self.selected_model_size())
        ctk.CTkLabel(frame, text=f"マニュアルで使うモデル: {model_label}",
                     font=self.font_small, text_color=self.text_color,
                     wraplength=460, justify="left").pack(anchor="w", pady=(4, 12))

        button_frame = ctk.CTkFrame(frame, fg_color="transparent")
        button_frame.pack(fill="x")

        def accept():
            selected_pattern["value"] = label_to_pattern.get(pattern_var.get())
            dialog.destroy()

        def cancel():
            dialog.destroy()

        self._gradient_button(button_frame, "追加", accept, height=36, width=92,
                              font=self.font_small, radius=10).pack(side="left")
        self._ghost_button(button_frame, "キャンセル", cancel, border=self.border_color,
                          font=self.font_small).pack(side="left", padx=(8, 0))
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        dialog.bind("<Return>", lambda _event: accept())
        dialog.bind("<Escape>", lambda _event: cancel())
        def show_dialog():
            if not dialog.winfo_exists():
                return
            dialog.update_idletasks()
            # 内容の実測値をウィンドウ倍率へ戻す。文字倍率が大きい場合も全て収める。
            scale = dialog._get_window_scaling()
            margin = 32 * frame._get_widget_scaling()
            width = max(500, math.ceil((frame.winfo_reqwidth() + margin) / scale))
            height = max(350, math.ceil((frame.winfo_reqheight() + margin) / scale))
            dialog.minsize(width, height)
            dialog.geometry(f"{width}x{height}")
            screen_width, screen_height = dialog.winfo_screenwidth(), dialog.winfo_screenheight()
            if 0 <= self.root.winfo_rootx() < screen_width and 0 <= self.root.winfo_rooty() < screen_height:
                x = max(0, min(screen_width - int(width * scale),
                               self.root.winfo_rootx() + (self.root.winfo_width() - int(width * scale)) // 2))
                y = max(0, min(screen_height - int(height * scale) - 60,
                               self.root.winfo_rooty() + (self.root.winfo_height() - int(height * scale)) // 2))
                dialog.geometry(f"{width}x{height}+{x}+{y}")
            dialog.deiconify()
            dialog.lift()
            dialog.focus_set()
            dialog.grab_set()
        # Windowsのタイトルバー色変更による一時withdrawが終わってから表示する。
        dialog.after(200, show_dialog)
        self.root.wait_window(dialog)
        return selected_pattern["value"]

    def add_video_queue_from_dialog(self):
        if not self._queue_changes_allowed():
            return
        video_path = filedialog.askopenfilename(
            title="文字起こし対象動画を選択",
            filetypes=[
                ("動画ファイル", "*.mp4 *.mov *.mkv *.avi *.m4v *.wmv *.flv *.webm"),
                ("すべてのファイル", "*.*"),
            ],
        )
        if not video_path:
            return
        video_path = Path(video_path)
        job = {
            "output_dir": video_path.parent,
            "video_path": video_path,
            "txt_out": video_path.with_suffix('.txt'),
            "memo_path": None,
        }
        self.enqueue_transcription_job(job)

    def remove_selected_queue(self):
        if not self._queue_changes_allowed():
            return
        selected = self.queue_listbox.curselection()
        if not selected:
            return
        for i in reversed(selected):
            del self.transcription_queue[i]
        self._save_transcription_queue()
        self.refresh_queue_listbox()

    def start_transcription_queue(self):
        if self.transcription_running:
            self.add_log("文字起こしキューは既に実行中です。")
            safe_messagebox_info("文字起こし中", "文字起こしは既に実行中です。")
            return
        if not self.transcription_queue:
            # 下の保存済みフォルダを選択していれば、開始操作だけでキューへ追加する。
            if not self.add_selected_history_to_queue():
                self.add_log("文字起こしキューが空です。")
                self.current_transcription_var.set("文字起こし: キューが空です")
                self.analysis_status_var.set("未開始: 対象を選択してください")
                return
        if self._backup_cleanup_busy:
            safe_messagebox_info("バックアップ整理中", "バックアップ整理が終わってから開始してください。")
            return
        self.transcription_running = True
        self._queue_total = len(self.transcription_queue)
        self._queue_position = self._queue_succeeded = self._queue_failed = 0
        self._transcription_started_at = time.monotonic()
        self._transcription_phase = "処理を開始しています"
        self.analysis_status_var.set(f"準備中: {self._queue_total} 件")
        self.start_transcribe_btn.configure(state="disabled", text="文字起こし中…")
        self.backup_cleanup_btn.configure(state="disabled")
        self.analysis_progress.configure(mode="indeterminate")
        self.analysis_progress.start()
        self._update_analysis_elapsed()
        self.status_var.set("文字起こしキュー実行中")
        threading.Thread(target=self._run_transcription_queue_worker, daemon=True).start()

    def _update_analysis_elapsed(self):
        if self._analysis_timer_job:
            self.root.after_cancel(self._analysis_timer_job)
            self._analysis_timer_job = None
        if not self.transcription_running or self.is_closing:
            return
        elapsed = int(time.monotonic() - self._transcription_started_at)
        self.analysis_detail_var.set(f"{self._transcription_phase}  ｜ 経過 {elapsed // 60:02d}:{elapsed % 60:02d}")
        self._analysis_timer_job = self.root.after(1000, self._update_analysis_elapsed)

    def _queue_job_started(self, position, job_name):
        self._queue_position = position
        self.set_transcription_status(job_name)

    def _backup_cleanup_exclusions(self):
        return [j.get("output_dir") for j in self.transcription_queue] + [self.recorder.output_dir]

    def cleanup_old_backups_from_ui(self):
        if (self._backup_cleanup_busy or self._maintenance_busy or self.transcription_running
                or self.recorder.is_recording or self._starting_recording or self._saving_recording):
            safe_messagebox_info("今は削除できません", "録音・文字起こし・点検が終わってから実行してください。")
            return
        self._backup_cleanup_busy = True
        self.backup_cleanup_btn.configure(state="disabled")
        self.backup_cleanup_var.set("1か月より古いバックアップを確認中…")
        excluded = self._backup_cleanup_exclusions()
        def scan():
            try:
                candidates = find_month_old_backups(BASE_DIR, excluded=excluded)
                self.run_on_ui_thread(self._confirm_backup_cleanup, candidates)
            except Exception as exc:
                self.run_on_ui_thread(self._finish_backup_cleanup, f"確認失敗: {exc}")
        threading.Thread(target=scan, daemon=True).start()

    def _confirm_backup_cleanup(self, candidates):
        if not candidates:
            self._finish_backup_cleanup("削除対象はありません（処理中・保護指定・1か月以内は除外）")
            return
        folders = len({str(Path(item["path"]).parent) for item in candidates})
        size_mb = sum(item["size"] for item in candidates) / 1024**2
        confirmed = messagebox.askyesno(
            "古い5分バックアップを削除",
            f"1か月より古い5分区切り音声を削除します。\n"
            f"{folders} フォルダ / {len(candidates)} ファイル / {size_mb:.1f} MB\n\n"
            "失敗した文字起こしのバックアップも対象です。\n"
            "MIX音声・文字起こし・録音フォルダは削除しません。\n"
            "この操作は元に戻せません。削除しますか？", parent=self.root)
        if not confirmed:
            self._finish_backup_cleanup("削除をキャンセルしました")
            return
        # Modal confirmation allows other UI callbacks to run; check again.
        if self.transcription_running or self.recorder.is_recording or self._starting_recording or self._saving_recording:
            self._finish_backup_cleanup("録音・処理が始まったため削除を中止しました")
            return
        self.backup_cleanup_var.set("古い5分バックアップを削除中…")
        excluded = self._backup_cleanup_exclusions()
        def work():
            try:
                removed, skipped = delete_month_old_backups(BASE_DIR, candidates, excluded=excluded, log=self.add_log)
                self.run_on_ui_thread(self._finish_backup_cleanup, f"{removed} ファイル削除 / {skipped} ファイル保留")
            except Exception as exc:
                self.run_on_ui_thread(self._finish_backup_cleanup, f"削除失敗: {exc}")
        threading.Thread(target=work, daemon=True).start()

    def _finish_backup_cleanup(self, message):
        self._backup_cleanup_busy = False
        self.backup_cleanup_btn.configure(state="normal")
        self.backup_cleanup_var.set(message)
        self.add_log(message)

    def open_selected_history_folder(self):
        """下の保存済み録音フォルダ一覧で選択しているフォルダをエクスプローラーで開く。"""
        selection = self.recording_history_listbox.curselection()
        if not selection or not self.recording_history_dirs:
            safe_messagebox_error("フォルダを開けません", "保存済み録音フォルダを選択してください。")
            return
        index = selection[0]
        if index >= len(self.recording_history_dirs):
            safe_messagebox_error("フォルダを開けません", "選択したフォルダが見つかりません。")
            return
        folder = Path(self.recording_history_dirs[index])
        try:
            os.startfile(str(folder.resolve()))
            self.copy_status_var.set(f"{folder.name} を開きました")
            self.add_log(f"録音フォルダを開く: {folder}")
        except Exception as e:
            write_error_log("App.open_selected_history_folder error", e)
            safe_messagebox_error("フォルダを開けません", f"フォルダを開けませんでした。\n\n{e}")

    def _run_transcription_queue_worker(self):
        done, total = 0, len(self.transcription_queue)
        try:
            jobs = list(self.transcription_queue)
            total = len(jobs)
            done = 0
            for position, job in enumerate(jobs, 1):
                self.run_on_ui_thread(self._queue_job_started, position, Path(job["output_dir"]).name)
                self.add_log(f"キュー処理開始: {job['output_dir']}")
                ok = self.run_transcription(job, notify=False)
                if ok:
                    done += 1
                    self.transcription_queue.remove(job)
                self._save_transcription_queue()
                self.run_on_ui_thread(self.refresh_queue_listbox)
                self.run_on_ui_thread(self.status_var.set, f"文字起こしキュー実行中 ({done}/{total})")
            self._queue_succeeded, self._queue_failed = done, total - done
            self.run_on_ui_thread(safe_messagebox_info, "完了", f"{done}/{total} 件成功。失敗した項目はキューに残しています。")
        except Exception as exc:
            self._queue_succeeded = done
            self._queue_failed = total - done
            self.add_log(f"キュー処理エラー: {exc}")
        finally:
            self.run_on_ui_thread(self._finish_transcription_queue)

    def _finish_transcription_queue(self):
        self.transcription_running = False
        if self._analysis_timer_job:
            self.root.after_cancel(self._analysis_timer_job)
            self._analysis_timer_job = None
        self.analysis_progress.stop()
        self.analysis_progress.configure(mode="determinate")
        self.analysis_progress.set(0)
        self.start_transcribe_btn.configure(state="normal", text="✐  文字起こし開始")
        self.backup_cleanup_btn.configure(state="normal")
        result = f"完了: {self._queue_succeeded}/{self._queue_total} 件成功 / {self._queue_failed} 件失敗"
        self.analysis_status_var.set(result)
        elapsed = int(time.monotonic() - self._transcription_started_at)
        self.analysis_detail_var.set(f"所要 {elapsed // 60:02d}:{elapsed % 60:02d}。" +
                                     ("失敗した項目はキューに残しています。" if self._queue_failed else "文字起こしを保存しました。"))
        self.status_var.set("録音中" if self.recorder.is_recording else "待機中")
        self.current_transcription_var.set(f"文字起こし: {result}")

    def open_output_folder(self):
        folder = self.last_output_dir or BASE_DIR

        try:
            folder = Path(folder).resolve()

            if not folder.exists():
                folder = BASE_DIR.resolve()

            os.startfile(str(folder))

        except Exception as e:
            write_error_log("App.open_output_folder error", e)
            self.add_log(f"フォルダを開けませんでした: {e}")
            safe_messagebox_error(
                "エラー",
                f"フォルダを開けませんでした。\n\n{e}"
            )

    def open_error_log(self):
        try:
            ensure_error_log()
            os.startfile(str(ERROR_LOG.resolve()))

        except Exception as e:
            self.add_log(f"エラーログを開けませんでした: {e}")
            safe_messagebox_error(
                "エラー",
                f"エラーログを開けませんでした。\n\n{e}"
            )

    def enable_controls(self):
        ready = not self.recorder._device_cleanup_running and self.recorder.system_writer is None and self.recorder.mic_writer is None
        self.start_btn.configure(state="normal" if ready else "disabled")
        self.recording_stop_btn.configure(state="normal")
        self.reload_btn.configure(state="normal" if ready else "disabled")
        self.system_combo.configure(state="normal")
        self.mic_combo.configure(state="normal")

    def schedule_preview_level_meter(self):
        """待機中に音声デバイスを開かない。

        Bluetoothイヤホン等は入力ストリームを開くだけで通話プロファイルへ切り替わり、
        Teamsや他アプリの再生を妨げる。感度表示は録音中の実ストリームだけで更新する。
        """
        self.stop_preview_level_meter()
        if not self.recorder.is_recording:
            self.reset_level_meter()

    def _open_preview_stream(self, device):
        last_error = None
        tried = set()
        dev_info = self.preview_audio.get_device_info_by_index(device["index"])
        max_input_channels = int(dev_info.get("maxInputChannels", 0))
        candidate_channels = [device.get("channels", 1), max_input_channels, 1]

        for channels in candidate_channels:
            channels = int(channels) if channels else 0
            if channels <= 0 or channels in tried:
                continue
            tried.add(channels)
            if max_input_channels > 0 and channels > max_input_channels:
                continue
            try:
                return self.preview_audio.open(
                    format=FORMAT,
                    channels=channels,
                    rate=device["rate"],
                    input=True,
                    input_device_index=device["index"],
                    frames_per_buffer=CHUNK,
                )
            except Exception as e:
                last_error = e
        self.add_log(
            f"事前感度表示をスキップ: {device.get('name', 'unknown')} ({last_error})"
        )
        return None

    def start_preview_level_meter(self):
        self.preview_start_job = None
        self.stop_preview_level_meter()
        if self.recorder.is_recording:
            return

        system_pos = self._option_index(self.system_device_var.get(), self._system_values)
        mic_pos = self._option_index(self.mic_device_var.get(), self._mic_values)
        if system_pos < 0 or mic_pos < 0:
            self.reset_level_meter()
            return

        try:
            self.preview_audio = pyaudio.PyAudio()
            system_device = self.system_devices[system_pos]
            mic_device = self.mic_devices[mic_pos]
            self.preview_streams = []

            # Bluetooth/ハンズフリー機器は profile 切替時にデバイスが再初期化され、
            # system + mic を同時に preview open すると不安定になることがあるため
            # preview はマイク側優先にする。
            system_name = system_device.get("name", "")
            mic_name = mic_device.get("name", "")
            unstable_pair = (
                AudioRecorder._is_headset_device({"name": system_name})
                or AudioRecorder._is_headphone_device({"name": system_name})
                or AudioRecorder._is_headset_device({"name": mic_name})
                or AudioRecorder._is_headphone_device({"name": mic_name})
            )

            if unstable_pair:
                self.add_log("Bluetooth/ハンズフリー機器を検出。事前感度表示はマイクのみ有効化します。")
                mic_stream = self._open_preview_stream(mic_device)
                if mic_stream:
                    self.preview_streams.append(("mic_level", mic_stream))
                self.recorder.system_level = 0
            else:
                system_stream = self._open_preview_stream(system_device)
                mic_stream = self._open_preview_stream(mic_device)
                if system_stream:
                    self.preview_streams.append(("system_level", system_stream))
                if mic_stream:
                    self.preview_streams.append(("mic_level", mic_stream))

            if not self.preview_streams:
                self.add_log("選択デバイスでは事前感度表示を開始できませんでした。録音は実行可能です。")
                self.recorder.system_level = 0
                self.recorder.mic_level = 0
                return

            self.preview_running = True
            self.preview_thread = threading.Thread(target=self._preview_loop, daemon=True)
            self.preview_thread.start()
            self.update_level_meter()
        except Exception as e:
            write_error_log("App.start_preview_level_meter fatal error", e)
            self.stop_preview_level_meter()
            self.add_log(f"入力レベルの事前表示に失敗: {e}")

    def _preview_loop(self):
        try:
            while self.preview_running and not self.recorder.is_recording:
                for attr, stream in self.preview_streams:
                    data = stream.read(CHUNK, exception_on_overflow=False)
                    setattr(self.recorder, attr, self.recorder._calc_level(data))
        except Exception as e:
            write_error_log("App._preview_loop error", e)
            self.add_log(f"入力レベル監視エラー: {e}")
        finally:
            self.preview_running = False
            if not self.is_closing:
                try:
                    self.root.after(0, self.stop_preview_level_meter)
                except Exception:
                    pass

    def stop_preview_level_meter(self):
        self.preview_running = False
        if self.preview_start_job:
            self.root.after_cancel(self.preview_start_job)
            self.preview_start_job = None
        if self.preview_thread and self.preview_thread is not threading.current_thread():
            self.preview_thread.join(timeout=1)
            self.preview_thread = None

        for _, stream in self.preview_streams:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        self.preview_streams = []

        if self.preview_audio:
            try:
                self.preview_audio.terminate()
            except Exception:
                pass
            self.preview_audio = None

    def update_timer(self):
        if self.recorder.capture_error and not self._saving_recording:
            self.add_log(f"録音を中断して保存します: {self.recorder.capture_error}")
            self.stop_recording()
            return
        self.elapsed_seconds = int(time.monotonic() - self._recording_started_at)
        minutes = self.elapsed_seconds // 60
        seconds = self.elapsed_seconds % 60

        self.timer_var.set(f"録音時間: {minutes:02d}:{seconds:02d}")
        self.refresh_status_banner()

        self.elapsed_seconds += 1
        self.timer_job = self.root.after(1000, self.update_timer)

    def update_level_meter(self):
        if not self.recorder.is_recording and not self.preview_running:
            self.reset_level_meter()
            return

        system_level = self.recorder.system_level
        mic_level = self.recorder.mic_level

        if self.recorder.is_recording:
            self.update_recording_level_values(system_level, mic_level)

        self.level_job = self.root.after(100, self.update_level_meter)

    def reset_level_meter(self):
        self.recording_system_device_var.set("相手音声")
        self.recording_mic_device_var.set("マイク")
        self.update_recording_level_values(0, 0)

    def update_recording_visual_state(self, is_recording):
        self.root.configure(fg_color=self.bg_color)
        self.root.title(APP_TITLE)
        self.refresh_status_banner()
        self._flash_taskbar_once()

    def refresh_status_banner(self):
        if not hasattr(self, "status_banner"):
            return

        status = self.status_var.get()
        if "録音中" in status:
            title_fg = self.accent_color
            detail_fg = self.text_color
            self.status_title_var.set("● 録音中")
            self.status_detail_var.set(self.timer_var.get())
        elif "文字起こし中" in status or self.transcription_running:
            title_fg = self.accent_color
            detail_fg = self.muted_color
            self.status_title_var.set("文字起こし中")
            self.status_detail_var.set("録音データを txt に変換しています")
        elif "エラー" in status:
            title_fg = "#fb7185"
            detail_fg = "#fb7185"
            self.status_title_var.set("エラー")
            self.status_detail_var.set("詳細はログを確認してください")
        elif "デバイス" in status:
            title_fg = self.text_color
            detail_fg = self.muted_color
            self.status_title_var.set(status)
            self.status_detail_var.set("録音デバイスの状態を確認しています")
        else:
            title_fg = self.text_color
            detail_fg = self.muted_color
            self.status_title_var.set("停止中")
            self.status_detail_var.set("録音は開始されていません")

        self.status_title_label.configure(text_color=title_fg)
        self.status_detail_label.configure(text_color=detail_fg)
        self.current_transcription_label.configure(
            text_color=(self.accent_color if "待機" not in self.current_transcription_var.get() else self.muted_color))

    def _flash_taskbar_once(self):
        if os.name != "nt":
            return
        try:
            hwnd = self.root.winfo_id()
            class FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_uint),
                    ("hwnd", ctypes.c_void_p),
                    ("dwFlags", ctypes.c_uint),
                    ("uCount", ctypes.c_uint),
                    ("dwTimeout", ctypes.c_uint),
                ]
            FLASHW_TRAY = 0x2
            info = FLASHWINFO(
                cbSize=ctypes.sizeof(FLASHWINFO),
                hwnd=ctypes.c_void_p(hwnd),
                dwFlags=FLASHW_TRAY,
                uCount=2,
                dwTimeout=0,
            )
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception as e:
            write_error_log("App._flash_taskbar_once error", e)

    def _set_lid_action(self, ac_value, dc_value):
        if os.name != "nt":
            self.add_log("この機能は Windows のみ対応です。")
            return
        commands = [
            ["powercfg", "/SETACVALUEINDEX", "SCHEME_CURRENT", "SUB_BUTTONS", LIDCLOSE_GUID, str(ac_value)],
            ["powercfg", "/SETDCVALUEINDEX", "SCHEME_CURRENT", "SUB_BUTTONS", LIDCLOSE_GUID, str(dc_value)],
            ["powercfg", "/SETACTIVE", "SCHEME_CURRENT"],
        ]
        for cmd in commands:
            run_hidden(
                cmd,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

    def _get_lid_action_value(self, power_mode):
        result = run_hidden(
            ["powercfg", f"/GET{power_mode}VALUEINDEX", "SCHEME_CURRENT", "SUB_BUTTONS", LIDCLOSE_GUID],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        matches = re.findall(r"0x[0-9a-fA-F]+|\b\d+\b", result.stdout)
        if not matches:
            raise RuntimeError(f"powercfg {power_mode} value not found: {result.stdout.strip()}")
        return int(matches[-1], 0)

    def _format_powercfg_error(self, error):
        if isinstance(error, subprocess.CalledProcessError):
            detail = (error.stderr or error.stdout or "").strip()
            if detail:
                return detail
            return f"powercfg exited with code {error.returncode}"
        return str(error)

    def load_lid_action_settings(self):
        if os.name != "nt":
            self.add_log("電源設定確認をスキップ: Windows 以外の環境です。")
            return

        try:
            self.original_lid_action = (
                self._get_lid_action_value("AC"),
                self._get_lid_action_value("DC"),
            )
            self.lid_action_available = True
            self.add_log(
                "電源設定取得: カバーを閉じたときの動作 "
                f"AC={self.original_lid_action[0]}, DC={self.original_lid_action[1]}"
            )
        except Exception as e:
            self.original_lid_action = None
            self.lid_action_available = False
            self.add_log(
                "カバー動作設定を取得できませんでした。デスクトップPCまたは非対応環境のため、"
                "録音中の電源設定変更をスキップします。"
            )
            self.add_log(f"powercfg取得結果: {self._format_powercfg_error(e)}")

    def set_lid_action_keep_running(self):
        try:
            if not self.lid_action_available or self.original_lid_action is None:
                self.add_log("電源設定変更をスキップ: カバー動作設定を起動時に取得できませんでした。")
                return
            self.lid_action_changed = True
            self._set_lid_action(ac_value=0, dc_value=0)
            self.add_log("電源設定変更: カバーを閉じたときの動作 = 何もしない")
        except Exception as e:
            write_error_log("App.set_lid_action_keep_running error", e)
            self.add_log(f"電源設定変更失敗（録音中）: {e}")

    def restore_lid_action(self):
        if os.name != "nt" or not self.lid_action_changed or self.original_lid_action is None:
            return
        try:
            ac_value, dc_value = self.original_lid_action
            self._set_lid_action(ac_value=ac_value, dc_value=dc_value)
            self.add_log(
                "電源設定復元: カバーを閉じたときの動作 "
                f"AC={ac_value}, DC={dc_value}"
            )
            self.lid_action_changed = False
        except Exception as e:
            write_error_log("App.restore_lid_action error", e)
            self.add_log(f"電源設定復元失敗（停止時）: {e}")

    def add_log(self, text):
        if self.is_closing:
            return
        if threading.get_ident() != self.main_thread_id:
            self._ui_events.put((self.add_log, (text,), {}))
            return

        now = datetime.now().strftime("%H:%M:%S")
        if self.transcription_running and text.startswith(("文字起こし開始:", "文字起こし完了:",
                "文字起こしモデル", "API", "前回中断", "動画から音声抽出:", "文字起こし用のノイズ除去:")):
            self._transcription_phase = text[:200]
            self._update_analysis_elapsed()
        self.log_text.insert("end", f"[{now}] {text}\n")
        self.log_text.see("end")
        if int(self.log_text.index("end-1c").split(".")[0]) > 2000:
            self.log_text.delete("1.0", "501.0")

    def on_close(self):
        if self._backup_cleanup_busy:
            safe_messagebox_info("バックアップ整理中", "整理が終わってから終了してください。")
            return
        if self._starting_recording:
            safe_messagebox_info("録音準備中", "録音デバイスへの接続完了後に停止して終了してください。")
            return
        if self._saving_recording:
            self._close_after_save = True
            return
        if self.recorder.is_recording:
            self._close_after_save = True
            self.stop_recording()
            return
        if self.transcription_running:
            safe_messagebox_info(
                "文字起こし中",
                "文字起こし中です。途中で終了すると、処理中のAPIリクエスト分が無駄になる場合があります。\n"
                "キュー完了後に終了してください。",
            )
            return
        self.is_closing = True
        try:
            if self.timer_job:
                self.root.after_cancel(self.timer_job)

            if self.level_job:
                self.root.after_cancel(self.level_job)

            self.stop_preview_level_meter()
            self.recorder.stop()
            self.restore_lid_action()
            self.update_recording_visual_state(is_recording=False)

        except Exception as e:
            write_error_log("App.on_close error", e)

        finally:
            self._prevent_idle_sleep(False)
            if self._power_proc and getattr(self, "_old_power_proc", None):
                self._power_user.SetWindowLongPtrW(self._power_hwnd, -4, self._old_power_proc)
            self.root.destroy()


def global_exception_handler(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        return

    try:
        ensure_error_log()

        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - GLOBAL ERROR\n")
            f.write("=" * 80 + "\n")
            traceback.print_exception(exc_type, exc_value, exc_traceback, file=f)
            f.write("\n")

    except Exception:
        pass


def main():
    if "--check-runtime" in sys.argv:
        # Offline package verification: no model download, API request, or device access.
        try:
            from faster_whisper import WhisperModel
            import onnxruntime
            from faster_whisper.utils import get_assets_path
            import openai
            model = Path(get_assets_path()) / "silero_encoder_v5.onnx"
            onnxruntime.InferenceSession(str(model), providers=["CPUExecutionProvider"])
            report = {"ok": True, "version": APP_VERSION}
        except Exception:
            report = {"ok": False, "error": traceback.format_exc()}
        (BASE_DIR / "runtime_check.json").write_text(json.dumps(report), encoding="utf-8")
        return
    # 同じユーザーの二重起動による録音ファイルの復旧・改名競合を防ぐ。
    mutex = None
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        mutex = kernel.CreateMutexW(None, False, "Local\\FrogRecordApp-v116")
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:
            ctypes.windll.user32.MessageBoxW(None, "レコードAppはすでに起動しています。", APP_TITLE, 0)
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(mutex)
            return
    ensure_error_log()
    sys.excepthook = global_exception_handler

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")

    root = ctk.CTk()

    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        try:
            app.on_close()
        except tk.TclError:
            pass


if __name__ == "__main__":
    main()
