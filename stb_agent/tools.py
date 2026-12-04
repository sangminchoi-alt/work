"""에이전트가 쓰는 도구 (OpenAI tool 스키마 + 실행)."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from . import keys as keymod
from .device import DANGEROUS_SHELL

VERDICTS = {
    "scenario": ["PASS", "FAIL", "BLOCKED"],
    "explore": ["NO_ISSUE", "ISSUES_FOUND", "BLOCKED"],
    "repro": ["REPRODUCED", "NOT_REPRODUCED", "BLOCKED"],
}


CHANNEL_KEYS = keymod.CHANNEL_KEYS  # config 의 custom_keys 에서 channel=true 인 키도 들어간다
SERIOUS = ("APP_CRASH", "ANR", "NATIVE_CRASH", "SYSTEM_RESTART")


@dataclass
class ToolResult:
    text: str
    image: str | None = None
    done: bool = False
    verdict: str = ""


def _fn(name, desc, props=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


class Toolbox:
    def __init__(self, session, mode: str):
        self.s = session
        self.mode = mode
        self.cfg = session.cfg
        self.alert_mark = session.log.mark()
        self.step_mark = self.alert_mark
        self.errors_mark = 0  # check_errors 는 처음에 테스트 시작부터 본다
        self.last_image: str | None = None
        self.channels: list = []      # 로그로 확인한 튜닝 채널 순서
        self.warnings: list = []      # 마지막 record_result 이후의 ⚠ 경고
        self.current_step: str | None = None  # 단계 모드에서 지금 진행 중인 단계 (None 이면 자유 모드)
        kt = self.cfg["log"].get("key_trace") or {}
        self.rx_app = re.compile(kt["app_key"]) if kt.get("app_key") else None
        self.rx_tune = re.compile(kt["tune"]) if kt.get("tune") else None
        self.rx_first_frame = re.compile(kt["first_frame"]) if kt.get("first_frame") else None
        self.first_frame_timeout = float(self.cfg["log"].get("first_frame_timeout", 10))

    # ---------- 스키마 ----------
    def specs(self) -> list:
        key_desc = "키 이름: " + ", ".join(keymod.KEY_NAMES)
        if keymod.custom_help():
            key_desc += ". " + keymod.custom_help()
        t = [
            _fn("press_keys",
                "리모컨 키를 차례로 누른 뒤 wait_after_sec 만큼 기다리고 화면을 캡처해서 보여준다. "
                "결과에는 로그로 확인한 '앱이 받은 키'와 '채널 튜닝' 정보가 붙는다 (화면보다 정확한 근거). " + key_desc,
                {"keys": {"type": "array", "items": {"type": "string"}, "description": "예: [\"DOWN\",\"DOWN\",\"OK\"]"},
                 "interval_sec": {"type": "number", "description": "키 사이 간격(초), 기본 0.8"},
                 "wait_after_sec": {"type": "number", "description": "마지막 키 후 대기(초), 기본 2"},
                 "long_press": {"type": "boolean", "description": "길게 누르기 (keys 가 하나일 때)"}},
                ["keys"]),
            _fn("look", "지금 화면을 캡처해서 보여준다 (밝기 수치와 포커스된 앱 포함)."),
            _fn("wait", "지정한 시간 기다린다. look=true 면 끝나고 화면을 캡처한다.",
                {"seconds": {"type": "number"}, "look": {"type": "boolean"}}, ["seconds"]),
            _fn("check_video",
                "seconds 동안 화면을 연속 샘플링해서 검은 화면 비율, 움직임, 가장 오래 멈춘 시간을 잰다. "
                "영상 재생/채널 시청이 정상인지 판단할 때 쓴다 (정지된 메뉴 화면은 원래 움직임이 없다).",
                {"seconds": {"type": "number", "description": "기본 5"}}),
            _fn("press_and_measure",
                "키 하나를 누르고 화면이 바뀌어 다시 나올 때까지 걸린 시간을 잰다 (채널 전환/화면 전환 시간).",
                {"key": {"type": "string"}, "timeout_sec": {"type": "number", "description": "기본 10"}}, ["key"]),
            _fn("get_ui",
                "현재 포커스된 앱/액티비티와 화면의 텍스트 요소, 포커스 위치를 텍스트로 돌려준다 "
                "(uiautomator). 메뉴 위치 파악에 유용. 영상 화면에서는 실패할 수 있다."),
            _fn("input_text", "검색창처럼 글자 입력 칸이 열려 있을 때만 쓴다. 채널 번호나 숫자 키는 "
                              "이 도구가 아니라 press_keys 로 [\"1\",\"1\"] 처럼 누른다.",
                {"text": {"type": "string"}}, ["text"]),
            _fn("read_log", "logcat 에서 최근 줄을 읽는다. pattern 은 정규식(대소문자 무시).",
                {"pattern": {"type": "string"}, "lines": {"type": "integer", "description": "기본 60, 최대 200"},
                 "since_test_start": {"type": "boolean", "description": "true 면 테스트 시작부터, 아니면 최근 행동 이후"}}),
            _fn("check_errors",
                "직전 check_errors 이후의 로그에서 앱 크래시, ANR, 네이티브 크래시, 시스템 재시작, "
                "미디어/튜너 오류를 찾고 STB 재부팅 여부를 확인한다."),
            _fn("device_info", "모델, 펌웨어 버전, uptime 을 돌려준다."),
        ]
        if self.cfg["agent"].get("allow_shell", True):
            t.append(_fn("adb_shell",
                         "STB 에서 adb shell 명령을 실행한다 (dumpsys, getprop, ps, cat 등 조회용). "
                         "삭제/초기화/재부팅/설정 변경 명령은 차단된다.",
                         {"command": {"type": "string"}}, ["command"]))
        if self.mode == "scenario":
            t.append(_fn("record_result",
                         "시나리오 단계 하나의 판정을 기록한다. 각 단계의 기대 결과를 확인한 직후 호출한다.",
                         {"step": {"type": "string", "description": "단계 번호와 짧은 이름"},
                          "result": {"type": "string", "enum": ["PASS", "FAIL", "BLOCKED", "SKIP"]},
                          "evidence": {"type": "string", "description": "화면/로그에서 확인한 근거"},
                          "confirm": {"type": "boolean",
                                      "description": "⚠ 경고가 있었는데도 PASS 라고 다시 확인했을 때만 true"}},
                         ["step", "result", "evidence"]))
        t.append(_fn("report_bug",
                     "결함을 보고한다. 현재 화면과 최근 오류 로그가 증거로 첨부된다.",
                     {"title": {"type": "string"},
                      "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                      "description": {"type": "string", "description": "재현 절차, 기대 결과, 실제 결과"}},
                     ["title", "severity", "description"]))
        t.append(_fn("note", "나중에 보고서에 남길 관찰 메모.", {"text": {"type": "string"}}, ["text"]))
        t.append(_fn("finish", "테스트를 끝내고 최종 판정과 요약을 남긴다.",
                     {"verdict": {"type": "string", "enum": VERDICTS[self.mode]},
                      "summary": {"type": "string", "description": "무엇을 했고 무엇을 확인했는지, 문제와 근거"}},
                     ["verdict", "summary"]))
        return t

    # ---------- 실행 ----------
    def execute(self, name: str, args: dict) -> ToolResult:
        fn = getattr(self, "t_" + name, None)
        if not fn:
            return ToolResult(f"오류: 없는 도구 '{name}'")
        try:
            r = fn(**(args or {}))
        except TypeError as e:
            return ToolResult(f"오류: 인자가 잘못됨 ({e}). 스키마를 확인하세요.")
        except Exception as e:
            return ToolResult(f"오류: {type(e).__name__}: {e}")
        alert = self._alerts()
        if alert and not r.done:
            r.text += "\n\n" + alert
        return r

    def _alerts(self) -> str:
        """새로 생긴 크래시/ANR/재부팅을 매 행동 결과에 덧붙인다 (사람 테스터가 팝업을 보는 것처럼)."""
        errs = self.s.log.scan_errors(self.alert_mark, context=2, limit=5)
        self.alert_mark = self.s.log.mark()
        serious = [e for e in errs if e["type"] in ("APP_CRASH", "ANR", "NATIVE_CRASH", "SYSTEM_RESTART", "ADB_DISCONNECT")]
        if not serious:
            return ""
        msg = "⚠ 새 오류 로그 감지:\n" + "\n".join(f"- {e['type']}: {e['line'][:200]}" for e in serious)
        self.warnings.append(msg.splitlines()[0] + " " + serious[0]["type"])
        return msg

    def _trace(self, names: list, ff: dict | None = None) -> str:
        """방금 누른 키를 앱이 어떻게 처리했고 어느 채널로 튜닝됐는지 logcat 으로 확인한다."""
        if not (self.rx_app or self.rx_tune):
            return ""
        time.sleep(0.5)  # logcat 파일에 기록될 시간
        app_keys, tunes = [], []
        for line in self.s.log.read_since(self.step_mark).splitlines():
            if self.rx_app:
                m = self.rx_app.search(line)
                if m and not m.group(1).isdigit():  # 숫자 keycode 줄은 빼고 이름만
                    app_keys.append(m.group(1))
            if self.rx_tune:
                m = self.rx_tune.search(line)
                if m:
                    num = m.group(1).lstrip("0") or "0"
                    tunes.append(f"{num} {m.group(2) if m.lastindex and m.lastindex >= 2 else ''}".strip())
        out = []
        if self.rx_app:
            out.append("앱이 받은 키: " + (" ".join(app_keys) if app_keys else "(로그 없음)"))
            if "NONE" in app_keys:
                out.append("⚠ 앱이 키를 처리하지 않음(NONE): 이 키는 이 STB 앱에서 아무 동작도 하지 않았다")
        if self.rx_tune:
            for t in tunes:
                if not self.channels or self.channels[-1] != t:
                    self.channels.append(t)
            if tunes:
                out.append("채널 튜닝: " + " → ".join(tunes))
            elif any(n in CHANNEL_KEYS for n in names):
                out.append("⚠ 채널 튜닝 로그 없음: 채널이 바뀌지 않았다")
            if self.channels:
                prev = f", 직전 채널: {self.channels[-2]}" if len(self.channels) > 1 else ""
                out.append(f"현재 채널(로그 기준): {self.channels[-1]}{prev}")
        if ff is not None:
            if ff["ms"] is None:
                out.append(f"⚠ 첫 화면(I-frame) 표시 로그가 {ff['waited']:.0f}초 안에 나오지 않음: 영상이 나오지 않았을 수 있다")
            else:
                out.append(f"첫 화면 표시: 튜닝 후 {ff['ms']} ms (키 입력 {ff['waited']}초 뒤 로그 확인, "
                           f"캡처 지연 {self.cfg['hdmi'].get('capture_latency_sec', 0)}초 보정 후 캡처)")
        self.warnings += [l for l in out if l.startswith("⚠")]
        return "[로그로 확인]\n" + "\n".join(out)

    def _capture(self, tag: str) -> tuple:
        f = self.s.screen.grab(tag)
        if not f:
            return None, "화면 캡처 실패 (HDMI 신호 없음?)"
        self.last_image = f.path
        return f.path, self.s.screen.describe(f)

    def _mark_step(self):
        self.step_mark = self.s.log.mark()

    # --- 입력 ---
    def t_press_keys(self, keys=None, interval_sec=0.8, wait_after_sec=2.0, long_press=False, **_):
        if isinstance(keys, str):
            keys = [k for k in keys.replace(",", " ").split() if k]
        if not keys:
            return ToolResult("오류: keys 가 비어 있음")
        if len(keys) > 30:
            return ToolResult("오류: 한 번에 30개까지만 누를 수 있음")
        self._mark_step()
        names = [keymod.normalize(k) for k in keys]
        last_mark = self.step_mark
        for i, name in enumerate(names):
            last_mark = self.s.log.mark()  # 마지막 키 직전 위치 (채널 전환 대기 기준)
            self.s.input.press(name, long_press and len(names) == 1)
            if i < len(names) - 1:
                time.sleep(max(0.2, float(interval_sec)))
        ff = self._wait_first_frame(names, last_mark)
        if ff is None:  # 채널 키가 아니면 지정한 시간만큼 기다린다
            time.sleep(max(0.0, min(float(wait_after_sec), 30)))
        img, desc = self._capture("after_" + names[-1])
        text = f"누름: {' '.join(names)}. 현재 화면: {desc}"
        trace = self._trace(names, ff)
        return ToolResult(text + ("\n" + trace if trace else ""), img)

    def _wait_first_frame(self, names: list, since: int):
        """채널 키를 눌렀으면 첫 I-frame 표시 로그가 나올 때까지 기다린다.
        채널 키가 아니거나 패턴이 없으면 None, 아니면 {"ms": 튜닝~첫 화면(ms) | None, "waited": 초}."""
        if not self.rx_first_frame or not any(n in CHANNEL_KEYS for n in names):
            return None
        m, waited = self.s.log.wait_for(self.rx_first_frame, since, self.first_frame_timeout)
        if m:
            time.sleep(float(self.cfg["hdmi"].get("capture_latency_sec", 0)))  # 캡처 경로 지연만큼
        return {"ms": int(m.group(1)) if m and m.lastindex else (0 if m else None), "waited": waited}

    def t_input_text(self, text="", **_):
        self._mark_step()
        self.s.adb.text(text)
        time.sleep(1.0)
        img, desc = self._capture("text")
        return ToolResult(f"입력함: {text!r}. 현재 화면: {desc}", img)

    def t_press_and_measure(self, key="", timeout_sec=10, **_):
        name = keymod.normalize(key)
        ref = self.s.screen.grab("before_" + name)
        if not ref:
            return ToolResult("화면 캡처 실패로 측정 불가")
        self._mark_step()
        self.s.input.press(name)
        m = self.s.screen.wait_change(ref, float(timeout_sec))
        ff = self._wait_first_frame([name], self.step_mark)
        img, desc = self._capture("measured_" + name)
        trace = self._trace([name], ff)
        if m["changed"]:
            txt = f"{name}: {m['sec']}초 후 화면 바뀜 (중간 검은 화면 {'있음' if m['saw_black'] else '없음'}). {desc}"
        else:
            txt = f"{name}: {timeout_sec}초 안에 화면이 바뀌지 않음 (검은 화면 {'계속' if m['saw_black'] else '없음'}). {desc}"
        return ToolResult(txt + ("\n" + trace if trace else ""), img)

    # --- 관찰 ---
    def t_look(self, **_):
        img, desc = self._capture("look")
        try:
            focus = self.s.adb.focus()
        except Exception:
            focus = "(포커스 조회 실패)"
        return ToolResult(f"{desc}\n포커스: {focus}", img)

    def t_wait(self, seconds=1, look=False, **_):
        seconds = max(0.0, min(float(seconds), 600))
        time.sleep(seconds)
        if look:
            img, desc = self._capture("wait")
            return ToolResult(f"{seconds:.0f}초 기다림. 현재 화면: {desc}", img)
        return ToolResult(f"{seconds:.0f}초 기다림")

    def t_check_video(self, seconds=5, **_):
        seconds = max(2.0, min(float(seconds), 60))
        r = self.s.screen.analyze(seconds)
        if not r.get("ok"):
            return ToolResult(r.get("error", "분석 실패"))
        self.last_image = r.get("frame")
        verdict = []
        if r["black_ratio"] >= 0.8:
            verdict.append("거의 검은 화면")
        elif r["black_ratio"] > 0:
            verdict.append(f"검은 프레임 {int(r['black_ratio'] * 100)}%")
        if r["all_still"]:
            verdict.append("움직임 없음 (메뉴/정지 화면이 아니라면 영상 멈춤 의심)")
        elif r["longest_still_sec"] >= 2:
            verdict.append(f"{r['longest_still_sec']}초 멈춘 구간 있음")
        else:
            verdict.append("영상 움직임 정상")
        data = {k: r[k] for k in ("samples", "seconds", "black_ratio", "motion_avg", "longest_still_sec", "brightness")}
        return ToolResult(f"{', '.join(verdict)}\n{json.dumps(data, ensure_ascii=False)}", r.get("frame"))

    def t_get_ui(self, **_):
        return ToolResult(f"포커스:\n{self.s.adb.focus()}\n\n화면 요소:\n{self.s.adb.ui_summary()}")

    def t_read_log(self, pattern="", lines=60, since_test_start=False, **_):
        lines = max(1, min(int(lines), 200))
        since = 0 if since_test_start else self.step_mark
        out = self.s.log.tail(lines, pattern, since)
        return ToolResult(out[-12000:] or "(해당 로그 없음)")

    def t_check_errors(self, **_):
        errs = self.s.log.scan_errors(self.errors_mark)
        self.errors_mark = self.s.log.mark()
        parts = []
        if self.s.rebooted_since_start():
            parts.append("⚠ STB 가 테스트 시작 이후 재부팅됨 (uptime 감소)")
        if not errs:
            parts.append("새 오류 로그 없음")
        for e in errs:
            parts.append(f"[{e['type']}]\n{e['excerpt'][:1500]}")
        return ToolResult("\n\n".join(parts))

    def t_device_info(self, **_):
        info = dict(self.s.report.device)
        info["uptime_sec"] = self.s.adb.uptime()
        return ToolResult(json.dumps(info, ensure_ascii=False, indent=1))

    def t_adb_shell(self, command="", **_):
        if not self.cfg["agent"].get("allow_shell", True):
            return ToolResult("adb_shell 이 설정에서 꺼져 있음")
        if DANGEROUS_SHELL.search(command):
            return ToolResult("차단됨: 장치를 바꾸거나 지우는 명령은 실행할 수 없음")
        out = self.s.adb.shell(command, 30)
        return ToolResult(out[-8000:] or "(출력 없음)")

    # --- 기록 ---
    def t_record_result(self, step="", result="", evidence="", confirm=False, **_):
        result = result.upper()
        if self.current_step is not None:
            if not self.current_step:
                return ToolResult("기록하지 않음: 아직 단계가 시작되지 않았다 (사전 조건 확인 중).")
            step = self.current_step  # 단계 모드: 지금 단계 이름으로 기록
        if result == "PASS" and self.warnings and not confirm:
            w = "\n".join(f"- {x}" for x in self.warnings[-5:])
            return ToolResult(
                f"기록하지 않음: 이 단계를 하는 동안 아래 경고가 있었다.\n{w}\n"
                "시나리오의 기대 결과와 다시 비교하라. 기대와 다르면 FAIL 로 기록하고, "
                "그래도 PASS 가 맞다면 근거를 evidence 에 쓰고 confirm=true 로 다시 호출하라.")
        if confirm and self.warnings:
            evidence += " (경고 확인 후 PASS: " + "; ".join(self.warnings[-3:]) + ")"
        self.s.report.add_result(step, result, evidence, self.last_image)
        self.warnings = []
        return ToolResult(f"기록함: {step} = {result}")

    def t_report_bug(self, title="", severity="major", description="", **_):
        errs = self.s.log.scan_errors(self.step_mark, context=12, limit=5)
        log = "\n\n".join(e["excerpt"] for e in errs) or self.s.log.tail(40, "", self.step_mark)
        self.s.report.add_bug(title, severity, description, self.last_image, log)
        return ToolResult(f"버그 보고함: {title}")

    def t_note(self, text="", **_):
        self.s.report.note(text)
        return ToolResult("메모함")

    def t_finish(self, verdict="", summary="", **_):
        verdict = (verdict or "").upper()
        if verdict not in VERDICTS[self.mode]:
            return ToolResult(f"오류: verdict 는 {VERDICTS[self.mode]} 중 하나여야 함")
        return ToolResult(summary, done=True, verdict=verdict)
