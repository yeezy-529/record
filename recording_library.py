"""Recording files, persistent duration cache, safe MIX and transactional naming."""
import json
import re
import wave
from pathlib import Path
from datetime import datetime
from recorder_utils import run_hidden, filename_component
from transcript_store import atomic_json, find_transcript_file
from recording_safety import BACKUP_DIR, STATE_NAME


class RecordingLibrary:
    def __init__(self, base, log=lambda *args: None):
        self.base, self.log = Path(base), log
        self.cache_path = self.base / 'recording_index.json'
        try:
            self.cache = json.loads(self.cache_path.read_text(encoding='utf-8'))
            if not isinstance(self.cache, dict):
                self.cache = {}
        except (OSError, ValueError):
            self.cache = {}

    @staticmethod
    def duration(folder):
        folder = Path(folder)
        values = []
        for name in ('system.wav', 'mic.wav', 'mixed.wav', 'mixed.m4a'):
            path = folder / name
            if not path.is_file():
                continue
            try:
                if path.suffix == '.wav':
                    with wave.open(str(path), 'rb') as stream:
                        values.append(stream.getnframes() / stream.getframerate())
                else:
                    result = run_hidden(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                         '-of', 'default=nk=1:nw=1', str(path)],
                                        check=True, capture_output=True, text=True, timeout=10)
                    values.append(float(result.stdout.strip()))
            except (OSError, ValueError, wave.Error, ZeroDivisionError):
                continue
            except Exception:
                continue
        return max(values, default=0.)

    def cached_duration(self, folder):
        folder = Path(folder)
        signature = []
        for name in ('system.wav', 'mic.wav', 'mixed.wav', 'mixed.m4a'):
            try:
                stat = (folder / name).stat()
                signature.append([name, stat.st_size, stat.st_mtime_ns])
            except OSError:
                pass
        key = str(folder.resolve())
        item = self.cache.get(key, {})
        if item.get('signature') == signature:
            return float(item.get('duration', 0))
        # New recordings already have exact frame counts, avoiding ffprobe on restart.
        try:
            info = json.loads((folder / 'recording_info.json').read_text(encoding='utf-8'))
            info_stat = (folder / 'recording_info.json').stat()
            duration = (float(info.get('duration_seconds', 0))
                        if all(item[2] <= info_stat.st_mtime_ns for item in signature) else 0)
        except (OSError, ValueError, TypeError):
            duration = 0
        if duration <= 0:
            duration = self.duration(folder)
        self.cache[key] = dict(signature=signature, duration=duration)
        return duration

    def scan(self, extras=(), minimum=30):
        folders = {str(p.resolve()).casefold(): p for p in self.base.iterdir() if p.is_dir()}
        for path in extras:
            path = Path(path)
            if path.is_dir():
                folders[str(path.resolve()).casefold()] = path
        result = []
        for folder in sorted(folders.values(), key=lambda p: p.name.casefold(), reverse=True):
            if self.cached_duration(folder) > minimum:
                result.append((folder, bool(find_transcript_file(folder, '.txt') and
                                            find_transcript_file(folder, '.json'))))
        try:
            self.cache = {k: v for k, v in self.cache.items() if Path(k).is_dir()}
            atomic_json(self.cache_path, self.cache)
        except OSError as exc:
            self.log(f'録音一覧キャッシュを保存できませんでした: {exc}')
        return result

    @staticmethod
    def title(rows):
        texts = [re.sub(r'\s+', ' ', r.get('text', '')).strip()
                 for r in sorted(rows, key=lambda r: float(r.get('start', 0)))[:20]]
        return filename_component(max((t for t in texts if len(t) >= 4), key=len, default=''), 20)

    def rename_from_transcript(self, result, rows):
        if not result.get('auto_title_from_transcript'):
            return False
        old = Path(result['output_dir'])
        title = self.title(rows)
        if not old.is_dir() or not title:
            return False
        match = re.match(r'^(\d{4}年\d{2}月\d{2}日\d{2}時\d{2}分)', old.name)
        prefix = match.group(1) if match else datetime.now().strftime('%Y年%m月%d日%H時%M分')
        new = old.with_name(prefix + '_' + title)
        index = 2
        while new.exists() and new != old:
            new = old.with_name(prefix + '_' + title + '_' + str(index)); index += 1
        if new == old:
            return False
        old_txt = Path(result['txt_out'])
        changes = [(old_txt, old / (new.name + '.txt')),
                   (old_txt.with_suffix('.json'), old / (new.name + '.json'))]
        changed = []
        try:
            for source, target in changes:
                if source == target or not source.exists():
                    continue
                if target.exists():
                    raise FileExistsError(str(target))
                source.rename(target)
                changed.append((source, target))
            # Move the folder last: a file rename failure cannot stale the queue path.
            old.rename(new)
        except Exception:
            for source, target in reversed(changed):
                if target.exists() and not source.exists():
                    target.rename(source)
            raise
        for key, value in list(result.items()):
            if not isinstance(value, (str, Path)):
                continue
            try:
                result[key] = new / Path(value).relative_to(old)
            except ValueError:
                pass
        result['output_dir'] = new
        result['txt_out'] = new / (new.name + '.txt')
        try:
            path = Path(result['txt_out']).with_suffix('.json')
            data = json.loads(path.read_text(encoding='utf-8'))
            data.setdefault('metadata', {}).update(output_dir=str(new), recording_title=title)
            atomic_json(path, data)
        except (OSError, ValueError) as exc:
            self.log(f'タイトルの補助情報を更新できませんでした: {exc}')
        self.log(f'文字起こし本文からフォルダ名を設定: {new.name}')
        return True

    @staticmethod
    def validate_audio(path):
        result = run_hidden(['ffmpeg', '-v', 'info', '-xerror', '-i', str(path), '-vn',
                             '-af', 'astats=metadata=0:reset=0', '-f', 'null', '-'],
                            check=True, capture_output=True, text=True, encoding='utf-8',
                            errors='replace', timeout=600)
        levels = re.findall(r'Peak level dB:\s*([-+\w.]+)', result.stderr or '')
        return any(value.lower() != '-inf' and float(value) > -100 for value in levels)

    def prepare_safe_mix(self, result, rows, recorder_factory, probe):
        result['safe_to_cleanup'] = False
        folder = Path(result['output_dir'])
        tracks = {kind: folder / (kind + '.wav') for kind in ('system', 'mic')
                  if (folder / (kind + '.wav')).is_file()}
        if not rows or not tracks or not set(tracks).issubset({r.get('source') for r in rows}):
            return
        # Uncertain alignment/capture never authorizes destructive source cleanup.
        if any(r.get('timing') == 'estimated_window' or r.get('quality_warning') for r in rows):
            self.log('推定時刻または未確定音声を含むため原音を保持します。')
            return
        try:
            state_path = folder / BACKUP_DIR / STATE_NAME
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding='utf-8'))
                if state.get('capture_issue') or state.get('quality_warning'):
                    return
            source_signature = {k: (p.stat().st_size, p.stat().st_mtime_ns) for k, p in tracks.items()}
            expected = max(probe(p) for p in tracks.values())
            helper = recorder_factory(self.log)
            temporary = folder / 'mixed.saving.m4a'
            helper.mixed_compressed = temporary
            # Never trust an old MIX just because its container duration matches.
            generated = helper._create_mixed_audio(tracks.get('system'), tracks.get('mic'))
            if not generated or probe(generated) < expected - .25:
                raise RuntimeError('MIXの長さを確認できません。')
            if not self.validate_audio(generated):
                raise RuntimeError('MIXが無音または正常にデコードできません。')
            if any((p.stat().st_size, p.stat().st_mtime_ns) != source_signature[k] for k, p in tracks.items()):
                raise RuntimeError('検証中に原音が変更されました。')
            temporary.replace(folder / 'mixed.m4a')
            result['mixed_wav'] = folder / 'mixed.m4a'
            stat = result['mixed_wav'].stat()
            result['validated_mix'] = (stat.st_size, stat.st_mtime_ns)
            result['validated_sources'] = source_signature
            result['safe_to_cleanup'] = True
        except Exception as exc:
            self.log(f'MIXの安全確認に失敗したため原音を保持します: {exc}')
