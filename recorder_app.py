"""Application screens, queue coordination and startup/shutdown lifecycle."""
import math
import queue
import os
import sys
import re
import json
import threading
import time
import subprocess
import traceback
import wave
import ctypes
from ctypes import wintypes
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
import tkinter as tk
from tkinter import messagebox, filedialog
import customtkinter as ctk
from PIL import Image
import pyaudiowpatch as pyaudio
from recording_safety import update_state, cleanup_expired_backups, find_month_old_backups, delete_month_old_backups
from recorder_settings import (
    API_KEY_MASK,
    API_TRANSCRIBE_MODELS,
    APP_TITLE,
    APP_VERSION,
    ASSET_DIR,
    BASE_DIR,
    CHUNK,
    COMPUTE_TYPE,
    DEFAULT_SETTINGS,
    DEFAULT_TRANSCRIPTION_PATTERN,
    ERROR_LOG,
    LIDCLOSE_GUID,
    MIN_HISTORY_RECORDING_SECONDS,
    MODEL_CHOICES,
    MODEL_FILENAME_CODES,
    MODEL_SIZE,
    MODE_CHOICES,
    PARALLEL_TRANSCRIPTION_PATTERNS,
    PATTERN_ROUTES,
    SETTINGS_FILE,
    TRANSCRIPTION_PATTERNS,
    VOCABULARY_FILE,
    _PROCESS_STARTED,
    ensure_error_log,
    load_user_settings,
    load_vocabulary_file,
    save_user_settings,
    save_vocabulary_file,
    write_error_log,
)
from recorder_utils import filename_component, run_hidden
from audio_recorder import AudioRecorder, FORMAT, PYCAW_AVAILABLE
from transcriber import Transcriber
from recording_library import RecordingLibrary
from recording_jobs import TranscriptionJob, validate_job
from transcript_store import find_transcript_file
from silent_recording import (RECORD_ONLY_LABEL, RECORD_ONLY_MISSING_LABEL, RECORD_ONLY_SETUP,
                              system_device_choices, validate_record_only_device)
