#!/usr/bin/env python3
"""Scan a YouTube stream for speech, scene cuts and loudness spikes."""

from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

# Importing the downloader must not leave a __pycache__ outside data/ and outputs/.
sys.dont_write_bytecode = True

# <root>/.claude/skills/stream-signal-scanner/scripts/scan_stream.py
PROJECT_ROOT = Path(__file__).resolve().parents[4]
DOWNLOADER_PATH = (
    PROJECT_ROOT / ".claude/skills/social-media-downloader/scripts/download_media.py"
)
DOWNLOADS_DIR = PROJECT_ROOT / "data" / "downloads"
MODELS_DIR = PROJECT_ROOT / "data" / "models"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_INTERRUPTED = 130

MODELS = ("tiny", "base", "small", "medium", "large-v3", "turbo")
VIDEO_QUALITIES = ("720p", "1080p", "best")  # In order of preference for reuse.

SAMPLE_RATE = 16_000
# Long streams are transcribed in chunks so that memory use stays flat.
CHUNK_SEC = 1800
CHUNK_SPLIT_SEARCH_SEC = 60

FRAME_SEC = 0.05
SMOOTH_SEC = 0.5
BASELINE_SEC = 60
SILENCE_DB = -60.0
MIN_SPIKE_DB = 3.0
MIN_SPIKE_GAP_SEC = 3.0
# Spikes are scored by a robust z-score: how many spreads a spike rises above the
# median excess over the baseline of all non-silent audio, where the spread is the
# scaled median absolute deviation. Medians ignore outliers, so one very loud moment
# does not shrink the scores of quieter hype moments, as scaling by the maximum did.
MAD_TO_SD = 1.4826  # Makes the MAD comparable to a standard deviation.
# The spread is at least this, so very even audio does not turn a small rise into 100.
MIN_SPREAD_DB = 3.0
# A spike this many spreads above the median scores 100. Louder spikes also score 100.
FULL_SCALE_Z = 3.0

TIMELINE_SEC = 10
DENSITY_SEC = 30

FFMPEG_HINT = (
    "ffmpeg and ffprobe are needed but are not on PATH.\n"
    "  Install them, then open a new terminal:\n"
    "    winget install --id Gyan.FFmpeg -e"
)
PIP_HINT = "Run:\n    python -m pip install -r requirements.txt"


class ScanError(Exception):
    """An expected failure with a message that is safe to show to the user."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Media:
    """The video file, either already on disk or still to be downloaded.

    The audio is decoded from the video locally, so no separate audio file is fetched.
    """

    path: Path
    exists: bool

    @property
    def download_targets(self) -> list[Path]:
        if self.exists:
            return []
        return [self.path, self.path.with_suffix(".meta.json")]


class PcmFile:
    """Read slices of a 16-bit mono PCM file without keeping it open or in memory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.length = path.stat().st_size // 2

    def __len__(self) -> int:
        return self.length

    def __getitem__(self, span: slice) -> Any:
        import numpy as np

        start, stop, _ = span.indices(self.length)
        return np.fromfile(
            self.path, dtype="<i2", count=max(stop - start, 0), offset=start * 2
        )


