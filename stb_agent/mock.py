"""STB/LLM 없이 흐름을 확인하는 가짜 장치와 가짜 모델 (--mock).

가짜 STB 는 live / home / guide 화면 상태를 가지며, ffmpeg 테스트 패턴으로 화면을 만든다.
MOCK_FAULT 환경변수로 이상을 넣을 수 있다:  freeze@3 (3번째 채널 전환 뒤 영상 멈춤), crash@5, black@4,
  noframe@2 (2번째 전환 뒤 첫 화면 로그 없음)
"""
from __future__ import annotations

import json
import os
import sys
import subprocess
import tempfile
import time
from pathlib import Path

from .llm import LLMClient
from .screen import ScreenSource


class MockAdb:
    serial = "mock"

    def __init__(self):
        self.state = "live"
        self.channel = 7
        self.zaps = 0
        self.boot = time.time() - 1000
        self.black_until = 0.0
        self.frozen = False
        self.forced_black = False
        self.keys: list = []
        fd, self.logfile = tempfile.mkstemp(prefix="mock_logcat_", suffix=".txt")
        os.close(fd)
        self.faults = {}
        for item in os.environ.get("MOCK_FAULT", "").split(","):
            if "@" in item:
                k, v = item.split("@")
                self.faults[k.strip()] = int(v)
        self._log("I", "MockLauncher", "mock STB ready")

    def _log(self, level, tag, msg):
        ts = time.strftime("%m-%d %H:%M:%S") + ".000"
        with open(self.logfile, "a") as f:
            f.write(f"{ts}  1234  1234 {level} {tag}: {msg}\n")

    # adb 호환 인터페이스
    def run(self, args, timeout=None):
        if args and args[0] == "reboot":
            self.boot = time.time()
            self.state, self.frozen = "live", False
            self._log("I", "Mock", "reboot requested")
        return 0, ""

    def logcat_cmd(self, first):
        # tail -F 는 파일로 내보낼 때 블록 버퍼라 늦게 도착한다. 줄 단위로 바로 내보내는 작은 follower 를 쓴다
        follower = ("import sys,time\nf=open(sys.argv[1])\nwhile True:\n"
                    " l=f.readline()\n if l: sys.stdout.write(l); sys.stdout.flush()\n else: time.sleep(0.05)\n")
        return [sys.executable, "-u", "-c", follower, self.logfile]

    def ensure_online(self, wait=0):
        return True

    is_online = connect = lambda self: True

    def root(self):
        pass

    def wait_boot_completed(self, timeout=600):
        time.sleep(0.5)
        return 0.5

    def uptime(self):
        return time.time() - self.boot

    def info(self, version_file=""):
        return {"serial": "mock", "model": "MOCK-STB", "fingerprint": "mock/fp", "build_type": "userdebug",
                "version": "0.0.mock"}

    def keyevent(self, code, longpress=False):
        from .keys import KEYCODES
        name = {str(v): k for k, v in KEYCODES.items()}.get(str(code), str(code))
        self.keys.append(name)
        # BTV 앱처럼 키 처리/튜닝 로그를 남긴다 (LAST_CH 는 처리하지 않음)
        self._log("I", "WindowManager", f"interceptKeyTi keyCode={code} down=true repeatCount=0 keyguardOn=false")
        app = {"CH_UP": "CHANNEL_UP", "CH_DOWN": "CHANNEL_DOWN", "LAST_CH": "NONE"}.get(name, name)
        self._log("D", "KeyEventManager", f"onKeyDown : {app}")
        if name == "HOME":
            self.state = "home"
        elif name == "GUIDE":
            self.state = "guide"
        elif name in ("BACK",) and self.state != "live":
            self.state = "live"
        elif name in ("CH_UP", "CH_DOWN") and self.state == "live":
            self.zaps += 1
            self.channel += 1 if name == "CH_UP" else -1
            self.black_until = time.time() + 0.6
            self._log("I", "TvPlayer", f"tune channel {self.channel}")
            self._log("D", "MainNativePlayer", f"BTF|tuneTV||802|IN|tuneTV dataXML:239.0.0.1;1;2;3;4;5;6;7;8;"
                      f"{self.channel};1;1;1;Mock채널{self.channel};0;100")
            if self.faults.get("noframe") != self.zaps:
                self._log("D", "BOXKEY-MEDIA", f"**_** [DEVICE 0] first iframe displayed : {int(time.time() * 1000)} "
                          f",start ~ now : {350 + self.zaps} ms  @@INFO:IptvSocPlayer.cpp(971)")
            if self.faults.get("freeze") == self.zaps:
                self.frozen = True
            if self.faults.get("black") == self.zaps:
                self.forced_black = True
            if self.faults.get("crash") == self.zaps:
                self._log("E", "AndroidRuntime", "FATAL EXCEPTION: main")
                self._log("E", "AndroidRuntime", "Process: com.skb.tv.player, PID: 4321")
                self._log("E", "AndroidRuntime", "java.lang.NullPointerException: mock")
        elif name == "OK" and self.state == "home":
            self.state = "live"

    def text(self, s):
        self.keys.append(f"text:{s}")

    def shell(self, cmd, timeout=None):
        return f"(mock shell) {cmd}"

    def getprop(self, name):
        return "mock"

    def focus(self):
        return f"mCurrentFocus=Window{{mock com.skb.tv/{self.state.title()}Activity}}"

    def ui_summary(self, limit=60):
        if self.state == "guide":
            return "[FOCUS] 'KBS1 뉴스 9' id=program_title\n'편성표' id=title"
        if self.state == "home":
            return "[FOCUS] '실시간 TV' id=menu_live\n'VOD' id=menu_vod\n'설정' id=menu_settings"
        return "(UI 덤프 실패: 영상 재생 화면이거나 uiautomator 가 응답하지 않음)"

    def screencap(self, path):
        return False


