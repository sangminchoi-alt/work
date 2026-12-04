"""adb 제어와 키 입력(adb / IR)."""
from __future__ import annotations

import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET

from . import keys


class AdbError(RuntimeError):
    pass


class Adb:
    def __init__(self, serial: str, timeout: float = 20):
        self.serial = serial
        self.timeout = timeout

    # ---- 기본 실행 ----
    def run(self, args: list, timeout: float | None = None) -> tuple:
        cmd = ["adb"] + (["-s", self.serial] if self.serial else []) + args
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired:
            return 124, f"timeout: {' '.join(cmd)}"
        out = (p.stdout + p.stderr).decode("utf-8", "replace")
        return p.returncode, out

    def shell(self, cmd: str, timeout: float | None = None) -> str:
        rc, out = self.run(["shell", cmd], timeout)
        if rc == 124:
            raise AdbError(out)
        return out.rstrip("\n")

    # ---- 연결 ----
    def connect(self) -> bool:
        if self.serial and ":" in self.serial:
            subprocess.run(["adb", "connect", self.serial], capture_output=True, timeout=15)
        return self.is_online()

    def is_online(self) -> bool:
        rc, out = self.run(["get-state"], timeout=5)
        return rc == 0 and out.strip() == "device"

    def ensure_online(self, wait: float = 0) -> bool:
        end = time.time() + wait
        while True:
            if self.is_online() or self.connect():
                return True
            if time.time() >= end:
                return False
            time.sleep(3)

    def root(self):
        rc, out = self.run(["root"], timeout=15)
        if "restarting" in out:
            time.sleep(3)
            self.ensure_online(30)

    def wait_boot_completed(self, timeout: float = 600) -> float | None:
        """부팅 완료까지 기다리고 걸린 시간(초)을 돌려준다. 시간 초과면 None."""
        start = time.time()
        while time.time() - start < timeout:
            if self.ensure_online(0):
                try:
                    if self.shell("getprop sys.boot_completed", 5).strip() == "1":
                        return time.time() - start
                except AdbError:
                    pass
            time.sleep(3)
        return None

    def logcat_cmd(self, first: bool) -> list:
        # 처음에는 최근 1 줄부터, 재연결(재부팅) 뒤에는 부팅 직후 로그까지 전부 받는다
        args = ["logcat", "-v", "threadtime"] + (["-T", "1"] if first else [])
        return ["adb"] + (["-s", self.serial] if self.serial else []) + args

    # ---- 입력 ----
    def keyevent(self, keycode: str, longpress: bool = False):
        self.shell("input keyevent " + ("--longpress " if longpress else "") + keycode)

    def text(self, s: str):
        # adb input text 는 공백을 %s 로 받는다
        self.shell("input text " + shlex.quote(s.replace(" ", "%s")))

    # ---- 상태 ----
    def getprop(self, name: str) -> str:
        return self.shell(f"getprop {name}", 5).strip()

    def uptime(self) -> float | None:
        try:
            return float(self.shell("cat /proc/uptime", 5).split()[0])
        except (AdbError, ValueError, IndexError):
            return None

    def info(self, version_file: str = "") -> dict:
        d = {
            "serial": self.serial,
            "model": self.getprop("ro.product.model"),
            "fingerprint": self.getprop("ro.build.fingerprint"),
            "build_type": self.getprop("ro.build.type"),
        }
        ver = ""
        if version_file:
            ver = self.shell(f"cat {version_file} 2>/dev/null", 5).strip()
        d["version"] = ver or self.getprop("ro.build.display.id")
        return d

    def focus(self) -> str:
        out = self.shell("dumpsys window 2>/dev/null | grep -E 'mCurrentFocus|mFocusedApp'", 10)
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        return "\n".join(dict.fromkeys(lines)) or "(포커스 정보 없음)"

    def ui_summary(self, limit: int = 60) -> str:
        """uiautomator 로 화면 구조를 요약한다. 영상 재생 중에는 실패할 수 있다."""
        out = self.shell("uiautomator dump /sdcard/stb_agent_ui.xml >/dev/null 2>&1; "
                         "cat /sdcard/stb_agent_ui.xml", 20)
        start = out.find("<?xml")
        if start < 0:
            return "(UI 덤프 실패: 영상 재생 화면이거나 uiautomator 가 응답하지 않음)"
        try:
            root = ET.fromstring(out[start:])
        except ET.ParseError:
            return "(UI 덤프 파싱 실패)"
        lines = []
        for n in root.iter("node"):
            text = n.get("text") or ""
            desc = n.get("content-desc") or ""
            focused = n.get("focused") == "true"
            selected = n.get("selected") == "true"
            if not (text or desc or focused):
                continue
            rid = (n.get("resource-id") or "").split("/")[-1]
            mark = "[FOCUS] " if focused else ("[SEL] " if selected else "")
            label = text or desc
            lines.append(f"{mark}{label!r} id={rid} {n.get('bounds', '')}")
            if len(lines) >= limit:
                lines.append("... (생략)")
                break
        return "\n".join(lines) or "(표시할 텍스트 요소 없음)"

    def screencap(self, path: str) -> bool:
        cmd = ["adb"] + (["-s", self.serial] if self.serial else []) + ["exec-out", "screencap", "-p"]
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            return False
        if p.returncode != 0 or not p.stdout.startswith(b"\x89PNG"):
            return False
        with open(path, "wb") as f:
            f.write(p.stdout)
        return True


# ---------------- 키 입력 백엔드 ----------------

class AdbInput:
    name = "adb"

    def __init__(self, adb: Adb):
        self.adb = adb

    def press(self, key: str, longpress: bool = False):
        self.adb.keyevent(keys.android_keycode(key), longpress)


class IrInput:
    """외부 명령으로 IR 블래스터/RC 로봇을 구동한다. 장치마다 명령만 바꾸면 된다."""
    name = "ir"

    def __init__(self, command: str, keymap: dict):
        if not command:
            raise ValueError("device.ir.command 가 비어 있습니다")
        self.command = command
        self.keymap = keymap or {}

    def press(self, key: str, longpress: bool = False):
        name = keys.normalize(key)
        code = self.keymap.get(name, name)
        cmd = self.command.format(key=name, code=code, longpress=int(longpress))
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=15)
        if p.returncode != 0:
            raise RuntimeError(f"IR 명령 실패({p.returncode}): {cmd}\n{p.stderr.decode(errors='replace')}")


def make_input(cfg: dict, adb: Adb):
    dev = cfg["device"]
    if dev["input"] == "ir":
        return IrInput(dev["ir"]["command"], dev["ir"].get("keymap", {}))
    return AdbInput(adb)


DANGEROUS_SHELL = re.compile(
    r"\brm\s+-[a-z]*r|\bmkfs|\bdd\s|\bwipe\b|recovery|factory|\breboot\b|\bsetprop\s+persist"
    r"|\bpm\s+(clear|uninstall|disable)|\bsvc\s+(wifi|data|ethernet)\s+disable|\bmasterclear",
    re.I,
)
