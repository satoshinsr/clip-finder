#!/usr/bin/env python3
"""Extract start, middle and end keyframes for each candidate clip window."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
except ModuleNotFoundError:
    print("Error: pydantic is not installed. Run:\n"
          "    python -m pip install -r requirements.txt", file=sys.stderr)
    sys.exit(2)

# <root>/.claude/skills/visual-clip-picker/scripts/extract_keyframes.py
PROJECT_ROOT = Path(__file__).resolve().parents[4]
ALLOWED_ROOTS = ("data", "outputs")
KEYFRAMES_DIR = PROJECT_ROOT / "outputs" / "keyframes"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_INTERRUPTED = 130

MAX_WIDTH = 640
MAX_WINDOWS = 15
MIN_WINDOWS = 12  # Fewer is allowed, because short videos cannot supply 12.
MIN_CLIP_SEC = 15.0
MAX_CLIP_SEC = 60.0
TOLERANCE_SEC = 0.01

EDGE_SEC = 1.0  # A spike closer than this to an edge would repeat the edge frame.
END_OFFSET_SEC = 0.1  # The frame at end_sec itself belongs to whatever comes next.
# Retried in this order when there is no frame at the requested time, which
# happens at the end of a video whose picture stops before its sound.
STEP_BACK_SEC = (0.0, 0.25, 1.0, 2.0)

FFMPEG_HINT = (
    "ffmpeg and ffprobe are needed but are not on PATH.\n"
    "  Install them, then open a new terminal:\n"
    "    winget install --id Gyan.FFmpeg -e"
)


class PickerError(Exception):
    """An expected failure with a message that is safe to show to the user."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


class Model(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class Spike(Model):
    start_sec: float
    peak_sec: float
    end_sec: float
    audio_spike_score: float


class Files(Model):
    video: str


class Signals(Model):
    video_id: str = Field(pattern=r"^[A-Za-z0-9_-]{11}$")
    source_url: str = Field(pattern=r"^https://")
    title: str | None = None
    duration_sec: float = Field(gt=0)
    files: Files
    audio_spikes: list[Spike]


class Window(Model):
    """Other fields in the windows file, such as notes, are ignored."""

    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)


@dataclass
class Keyframe:
    label: str
    time_sec: float
    target: Path


@dataclass
class Clip:
    id: str
    window: Window
    spike_score: float
    keyframes: list[Keyframe]


# --- Shared with write_candidates.py ----------------------------------------


def display_path(path: Path) -> str:
    try:
        return path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def require_allowed(value: str | Path) -> Path:
    """Resolve a path from the project root and reject anything outside data/ and outputs/."""
    resolved = (PROJECT_ROOT / value).resolve()
    if not any(resolved.is_relative_to(PROJECT_ROOT / name) for name in ALLOWED_ROOTS):
        raise PickerError(f"Path must be inside data/ or outputs/: {resolved}", EXIT_USAGE)
    return resolved


def format_errors(exc: ValidationError) -> str:
    return "\n".join(
        f"  {'.'.join(map(str, error['loc'])) or '(file)'}: {error['msg']}"
        for error in exc.errors()
    )


