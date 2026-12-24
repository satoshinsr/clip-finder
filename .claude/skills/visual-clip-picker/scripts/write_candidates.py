#!/usr/bin/env python3
"""Validate ranked clips against the CLAUDE.md schema, then save JSON and Markdown."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections import Counter
from pathlib import PurePosixPath, PureWindowsPath

# Importing the shared helpers must not leave a __pycache__ outside data/ and outputs/.
sys.dont_write_bytecode = True

from extract_keyframes import (  # noqa: E402
    EXIT_CONFLICT,
    EXIT_OK,
    PROJECT_ROOT,
    TOLERANCE_SEC,
    PickerError,
    Signals,
    clip_id,
    display_path,
    load_json,
    load_signals,
    move_into_place,
    report_conflicts,
    require_allowed,
    run_safely,
    spike_score,
    window_errors,
)
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter  # noqa: E402

MAX_CLIPS = 8
MIN_CLIPS = 5  # Fewer is allowed, because weak clips should not be added as padding.
# Two saved clips may share at most this much footage. Of a pair that shares more,
# only the higher-scoring clip is kept.
MAX_OVERLAP_SEC = 5.0


class Candidate(BaseModel):
    """One item of clip_candidates.json. Keep in step with the schema in CLAUDE.md."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    source_url: str = Field(pattern=r"^https://")
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)
    duration_sec: float = Field(gt=0)
    hook_text: str = Field(min_length=1)
    suggested_title: str = Field(min_length=1)
    viral_score: float = Field(ge=0, le=100)
    visual_score: float = Field(ge=0, le=100)
    audio_spike_score: float = Field(ge=0, le=100)
    reasoning: str = Field(min_length=1)
    keyframe_paths: list[str]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check ranked clips and save outputs/<video_id>_clip_candidates.json and .md."
    )
    parser.add_argument("--signals", required=True, help="signals.json of the video")
    parser.add_argument("--input", required=True, help="draft JSON array of candidates")
    parser.add_argument(
        "--dry-run", action="store_true", help="check the draft and write nothing"
    )
    parser.add_argument("--force", action="store_true", help="replace existing output files")
    return parser.parse_args(argv)


def keyframe_error(value: str) -> str | None:
    if not value or "\\" in value or PureWindowsPath(value).anchor:
        return f"keyframe path must be relative with forward slashes: {value!r}"
    try:
        exists = require_allowed(value).is_file()
    except PickerError as exc:
        return str(exc)
    return None if exists else f"keyframe does not exist: {value}"


def check(clips: list[Candidate], signals: Signals) -> None:
    """Check the rules that a JSON Schema cannot express."""
    errors: list[str] = []
    if not clips:
        errors.append("the list is empty")
    errors += [
        f"id {name} appears {count} times"
        for name, count in Counter(clip.id for clip in clips).items() if count > 1
    ]
    for clip in clips:
        start, end = clip.start_sec, clip.end_sec
        found = window_errors(start, end, signals.duration_sec)
        # The small extra allows for binary rounding at exactly 0.01.
        if abs(clip.duration_sec - (end - start)) > TOLERANCE_SEC + 1e-9:
            found.append(f"duration_sec must be {end - start:.3f}")
        if clip.source_url != signals.source_url:
            found.append(f"source_url must be {signals.source_url}")
        expected_id = clip_id(signals.video_id, start, end)
        if clip.id != expected_id:
            found.append(f"id does not match its times, which give {expected_id}")
        expected_score = spike_score(signals, start, end)
        if abs(clip.audio_spike_score - expected_score) > 0.05:
            found.append(f"audio_spike_score must be {expected_score:g}, from signals.json")
        found += [error for path in clip.keyframe_paths if (error := keyframe_error(path))]
        errors += [f"{clip.id}: {error}" for error in found]
    if errors:
        raise PickerError("The draft is not valid:\n  " + "\n  ".join(errors))


def rank_key(clip: Candidate) -> tuple[float, float, float, float]:
    """Best first: viral_score, then visual_score and audio_spike_score, then earlier start."""
    return (-clip.viral_score, -clip.visual_score, -clip.audio_spike_score, clip.start_sec)


def overlap_sec(a: Candidate, b: Candidate) -> float:
    return min(a.end_sec, b.end_sec) - max(a.start_sec, b.start_sec)


def drop_overlaps(
    clips: list[Candidate],
) -> tuple[list[Candidate], list[tuple[Candidate, Candidate, float]]]:
    """Rank the clips and keep each one only if it shares at most MAX_OVERLAP_SEC
    with every better clip already kept.

    Returns the kept clips, best first, and (dropped, kept_rival, overlap) for the rest.
    """
    kept: list[Candidate] = []
    dropped: list[tuple[Candidate, Candidate, float]] = []
    for clip in sorted(clips, key=rank_key):
        # The small extra allows for binary rounding at exactly MAX_OVERLAP_SEC.
        rival = next(
            (k for k in kept if overlap_sec(clip, k) > MAX_OVERLAP_SEC + 1e-9), None
        )
        if rival is None:
            kept.append(clip)
        else:
            dropped.append((clip, rival, overlap_sec(clip, rival)))
    return kept, dropped


