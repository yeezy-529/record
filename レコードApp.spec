# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import os
import shutil
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

project = Path(SPECPATH)
datas = [(str(project / 'icon.ico'), '.'), (str(project / 'logo.png'), '.')]
ffmpeg_dir = os.environ.get('FFMPEG_DIR')
binaries = []
for tool in ('ffmpeg', 'ffprobe'):
    location = str(Path(ffmpeg_dir) / (tool + '.exe')) if ffmpeg_dir else shutil.which(tool)
    if not location or not Path(location).is_file():
        raise RuntimeError(f'{tool}.exe is missing. Set PATH or FFMPEG_DIR to its directory.')
    binaries.append((location, '.'))
hiddenimports = ['pyaudiowpatch', 'pycaw.pycaw', 'comtypes', 'openai']
for package in ('faster_whisper', 'ctranslate2', 'onnxruntime', 'customtkinter'):
    datas.extend(collect_data_files(package))
    binaries.extend(collect_dynamic_libs(package))
hiddenimports.extend(['faster_whisper', 'onnxruntime.capi.onnxruntime_pybind11_state'])

a = Analysis([str(project / '録音.py')], pathex=[str(project)],
             binaries=binaries, datas=datas, hiddenimports=hiddenimports,
             hookspath=[], hooksconfig={}, runtime_hooks=[],
             excludes=['torch', 'torchaudio', 'tensorflow', 'transformers', 'pandas',
                       'matplotlib', 'scipy', 'numba', 'sympy', 'onnx',
                       'onnxruntime.tools', 'onnxruntime.transformers'], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='レコードApp',
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
          console=False, icon=str(project / 'icon.ico'))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='レコードApp')
