"""실행 기록과 결과 보고서 (steps.jsonl, report.md, report.html, Slack)."""
from __future__ import annotations

import html
import json
import os
import time
import urllib.request
from pathlib import Path


class RunReport:
    def __init__(self, run_dir: Path, mode: str, task: str):
        self.dir = Path(run_dir)
        self.frames = self.dir / "frames"
        self.frames.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.task = task
        self.device: dict = {}
        self.started = time.time()
        self.ended: float | None = None
        self.steps: list = []         # 에이전트 행동 기록
        self.results: list = []       # 시나리오 단계별 판정
        self.bugs: list = []          # 발견한 문제
        self.notes: list = []
        self.verdict = "INCOMPLETE"
        self.summary = ""
        self.extra_sections: list = []  # [(제목, markdown)]
        self._jsonl = open(self.dir / "steps.jsonl", "a", encoding="utf-8")

    # ---- 기록 ----
    def _event(self, kind: str, **data):
        data = {"t": time.strftime("%H:%M:%S"), "kind": kind, **data}
        self._jsonl.write(json.dumps(data, ensure_ascii=False) + "\n")
        self._jsonl.flush()
        return data

    def log_step(self, n: int, tool: str, args: dict, result: str, image: str | None = None, thought: str = ""):
        e = self._event("step", n=n, tool=tool, args=args, result=result[:2000],
                        image=self.rel(image), thought=thought[:1000])
        self.steps.append(e)
        arg = json.dumps(args, ensure_ascii=False)
        print(f"[{e['t']}] #{n} {tool}({arg[:120]}) -> {result.splitlines()[0][:120] if result else ''}", flush=True)
        if "⚠" in result:
            print("  " + result[result.index("⚠"):][:400].replace("\n", "\n  "), flush=True)

    def add_result(self, step: str, result: str, evidence: str, image: str | None = None):
        e = self._event("result", step=step, result=result, evidence=evidence, image=self.rel(image))
        self.results.append(e)

    def add_bug(self, title: str, severity: str, description: str, image: str | None = None, log: str = ""):
        e = self._event("bug", title=title, severity=severity, description=description,
                        image=self.rel(image), log=log[-3000:])
        self.bugs.append(e)
        print(f"  !! BUG [{severity}] {title}", flush=True)
        return e

    def note(self, text: str):
        self.notes.append(self._event("note", text=text))

    def finish(self, verdict: str, summary: str):
        self.verdict = verdict
        self.summary = summary
        self.ended = time.time()
        self._event("finish", verdict=verdict, summary=summary)

    def rel(self, path: str | None) -> str | None:
        if not path:
            return None
        try:
            return os.path.relpath(path, self.dir)
        except ValueError:
            return path

    def progress_note(self) -> str:
        """대화 압축 때 넣을 진행 요약."""
        lines = [f"- #{s['n']} {s['tool']}({json.dumps(s['args'], ensure_ascii=False)[:80]}) -> "
                 f"{(s['result'] or '').splitlines()[0][:100] if s['result'] else ''}" for s in self.steps[-25:]]
        lines += [f"- 판정: {r['step']} = {r['result']}" for r in self.results]
        lines += [f"- 버그 보고됨: {b['title']}" for b in self.bugs]
        return "\n".join(lines)

    # ---- 출력 ----
    def write(self) -> Path:
        dur = (self.ended or time.time()) - self.started
        d = self.device
        md = [f"# STB 에이전트 테스트 결과 — {self.verdict}", "",
              f"- 모드: `{self.mode}`",
              f"- 장치: {d.get('model', '?')} / {d.get('version', '?')} ({d.get('serial', '')})",
              f"- 시작: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.started))}, 소요 {dur / 60:.1f}분",
              f"- 행동 수: {len(self.steps)}, 버그: {len(self.bugs)}", "",
              "## 테스트 대상", "", self.task.strip(), "",
              "## 요약", "", self.summary or "(요약 없음)", ""]
        if self.results:
            md += ["## 단계별 판정", "", "| 단계 | 결과 | 근거 |", "|---|---|---|"]
            for r in self.results:
                img = f" ![]({r['image']})" if r.get("image") else ""
                md.append(f"| {r['step']} | **{r['result']}** | {r['evidence'].replace('|', '/')}{img} |")
            md.append("")
        if self.bugs:
            md += ["## 발견한 문제", ""]
            for i, b in enumerate(self.bugs, 1):
                md += [f"### {i}. [{b['severity']}] {b['title']}", "", b["description"], ""]
                if b.get("image"):
                    md += [f"![]({b['image']})", ""]
                if b.get("log"):
                    md += ["```", b["log"], "```", ""]
        for title, body in self.extra_sections:
            md += [f"## {title}", "", body, ""]
        if self.notes:
            md += ["## 메모", ""] + [f"- {n['text']}" for n in self.notes] + [""]
        md += ["## 행동 기록", "", "| # | 시각 | 행동 | 결과 |", "|---|---|---|---|"]
        for s in self.steps:
            arg = json.dumps(s["args"], ensure_ascii=False)
            res = (s["result"] or "").replace("\n", " ").replace("|", "/")[:160]
            img = f" [화면]({s['image']})" if s.get("image") else ""
            md.append(f"| {s['n']} | {s['t']} | `{s['tool']}` {arg[:80]} | {res}{img} |")
        md.append("")
        md += ["파일: `logcat.txt`(전체 로그), `video.mp4`(HDMI 녹화), `frames/`(캡처), `steps.jsonl`(원본 기록)", ""]

        text = "\n".join(md)
        (self.dir / "report.md").write_text(text, encoding="utf-8")
        (self.dir / "report.html").write_text(_md_to_html(text, self.verdict), encoding="utf-8")
        self._jsonl.flush()
        return self.dir / "report.md"

    def slack_text(self) -> str:
        d = self.device
        icon = {"PASS": ":white_check_mark:", "FAIL": ":x:", "REPRODUCED": ":rotating_light:"}.get(self.verdict, ":warning:")
        lines = [f"{icon} *STB 에이전트 [{self.mode}] {self.verdict}* — {d.get('model', '?')} {d.get('version', '')}",
                 self.summary[:800]]
        for b in self.bugs[:5]:
            lines.append(f"• [{b['severity']}] {b['title']}")
        lines.append(f"결과: {self.dir}")
        return "\n".join(lines)