def load_json(value: str, adapter: TypeAdapter, label: str) -> Any:
    path = require_allowed(value)
    try:
        return adapter.validate_json(path.read_text(encoding="utf-8-sig"))
    except ValidationError as exc:
        raise PickerError(
            f"{display_path(path)} is not a valid {label} file:\n{format_errors(exc)}",
            EXIT_USAGE,
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise PickerError(f"Cannot read the {label} file: {exc}", EXIT_USAGE) from exc


def load_signals(value: str) -> Signals:
    return load_json(value, TypeAdapter(Signals), "signals")


def clip_id(video_id: str, start_sec: float, end_sec: float) -> str:
    """The same window always gets the same id, whatever else is in the list."""
    return f"{video_id}_{int(start_sec):05d}-{int(end_sec):05d}"


def spike_score(signals: Signals, start: float, end: float) -> float:
    """Return the score of the strongest spike that overlaps the window, or 0."""
    return max(
        (s.audio_spike_score for s in signals.audio_spikes
         if s.start_sec < end and s.end_sec > start),
        default=0.0,
    )


def window_errors(start: float, end: float, duration: float) -> list[str]:
    if end <= start:
        return ["end_sec must be greater than start_sec"]
    errors = []
    length = end - start
    if not MIN_CLIP_SEC - TOLERANCE_SEC <= length <= MAX_CLIP_SEC + TOLERANCE_SEC:
        errors.append(
            f"lasts {length:.2f}s, but must last {MIN_CLIP_SEC:g} to {MAX_CLIP_SEC:g}s"
        )
    if end > duration + TOLERANCE_SEC:
        errors.append(f"ends at {end:g}s, after the video ends at {duration:g}s")
    return errors


def report_conflicts(conflicts: list[Path]) -> None:
    print("\nThese files already exist, so nothing can be written:", file=sys.stderr)
    for path in conflicts:
        print(f"  {display_path(path)}", file=sys.stderr)
    print("Pass --force to replace them.", file=sys.stderr)


def move_into_place(source: Path, target: Path, force: bool) -> None:
    if force:
        os.replace(source, target)
        return
    if target.exists():
        raise PickerError(
            f"{display_path(target)} appeared during the run, so it was not replaced.",
            EXIT_CONFLICT,
        )
    os.rename(source, target)


def run_safely(run: Callable[[argparse.Namespace], int], args: argparse.Namespace) -> int:
    """Run a script's main function and turn expected failures into exit codes."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    try:
        return run(args)
    except PickerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("\nInterrupted. Run the same command again.", file=sys.stderr)
        return EXIT_INTERRUPTED


# --- Planning ---------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract 3 JPEG keyframes (start, loudest moment, end) per candidate "
        "window into outputs/keyframes/."
    )
    parser.add_argument("--signals", required=True, help="signals.json of the video")
    parser.add_argument(
        "--windows", required=True,
        help=f"JSON array of up to {MAX_WINDOWS} objects with start_sec and end_sec",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show the plan and write nothing"
    )
    parser.add_argument("--force", action="store_true", help="replace existing keyframes")
    return parser.parse_args(argv)


def probe_video_duration(path: Path) -> float | None:
    """Return the length of the picture, which can be shorter than the sound."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_type,duration", "-of", "default=nw=1", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, check=False,
    )
    if result.returncode != 0 or "codec_type=video" not in result.stdout:
        detail = result.stderr.strip() or "it has no video stream"
        raise PickerError(f"Cannot read {display_path(path)}: {detail}")
    match = re.search(r"^duration=([\d.]+)", result.stdout, re.MULTILINE)
    return float(match[1]) if match else None


def middle_time(signals: Signals, window: Window) -> tuple[float, str]:
    """Return the peak of the strongest spike inside the window, else the midpoint."""
    inside = [
        s for s in signals.audio_spikes
        if window.start_sec + EDGE_SEC <= s.peak_sec <= window.end_sec - EDGE_SEC
    ]
    if inside:
        return max(inside, key=lambda s: s.audio_spike_score).peak_sec, "spike peak"
    return (window.start_sec + window.end_sec) / 2, "midpoint, no spike"


def make_clips(signals: Signals, windows: list[Window], video_duration: float) -> list[Clip]:
    errors: list[str] = []
    if not windows:
        errors.append("the list is empty")
    if len(windows) > MAX_WINDOWS:
        errors.append(f"{len(windows)} windows, but the maximum is {MAX_WINDOWS}")
    last = max(video_duration - END_OFFSET_SEC, 0.0)
    clips: list[Clip] = []
    seen: dict[str, int] = {}
    for number, window in enumerate(windows, 1):
        start, end = window.start_sec, window.end_sec
        errors += [
            f"window {number}: {error}"
            for error in window_errors(start, end, signals.duration_sec)
        ]
        identity = clip_id(signals.video_id, start, end)
        if identity in seen:
            errors.append(f"window {number}: nearly the same as window {seen[identity]}")
        seen.setdefault(identity, number)
        middle, middle_label = middle_time(signals, window)
        times = [
            ("start", start),
            (middle_label, middle),
            ("end", max(end - END_OFFSET_SEC, start)),
        ]
        keyframes = [
            Keyframe(label, min(time, last), KEYFRAMES_DIR / f"{identity}_{n:02d}.jpg")
            for n, (label, time) in enumerate(times, 1)
        ]
        clips.append(Clip(identity, window, spike_score(signals, start, end), keyframes))
    if errors:
        raise PickerError("Invalid windows:\n  " + "\n  ".join(errors), EXIT_USAGE)
    return clips


