"""Transactional TXT/JSON publishing and access to the last successful pair."""
import json
import hashlib
import os
import shutil
import uuid
from pathlib import Path


def atomic_json(path, payload):
    path = Path(path)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.saving')
    try:
        with temp.open('w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _restore(previous, final):
    temp = final.with_name(final.name + '.restore')
    shutil.copy2(previous, temp)
    temp.replace(final)


def _hash(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _published(txt, state):
    expected = state.get('hashes', {})
    return bool(expected) and all(p.is_file() and expected.get(p.suffix) == _hash(p)
                                  for p in (txt, txt.with_suffix('.json')))


def recover_publication(txt):
    txt = Path(txt)
    pending = txt.with_suffix('.pending')
    if not pending.exists():
        return
    try:
        state = json.loads(pending.read_text(encoding='utf-8'))
        if state.get('schema') != 1:
            return
        if _published(txt, state):
            pending.unlink()
            return
        existing = state.get('existing', ['.txt', '.json'] if state.get('had_pair') else [])
        for final in (txt, txt.with_suffix('.json')):
            if final.suffix in existing:
                previous = final.with_suffix(final.suffix + '.previous')
                if not previous.is_file():
                    raise OSError('前回成功版の一部がありません。')
        for final in (txt, txt.with_suffix('.json')):
            if final.suffix in existing:
                _restore(final.with_suffix(final.suffix + '.previous'), final)
            else:
                final.unlink(missing_ok=True)
        pending.unlink()
    except (OSError, ValueError, TypeError):
        # Unknown legacy markers are not evidence that final files form a pair.
        return


def publish_pair(txt, staged_txt, staged_json):
    txt, staged_txt, staged_json = Path(txt), Path(staged_txt), Path(staged_json)
    recover_publication(txt)
    pending = txt.with_suffix('.pending')
    if pending.exists():
        raise RuntimeError('前回の出力保存が未完了です。前回成功版と途中ファイルを保持しました。')
    finals = (txt, txt.with_suffix('.json'))
    had_pair = all(p.is_file() for p in finals)
    existing = [p.suffix for p in finals if p.is_file()]
    if existing:
        # Copy both backups before touching either final file or publishing a marker.
        for final in finals:
            if final.is_file():
                shutil.copy2(final, final.with_suffix(final.suffix + '.previous'))
    atomic_json(pending, dict(schema=1, had_pair=had_pair, existing=existing,
                             hashes={'.txt': _hash(staged_txt), '.json': _hash(staged_json)}))
    try:
        staged_txt.replace(finals[0])
        staged_json.replace(finals[1])
    except Exception:
        recover_publication(txt)
        raise
    pending.unlink()


def find_transcript_file(folder, suffix):
    folder = Path(folder)
    candidates = []
    for path in folder.glob(f'{folder.name}*{suffix}'):
        if not path.is_file() or '.saving.' in path.name:
            continue
        pending = path.with_suffix('.pending')
        if pending.exists():
            try:
                state = json.loads(pending.read_text(encoding='utf-8'))
                if isinstance(state, dict) and _published(path.with_suffix('.txt'), state):
                    candidates.append(path)
                    continue
            except (OSError, ValueError):
                pass
            previous = path.with_suffix(path.suffix + '.previous')
            other_suffix = '.json' if suffix == '.txt' else '.txt'
            other = path.with_suffix(other_suffix + '.previous')
            if previous.is_file() and other.is_file():
                candidates.append(previous)
        elif path.with_suffix('.json' if suffix == '.txt' else '.txt').is_file():
            candidates.append(path)
    return max(candidates, key=lambda p: p.stat().st_mtime, default=None)