def format_time(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600}:{total // 60 % 60:02d}:{total % 60:02d}"


def md(value: object) -> str:
    """Escape text for a Markdown line or table cell. Transcripts come from YouTube."""
    text = " ".join(str(value).split())
    return re.sub(r"([\\`*_\[\]<>|#])", r"\\\1", text)


def image_link(label: str, path: str) -> str:
    """Link an image from outputs/, where the summary is saved."""
    parts = PurePosixPath(path)
    if parts.parts[0] == "outputs":
        return f"![{label}](<{parts.relative_to('outputs')}>)"
    return f"![{label}](<../{parts}>)"


def render_markdown(clips: list[Candidate], signals: Signals) -> str:
    lines = [
        f"# Clip candidates: {md(signals.title or signals.video_id)}",
        "",
        f"Source: <{signals.source_url}>",
        "",
        "| Rank | Time | Length | Title | Viral | Visual | Audio |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rank, clip in enumerate(clips, 1):
        lines.append(
            f"| {rank} | {format_time(clip.start_sec)} to {format_time(clip.end_sec)} "
            f"| {clip.duration_sec:.1f}s | {md(clip.suggested_title)} | {clip.viral_score:g} "
            f"| {clip.visual_score:g} | {clip.audio_spike_score:g} |"
        )
    for rank, clip in enumerate(clips, 1):
        link = f"https://www.youtube.com/watch?v={signals.video_id}&t={int(clip.start_sec)}s"
        lines += [
            "",
            f"## {rank}. {md(clip.suggested_title)}",
            "",
            f"- **Time:** [{format_time(clip.start_sec)} to {format_time(clip.end_sec)}]({link}) "
            f"({clip.start_sec:g}s to {clip.end_sec:g}s)",
            f"- **Hook:** {md(clip.hook_text)}",
            f"- **Why:** {md(clip.reasoning)}",
            f"- **ID:** `{clip.id}`",
        ]
        if clip.keyframe_paths:
            images = [
                image_link(f"Keyframe {n}", path) for n, path in enumerate(clip.keyframe_paths, 1)
            ]
            lines += ["", " ".join(images)]
    return "\n".join(lines) + "\n"


def run(args: argparse.Namespace) -> int:
    signals = load_signals(args.signals)
    clips = load_json(args.input, TypeAdapter(list[Candidate]), "clip candidates")
    check(clips, signals)
    clips, dropped = drop_overlaps(clips)
    if dropped:
        print(f"Dropped {len(dropped)} clip(s) that overlap a higher-scoring clip "
              f"by more than {MAX_OVERLAP_SEC:g}s:")
        for clip, rival, shared in dropped:
            print(f"  {clip.id} (viral {clip.viral_score:g}) overlaps "
                  f"{rival.id} (viral {rival.viral_score:g}) by {shared:.2f}s")
    if len(clips) > MAX_CLIPS:
        raise PickerError(
            f"The draft is not valid:\n  {len(clips)} clips after removing overlaps, "
            f"but the maximum is {MAX_CLIPS}"
        )

    output_dir = PROJECT_ROOT / "outputs"
    stem = f"{signals.video_id}_clip_candidates"
    contents = {
        output_dir / f"{stem}.json": json.dumps(
            [clip.model_dump() for clip in clips], ensure_ascii=False, indent=2, allow_nan=False
        ) + "\n",
        output_dir / f"{stem}.md": render_markdown(clips, signals),
    }
    conflicts = [path for path in contents if path.exists()]
    work_dir = require_allowed(output_dir / ".partial" / signals.video_id)

    print(f"{len(clips)} valid clip(s)")
    if len(clips) < MIN_CLIPS:
        print(f"Note: the aim is {MIN_CLIPS} to {MAX_CLIPS}. Tell the user why there are fewer.")
    for rank, clip in enumerate(clips, 1):
        print(f"  {rank}. {clip.viral_score:5.1f}  {format_time(clip.start_sec)}  "
              f"{clip.suggested_title}")
    for path in contents:
        print(f"  output:  {display_path(path)}{'  [EXISTS]' if path.exists() else ''}")
    print(f"  working: {display_path(work_dir)}/ (removed afterwards)")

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
        for path, text in contents.items():
            (work_dir / path.name).write_text(text, encoding="utf-8")
        for path in contents:
            move_into_place(work_dir / path.name, path, args.force)
            print(f"  saved {display_path(path)}")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        try:
            work_dir.parent.rmdir()
        except OSError:
            pass  # Another run is still using it.
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(run_safely(run, parse_args()))
