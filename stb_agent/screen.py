"""화면 소스: HDMI 캡처(기본) 또는 adb screencap.

HDMI 는 ffmpeg 를 하나 띄워서 (1) 판정용 jpg 를 초당 sample_fps 장씩 덮어쓰고 (2) 필요하면 mp4 로 녹화한다.
검은 화면/멈춤 판정은 프레임을 64x36 흑백으로 줄인 값으로 계산한다 (추가 파이썬 패키지 없음).
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

THUMB_W, THUMB_H = 64, 36


def thumb(path: str) -> bytes | None:
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", path,
         "-vf", f"scale={THUMB_W}:{THUMB_H},format=gray", "-f", "rawvideo", "-"],
        capture_output=True, timeout=15)
    if p.returncode != 0 or len(p.stdout) != THUMB_W * THUMB_H:
        return None
    return p.stdout


def stats(th: bytes) -> tuple:
    n = len(th)
    mean = sum(th) / n
    var = sum((b - mean) ** 2 for b in th) / n
    return mean, math.sqrt(var)


def diff(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


@dataclass
class Frame:
    path: str
    ts: float
    thumb: bytes = field(repr=False)
    mean: float
    std: float


class ScreenSource:
    """공통 판정 로직. 하위 클래스는 _new_frame() 만 구현한다."""

    def __init__(self, cfg: dict, frames_dir: Path):
        self.cfg = cfg
        self.frames_dir = Path(frames_dir)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.seq = 0
        self.last: Frame | None = None
        h = cfg["hdmi"]
        self.black_mean = h["black_mean"]
        self.black_std = h["black_std"]
        self.freeze_diff = h["freeze_diff"]

    # 하위 클래스 구현: 새 프레임 파일 경로 (임시) 를 돌려준다. 실패하면 None
    def _new_frame(self, timeout: float) -> str | None:
        raise NotImplementedError

    def start(self):
        pass

    def stop(self):
        pass

    def is_black(self, f: Frame) -> bool:
        return f.mean < self.black_mean and f.std < self.black_std

    def _read(self, timeout: float = 3) -> Frame | None:
        src = self._new_frame(timeout)
        if not src:
            return None
        th = thumb(src)
        if th is None:
            return None
        m, s = stats(th)
        return Frame(src, time.time(), th, m, s)

    def grab(self, tag: str = "") -> Frame | None:
        """새 프레임을 frames/ 에 저장하고 돌려준다."""
        f = self._read()
        if not f:
            return None
        self.seq += 1
        name = f"{self.seq:04d}" + (f"_{tag}" if tag else "") + ".jpg"
        dst = self.frames_dir / name
        shutil.copyfile(f.path, dst)
        f.path = str(dst)
        self.last = f
        return f

    def describe(self, f: Frame) -> str:
        state = "검은 화면" if self.is_black(f) else "영상/화면 있음"
        return f"밝기 평균 {f.mean:.0f}, 편차 {f.std:.0f} ({state})"

    def analyze(self, seconds: float = 5.0, save: bool = True) -> dict:
        """seconds 동안 프레임을 모아 검은 화면/멈춤/움직임을 판단한다."""
        frames = []
        end = time.time() + seconds
        while time.time() < end:
            f = self._read(timeout=2)
            if f:
                frames.append(f)
        if not frames:
            return {"ok": False, "error": "프레임을 받지 못함 (HDMI 신호 없음 또는 캡처 장치 문제)"}
        diffs = [diff(a.thumb, b.thumb) for a, b in zip(frames, frames[1:])]
        black = sum(1 for f in frames if self.is_black(f))
        # 가장 길게 변화가 없던 구간(초)
        still, longest = 0.0, 0.0
        for (a, b), d in zip(zip(frames, frames[1:]), diffs):
            still = still + (b.ts - a.ts) if d < self.freeze_diff else 0.0
            longest = max(longest, still)
        res = {
            "ok": True,
            "samples": len(frames),
            "seconds": round(frames[-1].ts - frames[0].ts, 1),
            "black_ratio": round(black / len(frames), 2),
            "motion_avg": round(sum(diffs) / len(diffs), 2) if diffs else 0.0,
            "longest_still_sec": round(longest, 1),
            "all_still": bool(diffs) and all(d < self.freeze_diff for d in diffs),
            "brightness": round(sum(f.mean for f in frames) / len(frames), 1),
        }
        if save:
            last = frames[-1]
            self.seq += 1
            dst = self.frames_dir / f"{self.seq:04d}_analyze.jpg"
            shutil.copyfile(last.path, dst)
            last.path = str(dst)
            self.last = last
            res["frame"] = str(dst)
        return res

    def wait_change(self, ref: Frame, timeout: float = 10.0) -> dict:
        """키 입력 직후 호출: 화면이 ref 와 달라지고 검은 화면이 아니게 될 때까지 걸린 시간 (채널 전환 시간 근사)."""
        start = time.time()
        saw_black = False
        while time.time() - start < timeout:
            f = self._read(timeout=2)
            if not f:
                continue
            if self.is_black(f):
                saw_black = True
                continue
            if diff(f.thumb, ref.thumb) >= max(self.freeze_diff * 4, 3.0):
                return {"changed": True, "sec": round(f.ts - start, 2), "saw_black": saw_black}
        return {"changed": False, "sec": None, "saw_black": saw_black}


class HdmiSource(ScreenSource):
    def __init__(self, cfg: dict, frames_dir: Path, work_dir: Path, video_path: Path | None):
        super().__init__(cfg, frames_dir)
        self.work = Path(work_dir)
        self.work.mkdir(parents=True, exist_ok=True)
        self.latest = self.work / "latest.jpg"
        self.video_path = video_path
        self.proc: subprocess.Popen | None = None
        self._last_mtime = 0

    def start(self):
        h = self.cfg["hdmi"]
        w, hh = h["frame_size"].split("x")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               "-f", "avfoundation", "-pixel_format", "uyvy422",
               "-framerate", str(h["input_fps"]), "-video_size", h["input_size"],
               "-i", f"{h['video_device']}:none",
               "-map", "0:v", "-vf", f"fps={h['sample_fps']},scale={w}:{hh}",
               "-q:v", "4", "-update", "1", "-atomic_writing", "1", str(self.latest)]
        if self.video_path:
            cmd += ["-map", "0:v", "-c:v", "h264_videotoolbox", "-b:v", h["record_bitrate"],
                    "-movflags", "+frag_keyframe+empty_moov", str(self.video_path)]
        self._log = open(self.work / "ffmpeg.log", "ab")
        self.proc = subprocess.Popen(cmd, stdout=self._log, stderr=self._log, stdin=subprocess.DEVNULL)
        end = time.time() + 15
        while time.time() < end:
            if self.latest.exists():
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.3)
        err = (self.work / "ffmpeg.log").read_text(errors="replace")[-800:]
        self.stop()
        raise RuntimeError(
            f"HDMI 캡처 시작 실패 ('{h['video_device']}'): 15초 안에 프레임이 오지 않음.\n"
            "  - 실행 중인 앱(터미널/Claude)에 카메라 권한이 있는지 확인: "
            "시스템 설정 > 개인정보 보호 및 보안 > 카메라\n"
            "  - STB HDMI 출력이 캡처 장치에 연결되어 있고 STB 가 켜져 있는지 확인\n"
            "  - 장치 이름 확인: ffmpeg -f avfoundation -list_devices true -i \"\"\n" + err)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            # q 를 보내면 mp4 를 정상 종료하지만 stdin 이 닫혀 있으니 SIGINT 를 쓴다
            self.proc.send_signal(2)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def _new_frame(self, timeout: float) -> str | None:
        end = time.time() + timeout
        while time.time() < end:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError("HDMI 캡처 ffmpeg 가 종료됨 (캡처 장치 연결 확인)")
            try:
                m = os.stat(self.latest).st_mtime_ns
            except FileNotFoundError:
                m = 0
            if m and m != self._last_mtime:
                self._last_mtime = m
                tmp = self.work / "read.jpg"
                shutil.copyfile(self.latest, tmp)
                return str(tmp)
            time.sleep(0.05)
        return None


class ScreencapSource(ScreenSource):
    """HDMI 캡처 장치가 없을 때. 영상(DRM/터널 모드) 레이어는 검게 나올 수 있다."""

    def __init__(self, cfg: dict, frames_dir: Path, work_dir: Path, adb):
        super().__init__(cfg, frames_dir)
        self.adb = adb
        self.work = Path(work_dir)
        self.work.mkdir(parents=True, exist_ok=True)

    def _new_frame(self, timeout: float) -> str | None:
        png = self.work / "cap.png"
        jpg = self.work / "cap.jpg"
        if not self.adb.screencap(str(png)):
            return None
        w, h = self.cfg["hdmi"]["frame_size"].split("x")
        p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(png),
                            "-vf", f"scale={w}:{h}", "-q:v", "4", str(jpg)], capture_output=True)
        return str(jpg) if p.returncode == 0 else None