from ui_widgets import GradientButton, safe_messagebox_error, safe_messagebox_info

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

        self.recording_library = RecordingLibrary(BASE_DIR, self.add_log)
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
        self.record_only_note_var = tk.StringVar(value="")
        self._record_only_confirmed = False
        self._record_only_warning_shown = False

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
        self.transcription_queue: list[TranscriptionJob] = []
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
        self.system_combo.pack(fill="x", padx=16, pady=(4, 2))
        self.record_only_note = ctk.CTkLabel(
            device_card, textvariable=self.record_only_note_var, font=self.font_small,
            text_color=self.accent_color, wraplength=350, justify="left", anchor="w", height=1)
        self.record_only_note.pack(fill="x", padx=16, pady=(0, 6))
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
                          "混入検出用の辞書として保存します。認識APIへは送信しません"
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
                     text="文字起こし時の送信用音声だけノイズを軽減します。小さい音も原音に保存します。"
                          "録音停止時には適用せず、原音は上書きしません。",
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
        return RecordingLibrary.title(rows)

    def rename_recording_from_transcript(self, result, rows):
        changed = self.recording_library.rename_from_transcript(result, rows)
        if changed:
            self.last_output_dir = Path(result['output_dir'])
        return changed

    def cleanup_non_mixed_audio(self, result):
        """文字起こし済みの分離音声を削除し、MIX音声と結果だけを残す。"""
        if result.get("video_path"):
            return
        output_dir = Path(result.get("output_dir", ""))
        # 原音削除は両トラックの処理と、検証済みMIX・出力確定が揃った場合のみ。
        if not result.get("safe_to_cleanup"):
            self.add_log("原音を保持しました（MIXまたは文字起こし結果の安全確認が未完了）。")
            return
        signature = result.get('validated_sources', {})
        if not signature:
            return
        for kind, expected in signature.items():
            path = output_dir / (kind + '.wav')
            try:
                stat = path.stat()
                if (stat.st_size, stat.st_mtime_ns) != tuple(expected):
                    self.add_log('検証後に原音が変更されたため削除を中止しました。')
                    return
            except OSError:
                return
        try:
            mixed = Path(result['mixed_wav'])
            stat = mixed.stat()
            if (stat.st_size, stat.st_mtime_ns) != tuple(result.get('validated_mix', ())):
                self.add_log('検証後にMIXが変更されたため原音を保持します。')
                return
        except (OSError, TypeError, KeyError):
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
            "録音は取得用と保存用のスレッドを分け、5分バックアップも並行して保存します。\n"
            "録音専用モードはTeamsのスピーカーをCABLE Inputへ変更して使用します。\n\n"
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
            "通常APIの本文はローカルtinyモデルで音声と時刻を対応付けます（初回のみモデルを取得）。\n"
            "補正できない場合は推定時刻と明示し、原音を保持します。\n\n"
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

            choices = system_device_choices(self.system_devices)
            system_names = [label or AudioRecorder.device_label(self.system_devices[i], fallback_kind="スピーカー")
                            for i, label in enumerate(choices)]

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
            self._record_only_confirmed = False
            self._update_record_only_note()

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
        self._record_only_confirmed = False
        self._update_record_only_note()
        if self.system_device_var.get() == RECORD_ONLY_MISSING_LABEL:
            self.stop_preview_level_meter()
            safe_messagebox_info("録音専用モードの準備", RECORD_ONLY_SETUP)
            return
        self.schedule_preview_level_meter()

    def _update_record_only_note(self):
        choice = self.system_device_var.get()
        if choice == RECORD_ONLY_MISSING_LABEL:
            self.record_only_note_var.set("VB-CABLE未導入。録音専用モードはまだ開始できません。")
        elif choice == RECORD_ONLY_LABEL:
            self.record_only_note_var.set("TeamsのスピーカーをCABLE Inputへ。普段のマイクはそのまま選択。")
        else:
            self.record_only_note_var.set("")

    def _confirm_record_only_setup(self, device):
        if not device.get("record_only"):
            return True
        validate_record_only_device(device)
        if self._record_only_confirmed:
            return True
        confirmed = messagebox.askyesno(
            "録音専用モード", RECORD_ONLY_SETUP + "\n\nTeams等の出力先をCABLE Inputへ変更しましたか？",
            parent=self.root)
        self._record_only_confirmed = bool(confirmed)
        return bool(confirmed)

    def start_recording(self):
        if self._starting_recording or self._saving_recording or self.recorder.is_recording:
            return
        try:
            self.stop_preview_level_meter()
            system_pos = self._option_index(self.system_device_var.get(), self._system_values)
            mic_pos = self._option_index(self.mic_device_var.get(), self._mic_values)

            if self.system_device_var.get() == RECORD_ONLY_MISSING_LABEL:
                safe_messagebox_info("録音専用モードの準備", RECORD_ONLY_SETUP)
                return
            if system_pos < 0 or system_pos >= len(self.system_devices):
                raise RuntimeError("相手音声デバイスが選択されていません。")

            if mic_pos < 0 or mic_pos >= len(self.mic_devices):
                raise RuntimeError("マイクデバイスが選択されていません。")

            system_device = self.system_devices[system_pos]
            if not self._confirm_record_only_setup(system_device):
                return
            record_only = bool(system_device.get("record_only"))
            self._record_only_warning_shown = False
            if record_only and self.system_muted_var.get():
                self.toggle_system_mute()
            system_device_index = system_device["index"]
            mic_device_index = self.mic_devices[mic_pos]["index"]
            self.recorder.expected_devices = dict(system=system_device.get('name'),
                                                 mic=self.mic_devices[mic_pos].get('name'))

            self.memo_text.delete("1.0", "end")
            self._starting_recording = True
            self.status_var.set("録音デバイス接続中")
            self.start_btn.configure(state="disabled")
            self.reload_btn.configure(state="disabled")
            self.system_combo.configure(state="disabled")
            self.mic_combo.configure(state="disabled")
            def work():
                try:
                    self.recorder.start(system_device_index, mic_device_index, record_only=record_only)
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

            self.status_var.set("録音中（録音専用）" if self.recorder.record_only else "録音中")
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
                    all_rows = self.transcriber.transcribe_file(
                        temp_audio_path, "動画", checkpoint_source=result["video_path"])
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
                try:
                    Path(memo_path).unlink()
                    self.add_log(f"メモ一時ファイル削除: {memo_path}")
                except OSError as exc:
                    self.add_log(f'出力は保存済みです。メモの整理だけを保留します: {exc}')

            try:
                self.rename_recording_from_transcript(result, all_rows)
            except OSError as exc:
                result['safe_to_cleanup'] = False
                self.add_log(f'文字起こしは保存済みです。名前変更に失敗したため現在の名前と原音を保持します: {exc}')
            update_state(result["output_dir"], status="succeeded" if result.get("safe_to_cleanup") else "needs_review",
                         outputs=[Path(result["txt_out"]).name, Path(result["txt_out"]).with_suffix(".json").name])
            self.cleanup_non_mixed_audio(result)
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
        self.recording_library.prepare_safe_mix(result, rows, AudioRecorder,
                                               Transcriber._probe_duration_seconds)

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
        validate_job(result)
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
        return self.recording_library.scan(extras, minimum=MIN_HISTORY_RECORDING_SECONDS)

    def _cached_recording_duration(self, folder):
        return self.recording_library.cached_duration(folder)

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
        return RecordingLibrary.duration(folder)

    @staticmethod
    def _find_transcript_file(folder, suffix):
        return find_transcript_file(folder, suffix)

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




    def stop_preview_level_meter(self):
        # No idle streams: keep this hook without the obsolete preview implementation.
        self.preview_running = False
        if self.preview_start_job:
            self.root.after_cancel(self.preview_start_job)
            self.preview_start_job = None

    def update_timer(self):
        if self.recorder.capture_error and not self._saving_recording:
            self.add_log(f"録音を中断して保存します: {self.recorder.capture_error}")
            self.stop_recording()
            return

        self.elapsed_seconds = int(time.monotonic() - self._recording_started_at)
        self._warn_record_only_silence()
        minutes = self.elapsed_seconds // 60
        seconds = self.elapsed_seconds % 60

        self.timer_var.set(f"録音時間: {minutes:02d}:{seconds:02d}")
        self.refresh_status_banner()

        self.elapsed_seconds += 1
        self.timer_job = self.root.after(1000, self.update_timer)

    def _warn_record_only_silence(self):
        if (not self.recorder.is_recording or not self.recorder.record_only
                or self._record_only_warning_shown or self.recorder.system_muted_by_user):
            return
        if self.recorder.system_audio_seen:
            self._record_only_warning_shown = True
            return
        if self.elapsed_seconds >= 15:
            self._record_only_warning_shown = True
            self.add_log("録音専用: 相手音声が無音です。Teams等のスピーカーがCABLE Inputになっているか確認してください。")
            safe_messagebox_info("録音専用: 音声を確認してください",
                                 "相手音声が15秒間検出されませんでした。\nTeams等のスピーカーをCABLE Inputへ設定してください。\n会話がない場合はそのままで問題ありません。録音は継続します。")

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
            self.status_title_var.set("● 録音中（録音専用）" if self.recorder.record_only else "● 録音中")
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
        if self.recorder.system_writer is not None or self.recorder.mic_writer is not None:
            safe_messagebox_info('音声を保存中', '保存先の応答を待っています。未保存のバッファを保護するため、保存完了後に終了してください。')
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
            from speech_timing import detect_activity_windows, align_api_text
            with tempfile.TemporaryDirectory(prefix='record-runtime-') as scratch:
                silent = Path(scratch) / 'silent.wav'
                with wave.open(str(silent), 'wb') as stream:
                    stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    stream.writeframes(bytes(32000))
                assert detect_activity_windows(silent, 1) == ([], [])
                report['vad_ok'] = True
            alignment_audio = os.getenv('RECORD_APP_ALIGNMENT_CHECK_AUDIO')
            if alignment_audio:
                text = 'これは録音アプリのテストです。時刻の補正を確認します。'
                duration = Transcriber._probe_duration_seconds(alignment_audio)
                rows = align_api_text(alignment_audio, text, '検証', 0, duration)
                assert ''.join(r['text'] for r in rows) == text
                assert len(rows) >= 2 and rows[1]['start'] > rows[0]['end'] + .5
                report['alignment_ok'] = True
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
