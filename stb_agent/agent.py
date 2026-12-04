"""LLM 주도 테스트 루프 (scenario / explore / repro)."""
from __future__ import annotations

import re

from .llm import LLMClient, LLMError, compact, json_mode_tool_prompt, prune_images
from .prompts import system_prompt
from .tools import Toolbox


class Agent:
    def __init__(self, session, llm: LLMClient, mode: str, task: str,
                 max_steps: int | None = None, attempts: int = 5):
        self.s = session
        self.llm = llm
        self.mode = mode
        self.task = task
        cfg = session.cfg
        self.max_steps = max_steps or cfg["agent"]["max_steps"]
        self.keep_images = cfg["llm"]["keep_images"]
        self.max_messages = cfg["llm"]["max_messages"]
        self.tools = Toolbox(session, mode)
        self.specs = self.tools.specs()
        sys = system_prompt(mode, task, budget=self.max_steps, attempts=attempts)
        if llm.tool_mode == "json":
            sys += "\n\n" + json_mode_tool_prompt(self.specs)
        self.messages = [
            {"role": "system", "content": sys},
            {"role": "user", "content": "테스트를 시작한다. 먼저 look 으로 현재 화면을 확인하라."},
        ]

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

    def run(self) -> str:
        report = self.s.report
        step, nudges, verdict, summary, warned = 0, 0, "", "", False
        while step < self.max_steps:
            prune_images(self.messages, self.keep_images)
            self.messages = compact(self.messages, self.max_messages, report.progress_note())
            if not warned and self.max_steps - step <= 5:
                warned = True
                self._say("행동 예산이 5번 남았다. 마무리하고 finish 를 호출하라.")
            try:
                r = self.llm.chat(self.messages, self.specs)
            except LLMError as e:
                report.note(f"LLM 호출 실패: {e}")
                verdict, summary = "BLOCKED", f"LLM 호출 실패로 중단: {e}"
                break
            self.messages.append(r["message"])
            thought = re.sub(r"<tool_call>.*?</tool_call>", "", r["content"], flags=re.S).strip()
            if thought:
                print(f"  💭 {thought[:300]}", flush=True)

            if not r["tool_calls"]:
                nudges += 1
                if nudges > 3:
                    verdict, summary = "BLOCKED", "모델이 도구를 호출하지 않아 중단"
                    break
                self._say("도구를 호출해서 다음 행동을 하라. 끝났다면 finish 를 호출하라.")
                continue
            nudges = 0

            results, done = [], False
            for call in r["tool_calls"]:
                step += 1
                res = self.tools.execute(call["name"], call["arguments"])
                report.log_step(step, call["name"], call["arguments"], res.text, res.image, thought)
                results.append((call, res.text, res.image))
                if res.done:
                    verdict, summary, done = res.verdict, res.text, True
                    break
            self.messages.extend(self.llm.pack_results(results, r.get("text_mode", False)))
            if done:
                break
        else:
            verdict, summary = "BLOCKED", f"행동 예산({self.max_steps}) 소진으로 중단"

        # 시나리오 모드: 모델이 PASS 라고 해도 기록된 단계에 FAIL 이 있으면 FAIL
        if self.mode == "scenario" and verdict == "PASS":
            if any(x["result"] == "FAIL" for x in report.results):
                summary += "\n(기록된 단계 중 FAIL 이 있어 최종 판정을 FAIL 로 바꿈)"
                verdict = "FAIL"
        if self.mode == "explore" and verdict == "NO_ISSUE" and report.bugs:
            verdict = "ISSUES_FOUND"
        report.finish(verdict or "BLOCKED", summary)
        u = self.llm.usage
        report.note(f"LLM 호출 {u['calls']}회, 토큰 입력 {u['prompt_tokens']} / 출력 {u['completion_tokens']}")
        return report.verdict
