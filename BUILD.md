# Windows EXEのビルド

Python 3.11環境で、コンソールを表示しないフォルダ形式（onedir）のアプリを作成します。
アイコンは`icon.ico`です。起動時に大きな依存関係を展開する単一EXE形式は使用しません。

## 準備

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
```

`ffmpeg.exe`と`ffprobe.exe`をPATHに設定するか、ビルド時にフォルダを指定します。
個人のPC固有のパスはspecへ書き込みません。

## ビルド

```powershell
.\build.ps1 -Python .\.venv\Scripts\python.exe -FFmpegDir C:\ffmpeg\bin
```

PATHへ設定済みの場合は`-FFmpegDir`を省略できます。
生成物は`dist\レコードApp\レコードApp.exe`と隣接する`_internal`です。
**配布するときは`dist\レコードApp`フォルダ全体を使用してください。EXEだけでは動きません。**

このスクリプトはリポジトリ内の`dist`へビルドするだけで、
別の場所のインストール済みアプリや録音データには触れません。
普段使っているアプリを更新するときは、アプリを閉じたうえで、
同じ固定の配布先へEXEと`_internal`をセットで更新してください。

## オフライン環境チェック

`--check-runtime`は同梱ライブラリを検証します。実API通信やモデルのダウンロードはしません。
検証専用の保存先を指定すれば、実データに触れずに確認できます。

```powershell
$previous = $env:USERPROFILE
try {
    $env:USERPROFILE = Join-Path $env:TEMP ('record-runtime-' + [guid]::NewGuid().ToString('N'))
    $p = Start-Process -FilePath .\dist\レコードApp\レコードApp.exe -ArgumentList '--check-runtime' -WindowStyle Hidden -PassThru
    if (-not $p.WaitForExit(55000)) {
        Stop-Process -Id $p.Id -Force
        throw 'Runtime check timed out.'
    }
    Get-Content (Join-Path $env:USERPROFILE 'mtg_records\runtime_check.json')
} finally { $env:USERPROFILE = $previous }
```

EXEや`_internal`はGitへコミットしません。配布用ZIPはソースと分けて管理してください。