def send_slack(webhook: str, text: str) -> bool:
    if not webhook:
        return False
    req = urllib.request.Request(webhook, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15):
            return True
    except OSError as e:
        print(f"Slack 전송 실패: {e}")
        return False


def _md_to_html(md: str, verdict: str) -> str:
    """보고서용 최소 변환 (표, 제목, 이미지, 코드 블록)."""
    import re
    out, in_code, in_table = [], False, False
    color = {"PASS": "#1a7f37", "FAIL": "#cf222e", "REPRODUCED": "#cf222e"}.get(verdict, "#9a6700")

    def inline(s):
        s = html.escape(s)
        s = re.sub(r"!\[\]\(([^)]+)\)", r'<a href="\1"><img src="\1"></a>', s)
        s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return s

    for line in md.splitlines():
        if line.startswith("```"):
            out.append("</pre>" if in_code else "<pre>")
            in_code = not in_code
            continue
        if in_code:
            out.append(html.escape(line))
            continue
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(set(c) <= {"-"} for c in cells):
                continue
            if not in_table:
                out.append("<table>")
                in_table = True
                out.append("<tr>" + "".join(f"<th>{inline(c)}</th>" for c in cells) + "</tr>")
            else:
                out.append("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in cells) + "</tr>")
            continue
        if in_table:
            out.append("</table>")
            in_table = False
        m = re.match(r"^(#{1,3}) (.*)", line)
        if m:
            n = len(m.group(1))
            style = f' style="color:{color}"' if n == 1 else ""
            out.append(f"<h{n}{style}>{inline(m.group(2))}</h{n}>")
        elif line.startswith("- "):
            out.append(f"<li>{inline(line[2:])}</li>")
        elif line.strip():
            out.append(f"<p>{inline(line)}</p>")
    if in_table:
        out.append("</table>")
    css = ("body{font-family:-apple-system,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1f2328}"
           "table{border-collapse:collapse;width:100%;margin:8px 0}td,th{border:1px solid #d0d7de;padding:4px 8px;"
           "font-size:13px;vertical-align:top}img{max-width:320px;display:block;margin:4px 0}"
           "pre{background:#f6f8fa;padding:8px;overflow:auto;font-size:12px}code{background:#f6f8fa}")
    return f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>STB agent report</title><style>{css}</style></head><body>" \
           + "\n".join(out) + "</body></html>"
