"""Bounded audio buffering: device read never waits for disk synchronization."""
import queue
import threading


class BufferedAudioWriter:
    def __init__(self, append, on_error, max_chunks=256):
        self._queue = queue.Queue(maxsize=max_chunks)
        self._append, self._on_error = append, on_error
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._accepting = True
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True, name='record-disk-writer')
        self.thread.start()

    def submit(self, data):
        with self._lock:
            if not self._accepting:
                return False
            if self.error:
                raise RuntimeError('音声保存に失敗しました。途中音声を保持します。') from self.error
            try:
                self._queue.put_nowait(bytes(data))
            except queue.Full as exc:
                raise RuntimeError('保存先が遅く、録音バッファが上限に達しました。音声を黙って捨てずに保存を中断します。') from exc
            return True

    def _run(self):
        try:
            while not self._closing.is_set() or not self._queue.empty():
                try:
                    data = self._queue.get(timeout=.05)
                except queue.Empty:
                    continue
                try:
                    self._append(data)
                finally:
                    self._queue.task_done()
        except Exception as exc:
            self.error = exc
            with self._lock:
                self._accepting = False
            self._on_error(exc)

    def finish(self, timeout=2.0):
        with self._lock:
            self._accepting = False
            self._closing.set()
        self.thread.join(timeout=max(0, timeout))
        return not self.thread.is_alive()


# References must outlive blocked PortAudio calls. Do not close a stream from
# another thread while read() is using it; quarantine the old session instead.
_QUARANTINED = []
_QUARANTINE_LOCK = threading.Lock()


def release_audio_session(audio, tracks, mute_thread, log, timeout=.75):
    session = (audio, tracks, mute_thread)
    with _QUARANTINE_LOCK:
        _QUARANTINED.append(session)
    done = threading.Event()
    def release():
        try:
            for _kind, thread, stream in tracks:
                if thread:
                    thread.join()
                if stream:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception as exc:
                        log(f'音声デバイスの解放に失敗しました: {exc}')
            if mute_thread:
                mute_thread.join()
            if audio:
                audio.terminate()
        except Exception as exc:
            log(f'旧音声セッションの終了処理を保留しました: {exc}')
        finally:
            done.set()
            with _QUARANTINE_LOCK:
                if session in _QUARANTINED:
                    _QUARANTINED.remove(session)
    threading.Thread(target=release, daemon=True, name='record-device-reaper').start()
    complete = done.wait(timeout)
    if not complete:
        log('応答しない旧デバイスを隔離しました。保存済み音声は保持し、新しい接続で録音できます。')
    return complete
