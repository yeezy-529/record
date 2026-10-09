param(
    [string]$Python = 'python',
    [string]$FFmpegDir = ''
)
$ErrorActionPreference = 'Stop'
$oldFFmpegDir = $env:FFMPEG_DIR
try {
    if ($FFmpegDir) { $env:FFMPEG_DIR = [IO.Path]::GetFullPath($FFmpegDir) }
    & $Python -m PyInstaller --noconfirm --distpath (Join-Path $PSScriptRoot 'dist') --workpath (Join-Path $PSScriptRoot 'build') (Join-Path $PSScriptRoot 'レコードApp.spec')
    if ($LASTEXITCODE -ne 0) { throw 'Packaging failed.' }
    Write-Output ('Built: ' + (Join-Path $PSScriptRoot 'dist\レコードApp\レコードApp.exe'))
} finally {
    $env:FFMPEG_DIR = $oldFFmpegDir
}
