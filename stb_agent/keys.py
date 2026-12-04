"""리모컨 키 이름 <-> Android keycode."""
from __future__ import annotations

KEYCODES = {
    "UP": 19, "DOWN": 20, "LEFT": 21, "RIGHT": 22, "OK": 23,
    "BACK": 4, "HOME": 3, "MENU": 82, "SETTINGS": 176,
    "CH_UP": 166, "CH_DOWN": 167, "LAST_CH": 229,
    "VOL_UP": 24, "VOL_DOWN": 25, "MUTE": 164,
    "POWER": 26, "GUIDE": 172, "INFO": 165, "SEARCH": 84, "DVR": 173,
    "PLAY_PAUSE": 85, "PLAY": 126, "PAUSE": 127, "STOP": 86,
    "FF": 90, "REW": 89, "NEXT": 87, "PREV": 88,
    "RED": 183, "GREEN": 184, "YELLOW": 185, "BLUE": 186,
    "TV_INPUT": 178, "CAPTIONS": 175, "AUDIO_TRACK": 222,
    "ENTER": 66, "DEL": 67,
    "0": 7, "1": 8, "2": 9, "3": 10, "4": 11,
    "5": 12, "6": 13, "7": 14, "8": 15, "9": 16,
}

ALIASES = {
    "DPAD_UP": "UP", "DPAD_DOWN": "DOWN", "DPAD_LEFT": "LEFT", "DPAD_RIGHT": "RIGHT",
    "DPAD_CENTER": "OK", "CENTER": "OK", "SELECT": "OK", "CONFIRM": "OK",
    "CHANNEL_UP": "CH_UP", "CH+": "CH_UP", "CHUP": "CH_UP",
    "CHANNEL_DOWN": "CH_DOWN", "CH-": "CH_DOWN", "CHDOWN": "CH_DOWN",
    "VOLUME_UP": "VOL_UP", "VOL+": "VOL_UP", "VOLUME_DOWN": "VOL_DOWN", "VOL-": "VOL_DOWN",
    "VOLUME_MUTE": "MUTE", "EPG": "GUIDE", "PREVIOUS_CHANNEL": "LAST_CH",
    "MEDIA_PLAY_PAUSE": "PLAY_PAUSE", "MEDIA_STOP": "STOP",
    "MEDIA_FAST_FORWARD": "FF", "MEDIA_REWIND": "REW",
    "PROG_RED": "RED", "PROG_GREEN": "GREEN", "PROG_YELLOW": "YELLOW", "PROG_BLUE": "BLUE",
    "홈": "HOME", "뒤로": "BACK", "확인": "OK", "위": "UP", "아래": "DOWN",
    "왼쪽": "LEFT", "오른쪽": "RIGHT", "전원": "POWER", "메뉴": "MENU",
}


def normalize(key: str) -> str:
    """키 이름을 표준 이름으로 바꾼다. KEYCODE_XXX 나 숫자 keycode 도 그대로 통과시킨다."""
    k = str(key).strip()
    up = k.upper().replace(" ", "_")
    if up.startswith("KEYCODE_"):
        rest = up[len("KEYCODE_"):]
        rest = ALIASES.get(rest, rest)
        return rest if rest in KEYCODES else up
    if k in ALIASES:
        return ALIASES[k]
    up = ALIASES.get(up, up)
    if up in KEYCODES:
        return up
    if k.isdigit() and int(k) > 9:
        return k  # 숫자 keycode
    raise ValueError(f"알 수 없는 키: {key}. 사용 가능: {', '.join(KEY_NAMES)}")


def android_keycode(name: str) -> str:
    name = normalize(name)
    if name in KEYCODES:
        return str(KEYCODES[name])
    return name  # KEYCODE_XXX 또는 숫자


KEY_NAMES = list(KEYCODES.keys())

# 채널을 바꾸는 키 (누른 뒤 튜닝/첫 화면 로그를 기다린다)
CHANNEL_KEYS = {"CH_UP", "CH_DOWN", "LAST_CH"} | {str(i) for i in range(10)}

# 프로젝트 전용 키 (config.json 의 device.custom_keys). {이름: {"code", "desc", "channel"}}
CUSTOM: dict = {}


def register(custom: dict) -> None:
    """프로젝트 전용 키를 등록한다. 표준 키 이름(LAST_CH 등)을 쓰면 그 키의 keycode 를 바꾼다.

    custom 예) {"PREV_CH": {"code": 389, "desc": "이전 채널로 돌아간다", "channel": true,
                            "aliases": ["이전채널"]},
                "FAVORITE": 391}
    """
    for raw, v in (custom or {}).items():
        if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
            v = {"code": int(v)}
        if not isinstance(v, dict) or "code" not in v:
            raise ValueError(f"device.custom_keys.{raw}: code 가 필요합니다")
        name = str(raw).strip().upper().replace(" ", "_")
        KEYCODES[name] = int(v["code"])
        CUSTOM[name] = {"code": int(v["code"]), "desc": v.get("desc", ""), "channel": bool(v.get("channel"))}
        if v.get("channel"):
            CHANNEL_KEYS.add(name)
        elif name not in ("CH_UP", "CH_DOWN", "LAST_CH"):
            CHANNEL_KEYS.discard(name)
        for a in v.get("aliases", []):
            ALIASES[str(a).strip()] = name
            ALIASES[str(a).strip().upper().replace(" ", "_")] = name
    KEY_NAMES[:] = list(KEYCODES.keys())


def custom_help() -> str:
    """LLM 에 줄 프로젝트 전용 키 설명."""
    if not CUSTOM:
        return ""
    rows = [f"{n}({v['desc']})" if v["desc"] else n for n, v in CUSTOM.items()]
    return "이 STB 전용 키: " + ", ".join(rows)


_ANDROID_NAMES: dict = {}


def android_names(path: str) -> dict:
    """KeyEvent.java 에서 {keycode: 'KEYCODE_XXX'} 를 읽는다 (SKB_FUNC 같은 벤더 키 이름 확인용)."""
    if not _ANDROID_NAMES:
        import re
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            return {}
        for name, code in re.findall(r"int\s+(KEYCODE_\w+)\s*=\s*(\d+)\s*;", text):
            _ANDROID_NAMES.setdefault(int(code), name)
    return _ANDROID_NAMES
