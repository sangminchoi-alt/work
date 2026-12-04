"""사내/로컬 LLM 클라이언트 (OpenAI 호환 /chat/completions).

vLLM, Ollama, TGI, LM Studio, llama.cpp server 등이 같은 API 를 제공한다.
화면 판정을 하려면 비전 모델(예: Qwen2.5-VL)이어야 한다.

tool_mode
  native : 서버의 tool calling 을 쓴다 (vLLM 은 --enable-auto-tool-choice --tool-call-parser 필요)
  json   : 도구 목록을 프롬프트에 넣고 모델이 JSON 으로 답하게 한다 (tool calling 미지원 모델)
native 응답에 tool_calls 가 없어도 본문의 <tool_call>{...}</tool_call> / ```json``` 은 도구 호출로 해석한다.
"""
from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.request
import uuid


class LLMError(RuntimeError):
    pass


def image_part(path: str) -> dict:
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}


def _loads_loose(s: str):
    s = s.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        # 끝의 쉼표, 작은따옴표 같은 흔한 실수만 보정
        t = re.sub(r",\s*([}\]])", r"\1", s)
        try:
            return json.loads(t)
        except json.JSONDecodeError:
            return None


def _balanced_objects(text: str):
    depth, start, in_str, esc = 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                yield text[start:i + 1]


def parse_text_tool_calls(text: str) -> list:
    """본문에서 도구 호출을 찾는다. [{"name", "arguments"}]"""
    if not text:
        return []
    chunks = re.findall(r"<tool_call>(.*?)</tool_call>", text, re.S)
    if not chunks:
        chunks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if not chunks:
        chunks = list(_balanced_objects(text))
    calls = []
    for c in chunks:
        obj = _loads_loose(c)
        if not isinstance(obj, dict):
            continue
        name = obj.get("name") or obj.get("tool") or obj.get("function")
        args = obj.get("arguments", obj.get("args", obj.get("parameters", {})))
        if isinstance(args, str):
            args = _loads_loose(args) or {}
        if isinstance(name, str) and isinstance(args, dict):
            calls.append({"name": name, "arguments": args})
    return calls


