"""사용법

  python3 -m stb_agent check                                   # adb / HDMI / LLM 연결 점검
  python3 -m stb_agent scenario stb_agent/scenarios/live_zapping.md
  python3 -m stb_agent explore "설정 메뉴 전체" --max-steps 60
  python3 -m stb_agent repro --file voc_issue.md               # 또는 repro "채널 전환 중 검은 화면 ..."
  python3 -m stb_agent aging --action zap --key CH_UP --count 300 --interval 10
  python3 -m stb_agent aging --action reboot --count 100
  python3 -m stb_agent learn-keys --save                       # SKB 리모컨 전용 키 등록

공통 옵션: --config 파일, --serial IP[:port], --mock (STB/LLM 없이 흐름 확인), --json-tools
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import load_config


def _llm(cfg, mode, args, required=True):
    if args.mock:
        from .mock import MockLLM
        return MockLLM(cfg, mode, "json" if args.json_tools else "native")
    from .llm import LLMClient, LLMError
    try:
        return LLMClient(cfg)
    except LLMError as e:
        if required:
            sys.exit(f"에러: {e}")
        print(f"LLM 없이 진행 (이상 분석 생략): {e}")
        return None


def _task_text(args) -> str:
    if getattr(args, "file", None):
        return Path(args.file).read_text(encoding="utf-8")
    if getattr(args, "text", None):
        t = " ".join(args.text)
        if len(args.text) == 1 and Path(t).is_file():
            return Path(t).read_text(encoding="utf-8")
        return t
    sys.exit("에러: 테스트 내용을 인자나 --file 로 주세요")


def cmd_check(cfg, args):
    import subprocess
    ok = True
    print("[1] adb")
    if args.mock:
        print("    mock")
    else:
        from .device import Adb
        adb = Adb(cfg["device"]["serial"])
        if adb.ensure_online(5):
            print(f"    OK {adb.info(cfg['device']['version_file'])}")
        else:
            ok = False
            print(f"    실패: {cfg['device']['serial'] or 'device.serial 미설정'}")
    print("[2] HDMI 캡처")
    if cfg["hdmi"]["enabled"] and not args.mock:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                             capture_output=True).stderr.decode(errors="replace")
        if f"] {cfg['hdmi']['video_device']}" in out:
            import tempfile
            from .screen import HdmiSource
            d = Path(tempfile.mkdtemp(prefix="stb_agent_check_"))
            src = HdmiSource(cfg, d / "frames", d / "work", None)
            try:
                src.start()
                f = src.grab("check")
                if not f:
                    raise RuntimeError("프레임을 받지 못함")
                print(f"    OK '{cfg['hdmi']['video_device']}' 프레임 수신: {src.describe(f)}")
                print(f"       캡처: {f.path}")
            except Exception as e:
                ok = False
                print("    장치는 있지만 " + str(e).replace("\n", "\n    "))
            finally:
                src.stop()
        else:
            ok = False
            print(f"    '{cfg['hdmi']['video_device']}' 없음. 연결된 장치:")
            print("\n".join("      " + l.split("] ", 2)[-1] for l in out.splitlines() if "AVFoundation" in l and "] [" in l))
    else:
        print("    사용 안 함 (adb screencap)" if not args.mock else "    mock")
    print("[3] LLM")
    llm = _llm(cfg, "check", args, required=False) if (args.mock or (cfg["llm"]["base_url"] and cfg["llm"]["model"])) else None
    if llm and not args.mock:
        try:
            print(f"    OK {llm.model}: {llm.ping()[:60]!r}")
            from .llm import image_part
            import tempfile
            img = Path(tempfile.mkdtemp()) / "t.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "smptebars=s=640x360", "-frames:v", "1",
                            str(img)], check=True)
            r = llm.chat([{"role": "user", "content": [
                {"type": "text", "text": "이 이미지에 무엇이 보이는지 한 문장으로."}, image_part(str(img))]}])
            print(f"    비전 OK: {r['content'][:100]!r}")
            r = llm.chat([{"role": "user", "content": "look 도구를 호출하라."}],
                         [{"type": "function", "function": {"name": "look", "description": "화면 보기",
                                                            "parameters": {"type": "object", "properties": {}}}}])
            if r["tool_calls"]:
                how = "텍스트 파싱" if r["text_mode"] else "native"
                print(f"    도구 호출 OK ({how})")
            else:
                print("    도구 호출 안 됨 -> config 의 llm.tool_mode 를 json 으로 바꿔 보세요")
        except Exception as e:
            ok = False
            print(f"    실패: {e}")
    elif not llm:
        ok = False
        print("    llm.base_url / llm.model 을 config.json 에 설정하세요")
    print("점검 완료" if ok else "점검 실패 항목이 있습니다")
    return 0 if ok else 1


def cmd_agent(cfg, args, mode):
    from .agent import Agent
    from .session import Session
    task = _task_text(args)
    llm = _llm(cfg, mode, args)
    with Session(cfg, mode, task, mock=args.mock) as s:
        verdict = Agent(s, llm, mode, task, max_steps=args.max_steps,
                        attempts=getattr(args, "attempts", 5)).run()
        if args.mock:
            print(f"(mock) 모델이 본 최대 이미지 수: {llm.max_images_seen}, 누른 키: {s.adb.keys}")
    print(f"최종 판정: {verdict}")
    return 0 if verdict in ("PASS", "NO_ISSUE", "REPRODUCED", "NOT_REPRODUCED") else 2


def cmd_aging(cfg, args):
    from .aging import AgingRunner
    from .session import Session
    keys = args.key or (["CH_UP"] if args.action == "zap" else [])
    if args.action in ("zap", "keys") and not keys:
        sys.exit("에러: --key 를 하나 이상 주세요")
    llm = None if args.no_llm else _llm(cfg, "aging", args, required=False)
    runner_args = dict(action=args.action, keys=keys, count=args.count, interval=args.interval,
                       settle=args.settle, check_sec=args.check_sec,
                       expect_motion=args.action != "keys" or args.expect_motion,
                       stop_on_anomaly=args.stop_on_anomaly, boot_timeout=args.boot_timeout)
    task = f"에이징: {args.action} {' '.join(keys)} x{args.count}"
    with Session(cfg, "aging", task, mock=args.mock) as s:
        runner = AgingRunner(s, llm, **runner_args)
        s.report.task = runner.describe()
        verdict = runner.run()
    print(f"최종 판정: {verdict}")
    return 0 if verdict == "PASS" else 2


def main(argv=None):
    p = argparse.ArgumentParser(prog="stb_agent", description="STB 테스터 LLM 에이전트",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="설정 파일 (기본 stb_agent/config.json)")
    common.add_argument("--serial", help="adb 시리얼 또는 STB IP[:port]")
    common.add_argument("--mock", action="store_true", help="가짜 STB/LLM 으로 흐름만 확인")
    common.add_argument("--json-tools", action="store_true", help="tool calling 대신 JSON 프롬프트 방식")
    common.add_argument("--no-hdmi", action="store_true", help="HDMI 대신 adb screencap 사용")
    common.add_argument("--no-record", action="store_true", help="HDMI 녹화(mp4) 안 함")
    common.add_argument("--slack", action="store_true", help="결과를 Slack 으로 알림")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", parents=[common], help="연결 점검")

    for name, h in (("scenario", "시나리오(테스트 케이스) 수행"), ("explore", "탐색 테스트"), ("repro", "이슈 재현")):
        sp = sub.add_parser(name, parents=[common], help=h)
        sp.add_argument("text", nargs="*", help="테스트 내용 또는 파일 경로")
        sp.add_argument("--file", help="테스트 내용 파일 (.md)")
        sp.add_argument("--max-steps", type=int, help="최대 행동 수")
        if name == "repro":
            sp.add_argument("--attempts", type=int, default=5, help="재현 시도 횟수")

    ap = sub.add_parser("aging", parents=[common], help="에이징 (반복 + 이상 감지)")
    ap.add_argument("--action", choices=["zap", "keys", "reboot"], default="zap",
                    help="zap: 채널 전환, keys: 키 시퀀스 반복, reboot: 재부팅 반복")
    ap.add_argument("--key", action="append", help="누를 키 (여러 번 지정하면 순서대로)")
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--interval", type=float, default=10, help="회차 간격(초)")
    ap.add_argument("--settle", type=float, default=3, help="조작 후 판정 전 대기(초)")
    ap.add_argument("--check-sec", type=float, default=3, help="영상 확인 시간(초)")
    ap.add_argument("--expect-motion", action="store_true", help="keys 동작에서도 영상 움직임을 기대")
    ap.add_argument("--stop-on-anomaly", action="store_true", help="이상이 생기면 멈춤 (상태 보존)")
    ap.add_argument("--boot-timeout", type=float, default=600)
    ap.add_argument("--no-llm", action="store_true", help="LLM 분석 없이 규칙만")

    lp = sub.add_parser("learn-keys", parents=[common], help="리모컨 키를 눌러 keycode/앱 키 이름 확인")
    lp.add_argument("--save", action="store_true", help="끝난 뒤 이름/설명을 물어보고 config.json 에 저장")
    lp.add_argument("--seconds", type=float, help="이 시간이 지나면 자동으로 끝냄 (기본: Ctrl-C 까지)")

    args = p.parse_args(argv)
    cfg = load_config(args.config)
    if args.serial:
        cfg["device"]["serial"] = args.serial if ":" in args.serial or args.serial.count(".") != 3 \
            else args.serial + ":5555"
    if args.no_hdmi:
        cfg["hdmi"]["enabled"] = False
    if args.no_record:
        cfg["hdmi"]["record"] = False
    if args.slack:
        cfg["slack"]["enabled"] = True

    if args.cmd == "check":
        return cmd_check(cfg, args)
    if args.cmd == "learn-keys":
        from . import learnkeys
        if args.mock:
            from .mock import MockAdb
            adb = MockAdb()
        else:
            from .device import Adb
            adb = Adb(cfg["device"]["serial"])
            if not adb.ensure_online(10):
                sys.exit(f"에러: adb 연결 실패: {cfg['device']['serial']}")
        return learnkeys.run(cfg, adb, args.save, args.seconds)
    if args.cmd == "aging":
        return cmd_aging(cfg, args)
    return cmd_agent(cfg, args, args.cmd)


if __name__ == "__main__":
    sys.exit(main())
