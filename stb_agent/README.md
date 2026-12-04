# stb_agent — STB 테스터 LLM 에이전트

사람 테스터처럼 **리모컨을 누르고(adb/IR) → TV 화면을 보고(HDMI 캡처 + 비전 LLM) → 로그를 확인하고(logcat) → 판정/결함 보고**를 한다.
사내/로컬 LLM(OpenAI 호환 API)을 쓰고, 파이썬 추가 패키지 없이 macOS 기본 python3 + ffmpeg + adb 로 동작한다.

## 모드

| 모드 | 하는 일 | LLM |
|---|---|---|
| `scenario` | 자연어 테스트 케이스(.md)를 단계별 수행하고 PASS/FAIL 판정 | 매 행동 |
| `explore` | 지정 영역을 자유롭게 돌아다니며 결함 탐색 | 매 행동 |
| `repro` | VOC/Mantis 이슈 내용을 읽고 재현 시도, 증거 수집 | 매 행동 |
| `aging` | 채널 전환/키 반복/재부팅을 규칙대로 반복, 검은 화면·멈춤·크래시·재부팅 감지 | 이상 발생 시에만 분석 |

## 준비

1. `cp stb_agent/config.example.json stb_agent/config.json` 후 수정
   - `device.serial`: STB IP
   - `hdmi.video_device`: `ffmpeg -f avfoundation -list_devices true -i ""` 에 나오는 캡처 장치 이름
   - `llm.base_url`, `llm.model`: **비전 지원 모델** (예: Qwen2.5-VL). vLLM 은
     `--enable-auto-tool-choice --tool-call-parser hermes` 로 띄우면 tool calling 이 된다.
     tool calling 이 안 되면 `"tool_mode": "json"`.
2. 점검: `python3 -m stb_agent check` (adb, HDMI, LLM 텍스트/비전/도구 호출 확인)

> BFX-AT400 user 빌드에서는 `adb screencap` 이 완전히 검게 나오고, BTV 메인 화면은 uiautomator 로
> 텍스트를 거의 읽을 수 없다. 화면 판정은 HDMI 캡처가 사실상 필수.

## 실행 예

```bash
python3 -m stb_agent scenario stb_agent/scenarios/live_zapping.md
python3 -m stb_agent explore "설정 메뉴 전체를 탐색하고 각 하위 메뉴 진입/복귀 확인" --max-steps 60
python3 -m stb_agent repro --file issue_1234.md --attempts 5
python3 -m stb_agent aging --action zap --key CH_UP --count 500 --interval 10 --slack
python3 -m stb_agent aging --action keys --key HOME --key OK --count 200 --expect-motion
python3 -m stb_agent aging --action reboot --count 100 --settle 30
```

STB/LLM 없이 흐름만 보려면 `--mock` (이상 주입: `MOCK_FAULT="freeze@3,crash@5"`).

## 결과

`stb_agent_runs/<시각>_<모드>_<모델>_<버전>/`
- `report.md`, `report.html` — 판정, 단계별 근거(캡처), 결함(캡처 + 로그), 행동 기록
- `logcat.txt` — 테스트 동안의 전체 logcat (재부팅을 넘어 이어 받음)
- `video.mp4` — HDMI 전체 녹화, `frames/` — 판정에 쓴 캡처
- `aging.csv` — 에이징 회차별 측정값(화면 전환 시간, 검은 화면 비율, 움직임, 오류)
- `steps.jsonl` — 원본 기록

## 판정을 믿을 수 있게 하는 장치

작은 로컬 모델(8B)은 단계를 건너뛰거나, 기록 없이 PASS 로 끝내거나, 화면만 보고 잘못 PASS 하는 일이 있다.
그래서 판정은 모델 말이 아니라 아래 근거로 정한다.

- **단계별 진행**: 시나리오의 `1.` `2.` … 번호 단계를 코드가 하나씩 지시한다. 그 단계의 `record_result` 가
  기록되어야 다음 단계로 가고, 10 행동 안에 기록하지 못하면 BLOCKED. 최종 판정은 기록된 단계 결과로 계산한다.
