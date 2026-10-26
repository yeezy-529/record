"""Defaults, persistent settings, asset paths and error logging."""
import time
_PROCESS_STARTED = time.monotonic()
import os
import sys
import json
import traceback
from pathlib import Path
from datetime import datetime



# PyInstaller の onedir/onefile 実行時は、同梱ファイルが _MEIPASS に展開される。
# 開発時はこのスクリプトと同じフォルダを使う。
ASSET_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

# =========================
# 設定
# =========================
APP_TITLE = "レコードApp"

# PRごとにこのバージョンを更新し、PRタイトルにも同じバージョンを含める。
APP_VERSION = "1.26"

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
