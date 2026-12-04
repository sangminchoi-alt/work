"""LLM 주도 테스트 루프 (scenario / explore / repro).

scenario 모드는 시나리오를 번호 단계로 나눠 한 단계씩 모델에게 준다. 단계 결과가 기록되어야 다음 단계로
넘어가고, 최종 판정은 모델 말이 아니라 기록된 단계 결과와 자동 로그 검사로 정한다.
(작은 로컬 모델은 긴 시나리오를 통째로 주면 단계를 건너뛰거나 기록 없이 끝내는 일이 잦다.)
"""
from __future__ import annotations

import re

from .llm import LLMClient, LLMError, compact, json_mode_tool_prompt, prune_images
from .prompts import system_prompt
from .tools import Toolbox

SERIOUS = ("APP_CRASH", "ANR", "NATIVE_CRASH", "SYSTEM_RESTART")


def parse_steps(task: str) -> list:
    """'1. ...' 형태의 번호 단계를 뽑는다. 다음 번호 전까지의 줄(기대 결과 등)은 그 단계에 붙인다."""
    steps, cur = [], None
    for line in task.splitlines():
        m = re.match(r"^\s{0,3}(\d+)\s*[.)]\s+(.*)", line)
        if m:
            cur = {"no": int(m.group(1)), "title": m.group(2).strip(), "text": [line.strip()]}
            steps.append(cur)
        elif cur is not None and line.strip():
            if not line.startswith((" ", "\t", "-")) and line.lstrip().startswith("#"):
                cur = None  # 다음 섹션 제목
                continue
            cur["text"].append(line.strip())
    for s in steps:
        s["text"] = "\n".join(s["text"])
        s["label"] = f"{s['no']}. {s['title'][:40]}"
    return steps


