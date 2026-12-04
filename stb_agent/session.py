"""테스트 한 번에 필요한 장치/로그/화면/보고서를 묶어 시작하고 정리한다."""
from __future__ import annotations

import re
import time
from pathlib import Path

from .device import Adb, make_input
from .logmon import LogMonitor
from .report import RunReport, send_slack
from .screen import HdmiSource, ScreencapSource


class Session:
    def __init__(self, cfg: dict, mode: str, task: str, mock: bool = False):
        self.cfg = cfg
        self.mode = mode
        self.mock = mock
        self.task = task
        self.adb = None
        self.input = None
        self.screen = None
        self.log: LogMonitor | None = None
        self.report: RunReport | None = None
        self.start_uptime: float | None = None

    def __enter__(self):
        cfg = self.cfg
        if self.mock:
            from .mock import MockAdb, MockScreen
            self.adb = MockAdb()
        else:
            self.adb = Adb(cfg["device"]["serial"])
            if not self.adb.ensure_online(10):
                raise RuntimeError(f"adb 연결 실패: {cfg['device']['serial'] or '(serial 미설정)'}")
            if cfg["device"]["adb_root"]:
                self.adb.root()
        info = self.adb.info(cfg["device"]["version_file"])

        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe = lambda s: re.sub(r"[^\w.-]+", "_", s or "unknown")[:40]
        run_dir = Path(cfg["runs_dir"]) / f"{stamp}_{self.mode}_{safe(info['model'])}_{safe(info['version'])}"
        self.report = RunReport(run_dir, self.mode, self.task)
        self.report.device = info
        print(f"결과 폴더: {run_dir}")

        self.input = make_input(cfg, self.adb)
        work = run_dir / ".work"
        if self.mock:
            from .mock import MockScreen
            self.screen = MockScreen(cfg, self.report.frames, work, self.adb)
        elif cfg["hdmi"]["enabled"]:
            video = run_dir / "video.mp4" if cfg["hdmi"]["record"] else None
            self.screen = HdmiSource(cfg, self.report.frames, work, video)
        else:
            self.screen = ScreencapSource(cfg, self.report.frames, work, self.adb)
        self.screen.start()

        self.log = LogMonitor(self.adb, run_dir / "logcat.txt",
                              cfg["log"].get("extra_patterns"), cfg["log"].get("clear_on_start", False))
        self.log.start()
        self.start_uptime = self.adb.uptime()
        return self

    def rebooted_since_start(self) -> bool:
        up = self.adb.uptime()
        if up is None or self.start_uptime is None:
            return False
        return up + 5 < self.start_uptime

    def __exit__(self, exc_type, exc, tb):
        if exc and self.report:
            self.report.finish("ERROR", f"실행 중 오류: {exc_type.__name__}: {exc}")
        for part in (self.log, self.screen):
            try:
                if part:
                    part.stop()
            except Exception as e:  # 정리 중 오류는 보고서 작성을 막지 않는다
                print(f"정리 중 오류: {e}")
        if self.report:
            path = self.report.write()
            print(f"보고서: {path}")
            print(f"        {path.with_suffix('.html')}")
            sl = self.cfg["slack"]
            if sl.get("enabled") and sl.get("webhook") and not self.mock:
                send_slack(sl["webhook"], self.report.slack_text())
        return False
