"""실제 리모컨 키를 눌러 keycode 와 BTV 앱이 붙인 키 이름을 알아내고, 원하면 config.json 에 저장한다.

  python3 -m stb_agent learn-keys            # 누른 키를 보여 주기만
  python3 -m stb_agent learn-keys --save     # 끝난 뒤 이름/설명을 물어보고 device.custom_keys 에 저장

키는 사람이 리모컨으로 누른다 (에이전트가 모르는 키코드를 보내지 않는다).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import keys
from .config import PKG_DIR, REPO_DIR

RX_CODE = re.compile(r"interceptKeyTi keyCode=(\d+) down=true repeatCount=0")
RX_APP = re.compile(r"KeyEventManager: onKeyDown : (\S+)")


def _standard_name(code: int) -> str:
    for n, c in keys.KEYCODES.items():
        if c == code and n not in keys.CUSTOM:
            return n
    return ""


def _listen(adb, seconds: float | None) -> dict:
    """logcat 을 보면서 눌린 키를 모은다. {code: {"android", "app", "count"}}"""
    cmd = adb.logcat_cmd(True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, errors="replace", bufsize=1)
    names = keys.android_names(str(REPO_DIR / "KeyEvent.java"))
    seen: dict = {}
    last = {"code": None}
    if seconds:
        threading.Timer(seconds, proc.terminate).start()
    print("리모컨 키를 하나씩 천천히 누르세요 (같은 키를 두 번 누르면 확인이 쉽습니다). 다 누르면 Ctrl-C.\n", flush=True)
    try:
        for line in proc.stdout:
            m = RX_CODE.search(line)
            if m:
                code = int(m.group(1))
                last["code"] = code
                e = seen.setdefault(code, {"android": names.get(code, ""), "app": "", "count": 0})
                e["count"] += 1
                std = _standard_name(code)
                tag = f"  (표준 키 {std})" if std else ""
                print(f"keyCode={code:<4} {e['android'] or '(이름 없음)'}{tag}", flush=True)
                continue
            m = RX_APP.search(line)
            if m and last["code"] is not None and not m.group(1).isdigit():
                e = seen[last["code"]]
                if not e["app"]:
                    e["app"] = m.group(1)
                    note = "  ← 앱이 처리하지 않는 키" if m.group(1) == "NONE" else ""
                    print(f"             BTV 앱 이름: {m.group(1)}{note}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        if proc.poll() is None:
            proc.terminate()
    return seen


def _ask(prompt: str, default: str = "") -> str:
    try:
        v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        v = ""
    return v or default


def run(cfg: dict, adb, save: bool, seconds: float | None = None) -> int:
    seen = _listen(adb, seconds)
    if not seen:
        print("\n눌린 키를 받지 못했습니다. adb 연결과 STB 화면이 켜져 있는지 확인하세요.")
        return 1

    print("\n결과")
    print(f"  {'keyCode':<8} {'Android 이름':<28} {'BTV 앱 이름':<20} 횟수")
    for code, e in sorted(seen.items()):
        print(f"  {code:<8} {e['android'] or '-':<28} {e['app'] or '-':<20} {e['count']}")
    if not save:
        print("\n저장하려면 --save 를 붙여 다시 실행하세요.")
        return 0

    path = Path(cfg.get("_config_path") or PKG_DIR / "config.json")
    raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    custom = raw.setdefault("device", {}).setdefault("custom_keys", {})
    print(f"\n{path} 의 device.custom_keys 에 저장합니다. 이름에 '-' 를 넣으면 그 키는 건너뜁니다.")
    added = 0
    for code, e in sorted(seen.items()):
        std = _standard_name(code)
        if std and e["app"] != "NONE":
            continue  # 이미 아는 표준 키
        if e["app"] == "NONE":
            guess = "-"  # 앱이 처리하지 않는 키는 기본으로 건너뛴다
        else:
            guess = e["app"] or (e["android"].replace("KEYCODE_", "") if e["android"] else f"KEY_{code}")
        print(f"\nkeyCode={code} ({e['android'] or '-'}, BTV: {e['app'] or '-'})"
              + ("  ← 앱이 처리하지 않는 키라 기본은 건너뜀" if e["app"] == "NONE" else ""))
        name = _ask("  이름", guess)
        if name == "-":
            continue
        desc = _ask("  설명 (에이전트가 읽는 뜻, 예: 이전 채널로 돌아간다)")
        channel = _ask("  채널을 바꾸는 키인가요? (y/N)", "n").lower().startswith("y")
        entry = {"code": code, "desc": desc}
        if channel:
            entry["channel"] = True
        custom[name.strip().upper().replace(" ", "_")] = entry
        added += 1
    if added:
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n{added}개를 저장했습니다: {path}")
    else:
        print("\n저장할 키가 없습니다.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit("python3 -m stb_agent learn-keys 로 실행하세요")
