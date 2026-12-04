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

## 에이전트 도구

`press_keys`(누르고 캡처), `look`, `wait`, `check_video`(검은 화면/멈춤 측정), `press_and_measure`(전환 시간),
`get_ui`, `input_text`, `read_log`, `check_errors`(크래시/ANR/재부팅), `device_info`, `adb_shell`(조회용, 위험 명령 차단),
`record_result`, `report_bug`, `note`, `finish`.
매 행동 뒤 새 크래시/ANR 로그가 생기면 결과에 경고가 자동으로 붙는다.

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