class Agent:
    def __init__(self, session, llm: LLMClient, mode: str, task: str,
                 max_steps: int | None = None, attempts: int = 5, step_budget: int = 10):
        self.s = session
        self.llm = llm
        self.mode = mode
        self.task = task
        cfg = session.cfg
        self.max_steps = max_steps or cfg["agent"]["max_steps"]
        self.step_budget = step_budget
        self.keep_images = cfg["llm"]["keep_images"]
        self.max_messages = cfg["llm"]["max_messages"]
        self.tools = Toolbox(session, mode)
        self.steps = parse_steps(task) if mode == "scenario" else []
        specs = self.tools.specs()
        if self.steps:
            # 단계 모드에서는 끝내는 시점을 코드가 정한다
            specs = [t for t in specs if t["function"]["name"] != "finish"]
        self.specs = specs
        self.allowed = {t["function"]["name"] for t in specs}
        sys = system_prompt(mode, task, budget=self.max_steps, attempts=attempts, stepwise=bool(self.steps))
        if llm.tool_mode == "json":
            sys += "\n\n" + json_mode_tool_prompt(self.specs)
        first = ("테스트를 시작한다. 먼저 look 으로 현재 화면을 확인하고, 사전 조건이 있으면 맞춰라. "
                 "사전 조건을 맞추는 동안에는 record_result 를 호출하지 않는다.") if self.steps else \
            "테스트를 시작한다. 먼저 look 으로 현재 화면을 확인하라."
        self.messages = [{"role": "system", "content": sys}, {"role": "user", "content": first}]
        self.n = 0  # 전체 행동 수
        if self.steps:
            self.tools.current_step = ""  # 단계 모드, 아직 시작 전

    def _say(self, text: str):
        """user 메시지를 붙인다. 직전도 user 면 합친다 (user 가 연달아 오면 거부하는 템플릿이 있다)."""
        last = self.messages[-1]
        if last.get("role") == "user":
            if isinstance(last["content"], list):
                last["content"].append({"type": "text", "text": text})
            else:
                last["content"] = f"{last['content']}\n\n{text}"
        else:
            self.messages.append({"role": "user", "content": text})

    def _turn(self) -> list:
        """LLM 한 번 호출하고 도구를 실행한다. [(name, ToolResult)] 를 돌려준다. 도구 호출이 없으면 []."""
        prune_images(self.messages, self.keep_images)
        self.messages = compact(self.messages, self.max_messages, self.s.report.progress_note())
        r = self.llm.chat(self.messages, self.specs)
        self.messages.append(r["message"])
        thought = re.sub(r"<tool_call>.*?</tool_call>", "", r["content"], flags=re.S).strip()
        if thought:
            print(f"  💭 {thought[:300]}", flush=True)
        out, results = [], []
        for call in r["tool_calls"]:
            self.n += 1
            if call["name"] not in self.allowed:
                from .tools import ToolResult
                res = ToolResult(f"오류: 지금은 '{call['name']}' 도구를 쓸 수 없다. "
                                 + ("단계 결과는 record_result 로 기록한다." if self.steps else ""))
            else:
                res = self.tools.execute(call["name"], call["arguments"])
            self.s.report.log_step(self.n, call["name"], call["arguments"], res.text, res.image, thought)
            results.append((call, res.text, res.image))
            out.append((call["name"], res))
            if res.done:
                break
        if results:
            self.messages.extend(self.llm.pack_results(results, r.get("text_mode", False)))
        return out

    # ---------------- 자유 모드 (explore / repro / 번호 없는 시나리오) ----------------
    def _run_free(self) -> tuple:
        nudges, warned = 0, False
        while self.n < self.max_steps:
            if not warned and self.max_steps - self.n <= 5:
                warned = True
                self._say("행동 예산이 5번 남았다. 마무리하고 finish 를 호출하라.")
            out = self._turn()
            if not out:
                nudges += 1
                if nudges > 3:
                    return "BLOCKED", "모델이 도구를 호출하지 않아 중단"
                self._say("도구를 호출해서 다음 행동을 하라. 끝났다면 finish 를 호출하라.")
                continue
            nudges = 0
            for name, res in out:
                if res.done:
                    return res.verdict, res.text
        return "BLOCKED", f"행동 예산({self.max_steps}) 소진으로 중단"

    # ---------------- 단계 모드 (번호 시나리오) ----------------
    def _run_steps(self) -> tuple:
        report = self.s.report
        # 사전 조건: 화면 확인 정도만 (최대 4 행동)
        for _ in range(4):
            out = self._turn()
            if not out or any(n in ("press_keys", "look") for n, _ in out):
                break
        for i, st in enumerate(self.steps):
            if self.n >= self.max_steps:
                report.add_result(st["label"], "BLOCKED", "전체 행동 예산 소진")
                continue
            before = len(report.results)
            self.tools.current_step = st["label"]
            self.tools.warnings = []
            self._say(f"[단계 {i + 1}/{len(self.steps)}] 이제 이 단계만 수행한다:\n{st['text']}\n"
                      "필요한 키를 누르고 결과를 확인한 뒤 record_result 로 이 단계의 판정을 기록하라. "
                      "다른 단계는 아직 하지 않는다.")
            used, nudges = 0, 0
            while len(report.results) == before and used < self.step_budget and self.n < self.max_steps:
                out = self._turn()
                if not out:
                    nudges += 1
                    if nudges > 2:
                        break
                    self._say("도구를 호출하라. 이 단계를 확인했으면 record_result 로 기록하라.")
                    continue
                used += len(out)
                if used == self.step_budget - 2 and len(report.results) == before:
                    self._say("이 단계의 행동 예산이 거의 끝났다. 지금 확인한 것으로 record_result 를 호출하라.")
            if len(report.results) == before:
                report.add_result(st["label"], "BLOCKED", f"{used}번 행동 안에 판정을 기록하지 못함")
                self._say(f"단계 {i + 1} 은 BLOCKED 로 기록했다.")
        self.tools.current_step = None
        res = list(report.results)
        counts = {k: sum(1 for r in res if r["result"] == k) for k in ("PASS", "FAIL", "BLOCKED", "SKIP")}
        verdict = "FAIL" if counts["FAIL"] else ("BLOCKED" if counts["BLOCKED"] else "PASS")
        summary = (f"{len(self.steps)}단계 중 PASS {counts['PASS']}, FAIL {counts['FAIL']}, "
                   f"BLOCKED {counts['BLOCKED']}, SKIP {counts['SKIP']}.")
        for r in res:
            if r["result"] in ("FAIL", "BLOCKED"):
                summary += f"\n- {r['step']}: {r['result']} — {r['evidence']}"
        return verdict, summary

    # ---------------- 공통 ----------------
    def run(self) -> str:
        report = self.s.report
        try:
            verdict, summary = self._run_steps() if self.steps else self._run_free()
        except LLMError as e:
            report.note(f"LLM 호출 실패: {e}")
            verdict, summary = "BLOCKED", f"LLM 호출 실패로 중단: {e}"

        # 모델 말과 상관없이 테스트 전체 로그를 직접 검사한다
        errs = [e for e in self.s.log.scan_errors(0, limit=20) if e["type"] in SERIOUS]
        rebooted = self.s.rebooted_since_start()
        found = [f"{e['type']}: {e['line'][:150]}" for e in errs] + (["STB 재부팅됨 (uptime 감소)"] if rebooted else [])
        if self.mode == "scenario":
            report.add_result("자동 로그 검사 (크래시/ANR/재부팅)", "FAIL" if found else "PASS",
                              "; ".join(found) if found else "테스트 전체 logcat 에서 크래시/ANR/재부팅 없음")
        if found:
            report.note("자동 로그 검사에서 발견: " + "; ".join(found))
            if verdict in ("PASS", "NO_ISSUE"):
                summary += "\n(자동 로그 검사에서 크래시/ANR/재부팅이 발견되어 판정을 바꿈)"
                verdict = "FAIL" if self.mode == "scenario" else "ISSUES_FOUND"

        if self.mode == "scenario" and verdict == "PASS":
            if any(x["result"] == "FAIL" for x in report.results):
                summary += "\n(기록된 단계 중 FAIL 이 있어 최종 판정을 FAIL 로 바꿈)"
                verdict = "FAIL"
            elif not self.steps and len(report.results) <= 1:
                summary += "\n(단계 판정이 하나도 기록되지 않아 PASS 로 볼 수 없음)"
                verdict = "BLOCKED"
        if self.mode == "explore" and verdict == "NO_ISSUE" and report.bugs:
            verdict = "ISSUES_FOUND"
        report.finish(verdict or "BLOCKED", summary)
        u = self.llm.usage
        report.note(f"LLM 호출 {u['calls']}회, 토큰 입력 {u['prompt_tokens']} / 출력 {u['completion_tokens']}")
        return report.verdict
