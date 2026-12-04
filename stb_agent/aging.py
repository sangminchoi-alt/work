"""에이징 테스트: 반복 조작은 규칙대로 빠르게 돌리고, 이상이 생겼을 때만 LLM 이 화면과 로그를 분석한다.

수천 회 반복에 매번 LLM 을 부르면 느리고 비싸므로, 정상 회차에는 측정값만 기록한다.
"""
from __future__ import annotations

import csv
import json
import re
import statistics
import time

from . import keys as keymod
from .llm import LLMError, _balanced_objects, _loads_loose, image_part
from .prompts import TRIAGE
from .report import send_slack

SERIOUS = ("APP_CRASH", "ANR", "NATIVE_CRASH", "SYSTEM_RESTART")


class AgingRunner:
    def __init__(self, session, llm, action: str, keys: list, count: int, interval: float,
                 settle: float, check_sec: float, expect_motion: bool, stop_on_anomaly: bool,
                 boot_timeout: float = 600):
        self.s = session
        self.llm = llm
        self.action = action
        self.keys = [keymod.normalize(k) for k in keys]
        self.count = count
        self.interval = interval
        self.settle = settle
        self.check_sec = check_sec
        self.expect_motion = expect_motion
        self.stop_on_anomaly = stop_on_anomaly
        self.boot_timeout = boot_timeout
        self.rows: list = []
        self.anomalies: list = []
        self.slack_sent = 0
        self.last_types: tuple = ()
        kt = session.cfg["log"].get("key_trace") or {}
        self.rx_first_frame = re.compile(kt["first_frame"]) if kt.get("first_frame") else None
        self.first_frame_timeout = float(session.cfg["log"].get("first_frame_timeout", 10))

    def describe(self) -> str:
        if self.action == "reboot":
            return f"adb reboot 반복 {self.count}회 (부팅 후 {self.settle}초 대기 뒤 영상 확인)"
        return (f"키 {' '.join(self.keys)} 반복 {self.count}회, 간격 {self.interval}초, "
                f"키 후 {self.settle}초 대기 뒤 {self.check_sec}초 영상 확인")

    # ---------------- 한 회차 ----------------
    def _iteration(self, i: int) -> dict:
        s = self.s
        mark = s.log.mark()
        up_before = s.adb.uptime()
        row = {"iter": i, "time": time.strftime("%H:%M:%S"), "change_sec": "", "first_frame_ms": "",
               "boot_sec": "", "_mark": mark}
        found = []

        if self.action == "reboot":
            s.adb.run(["reboot"], timeout=20)
            time.sleep(15)
            boot = s.adb.wait_boot_completed(self.boot_timeout)
            if boot is None:
                found.append(("BOOT_TIMEOUT", f"{self.boot_timeout}초 안에 부팅 완료되지 않음"))
            else:
                row["boot_sec"] = round(boot + 15, 1)
            time.sleep(self.settle)
        else:
            ref = None if (self.rx_first_frame and self.action == "zap") else s.screen._read(timeout=3)
            last_mark = mark
            for j, k in enumerate(self.keys):
                last_mark = s.log.mark()
                s.input.press(k)
                if j < len(self.keys) - 1:
                    time.sleep(0.8)
            if self.rx_first_frame and self.action == "zap":
                # 첫 I-frame 표시 로그가 나오면 화면이 나온 것으로 본다
                m, waited = s.log.wait_for(self.rx_first_frame, last_mark, self.first_frame_timeout)
                if m:
                    row["change_sec"] = waited
                    row["first_frame_ms"] = int(m.group(1)) if m.lastindex else ""
                    time.sleep(float(s.cfg["hdmi"].get("capture_latency_sec", 0)))  # 캡처 경로 지연만큼
                else:
                    found.append(("NO_FIRST_FRAME", f"{self.first_frame_timeout:.0f}초 안에 첫 화면 표시 로그 없음"))
            elif ref is not None and self.action == "zap":
                m = s.screen.wait_change(ref, timeout=max(self.settle, 8))
                row["change_sec"] = m["sec"] if m["changed"] else ""
                if not m["changed"]:
                    found.append(("NO_CHANGE", "키 입력 후 화면이 바뀌지 않음"))
            time.sleep(self.settle)

        video = s.screen.analyze(self.check_sec, save=False)
        row.update({k: video.get(k, "") for k in ("black_ratio", "motion_avg", "longest_still_sec", "brightness")})
        if not video.get("ok"):
            found.append(("NO_SIGNAL", video.get("error", "")))
        else:
            if video["black_ratio"] >= 0.8:
                found.append(("BLACK_SCREEN", f"검은 프레임 {int(video['black_ratio'] * 100)}%"))
            elif self.expect_motion and video["all_still"]:
                found.append(("VIDEO_FREEZE", f"{video['seconds']}초 동안 움직임 없음"))

        errs = s.log.scan_errors(mark)
        for e in errs:
            if e["type"] in SERIOUS or (e["type"] == "ADB_DISCONNECT" and self.action != "reboot"):
                found.append((e["type"], e["line"][:200]))
        if self.action != "reboot":
            up_after = s.adb.uptime()
            if up_before and up_after is not None and up_after + 5 < up_before:
                found.append(("UNEXPECTED_REBOOT", f"uptime {up_before:.0f}s -> {up_after:.0f}s"))

        row["errors"] = ",".join(sorted({e["type"] for e in errs}))
        row["anomalies"] = ",".join(t for t, _ in found)
        row["_video"] = video
        row["_found"] = found
        row["_errs"] = errs
        return row

    # ---------------- 이상 처리 ----------------
    def _handle_anomaly(self, row: dict):
        s = self.s
        f = s.screen.grab(f"iter{row['iter']:05d}_anomaly")
        img = f.path if f else None
        log = "\n\n".join(e["excerpt"] for e in row["_errs"])[-6000:] or s.log.tail(40, "", row["_mark"])
        detected = "; ".join(f"{t}: {d}" for t, d in row["_found"])
        video = {k: row["_video"].get(k) for k in ("black_ratio", "motion_avg", "longest_still_sec", "brightness")}

        triage = self._triage(row["iter"], detected, video, log, img)
        title = f"[{row['iter']}회차] " + (triage.get("summary") if triage else detected)[:120]
        desc = f"동작: {self.describe()}\n자동 감지: {detected}\n영상: {json.dumps(video, ensure_ascii=False)}"
        severity = "critical" if any(t in ("UNEXPECTED_REBOOT", "BOOT_TIMEOUT", "SYSTEM_RESTART", "NATIVE_CRASH")
                                     for t, _ in row["_found"]) else "major"
        if triage:
            severity = triage.get("severity", severity)
            desc += (f"\n\nLLM 분석: {triage.get('category')} — {triage.get('summary')}"
                     f"\n원인 후보: {triage.get('likely_cause')}\n다음 확인: {triage.get('next_check')}")
            if triage.get("category") == "false_alarm":
                severity = "minor"
        s.report.add_bug(title, severity, desc, img, log)
        self.anomalies.append({"iter": row["iter"], "types": [t for t, _ in row["_found"]],
                               "triage": triage.get("category") if triage else ""})

        sl = s.cfg["slack"]
        if sl.get("enabled") and sl.get("webhook") and not s.mock and self.slack_sent < 20:
            self.slack_sent += 1
            d = s.report.device
            send_slack(sl["webhook"], f":warning: *에이징 이상* {d.get('model')} {d.get('version')}\n{title}\n{detected}")

    def _triage(self, it: int, detected: str, video: dict, log: str, img: str | None) -> dict:
        if not self.llm:
            return {}
        text = TRIAGE.format(action=self.describe(), iteration=it, detected=detected,
                             video=json.dumps(video, ensure_ascii=False), log=log[-5000:])
        content = [{"type": "text", "text": text}] + ([image_part(img)] if img else [])
        try:
            r = self.llm.chat([{"role": "user", "content": content}])
        except LLMError as e:
            self.s.report.note(f"{it}회차 LLM 분석 실패: {e}")
            return {}
        for obj in _balanced_objects(r["content"]):
            d = _loads_loose(obj)
            if isinstance(d, dict) and "category" in d:
                return d
        return {"category": "other", "summary": r["content"][:200]}

    # ---------------- 전체 ----------------
    def run(self) -> str:
        s = self.s
        csv_path = s.report.dir / "aging.csv"
        fields = ["iter", "time", "change_sec", "first_frame_ms", "boot_sec", "black_ratio", "motion_avg",
                  "longest_still_sec", "brightness", "errors", "anomalies"]
        print(f"에이징 시작: {self.describe()}")
        stopped = ""
        with open(csv_path, "w", newline="", encoding="utf-8") as fcsv:
            w = csv.DictWriter(fcsv, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            try:
                for i in range(1, self.count + 1):
                    t0 = time.time()
                    row = self._iteration(i)
                    w.writerow(row)
                    fcsv.flush()
                    self.rows.append({k: row[k] for k in fields})
                    status = row["anomalies"] or "OK"
                    print(f"[{row['time']}] {i}/{self.count} change={row['change_sec']}s ff={row['first_frame_ms']}ms "
                          f"black={row.get('black_ratio')} motion={row.get('motion_avg')} -> {status}", flush=True)
                    types = tuple(sorted(t for t, _ in row["_found"]))
                    if types and types == self.last_types:
                        # 같은 이상이 이어지는 중: 새 버그로 올리지 않고 회차만 기록
                        self.anomalies.append({"iter": i, "types": list(types), "triage": "continued"})
                        s.report.note(f"{i}회차: 이전 회차와 같은 이상 계속 ({', '.join(types)})")
                    elif types:
                        self._handle_anomaly(row)
                    self.last_types = types
                    if types:
                        if self.stop_on_anomaly:
                            stopped = f"{i}회차 이상으로 중단"
                            break
                    rest = self.interval - (time.time() - t0)
                    if rest > 0 and i < self.count:
                        time.sleep(rest)
            except KeyboardInterrupt:
                stopped = f"사용자 중단 ({len(self.rows)}회 완료)"

        done = len(self.rows)
        changes = [r["change_sec"] for r in self.rows if isinstance(r["change_sec"], (int, float))]
        boots = [r["boot_sec"] for r in self.rows if isinstance(r["boot_sec"], (int, float))]
        by_type: dict = {}
        for a in self.anomalies:
            for t in a["types"]:
                by_type[t] = by_type.get(t, 0) + 1
        lines = [f"- 동작: {self.describe()}", f"- 완료 {done}/{self.count}회" + (f" — {stopped}" if stopped else ""),
                 f"- 이상 회차: {len(self.anomalies)}회 " + (json.dumps(by_type, ensure_ascii=False) if by_type else "")]
        if changes:
            q = statistics.quantiles(changes, n=20) if len(changes) >= 2 else [changes[0]] * 19
            lines.append(f"- 키~첫 화면 시간: 평균 {statistics.mean(changes):.2f}s, 중앙 {statistics.median(changes):.2f}s, "
                         f"p95 {q[18]:.2f}s, 최대 {max(changes):.2f}s (n={len(changes)})")
        ffs = [r["first_frame_ms"] for r in self.rows if isinstance(r["first_frame_ms"], int)]
        if ffs:
            lines.append(f"- 튜닝~첫 화면(로그): 평균 {statistics.mean(ffs):.0f}ms, 중앙 {statistics.median(ffs):.0f}ms, "
                         f"최대 {max(ffs)}ms (n={len(ffs)})")
        if boots:
            lines.append(f"- 부팅 시간: 평균 {statistics.mean(boots):.1f}s, 최대 {max(boots):.1f}s (n={len(boots)})")
        lines.append(f"- 회차별 측정값: `aging.csv`")
        s.report.extra_sections.append(("에이징 통계", "\n".join(lines)))
        real = [a for a in self.anomalies if a["triage"] != "false_alarm"]
        verdict = "FAIL" if real else ("PASS" if done == self.count else "INCOMPLETE")
        s.report.finish(verdict, "\n".join(lines))
        return verdict
