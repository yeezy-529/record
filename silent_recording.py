"""Record-only virtual audio routing; never change Windows volume or defaults."""
import re

RECORD_ONLY_LABEL = "録音のみ（音を出さない）"
RECORD_ONLY_MISSING_LABEL = "録音のみ（専用デバイス未導入）"
RECORD_ONLY_SETUP = (
    "1. VB-CABLEをインストールします（管理者権限・再起動が必要な場合があります）。\n"
    "2. Teamsの設定 → デバイス → スピーカーを「CABLE Input」に変更します。\n"
    "   ブラウザ等の音も録る場合は、そのアプリのWindows出力先もCABLE Inputにします。\n"
    "3. Windowsの「CABLE Output」で「このデバイスを聴く」をオフにします。\n"
    "4. このアプリで「録音のみ（音を出さない）」と普段のマイクを選びます。\n\n"
    "Teamsの出力先を普通のスピーカーのままにすると、音は出て、相手の声も録れません。\n"
    "通常の通話に戻すときは、Teamsのスピーカーを普段のデバイスへ戻してください。\n"
    "このモードはWindows全体のミュート・出力設定を変更しません。"
)


def is_virtual_cable(name):
    return "vb-audio virtual cable" in str(name or "").casefold()


def is_record_only_device(device):
    name = str(device.get("name", ""))
    return is_virtual_cable(name) and re.search(r"\bcable input\b", name, re.I) is not None


def system_device_choices(devices):
    """Return aligned real-device labels plus a non-recordable setup placeholder."""
    labels = []
    for device in devices:
        if device.get("record_only"):
            labels.append(RECORD_ONLY_LABEL)
        else:
            labels.append(None)  # caller formats physical device names
    if not any(device.get("record_only") for device in devices):
        labels.append(RECORD_ONLY_MISSING_LABEL)
    return labels


def validate_record_only_device(device):
    if not device or not device.get("record_only") or not is_record_only_device(device):
        raise RuntimeError("録音専用デバイスが見つかりません。VB-CABLEを導入し、デバイスを再読み込みしてください。")
    if device.get("index") is None:
        raise RuntimeError("録音専用デバイスの番号が無効です。デバイスを再読み込みしてください。")