- **로그 근거**: 키를 누를 때마다 logcat 에서 앱이 받은 키(`KeyEventManager: onKeyDown`)와
  튜닝된 채널(`tuneTV`)을 뽑아 결과에 붙인다. 앱이 키를 `NONE` 으로 처리했거나 채널 키인데 튜닝이 없으면 ⚠ 경고.
  패턴은 `config.json` 의 `log.key_trace` (BTV 앱 기준).
- **채널 전환 캡처 시점**: 채널 키(CH_UP/CH_DOWN/LAST_CH/숫자)를 누르면 정해진 시간을 기다리지 않고
  `first iframe displayed ... start ~ now : N ms` 로그(`log.key_trace.first_frame`)가 나올 때까지 기다린 뒤,
  HDMI 캡처 경로 지연(`hdmi.capture_latency_sec`, 기본 0.8초, USB Video 동글 실측 0.52~0.71초)만큼 지나서 캡처한다.
  `log.first_frame_timeout`(기본 10초) 안에 로그가 없으면 ⚠ 경고(에이징은 `NO_FIRST_FRAME` 이상).
  N ms 는 튜닝~첫 화면 시간으로 결과와 `aging.csv` 의 `first_frame_ms` 에 남는다.
- **경고 뒤 PASS 되묻기**: ⚠ 경고가 있었던 단계를 PASS 로 기록하려 하면 한 번 거절하고 기대 결과와 다시 비교하게 한다.
- **자동 로그 검사**: 끝날 때 테스트 전체 logcat 의 크래시/ANR/시스템 재시작과 STB 재부팅을 코드가 직접 검사한다.

## 에이전트 도구

`press_keys`(누르고 캡처), `look`, `wait`, `check_video`(검은 화면/멈춤 측정), `press_and_measure`(전환 시간),
`get_ui`, `input_text`, `read_log`, `check_errors`(크래시/ANR/재부팅), `device_info`, `adb_shell`(조회용, 위험 명령 차단),
`record_result`, `report_bug`, `note`, `finish`.
매 행동 뒤 새 크래시/ANR 로그가 생기면 결과에 경고가 자동으로 붙는다.

## SKB 전용 리모컨 키

`KeyEvent.java` 에는 SKB 전용 키코드 `KEYCODE_SKB_FUNC_01~70`(385~454)이 있지만 각 키의 기능은 적혀 있지 않다.
에이전트가 이 키를 쓰게 하려면 `config.json` 의 `device.custom_keys` 에 이름, 키코드, 설명을 등록한다.
등록한 키와 설명은 LLM 이 받는 키 안내에 들어가고, 시나리오에서도 이름으로 쓸 수 있다.

```json
"custom_keys": {
  "PREV_CH":  {"code": 389, "desc": "이전 채널로 돌아간다", "channel": true, "aliases": ["이전채널"]},
  "FAVORITE": {"code": 391, "desc": "선호 채널 목록을 연다"}
}
```

- `channel: true` 면 채널 키로 보고, 누른 뒤 튜닝/첫 I-frame 로그를 기다린다.
- 표준 키 이름(예: `LAST_CH`)으로 등록하면 그 키의 keycode 를 바꾼다.

키코드를 모르면 실제 리모컨으로 확인한다. 실행해 두고 특수 키를 하나씩 누르면 keyCode, Android 이름,
BTV 앱이 붙인 이름(`KeyEventManager: onKeyDown`)을 보여 주고, `--save` 면 끝난 뒤 이름/설명을 물어 저장한다.

```bash
python3 -m stb_agent learn-keys --save
```

## IR 블래스터

`device.input` 을 `"ir"` 로 바꾸고 `device.ir.command` 에 키 하나 보내는 명령을 적는다.
`{key}`(표준 키 이름), `{code}`(keymap 에서 바꾼 코드)를 쓸 수 있다.

```json
"input": "ir",
"ir": {"command": "irsend SEND_ONCE btv {code}", "keymap": {"OK": "KEY_OK", "CH_UP": "KEY_CHANNELUP"}}
```

## 한계 / 다음 단계

- 오디오 판정 없음 (HDMI 오디오 무음/잡음 감지는 다음 단계)
- 판정 품질은 비전 모델 성능에 좌우된다. 작은 모델이면 `keep_images` 를 줄이고 시나리오를 구체적으로 쓴다.
- 화면 전환 시간은 4fps 샘플 기준 근사값(±0.25s). 정밀 측정은 기존 zapping/pftrace 스크립트를 쓴다.
