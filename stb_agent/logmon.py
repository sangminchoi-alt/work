"""logcat 을 백그라운드로 파일에 모으고, 구간별로 오류를 찾는다.

STB 가 재부팅되거나 adb 가 끊기면 표시 줄을 남기고 다시 연결해서 이어 받는다.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path

ERROR_PATTERNS = {
    "APP_CRASH": r"FATAL EXCEPTION|am_crash",
    "ANR": r"ANR in |am_anr",
    "NATIVE_CRASH": r"Fatal signal \d+|\*\*\* \*\*\* \*\*\* \*\*\*|backtrace:",
    "SYSTEM_RESTART": r"WATCHDOG KILLING|Watchdog.*GOODBYE|Exit zygote|system_server.*died",
    "LOW_MEMORY": r"lowmemorykiller.*[Kk]ill|lmkd.*[Kk]ill",
    # api_error_policy 같은 설정 이름은 빼고 error/fail 이 단어로 나올 때만
    "MEDIA_ERROR": r"MediaCodec.*\b[Ee]rror\b|ExoPlaybackException|AudioTrack.*\bdead\b|"
                   r"(?:vdec|amvdec|decoder).*\b(?:[Ee]rror|[Ff]ail(?:ed|ure)?)\b",
    # dvb_tuner_unlock 같은 함수 이름은 정상 동작이라 단어 단위로만 본다
    "TUNER_ERROR": r"(?:[Tt]uner|DVB|frontend)\b.*(?:\bunlocked\b|\block (?:fail|lost)|signal (?:lost|loss)|\bno signal\b)",
}

DISCONNECT_MARK = "==== [stb_agent] logcat 연결 끊김"


class LogMonitor:
    def __init__(self, adb, path: Path, extra_patterns: dict | None = None, clear: bool = False):
        self.adb = adb
        self.path = Path(path)
        self.patterns = {k: re.compile(v) for k, v in {**ERROR_PATTERNS, **(extra_patterns or {})}.items()}
        self.clear = clear
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self.disconnects = 0

    def start(self):
        if self.clear:
            self.adb.run(["logcat", "-c"], timeout=10)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        # 로그가 실제로 들어오기 시작할 때까지 기다린다 (그 전에 누른 키의 로그를 놓치지 않도록)
        end = time.time() + 5
        while time.time() < end and self.mark() == 0:
            time.sleep(0.1)

    def stop(self):
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
        if self._thread:
            self._thread.join(5)

    def _loop(self):
        first = True
        while not self._stop.is_set():
            if not self.adb.ensure_online(0):
                time.sleep(3)
                continue
            cmd = self.adb.logcat_cmd(first)
            with open(self.path, "ab") as out:
                self._proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                              stdin=subprocess.DEVNULL)
                while self._proc.poll() is None and not self._stop.is_set():
                    time.sleep(0.5)
            if self._stop.is_set():
                break
            first = False
            self.disconnects += 1
            with open(self.path, "a", encoding="utf-8") as out:
                out.write(f"\n{DISCONNECT_MARK} {time.strftime('%Y-%m-%d %H:%M:%S')} ====\n")
            time.sleep(2)

    # ---- 읽기 ----
    def mark(self) -> int:
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def read_since(self, offset: int, max_bytes: int = 4_000_000) -> str:
        with open(self.path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            start = max(offset, size - max_bytes)
            f.seek(start)
            return f.read().decode("utf-8", "replace")

    def wait_for(self, rx, since: int, timeout: float) -> tuple:
        """since 이후에 rx 와 맞는 줄이 나올 때까지 기다린다. (match, 걸린 초) 또는 (None, timeout)."""
        start = time.time()
        while True:
            for line in self.read_since(since).splitlines():
                m = rx.search(line)
                if m:
                    return m, round(time.time() - start, 2)
            if time.time() - start >= timeout:
                return None, timeout
            time.sleep(0.1)

    def tail(self, lines: int = 80, pattern: str = "", since: int = 0) -> str:
        text = self.read_since(since)
        rows = text.splitlines()
        if pattern:
            try:
                rx = re.compile(pattern, re.I)
            except re.error:
                rx = re.compile(re.escape(pattern), re.I)
            rows = [r for r in rows if rx.search(r)]
        return "\n".join(rows[-lines:])

    def scan_errors(self, since: int, context: int = 6, limit: int = 10) -> list:
        """since 이후 로그에서 오류를 찾는다. [{type, line, excerpt}]"""
        rows = self.read_since(since).splitlines()
        found, seen = [], set()
        for i, r in enumerate(rows):
            if r.startswith(DISCONNECT_MARK):
                found.append({"type": "ADB_DISCONNECT", "line": r, "excerpt": r})
                continue
            for name, rx in self.patterns.items():
                if rx.search(r):
                    # 같은 종류/같은 프로세스 메시지는 한 번만
                    key = (name, re.sub(r"^\S+ \S+\s+\d+\s+\d+\s+", "", r)[:80])
                    if key in seen:
                        break
                    seen.add(key)
                    excerpt = "\n".join(rows[max(0, i - 2): i + context])
                    found.append({"type": name, "line": r.strip(), "excerpt": excerpt})
                    break
            if len(found) >= limit:
                break
        return found
