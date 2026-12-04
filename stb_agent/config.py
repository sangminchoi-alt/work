"""설정 로드: 기본값 <- config.json <- 환경변수 <- CLI 인자 순으로 덮어쓴다."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
REPO_DIR = PKG_DIR.parent

DEFAULTS = {
    "device": {
        # adb 시리얼. IP 면 "192.168.0.10:5555" 형태 (포트가 없으면 5555 를 붙인다)
        "serial": "",
        "adb_root": True,
        # 키 입력 방식: adb | ir
        "input": "adb",
        "ir": {
            # 키 하나를 보낼 때 실행할 명령. {key} = 키 이름, {code} = keymap 에서 찾은 코드
            # 예) "irsend SEND_ONCE btv {code}"  /  "python3 ir_blaster.py {code}"
            "command": "",
            "keymap": {},
        },
        # 프로젝트 전용 리모컨 키 {이름: {"code": keycode, "desc": 설명, "channel": 채널 키 여부, "aliases": [...]}}
        # python3 -m stb_agent learn-keys --save 로 실제 리모컨을 눌러 채울 수 있다
        "custom_keys": {},
        # 펌웨어 버전을 읽을 파일 (없으면 ro.build.display.id)
        "version_file": "/system/usr/skb/version.txt",
    },
    "hdmi": {
        # false 면 adb screencap 으로 대신한다 (DRM 영상은 검게 나올 수 있음)
        "enabled": True,
        "video_device": "USB3.0 Video",
        # 이 캡처 장치는 1080p 가 최대 50fps 라서 720p60 을 쓴다 (capture_logcat.sh 와 동일)
        "input_size": "1280x720",
        "input_fps": 60,
        # 판정용 프레임: 초당 몇 장, 어떤 크기로 저장할지
        "sample_fps": 4,
        "frame_size": "960x540",
        # 테스트 전체를 mp4 로 녹화할지
        "record": True,
        "record_bitrate": "8M",
        # 판정 임계값 (0~255 밝기 기준)
        "black_mean": 20,
        "black_std": 8,
        "freeze_diff": 0.8,
        # HDMI 캡처 경로(동글 → ffmpeg → 프레임 파일) 지연. 로그로 첫 화면을 확인한 뒤 이만큼 지난 프레임을
        # 캡처해야 실제로 그 화면이 찍힌다 (USB Video 동글 실측 0.52~0.71초)
        "capture_latency_sec": 0.8,
    },
    "llm": {
        # OpenAI 호환 엔드포인트 (vLLM: http://host:8000/v1, Ollama: http://host:11434/v1)
        "base_url": "",
        "model": "",
        "api_key": "",
        # native: 서버의 tool calling 사용 / json: 프롬프트로 JSON 도구 호출 (tool calling 미지원 모델)
        "tool_mode": "native",
        "temperature": 0.2,
        "max_tokens": 1024,
        "timeout": 180,
        # 대화에 남겨 둘 최근 화면 수 (로컬 모델 컨텍스트 절약)
        "keep_images": 3,
        # 대화 메시지가 이 수를 넘으면 오래된 부분을 요약 노트로 바꾼다
        "max_messages": 60,
    },
    "agent": {
        "max_steps": 80,
        # adb_shell 도구 허용 여부 (위험 명령은 항상 차단)
        "allow_shell": True,
        "language": "ko",
    },
    "log": {
        # 시작할 때 logcat 버퍼를 비울지
        "clear_on_start": False,
        # 기본 패턴 외에 감지할 오류 패턴 {"이름": "정규식"}
        "extra_patterns": {},
        # 키를 누른 뒤 logcat 에서 '앱이 키를 어떻게 처리했는지'와 '어느 채널로 튜닝했는지'를 뽑아
        # 에이전트에게 근거로 준다 (BTV 앱 기준). 다른 앱이면 패턴을 바꾸거나 빈 문자열로 끈다.
        #   app_key: 그룹1 = 앱이 해석한 키 이름 (NONE 이면 처리 안 함)
        #   tune   : 그룹1 = 채널 번호, 그룹2 = 채널 이름
        "key_trace": {
            "app_key": r"KeyEventManager: onKeyDown : (\S+)",
            "tune": r"tuneTV dataXML:(?:[^;]*;){9}([^;]*);(?:[^;]*;){3}([^;]*);",
            # 채널을 바꾼 뒤 이 로그가 나오면 첫 화면이 표시된 것으로 보고 그때 캡처한다.
            #   그룹1 = 튜닝 시작부터 첫 I-frame 표시까지 걸린 시간(ms)
            "first_frame": r"first iframe displayed\s*:\s*\d+\s*,\s*start ~ now\s*:\s*(\d+)\s*ms",
        },
        # first_frame 로그를 기다리는 최대 시간(초). 숫자 키 입력은 약 3초 뒤에 튜닝된다
        "first_frame_timeout": 10,
    },
    "slack": {
        "enabled": False,
        "webhook": "",
    },
    "runs_dir": str(REPO_DIR / "stb_agent_runs"),
}


def _merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)

    candidates = [path] if path else [str(PKG_DIR / "config.json")]
    for p in candidates:
        if p and Path(p).is_file():
            with open(p, encoding="utf-8") as f:
                _merge(cfg, json.load(f))
            cfg["_config_path"] = str(Path(p).resolve())
        elif path:
            raise FileNotFoundError(f"설정 파일이 없습니다: {path}")

    env = {
        ("device", "serial"): "STB_SERIAL",
        ("llm", "base_url"): "STB_LLM_BASE_URL",
        ("llm", "model"): "STB_LLM_MODEL",
        ("llm", "api_key"): "STB_LLM_API_KEY",
        ("slack", "webhook"): "SLACK_WEBHOOK",
    }
    for (sec, key), name in env.items():
        if os.environ.get(name):
            cfg[sec][key] = os.environ[name]

    # Slack 웹훅은 다른 스크립트처럼 저장소의 .slack_webhook 파일(git 제외)도 읽는다
    if not cfg["slack"]["webhook"]:
        wf = REPO_DIR / ".slack_webhook"
        if wf.is_file():
            cfg["slack"]["webhook"] = wf.read_text().strip().splitlines()[0].strip()

    from . import keys
    keys.register(cfg["device"].get("custom_keys") or {})

    serial = cfg["device"]["serial"]
    if serial and ":" not in serial and serial.count(".") == 3:
        cfg["device"]["serial"] = serial + ":5555"
    return cfg
