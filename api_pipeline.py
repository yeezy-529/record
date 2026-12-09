"""Bounded parallel API windows with durable, out-of-order completion tracking."""
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

API_IN_FLIGHT = threading.BoundedSemaphore(4)


class ApiWindowPipeline:
    def __init__(self, owner, workers=2):
        self.owner, self.workers = owner, workers
        self.local = threading.local()
        self.clients = []
        self.lock = threading.Lock()

    @staticmethod
    def key(start, end):
        return f'{start:.6f}:{end:.6f}'

    def _process(self, audio_path, speaker, start, end):
        if not hasattr(self.local, 'transcriber'):
            self.local.transcriber = self.owner._new_window_worker()
            with self.lock:
                self.clients.append(self.local.transcriber)
        with API_IN_FLIGHT:
            rows = self.local.transcriber._transcribe_api_chunk_with_retry(
                audio_path, speaker, start, end, start)
        uncertain = any(start < b and end > a for a, b in getattr(self.owner, '_uncertain_windows', []))
        for row in rows:
            row['_chunk_core_start'], row['_chunk_core_end'] = start, end
            if uncertain:
                row['quality_warning'] = 'vad_uncertain'
        return rows

    def run(self, audio_path, speaker, duration, chunk_seconds):
        owner = self.owner
        windows = owner._detect_speech_windows(audio_path, duration)
        if not windows:
            owner.log(f'{speaker}: 送信対象の発話・音声区間がないためAPI送信をスキップしました。')
            return []
        owner._load_api_checkpoint(duration, chunk_seconds)
        completed = dict(getattr(owner, '_checkpoint_windows', {}))
        iterator = iter((index, a, b) for index, (a, b) in enumerate(windows, 1)
                        if self.key(a, b) not in completed)
        failure = None
        def save():
            rows = [row for a, b in windows
                    for row in completed.get(self.key(a, b), {}).get('rows', [])]
            contiguous = 0.
            for a, b in windows:
                if self.key(a, b) not in completed:
                    break
                contiguous = b
            owner._save_api_checkpoint(rows, contiguous, duration, chunk_seconds,
                                       completed_windows=completed)
            return rows
        try:
            with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix='record-api') as executor:
                pending = {}
                def submit():
                    item = next(iterator, None)
                    if item is None:
                        return False
                    index, a, b = item
                    owner.log(f'API {speaker}: {index}/{len(windows)} 区間 [{owner.fmt(a)} / {owner.fmt(duration)}]')
                    pending[executor.submit(self._process, audio_path, speaker, a, b)] = (a, b)
                    return True
                for _ in range(self.workers):
                    if not submit():
                        break
                while pending:
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        a, b = pending.pop(future)
                        try:
                            completed[self.key(a, b)] = dict(start=a, end=b, rows=future.result())
                            save()
                        except Exception as exc:
                            failure = failure or exc
                    if failure is None:
                        while len(pending) < self.workers and submit():
                            pass
            if failure:
                raise failure
            return save()
        finally:
            for worker in self.clients:
                if worker._api_client is not None:
                    worker._api_client.close()
