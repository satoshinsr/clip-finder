#!/usr/bin/env python3
"""Render clip candidates as 1080x1920 Shorts with Remotion.

Each clip gets a face-tracked layout (talking-head crop, split-screen facecam,
or blur-bg fallback) from track_subject.py and animated word-synced captions.
Audio is normalised to -14 LUFS with the same two-pass loudnorm as
auto-clip-exporter, and files use its <genre>_clip<NN>_<slug>.mp4 naming.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import track_subject as ts  # noqa: E402  (also loads auto-clip-exporter)

ex = ts.ex
ExportError = ex.ExportError

SKILL_DIR = Path(__file__).resolve().parents[1]
REMOTION_DIR = SKILL_DIR / "remotion-renderer"
CAPTION_STYLES = ("active-pop", "highlight-box", "word-pop")
NODE_MIN_MAJOR = 18
NODE_HINT = (
    "Node.js 18 or newer is needed for Remotion but `node` is not on PATH.\n"
    "  Install it, then open a new terminal:\n"
    "    winget install --id OpenJS.NodeJS.LTS -e"
)
NPM_HINT = (
    "The Remotion project's packages are not installed. Run once (about 200 MB):\n"
    f"    npm install --prefix \"{REMOTION_DIR}\""
)


@dataclass
class RenderJob:
    job: Any  # export_clips.Job
    tracking: Path
    reuse_tracking: bool

    @property
    def targets(self) -> list[Path]:
        return self.job.targets + ([] if self.reuse_tracking else [self.tracking])


# --- Checks -----------------------------------------------------------------


def node_problem() -> str | None:
    node = shutil.which("node")
    if not node:
        return NODE_HINT
    result = ex.run_cmd([node, "--version"])
    match = re.match(r"v(\d+)", result.stdout.strip())
    if not match or int(match[1]) < NODE_MIN_MAJOR:
        return f"Node.js {NODE_MIN_MAJOR}+ is needed; found {result.stdout.strip() or 'unknown'}"
    if not (REMOTION_DIR / "node_modules" / "@remotion" / "renderer").is_dir():
        return NPM_HINT
    return None


def hex_colour(value: str) -> str:
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        raise argparse.ArgumentTypeError(f"expected a colour like #FFE600, not {value!r}")
    return value.upper()


# --- Inputs for Remotion ----------------------------------------------------


def caption_words(words: list[Any]) -> list[dict[str, Any]]:
    """Clip-relative words in @remotion/captions Caption format (leading space = new word)."""
    out = []
    for i, w in enumerate(words):
        text = w.word.strip()
        if not text:
            continue
        start = round(w.start_sec * 1000)
        end = max(round(w.end_sec * 1000), start + 1)
        out.append({"text": text if not out else f" {text}", "startMs": start, "endMs": end,
                    "timestampMs": (start + end) // 2, "confidence": None})
    return out


def load_tracking(path: Path, start: float, end: float) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(doc["segments"], list) or not isinstance(doc["samples"], list):
            raise TypeError("segments and samples must be lists")
        doc["source"]["width"], doc["source"]["height"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ExportError(f"{ex.display_path(path)} is not a valid tracking file: {exc}",
                          ex.EXIT_USAGE) from exc
    if abs(doc.get("start_sec", -1) - start) > 0.05 or abs(doc.get("end_sec", -1) - end) > 0.05:
        raise ExportError(
            f"{ex.display_path(path)} was made for {doc.get('start_sec')}-{doc.get('end_sec')}s, "
            f"not {start:g}-{end:g}s. Drop --reuse-tracking and pass --force to redo it.",
            ex.EXIT_USAGE)
    return doc


def cut_video(source: Path, job: Any, target: Path) -> None:
    """Exact-frame silent cut of the clip window, with short GOPs for fast seeking.

    The cut is resampled to the composition's frame rate: Remotion's compositor
    fails with "No frame found at position" on 60 fps sources.
    """
    result = ex.run_cmd([
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-ss", f"{job.start:.3f}", "-i", str(source), "-t", f"{job.duration:.3f}",
        "-map", "0:v:0", "-an", "-vf", f"fps={ex.FPS}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "15",
        "-g", "15", "-bf", "0", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(target),
    ])
    if result.returncode != 0 or not target.is_file():
        raise ExportError(f"ffmpeg could not cut {job.candidate.id}:\n"
                          f"{result.stderr.strip()[-1200:]}")


def cut_audio(source: Path, job: Any, target: Path) -> None:
    """Two-pass loudnorm to -14 LUFS, as auto-clip-exporter does."""
    measured = ex.measure_loudness(source, job)
    result = ex.run_cmd([
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-ss", f"{job.start:.3f}", "-i", str(source), "-t", f"{job.duration:.3f}",
        "-map", "0:a:0", "-vn",
        "-af", f"{ex.loudnorm_filter(measured)},aresample={ex.AUDIO_RATE}",
        "-c:a", "aac", "-b:a", "192k", "-ar", str(ex.AUDIO_RATE), "-ac", "2", str(target),
    ])
    if result.returncode != 0 or not target.is_file():
        raise ExportError(f"ffmpeg could not normalise the audio of {job.candidate.id}:\n"
                          f"{result.stderr.strip()[-1200:]}")


def mux(video: Path, audio: Path | None, target: Path) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(video)]
    if audio:
        cmd += ["-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    cmd += ["-c", "copy", "-movflags", "+faststart", str(target)]
    result = ex.run_cmd(cmd)
    if result.returncode != 0 or not target.is_file():
        raise ExportError(f"ffmpeg could not add the audio:\n{result.stderr.strip()[-1200:]}")


def integrated_loudness(path: Path) -> str:
    result = ex.run_cmd([
        "ffmpeg", "-hide_banner", "-nostdin", "-i", str(path), "-map", "0:a:0",
        "-af", "ebur128", "-f", "null", "-",
    ])
    found = re.findall(r"I:\s+(-?[\d.]+) LUFS", result.stderr)
    return f"{found[-1]} LUFS" if found else "not measured"


def run_remotion(jobs_file: Path) -> None:
    node = shutil.which("node")
    proc = subprocess.Popen(
        [node, str(REMOTION_DIR / "render.mjs"), str(jobs_file)], cwd=REMOTION_DIR,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )
    tail: deque[str] = deque(maxlen=40)
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        tail.append(line)
        print(f"  [remotion] {line}", flush=True)
    if proc.wait() != 0:
        raise ExportError("Remotion render failed:\n" + "\n".join(tail))


# --- Main -------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render clip candidates as 1080x1920 Shorts with Remotion: face-tracked "
        "layouts, animated word-synced captions and -14 LUFS audio.")
    parser.add_argument("--candidates", required=True,
                        help="outputs/<video_id>_clip_candidates.json")
    parser.add_argument("--clips", help="comma-separated 1-based ranks or ids, e.g. 1,2,3")
    parser.add_argument("--caption-style", choices=CAPTION_STYLES, default="active-pop",
                        help="active-pop (default), highlight-box or word-pop")
    parser.add_argument("--no-captions", action="store_true", help="render without captions")
    parser.add_argument("--highlight-color", type=hex_colour, default="#FFE600",
                        help="active word / pill colour (default #FFE600)")
    parser.add_argument("--layout", choices=tuple(ts.LAYOUTS), default="auto",
                        help="auto picks per segment from face tracking; split, crop or blur "
                        "force split-screen, talking-head crop or blurred background")
    parser.add_argument("--trim", action="append", default=[], metavar="CLIP=START:END",
                        help="override a clip's bounds in source seconds, e.g. 8=1286.9: "
                        "(repeatable)")
    parser.add_argument("--genre", help="file name prefix, e.g. pokemontcg (default as in "
                        "auto-clip-exporter)")
    parser.add_argument("--output-dir", help="default outputs/clips/<video_id>/")
    parser.add_argument("--sample-every", type=int, default=ts.DEFAULT_SAMPLE_EVERY, metavar="N",
                        help="detect faces on every Nth frame (1-15, default 4)")
    parser.add_argument("--reuse-tracking", action="store_true",
                        help="use existing .tracking/<clip_id>.json files instead of redoing them")
    parser.add_argument("--concurrency", type=int, help="Remotion render threads "
                        "(default: Remotion's choice)")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and write nothing")
    parser.add_argument("--force", action="store_true",
                        help="replace existing files that this run produces")
    args = parser.parse_args(argv)
    if not 1 <= args.sample_every <= 15:
        parser.error("--sample-every must be between 1 and 15")
    if args.concurrency is not None and args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.genre is not None:
        genre = ex.slugify_genre(args.genre)
        if not genre:
            parser.error(f"--genre {args.genre!r} has no letters or digits")
        args.genre = genre
    return args


def run(args: argparse.Namespace) -> int:
    candidates_path = ex.require_allowed(args.candidates)
    if not candidates_path.is_file():
        raise ExportError(f"{ex.display_path(candidates_path)} does not exist", ex.EXIT_USAGE)
    candidates = ex.load_candidates(candidates_path)
    video_id = ex.video_id_from(candidates_path, candidates)
    chosen = ex.select(candidates, args.clips)
    trims = ex.parse_trims(args.trim, candidates)
    unused = set(trims) - {c.id for _, c in chosen}
    if unused:
        print(f"Note: --trim given for clips that are not selected: {', '.join(sorted(unused))}")

    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise ExportError(ex.FFMPEG_HINT, ex.EXIT_USAGE)
    blocker = node_problem()
    source = ex.find_source_video(video_id)
    src_w, src_h, src_duration = ex.probe_video(source)
    audio = ex.has_audio(source)
    captions = not args.no_captions
    transcript_file = ex.DOWNLOADS_DIR / video_id / "transcript.json"
    words = ex.load_transcript(video_id) if captions or transcript_file.is_file() else []

    out_dir = ex.require_allowed(args.output_dir or ex.CLIPS_DIR / video_id)
    if out_dir.exists() and not out_dir.is_dir():
        raise ExportError(f"{ex.display_path(out_dir)} exists and is not a folder", ex.EXIT_USAGE)

    genres = ex.known_genres()
    run_genre, genre_source = args.genre, "--genre"
    if run_genre is None:
        run_genre = ex.playbook_genre(video_id, genres)
        genre_source = f"playbook named in outputs/{video_id}_clip_candidates.md"

    jobs: list[RenderJob] = []
    errors: list[str] = []
    for number, cand in chosen:
        start, end = float(cand.start_sec), float(cand.end_sec)
        trimmed = cand.id in trims
        if trimmed:
            t_start, t_end = trims[cand.id]
            start = t_start if t_start is not None else start
            end = t_end if t_end is not None else end
        if end > src_duration + ex.TOLERANCE_SEC:
            errors.append(f"clip {number} ({cand.id}): ends at {end:g}s, after the video "
                          f"ends at {src_duration:.2f}s")
        end = min(end, src_duration)
        if end - start < ex.MIN_CLIP_SEC:
            errors.append(f"clip {number} ({cand.id}): {start:g}s to {end:g}s is too short")
        genre = run_genre or ex.hashtag_genre(cand.suggested_title, genres) or ex.DEFAULT_GENRE
        slug = ex.slugify_title(cand.suggested_title) or ex.slugify_title(cand.id) or "untitled"
        stem = f"{genre}_clip{number:02d}_{slug}"
        job = ex.Job(number, cand, start, end, trimmed, out_dir / f"{stem}.mp4",
                     out_dir / f"{stem}.upload.txt", out_dir / f"{stem}.upload.json",
                     genre=genre)
        job.words = ex.clip_words(words, start, end)
        tracking = ex.require_allowed(ts.tracking_path(out_dir, cand.id))
        jobs.append(RenderJob(job, tracking, args.reuse_tracking and tracking.is_file()))
    if errors:
        raise ExportError("Invalid clips:\n  " + "\n  ".join(errors), ex.EXIT_USAGE)

    print(f"Video {video_id}: {ex.display_path(source)} ({src_w}x{src_h}, "
          f"{'with' if audio else 'NO'} audio)")
    print(f"Genre: {run_genre or ', '.join(sorted({r.job.genre for r in jobs}))} (from "
          f"{genre_source if run_genre else 'playbook hashtag in each title, else general'})")
    print(f"Renderer: Remotion ShortClip, {ex.OUT_W}x{ex.OUT_H} at {ex.FPS} fps; layout "
          f"{args.layout}; captions {args.caption_style if captions else 'off'}; audio "
          f"{ex.LOUDNESS_I:g} LUFS / {ex.LOUDNESS_TP:g} dBTP")
    if args.layout != "blur":
        print(f"Face model: {ex.display_path(ts.MODEL_PATH)} ({ts.model_status()}"
              f"{', would be downloaded from ' + ts.MODEL_URL if ts.model_status() == 'missing' else ''})")
    for r in jobs:
        job = r.job
        trim_note = (f"  [trimmed from {float(job.candidate.start_sec):g}-"
                     f"{float(job.candidate.end_sec):g}s]" if job.trimmed else "")
        cap_note = f", {len(job.words)} caption words" if captions else ""
        print(f"\n{job.number}. {job.candidate.id}  {ex.fmt_time(job.start)} to "
              f"{ex.fmt_time(job.end)} ({job.start:g}s to {job.end:g}s, {job.duration:.2f}s"
              f"{cap_note}){trim_note}")
        print(f"   {job.candidate.suggested_title}")
        if captions and not job.words:
            print("   Note: no transcript words in this window, so it will have no captions.")
        for target in r.targets:
            print(f"   {ex.display_path(target)}{'  [EXISTS]' if target.exists() else ''}")
        if r.reuse_tracking:
            print(f"   reusing {ex.display_path(r.tracking)}")

    conflicts = [t for r in jobs for t in r.targets if t.exists()]
    work_root = out_dir / ".partial-remotion"
    print(f"\nWorking folder: {ex.display_path(work_root)}/ (removed afterwards)")
    if blocker:
        print(f"\nCannot render yet: {blocker}", file=sys.stderr)

    if conflicts and not args.force:
        print("\nThese files already exist, so nothing can be written:", file=sys.stderr)
        for path in conflicts:
            print(f"  {ex.display_path(path)}", file=sys.stderr)
        print("Pass --force to replace them.", file=sys.stderr)
        if args.dry_run:
            print("\nDry run: nothing was written.")
        return ex.EXIT_CONFLICT
    if args.dry_run:
        print("\nDry run: nothing was written.")
        if conflicts:
            print(f"--force would overwrite {len(conflicts)} existing file(s).")
        return ex.EXIT_USAGE if blocker else ex.EXIT_OK
    if blocker:
        raise ExportError(blocker, ex.EXIT_USAGE)

    public = work_root / "public"
    public.mkdir(parents=True, exist_ok=True)
    try:
        render_jobs = []
        for i, r in enumerate(jobs, 1):
            job = r.job
            cid = job.candidate.id
            work = work_root / cid
            work.mkdir(parents=True, exist_ok=True)
            print(f"\nPreparing {i}/{len(jobs)}: {cid}", flush=True)
            if r.reuse_tracking:
                doc = load_tracking(r.tracking, job.start, job.end)
            else:
                doc = ts.track_clip(source, job.start, job.end, layout=args.layout,
                                    sample_every=args.sample_every, clip_id=cid,
                                    video_id=video_id)
                (work / "tracking.json").write_text(
                    json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            print(f"  Tracking: {ts.summary(doc)}")
            for warning in doc.get("warnings", []):
                print(f"  Warning: {warning}")
            (public / cid).mkdir(exist_ok=True)
            cut_video(source, job, public / cid / "clip.mp4")
            if audio:
                cut_audio(source, job, work / "audio.m4a")
            props = {
                "videoPath": f"{cid}/clip.mp4",
                "durationSec": round(job.duration, 3),
                "trackingData": doc,
                "words": caption_words(job.words),
                "captionStyle": args.caption_style if captions else "none",
                "highlightColor": args.highlight_color,
            }
            (work / "props.json").write_text(json.dumps(props, ensure_ascii=False),
                                             encoding="utf-8")
            render_jobs.append({"id": cid, "propsPath": str(work / "props.json"),
                                "output": str(work / "video.mp4")})

        jobs_file = work_root / "jobs.json"
        jobs_file.write_text(json.dumps({
            "publicDir": str(public), "bundleDir": str(work_root / "bundle"),
            "concurrency": args.concurrency, "jobs": render_jobs,
        }, indent=1), encoding="utf-8")
        print("\nRendering with Remotion ...", flush=True)
        run_remotion(jobs_file)

        staged: list[tuple[Path, Path]] = []
        for r in jobs:
            job = r.job
            work = work_root / job.candidate.id
            mux(work / "video.mp4", work / "audio.m4a" if audio else None, work / "out.mp4")
            info = ex.upload_info(job, video_id)
            info["renderer"] = "remotion-clip-renderer"
            info["caption_style"] = args.caption_style if captions else None
            (work / "upload.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (work / "upload.txt").write_text(ex.upload_text(info), encoding="utf-8")
            staged += [(work / "out.mp4", job.video), (work / "upload.txt", job.sidecar_txt),
                       (work / "upload.json", job.sidecar_json)]
            if not r.reuse_tracking:
                staged.append((work / "tracking.json", r.tracking))
        for src, target in staged:
            target.parent.mkdir(parents=True, exist_ok=True)
            ex.move_into_place(src, target, args.force)
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    print(f"\nSaved {len(jobs)} clip(s) with upload text in {ex.display_path(out_dir)}/")
    for r in jobs:
        print(f"  {ex.display_path(r.job.video)}  (audio "
              f"{integrated_loudness(r.job.video) if audio else 'none'})")
    return ex.EXIT_OK


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    try:
        return run(parse_args())
    except ExportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return ex.EXIT_FAILED
    except KeyboardInterrupt:
        print("\nInterrupted. Run the same command again.", file=sys.stderr)
        return ex.EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