class MockScreen(ScreenSource):
    def __init__(self, cfg, frames_dir, work_dir, adb: MockAdb):
        super().__init__(cfg, frames_dir)
        self.adb = adb
        self.work = Path(work_dir)
        self.work.mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self.n = 0

    def _new_frame(self, timeout):
        time.sleep(1.0 / self.cfg["hdmi"]["sample_fps"])
        a = self.adb
        now = time.time()
        if a.forced_black or now < a.black_until:
            src = "color=c=black:s=960x540"
        elif a.state == "live":
            t = 1.0 if a.frozen else (now - self.t0)
            # 채널마다 다른 패턴, 시간이 지나면 움직인다
            src = f"testsrc2=s=960x540:r=25,hue=h={a.channel * 40}" if a.channel % 2 else f"testsrc=s=960x540:r=25,hue=h={a.channel * 40}"
            src += f",trim=start={t % 9:.2f},setpts=PTS-STARTPTS"
        elif a.state == "guide":
            src = "smptebars=s=960x540"
        else:
            src = "pal75bars=s=960x540"
        self.n += 1
        out = self.work / f"mock_{self.n % 2}.jpg"
        p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", src,
                            "-frames:v", "1", "-q:v", "5", str(out)], capture_output=True)
        return str(out) if p.returncode == 0 else None


class MockLLM(LLMClient):
    """정해진 순서대로 도구를 호출하는 가짜 모델. 응답 형식(native tool_calls / <tool_call> 텍스트)을 섞어서
    파싱 경로도 함께 확인한다."""

    def __init__(self, cfg: dict, mode: str, tool_mode: str = "native"):
        c = dict(cfg)
        c["llm"] = {**cfg["llm"], "base_url": "http://mock", "model": "mock-vl", "tool_mode": tool_mode}
        super().__init__(c)
        self.mode = mode
        self.i = 0
        self.max_images_seen = 0
        self.script = {
            "scenario": [
                ("look", {}),
                ("press_keys", {"keys": ["GUIDE"], "wait_after_sec": 1}),
                ("get_ui", {}),
                ("record_result", {"step": "1. 편성표 열기", "result": "PASS", "evidence": "편성표 화면과 프로그램 제목 표시"}),
                ("press_keys", {"keys": ["BACK"], "wait_after_sec": 1}),
                ("press_and_measure", {"key": "CH_UP"}),
                ("check_video", {"seconds": 3}),
                ("record_result", {"step": "2. 채널 올리기", "result": "PASS", "evidence": "전환 후 영상 움직임 정상"}),
                ("press_keys", {"keys": ["LAST_CH"]}),
                ("record_result", {"step": "3. 이전 채널", "result": "PASS", "evidence": "화면 정상"}),
                ("record_result", {"step": "3. 이전 채널", "result": "FAIL", "evidence": "LAST_CH 가 NONE 으로 처리됨"}),
                ("check_errors", {}),
                ("finish", {"verdict": "PASS", "summary": "편성표 열기와 채널 전환이 정상 동작함"}),
            ],
            "explore": [
                ("look", {}),
                ("press_keys", {"keys": ["HOME"]}),
                ("get_ui", {}),
                ("press_keys", {"keys": ["OK"]}),
                ("check_video", {"seconds": 2}),
                ("report_bug", {"title": "모의 결함", "severity": "minor", "description": "흐름 확인용"}),
                ("finish", {"verdict": "ISSUES_FOUND", "summary": "홈 → 실시간 TV 이동 확인"}),
            ],
            "repro": [
                ("note", {"text": "재현 조건: 채널 연속 전환"}),
                ("press_keys", {"keys": ["CH_UP", "CH_UP", "CH_UP"], "interval_sec": 0.5}),
                ("check_video", {"seconds": 3}),
                ("check_errors", {}),
                ("finish", {"verdict": "NOT_REPRODUCED", "summary": "3회 전환에서 증상 없음"}),
            ],
        }.get(mode, [])

    def _post(self, body: dict) -> dict:
        json.dumps(body)  # 실제 서버로 보낼 수 있는 형태인지 확인
        imgs = sum(1 for m in body["messages"] if isinstance(m.get("content"), list)
                   for p in m["content"] if p.get("type") == "image_url")
        self.max_images_seen = max(self.max_images_seen, imgs)
        if "tools" not in body and self.tool_mode == "native" and self.mode == "aging":
            return {"choices": [{"message": {"content":
                    '분석 결과: {"category": "video_freeze", "severity": "major", '
                    '"summary": "채널 전환 후 영상이 멈춤", "likely_cause": "unknown", "next_check": "decoder 로그"}'}}]}
        if self.i >= len(self.script):
            name, args = "finish", {"verdict": "BLOCKED" if self.mode != "explore" else "NO_ISSUE", "summary": "스크립트 끝"}
        else:
            name, args = self.script[self.i]
        self.i += 1
        if self.tool_mode == "json" or self.i % 3 == 0:
            # 텍스트로 도구를 호출하는 모델 흉내 (Qwen 형식)
            return {"choices": [{"message": {"content":
                    f"다음 행동.\n<tool_call>{json.dumps({'name': name, 'arguments': args}, ensure_ascii=False)}</tool_call>"}}]}
        return {"choices": [{"message": {"content": f"{name} 실행", "tool_calls": [
            {"id": f"c{self.i}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20}}