class LLMClient:
    def __init__(self, cfg: dict):
        c = cfg["llm"]
        if not c["base_url"] or not c["model"]:
            raise LLMError("llm.base_url / llm.model 이 설정되지 않았습니다 (config.json 또는 STB_LLM_BASE_URL/STB_LLM_MODEL)")
        self.url = c["base_url"].rstrip("/") + "/chat/completions"
        self.model = c["model"]
        self.api_key = c.get("api_key") or ""
        self.tool_mode = c.get("tool_mode", "native")
        self.temperature = c.get("temperature", 0.2)
        self.max_tokens = c.get("max_tokens", 1024)
        self.timeout = c.get("timeout", 180)
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    # ---- HTTP ----
    def _post(self, body: dict) -> dict:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        last = None
        for attempt in range(3):
            req = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:600]
                last = LLMError(f"HTTP {e.code}: {detail}")
                if e.code < 500 and e.code != 429:
                    raise last
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = LLMError(f"연결 실패: {e}")
            time.sleep(2 * (attempt + 1))
        raise last

    # ---- 대화 ----
    def chat(self, messages: list, tools: list | None = None) -> dict:
        """한 번 호출. 돌려주는 값:
        {"content": str, "tool_calls": [{"id","name","arguments"}], "message": 대화에 붙일 assistant 메시지}
        """
        body = {"model": self.model, "messages": messages,
                "temperature": self.temperature, "max_tokens": self.max_tokens}
        if tools and self.tool_mode == "native":
            body["tools"] = tools
            body["tool_choice"] = "auto"
        resp = self._post(body)
        u = resp.get("usage") or {}
        self.usage["prompt_tokens"] += u.get("prompt_tokens", 0) or 0
        self.usage["completion_tokens"] += u.get("completion_tokens", 0) or 0
        self.usage["calls"] += 1
        try:
            msg = resp["choices"][0]["message"]
        except (KeyError, IndexError):
            raise LLMError(f"예상하지 못한 응답: {str(resp)[:400]}")
        content = msg.get("content") or ""
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        # 일부 추론 모델은 <think> 를 본문에 남긴다
        visible = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()

        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                args = _loads_loose(args) or {}
            calls.append({"id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                          "name": fn.get("name", ""), "arguments": args})
        text_mode = False
        if not calls and tools:
            calls = [{"id": f"call_{uuid.uuid4().hex[:8]}", **c} for c in parse_text_tool_calls(visible)]
            text_mode = bool(calls)

        if calls and self.tool_mode == "native" and not text_mode:
            out_msg = {"role": "assistant", "content": visible or None,
                       "tool_calls": [{"id": c["id"], "type": "function",
                                       "function": {"name": c["name"],
                                                    "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                                      for c in calls]}
        else:
            out_msg = {"role": "assistant", "content": visible or content}
        return {"content": visible, "tool_calls": calls, "message": out_msg, "text_mode": text_mode}

    def pack_results(self, results: list, text_mode: bool) -> list:
        """도구 결과들을 대화 메시지로 만든다. results = [(call, text, image_path|None)]
        이미지는 tool 메시지에 못 넣는 서버가 많아서 마지막에 user 메시지 하나로 모아 붙인다."""
        images = [(c["name"], img) for c, _, img in results if img]
        if self.tool_mode == "native" and not text_mode:
            msgs = [{"role": "tool", "tool_call_id": c["id"], "content": t} for c, t, _ in results]
            if images:
                parts = [{"type": "text", "text": "방금 도구가 캡처한 현재 STB 화면입니다."}]
                parts += [image_part(img) for _, img in images]
                msgs.append({"role": "user", "content": parts})
            return msgs
        text = "\n\n".join(f"[도구 결과: {c['name']}]\n{t}" for c, t, _ in results)
        if not images:
            return [{"role": "user", "content": text}]
        return [{"role": "user", "content": [{"type": "text", "text": text}] + [image_part(i) for _, i in images]}]

    def ping(self) -> str:
        r = self.chat([{"role": "user", "content": "한 단어로만 답하세요: OK"}])
        return r["content"]


def json_mode_tool_prompt(tools: list) -> str:
    lines = ["사용할 수 있는 도구 (반드시 한 번에 하나씩, 아래 형식의 JSON 만 출력):",
             '<tool_call>{"name": "도구이름", "arguments": {...}}</tool_call>', ""]
    for t in tools:
        f = t["function"]
        props = f["parameters"].get("properties", {})
        req = set(f["parameters"].get("required", []))
        args = ", ".join(f"{k}{'' if k in req else '?'}: {v.get('type', '')}" for k, v in props.items())
        lines.append(f"- {f['name']}({args}): {f['description']}")
    return "\n".join(lines)


def prune_images(messages: list, keep: int) -> None:
    """최근 keep 장만 남기고 오래된 이미지는 텍스트 표시로 바꾼다 (컨텍스트 절약)."""
    seen = 0
    for m in reversed(messages):
        c = m.get("content")
        if not isinstance(c, list):
            continue
        new = []
        for p in c:
            if p.get("type") == "image_url":
                seen += 1
                if seen > keep:
                    new.append({"type": "text", "text": "[이전 화면 이미지는 생략됨]"})
                    continue
            new.append(p)
        m["content"] = new


def compact(messages: list, max_messages: int, note: str) -> list:
    """메시지가 너무 많으면 system + (첫 user + 진행 노트) + 최근 부분만 남긴다.
    tool 결과가 짝 없이 남지 않도록 assistant 메시지에서 자른다."""
    if len(messages) <= max_messages:
        return messages
    first = dict(messages[1])
    add = "\n\n[지금까지의 진행 요약 — 오래된 대화는 생략됨]\n" + note
    if isinstance(first.get("content"), list):
        first["content"] = first["content"] + [{"type": "text", "text": add}]
    else:
        first["content"] = (first.get("content") or "") + add
    keep = max_messages // 2
    tail_start = len(messages) - keep
    while tail_start < len(messages) and messages[tail_start].get("role") != "assistant":
        tail_start += 1
    if tail_start >= len(messages):
        return messages
    return [messages[0], first] + messages[tail_start:]