# --- Extraction -------------------------------------------------------------


def extract_frame(video: Path, time_sec: float, target: Path) -> None:
    """Save the frame at time_sec, or a slightly earlier one if there is none."""
    detail = ""
    for step in STEP_BACK_SEC:
        target.unlink(missing_ok=True)
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
             "-ss", f"{max(time_sec - step, 0.0):.3f}", "-i", str(video),
             "-map", "0:v:0", "-frames:v", "1",
             "-vf", f"scale=w='min({MAX_WIDTH},iw)':h=-2:out_range=full,format=yuvj420p",
             "-q:v", "3", "-update", "1", "-f", "image2", str(target)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, check=False,
        )
        # Past the last frame, ffmpeg either fails or succeeds and writes nothing.
        if result.returncode == 0 and target.is_file() and target.stat().st_size:
            return
        detail = result.stderr.strip() or detail
    raise PickerError(
        f"No frame at {time_sec:.2f}s in {display_path(video)}. {detail}".strip()
    )


def run(args: argparse.Namespace) -> int:
    signals = load_signals(args.signals)
    windows = load_json(args.windows, TypeAdapter(list[Window]), "windows")
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise PickerError(FFMPEG_HINT, EXIT_USAGE)
    video = require_allowed(signals.files.video)
    if not video.is_file():
        raise PickerError(
            f"The video is missing: {display_path(video)}. Run stream-signal-scanner again.",
            EXIT_USAGE,
        )
    clips = make_clips(signals, windows, probe_video_duration(video) or signals.duration_sec)
    keyframes = [frame for clip in clips for frame in clip.keyframes]
    conflicts = [frame.target for frame in keyframes if frame.target.exists()]
    work_dir = require_allowed(KEYFRAMES_DIR / ".partial" / signals.video_id)

    print(f"Video {signals.video_id}: {display_path(video)}")
    if len(clips) < MIN_WINDOWS:
        print(f"Note: {len(clips)} window(s). Use {MIN_WINDOWS} to {MAX_WINDOWS} "
              "unless the video is too short.")
    for clip in clips:
        print(f"\n{clip.id}  {clip.window.start_sec:g}s to {clip.window.end_sec:g}s  "
              f"audio_spike_score={clip.spike_score:g}")
        for frame in clip.keyframes:
            mark = "  [EXISTS]" if frame.target.exists() else ""
            print(f"  {frame.time_sec:9.2f}s  {display_path(frame.target)}  "
                  f"({frame.label}){mark}")
    print(f"\nWorking folder: {display_path(work_dir)}/ (removed afterwards)")

    if conflicts and not args.force:
        report_conflicts(conflicts)
        if args.dry_run:
            print("\nDry run: nothing was written.")
        return EXIT_CONFLICT
    if args.dry_run:
        print("\nDry run: nothing was written.")
        if conflicts:
            print(f"--force would overwrite {len(conflicts)} existing file(s).")
        return EXIT_OK

    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Extract everything first, so that an ffmpeg failure saves nothing.
        for frame in keyframes:
            extract_frame(video, frame.time_sec, work_dir / frame.target.name)
        for frame in keyframes:
            move_into_place(work_dir / frame.target.name, frame.target, args.force)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        try:
            work_dir.parent.rmdir()
        except OSError:
            pass  # Another run is still using it.
    print(f"\nSaved {len(keyframes)} keyframe(s) in {display_path(KEYFRAMES_DIR)}/")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(run_safely(run, parse_args()))