def display_path(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


def format_time(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600}:{total // 60 % 60:02d}:{total % 60:02d}"


# --- Set-up -----------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    def threshold(value: str) -> float:
        number = float(value)
        if not 0 < number < 1:
            raise argparse.ArgumentTypeError("must be between 0 and 1")
        return number

    def positive_int(value: str) -> int:
        number = int(value)
        if number < 1:
            raise argparse.ArgumentTypeError("must be at least 1")
        return number

    parser = argparse.ArgumentParser(
        description="Combine transcript, scene cuts and loudness spikes for a YouTube "
        "stream into data/downloads/<video_id>/signals.json."
    )
    parser.add_argument("--url", required=True, help="YouTube video or finished stream")
    parser.add_argument(
        "--model", choices=MODELS, default="base",
        help="faster-whisper model (default: %(default)s)",
    )
    parser.add_argument(
        "--language", help="spoken language code, e.g. en (default: detect)"
    )
    parser.add_argument(
        "--device", choices=("cpu", "cuda"), default="cpu",
        help="where to run the model (default: %(default)s)",
    )
    parser.add_argument(
        "--scene-threshold", type=threshold, default=0.35,
        help="ffmpeg scene score that counts as a cut (default: %(default)s)",
    )
    parser.add_argument(
        "--top-spikes", type=positive_int, default=50,
        help="maximum number of loudness spikes to keep (default: %(default)s)",
    )
    parser.add_argument(
        "--reuse-transcript", action="store_true",
        help="use the existing transcript.json instead of transcribing again",
    )
    parser.add_argument(
        "--cookies-from-browser", metavar="BROWSER[:PROFILE]",
        help="passed to the downloader, e.g. firefox",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show the plan and write nothing"
    )
    parser.add_argument(
        "--force", action="store_true",
        help="replace existing output files; downloaded media is still reused",
    )
    return parser.parse_args(argv)


def parse_video_id(url: str) -> str:
    """Return the video ID of any common YouTube URL without using the network."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise ScanError(f"Invalid URL: {exc}", EXIT_USAGE) from exc
    if parts.scheme not in ("http", "https"):
        raise ScanError("URL must start with https://", EXIT_USAGE)
    path = [part for part in parts.path.split("/") if part]
    video_id = ""
    if host == "youtu.be":
        video_id = path[0] if path else ""
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        if path and path[0] in ("live", "shorts", "embed", "v"):
            video_id = path[1] if len(path) > 1 else ""
        elif path == ["watch"]:
            video_id = parse_qs(parts.query).get("v", [""])[0]
    else:
        raise ScanError(f"Not a YouTube URL: {host or url}", EXIT_USAGE)
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ScanError(
            "No video ID in this URL. Pass a single video or stream, "
            "not a channel or playlist.",
            EXIT_USAGE,
        )
    return video_id


def check_dependencies() -> None:
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise ScanError(FFMPEG_HINT, EXIT_USAGE)
    missing = [
        package
        for module, package in (
            ("faster_whisper", "faster-whisper"),
            ("numpy", "numpy"),
            ("scipy", "scipy"),
            ("yt_dlp", "yt-dlp"),
        )
        if importlib.util.find_spec(module) is None
    ]
    if missing:
        raise ScanError(f"Not installed: {', '.join(missing)}. {PIP_HINT}", EXIT_USAGE)


def load_downloader() -> ModuleType:
    """Import the social-media-downloader script as a module."""
    name = "download_media"
    if not DOWNLOADER_PATH.is_file():
        raise ScanError(
            f"The social-media-downloader skill is missing: {display_path(DOWNLOADER_PATH)}",
            EXIT_USAGE,
        )
    spec = importlib.util.spec_from_file_location(name, DOWNLOADER_PATH)
    if spec is None or spec.loader is None:
        raise ScanError(f"Cannot load {display_path(DOWNLOADER_PATH)}", EXIT_USAGE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses need the module to be registered.
    spec.loader.exec_module(module)
    return module


def find_media(video_id: str, video_dir: Path) -> Media:
    """Find the video: any *.mp4 in its own folder, then one named after it in data/downloads/.

    Files with the downloader's id names (youtube_<id>_720p.mp4 first) are preferred,
    then any other name, such as <genre>_<title>_<id>.mp4, in name order.
    """
    names = [f"youtube_{video_id}_{quality}.mp4" for quality in VIDEO_QUALITIES]

    def ranked(paths: list[Path]) -> list[Path]:
        known = [p for name in names for p in paths if p.name == name]
        return known + sorted(p for p in paths if p not in known)

    def usable(paths: Any) -> list[Path]:
        return [p for p in paths if p.is_file() and p.stat().st_size]

    in_folder = usable(video_dir.glob("*.mp4")) if video_dir.is_dir() else []
    escaped = glob.escape(video_id)
    in_root = usable(
        {*DOWNLOADS_DIR.glob(f"*_{escaped}.mp4"), *DOWNLOADS_DIR.glob(f"*_{escaped}_*.mp4")}
    ) if DOWNLOADS_DIR.is_dir() else []
    existing = next(iter(ranked(in_folder) + ranked(in_root)), None)
    return Media(existing or video_dir / names[0], existing is not None)


def download(
    downloader: ModuleType, media: Media, source_url: str, args: argparse.Namespace
) -> int:
    argv = [
        "--url", source_url, "--mode", "video", "--quality", "720p",
        "--output-dir", display_path(media.path.parent),
    ]
    if args.cookies_from_browser:
        argv += ["--cookies-from-browser", args.cookies_from_browser]
    if args.dry_run:
        argv.append("--dry-run")
    if args.force:
        argv.append("--force")
    try:
        return downloader.run(downloader.parse_args(argv))
    except downloader.DownloaderError as exc:
        raise ScanError(str(exc), EXIT_USAGE) from exc


def configure_model_cache() -> None:
    """Keep every Hugging Face file under data/. Call before importing the package."""
    os.environ["HF_HOME"] = str(MODELS_DIR)
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"


def find_local_model(name: str) -> str | None:
    if not MODELS_DIR.is_dir():
        return None
    from faster_whisper.utils import download_model

    try:
        folder = download_model(name, local_files_only=True, cache_dir=str(MODELS_DIR))
    except (OSError, ValueError):
        return None
    return folder if (Path(folder) / "model.bin").is_file() else None


# --- ffmpeg -----------------------------------------------------------------


def run_ffmpeg(
    arguments: list[str],
    label: str,
    duration: float,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """Run ffmpeg, print progress in 10% steps and pass stdout lines to on_line."""
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
        "-progress", "pipe:2", *arguments,
    ]
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
    )
    errors: list[str] = []

    def read_stderr() -> None:
        last_step = 0
        for line in process.stderr:
            line = line.strip()
            match = re.fullmatch(r"([a-z0-9_]+)=(.*)", line)
            if not match:
                if line:
                    errors.append(line)
                    del errors[:-10]
                continue
            if match[1] == "out_time_us" and match[2].strip().isdigit() and duration > 0:
                step = min(int(int(match[2]) / 1e6 / duration * 10), 10)
                if step > last_step:
                    last_step = step
                    print(f"  {label}: {step * 10}%", flush=True)

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    try:
        for line in process.stdout:
            if on_line:
                on_line(line)
        code = process.wait()
        reader.join()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if code != 0:
        detail = "\n  ".join(errors) or f"exit code {code}"
        raise ScanError(f"ffmpeg failed while {label}:\n  {detail}")


def probe_duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, check=False,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        detail = result.stderr.strip() or "no duration"
        raise ScanError(f"Cannot read {display_path(path)}: {detail}") from None


def has_audio_stream(path: Path) -> bool:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise ScanError(f"Cannot read {display_path(path)}: {detail}")
    return bool(result.stdout.strip())


def decode_audio(source: Path, target: Path, duration: float) -> None:
    """Write 16 kHz mono PCM whose first sample is at time zero of the source."""
    run_ffmpeg(
        ["-y", "-i", str(source), "-map", "0:a:0", "-vn",
         "-af", "aresample=async=1:first_pts=0",
         "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", str(target)],
        "decoding audio", duration,
    )
    if target.stat().st_size < 2 * SAMPLE_RATE:
        raise ScanError(f"{display_path(source)} contains less than 1 second of audio.")


def detect_scene_cuts(video: Path, threshold: float, duration: float) -> list[dict[str, float]]:
    cuts: list[dict[str, float]] = []
    current: float | None = None

    def on_line(line: str) -> None:
        nonlocal current
        if match := re.search(r"pts_time:\s*(-?[\d.]+)", line):
            current = float(match[1])
        elif (match := re.search(r"lavfi\.scene_score=([\d.]+)", line)) and current is not None:
            cuts.append(
                {"time_sec": round(max(current, 0.0), 3), "scene_score": round(float(match[1]), 3)}
            )
            current = None

    run_ffmpeg(
        ["-i", str(video), "-map", "0:v:0", "-an", "-sn", "-dn",
         "-vf", f"select='gt(scene,{threshold:f})',metadata=mode=print:file=-",
         "-fps_mode", "passthrough", "-f", "null", os.devnull],
        "detecting scene cuts", duration, on_line,
    )
    return cuts


# --- Loudness ---------------------------------------------------------------


def frame_power(samples: Any) -> Any:
    """Return the mean power of each FRAME_SEC frame, where full scale is 1."""
    import numpy as np

    size = int(SAMPLE_RATE * FRAME_SEC)
    count = len(samples) // size
    power = np.empty(count)
    block = 20_000  # Frames read from disk at a time.
    for start in range(0, count, block):
        stop = min(start + block, count)
        frames = samples[start * size:stop * size].astype(np.float32).reshape(-1, size)
        power[start:stop] = np.mean((frames / 32768.0) ** 2, axis=1)
    return power


def robust_z(values: Any, reference: Any) -> Any:
    """Return how many robust spreads each value lies above the median of reference."""
    import numpy as np

    centre = float(np.median(reference))
    spread = MAD_TO_SD * float(np.median(np.abs(reference - centre)))
    return (values - centre) / max(spread, MIN_SPREAD_DB)


def detect_spikes(samples: Any, top: int) -> list[dict[str, Any]]:
    """Find moments that are louder than both their surroundings and the whole video."""
    import numpy as np
    from scipy.ndimage import median_filter, uniform_filter1d
    from scipy.signal import find_peaks, peak_widths
    from scipy.stats import rankdata

    power = uniform_filter1d(
        frame_power(samples), max(1, round(SMOOTH_SEC / FRAME_SEC)), mode="nearest"
    )
    # The running mean can dip just below zero through rounding.
    level = 10 * np.log10(np.maximum(power, 10 ** (SILENCE_DB / 10)))
    is_active = level > SILENCE_DB + 10
    active = level[is_active]
    if active.size == 0:
        return []

    per_second = round(1 / FRAME_SEC)
    seconds = np.array(
        [np.median(level[i:i + per_second]) for i in range(0, len(level), per_second)]
    )
    local = median_filter(seconds, size=BASELINE_SEC + 1, mode="reflect")
    centres = (np.arange(len(seconds)) + 0.5) * per_second
    local = np.interp(np.arange(len(level)), centres, local)
    excess = level - np.maximum(local, np.median(active))

    # Padding lets a spike at the very start or end count as a peak.
    padded = np.pad(np.maximum(excess, 0.0), 1)
    peaks, _ = find_peaks(
        padded, height=MIN_SPIKE_DB, prominence=MIN_SPIKE_DB,
        distance=max(1, round(MIN_SPIKE_GAP_SEC / FRAME_SEC)),
    )
    if peaks.size == 0:
        return []
    _, _, left, right = peak_widths(padded, peaks, rel_height=0.5)
    heights = padded[peaks]
    z_scores = robust_z(heights, excess[is_active])
    scores = 100 * np.clip(z_scores / FULL_SCALE_Z, 0.0, 1.0)
    # Share of this video's spikes that are no louder than this one.
    percentiles = 100 * rankdata(heights, method="max") / heights.size

    end = len(level) * FRAME_SEC
    best = sorted(np.argsort(-heights, kind="stable")[:top].tolist())
    return [
        {
            "id": number,
            "start_sec": round(max(float(left[i] - 1) * FRAME_SEC, 0.0), 2),
            "peak_sec": round(float(peaks[i] - 0.5) * FRAME_SEC, 2),
            "end_sec": round(min(float(right[i]) * FRAME_SEC, end), 2),
            "loudness_dbfs": round(float(level[peaks[i] - 1]), 1),
            "above_baseline_db": round(float(heights[i]), 1),
            "robust_z": round(float(z_scores[i]), 2),
            "percentile": round(float(percentiles[i]), 1),
            "audio_spike_score": round(float(scores[i]), 1),
        }
        for number, i in enumerate(best)
    ]


# --- Transcript -------------------------------------------------------------


def chunk_bounds(samples: Any) -> list[tuple[int, int]]:
    """Split long audio at the quietest moment near each chunk's end."""
    import numpy as np

    bounds = []
    start, total = 0, len(samples)
    half = SAMPLE_RATE // 2
    while total - start > (CHUNK_SEC + CHUNK_SPLIT_SEARCH_SEC) * SAMPLE_RATE:
        stop = start + CHUNK_SEC * SAMPLE_RATE
        region = samples[stop - CHUNK_SPLIT_SEARCH_SEC * SAMPLE_RATE:stop]
        power = np.mean(region.astype(np.float32).reshape(-1, half) ** 2, axis=1)
        split = stop - len(region) + int(np.argmin(power)) * half + half // 2
        bounds.append((start, split))
        start = split
    bounds.append((start, total))
    return bounds


def transcribe(samples: Any, video_id: str, args: argparse.Namespace) -> dict[str, Any]:
    import numpy as np
    from faster_whisper import WhisperModel

    folder = find_local_model(args.model)
    if folder is None:
        print(f"  downloading model '{args.model}' to {display_path(MODELS_DIR)}/", flush=True)
    try:
        model = WhisperModel(
            folder or args.model, device=args.device,
            compute_type="int8" if args.device == "cpu" else "float16",
            download_root=str(MODELS_DIR),
        )
    except Exception as exc:  # Hub, network and CUDA errors share no base class.
        raise ScanError(f"Cannot load the '{args.model}' model: {exc}") from exc

    total = len(samples) / SAMPLE_RATE
    language, probability = args.language, None
    segments: list[dict[str, Any]] = []
    last_step = 0
    for start, stop in chunk_bounds(samples):
        offset = start / SAMPLE_RATE
        audio = samples[start:stop].astype(np.float32) / 32768.0
        try:
            results, info = model.transcribe(
                audio, language=language, word_timestamps=True, vad_filter=True,
                condition_on_previous_text=False,
            )
            before = len(segments)
            for result in results:
                words = [
                    {
                        "word": word.word.strip(),
                        "start_sec": round(offset + float(word.start), 3),
                        "end_sec": round(offset + float(word.end), 3),
                        "probability": round(float(word.probability), 3),
                    }
                    for word in result.words or []
                ]
                text = result.text.strip()
                if not text:
                    continue
                segments.append(
                    {
                        "id": len(segments),
                        "start_sec": words[0]["start_sec"] if words
                        else round(offset + float(result.start), 3),
                        "end_sec": words[-1]["end_sec"] if words
                        else round(offset + float(result.end), 3),
                        "text": text,
                        "words": words,
                    }
                )
                step = min(int((offset + result.end) / total * 10), 10)
                if step > last_step:
                    last_step = step
                    print(f"  transcribing: {step * 10}%", flush=True)
        except (RuntimeError, ValueError) as exc:
            raise ScanError(f"Transcription failed: {exc}") from exc
        # Keep the language of the first chunk that contains speech.
        if language is None and len(segments) > before:
            language = info.language
            probability = round(float(info.language_probability), 3)

    return {
        "video_id": video_id,
        "model": args.model,
        "language": language,
        "language_probability": probability,
        "segments": segments,
    }


def load_transcript(path: Path, video_id: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["video_id"] != video_id:
            raise ValueError(f"it belongs to video {data['video_id']}")
        for key in ("model", "language"):
            data[key]
        for segment in data["segments"]:
            float(segment["start_sec"]), float(segment["end_sec"])
            segment["id"], segment["text"], len(segment["words"])
            for word in segment["words"]:
                float(word["start_sec"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ScanError(f"Cannot reuse {display_path(path)}: {exc!r}", EXIT_USAGE) from exc
    return data


# --- Combining --------------------------------------------------------------


def combine(
    transcript: dict[str, Any],
    cuts: list[dict[str, float]],
    spikes: list[dict[str, Any]],
    duration: float,
) -> dict[str, Any]:
    cut_times = [cut["time_sec"] for cut in cuts]
    word_times = sorted(
        word["start_sec"] for segment in transcript["segments"] for word in segment["words"]
    )

    def count(times: list[float], start: float, end: float) -> int:
        return bisect_left(times, end) - bisect_left(times, start)

    def cuts_per_min(start: float, end: float) -> float:
        """Cut rate over at least DENSITY_SEC, so short spans are not exaggerated."""
        pad = max(DENSITY_SEC - (end - start), 0) / 2
        low, high = max(start - pad, 0.0), min(end + pad, duration)
        if high <= low:
            return 0.0
        number = bisect_right(cut_times, high) - bisect_left(cut_times, low)
        return round(number * 60 / (high - low), 2)

    def signals(start: float, end: float) -> dict[str, Any]:
        hits = [s for s in spikes if s["start_sec"] < end and s["end_sec"] > start]
        return {
            "audio_spike_score": max((s["audio_spike_score"] for s in hits), default=0.0),
            "audio_spike_ids": [s["id"] for s in hits],
            "scene_cut_count": count(cut_times, start, end),
            "scene_cuts_per_min": cuts_per_min(start, end),
        }

    segments = [
        {
            "id": segment["id"],
            "start_sec": segment["start_sec"],
            "end_sec": segment["end_sec"],
            "text": segment["text"],
            **signals(segment["start_sec"], segment["end_sec"]),
        }
        for segment in transcript["segments"]
    ]
    timeline = []
    start = 0.0
    while start < duration:
        end = start + TIMELINE_SEC
        if duration - end < 1:  # Do not leave a sliver as the last window.
            end = duration
        timeline.append(
            {
                "start_sec": start,
                "end_sec": round(end, 3),
                **signals(start, end),
                "word_count": count(word_times, start, end),
                "segment_ids": [
                    s["id"] for s in segments if s["start_sec"] < end and s["end_sec"] > start
                ],
            }
        )
        start = end
    return {
        "segments": segments,
        "scene_cuts": cuts,
        "audio_spikes": spikes,
        "timeline": timeline,
    }


def read_title(media: Media) -> str | None:
    try:
        data = json.loads(media.path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        return str(data["title"]) if data.get("title") else None
    except (OSError, ValueError, AttributeError):
        return None


# --- Main flow --------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    video_id = parse_video_id(args.url)
    check_dependencies()
    configure_model_cache()
    downloader = load_downloader()

    source_url = f"https://www.youtube.com/watch?v={video_id}"
    video_dir = downloader.require_allowed(DOWNLOADS_DIR / video_id)
    transcript_path = video_dir / "transcript.json"
    signals_path = video_dir / "signals.json"
    work_dir = video_dir / ".partial" / "scan"

    media = find_media(video_id, video_dir)
    reused = load_transcript(transcript_path, video_id) if args.reuse_transcript else None
    targets = list(media.download_targets)
    targets += [signals_path] if reused else [transcript_path, signals_path]
    conflicts = [path for path in targets if path.exists()]

    print(f"Video {video_id}")
    print(f"  video:      {'reuse' if media.exists else 'download'} {display_path(media.path)}")
    print("  audio:      extracted locally from the video (no separate download)")
    if reused:
        print(f"  transcript: reuse {display_path(transcript_path)}")
    else:
        state = "ready" if find_local_model(args.model) else (
            f"will be downloaded to {display_path(MODELS_DIR)}/"
        )
        print(f"  model:      {args.model} on {args.device} ({state})")
    for path in targets:
        print(f"  output:     {display_path(path)}{'  [EXISTS]' if path.exists() else ''}")
    print(f"  working:    {display_path(work_dir)}/ (removed afterwards)", flush=True)

    if conflicts and not args.force:
        print("\nThese files already exist, so nothing can be written:", file=sys.stderr)
        for path in conflicts:
            print(f"  {display_path(path)}", file=sys.stderr)
        print("Pass --force to replace them.", file=sys.stderr)
        if args.dry_run:
            print("\nDry run: nothing was written.")
        return EXIT_CONFLICT

    if not media.exists:
        print(f"\n{'Checking' if args.dry_run else 'Downloading'} video", flush=True)
        code = download(downloader, media, source_url, args)
        if code != EXIT_OK:
            return code
        if not args.dry_run:
            media = find_media(video_id, video_dir)
            if not media.exists:
                raise ScanError(
                    f"The download finished but no .mp4 is in {display_path(video_dir)}/"
                )
    if args.dry_run:
        print("\nDry run: nothing was written.")
        if conflicts:
            print(f"--force would overwrite {len(conflicts)} existing file(s).")
        return EXIT_OK

    video_path = media.path
    if not has_audio_stream(video_path):
        raise ScanError(
            f"{display_path(video_path)} has no audio track. Delete it and its .meta.json, "
            "then run again to download it with audio.",
        )
    video_duration = probe_duration(video_path)
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        print("\nAnalysing audio", flush=True)
        pcm_path = work_dir / "audio.pcm"
        decode_audio(video_path, pcm_path, video_duration)
        samples = PcmFile(pcm_path)
        spikes = detect_spikes(samples, args.top_spikes)
        print(f"  {len(spikes)} loudness spike(s)")

        print("\nAnalysing video", flush=True)
        cuts = detect_scene_cuts(video_path, args.scene_threshold, video_duration)
        print(f"  {len(cuts)} scene cut(s)")
        duration = round(max(len(samples) / SAMPLE_RATE, video_duration), 3)

        def save(data: dict[str, Any], target: Path) -> None:
            staged = work_dir / target.name
            staged.write_text(
                json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            downloader.move_into_place(staged, target, args.force)
            print(f"  saved {display_path(target)}")

        if reused:
            transcript = reused
        else:
            print("\nTranscribing", flush=True)
            transcript = transcribe(samples, video_id, args)
            print(
                f"  {len(transcript['segments'])} segment(s), "
                f"language {transcript['language'] or 'unknown'}"
            )
            save(transcript, transcript_path)

        save(
            {
                "video_id": video_id,
                "source_url": source_url,
                "title": read_title(media),
                "duration_sec": duration,
                "language": transcript["language"],
                "settings": {
                    "model": transcript["model"],
                    "scene_threshold": args.scene_threshold,
                    "top_spikes": args.top_spikes,
                    "timeline_window_sec": TIMELINE_SEC,
                    "scene_density_window_sec": DENSITY_SEC,
                    "spike_scoring": {
                        "method": "robust_z",
                        "full_scale_z": FULL_SCALE_Z,
                        "min_spread_db": MIN_SPREAD_DB,
                    },
                },
                "files": {
                    "audio": display_path(video_path),
                    "video": display_path(video_path),
                    "transcript": display_path(transcript_path),
                },
                **combine(transcript, cuts, spikes, duration),
            },
            signals_path,
        )
    except downloader.DownloaderError as exc:
        raise ScanError(str(exc), EXIT_CONFLICT) from exc
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        try:
            work_dir.parent.rmdir()
        except OSError:
            pass  # An unfinished download is still in there.

    for spike in sorted(spikes, key=lambda s: -s["audio_spike_score"])[:5]:
        print(f"  spike {spike['audio_spike_score']:5.1f} at {format_time(spike['peak_sec'])}")
    return EXIT_OK


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    args = parse_args()
    try:
        return run(args)
    except ScanError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("\nInterrupted. Run the same command again.", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
