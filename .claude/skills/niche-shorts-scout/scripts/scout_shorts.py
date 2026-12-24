#!/usr/bin/env python3
"""Find high-engagement YouTube Shorts for a keyword or hashtag and save a benchmark."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

# <root>/.claude/skills/niche-shorts-scout/scripts/scout_shorts.py
PROJECT_ROOT = Path(__file__).resolve().parents[4]
ALLOWED_ROOTS = ("data", "outputs")
DEFAULT_OUTPUT_DIR = "data/benchmarks"
MODELS_DIR = PROJECT_ROOT / "data" / "models"
AUDIO_DIR = PROJECT_ROOT / "data" / "downloads" / ".partial" / "scout_audio"
SAMPLE_RATE = 16000
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3", "turbo")
# The smallest audio-only stream: m4a first, then opus, then anything with sound.
# YouTube adds auto-dubbed audio tracks to many Shorts. Prefer the track marked
# "original", or the smallest stream would often be a dub in another language.
AUDIO_FORMAT = (
    "worstaudio[ext=m4a][format_note*=original]/worstaudio[acodec=opus][format_note*=original]"
    "/worstaudio[format_note*=original]/worstaudio[ext=m4a]/worstaudio[acodec=opus]/worstaudio/bestaudio"
)
# YouTube transcript results that the Whisper fallback replaces.
FALLBACK_STATUSES = frozenset({"blocked", "disabled", "unavailable", "empty", "error"})

MAX_DURATION_SEC = 60
MAX_SCAN = 200
MAX_SEARCH_PAGES = 15
LOOKUP_WORKERS = 4
# YouTube's "Type: Shorts" search filter.
SHORTS_FILTER = "EgIQCQ=="

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_INTERRUPTED = 130

HASHTAG_PATTERN = re.compile(r"#(\w+)")
VIEWS_PATTERN = re.compile(r"([\d.,]+)\s*([KMB]?)\s+views?\b", re.IGNORECASE)
BLOCKED_PATTERN = re.compile(
    r"not a bot|too many requests|rate.?limit|http error (?:403|429)", re.IGNORECASE
)
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;]*m")
WINDOWS_RESERVED = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)")


class ScoutError(Exception):
    """An expected failure with a message that is safe to show to the user."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


class SilentLogger:
    """Drop yt-dlp output. Errors are raised and reported once."""

    def debug(self, message: str) -> None:
        pass

    info = warning = error = debug


def clean_message(message: object) -> str:
    text = ANSI_PATTERN.sub("", str(message)).strip()
    return re.sub(r"^(?:ERROR|WARNING):\s*", "", text)


def display_path(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


def import_yt_dlp() -> Any:
    try:
        import yt_dlp
    except ImportError as exc:
        raise ScoutError(
            "yt-dlp is not installed. Run:\n"
            "    python -m pip install -r requirements.txt",
            EXIT_USAGE,
        ) from exc
    return yt_dlp


def import_transcript_api() -> Any:
    try:
        import youtube_transcript_api
    except ImportError as exc:
        raise ScoutError(
            "youtube-transcript-api is not installed. Run:\n"
            "    python -m pip install -r requirements.txt\n"
            "or pass --transcripts 0.",
            EXIT_USAGE,
        ) from exc
    return youtube_transcript_api


def configure_model_cache() -> None:
    """Keep every Hugging Face file under data/. Call before importing faster-whisper."""
    os.environ["HF_HOME"] = str(MODELS_DIR)
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"


def import_faster_whisper() -> Any:
    configure_model_cache()
    try:
        import faster_whisper
    except ImportError as exc:
        raise ScoutError(
            "faster-whisper is not installed. Run:\n"
            "    python -m pip install -r requirements.txt\n"
            "or leave out --whisper-fallback.",
            EXIT_USAGE,
        ) from exc
    return faster_whisper


def find_local_model(name: str) -> str | None:
    """Return the cached model folder in data/models/, or None if it is not there."""
    if not MODELS_DIR.is_dir():
        return None
    from faster_whisper.utils import download_model

    try:
        folder = download_model(name, local_files_only=True, cache_dir=str(MODELS_DIR))
    except (OSError, ValueError):
        return None
    return folder if (Path(folder) / "model.bin").is_file() else None


def int_between(low: int, high: int | None = None) -> Any:
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"not a whole number: {value}") from exc
        if number < low or (high is not None and number > high):
            limit = f"at least {low}" if high is None else f"from {low} to {high}"
            raise argparse.ArgumentTypeError(f"must be {limit}")
        return number

    return parse


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rank YouTube Shorts (60 seconds or less) for a keyword or hashtag."
    )
    parser.add_argument(
        "--query", required=True, help='keyword or hashtag, e.g. "ai coding" or "#ishowspeed"'
    )
    parser.add_argument(
        "--limit", type=int_between(1, MAX_SCAN), default=25,
        help="most results to save (default: %(default)s)",
    )
    parser.add_argument(
        "--min-views", type=int_between(0), default=10000,
        help="ignore Shorts with fewer views (default: %(default)s)",
    )
    parser.add_argument(
        "--output",
        help="JSON file under data/ or outputs/, relative to the project root "
        f"(default: {DEFAULT_OUTPUT_DIR}/<slug>.json)",
    )
    parser.add_argument(
        "--transcripts", type=int_between(0, MAX_SCAN), default=10, metavar="N",
        help="fetch transcripts for the top N results, 0 for none (default: %(default)s)",
    )
    parser.add_argument(
        "--scan", type=int_between(1, MAX_SCAN),
        help="Shorts to examine before ranking "
        f"(default: 3 x limit, at least 40, at most {MAX_SCAN})",
    )
    parser.add_argument(
        "--whisper-fallback", action="store_true",
        help="when YouTube has no usable transcript for a top-N Short, download its "
        "audio and transcribe it locally with faster-whisper (off by default)",
    )
    parser.add_argument(
        "--whisper-model", choices=WHISPER_MODELS, default="base",
        help="faster-whisper model in data/models/ for --whisper-fallback "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="search and print the plan without writing, downloading or transcribing",
    )
    parser.add_argument(
        "--force", action="store_true", help="replace an existing output file"
    )
    return parser.parse_args(argv)


def slugify(query: str) -> str:
    text = unicodedata.normalize("NFKC", query).lower()
    slug = re.sub(r"[\W_]+", "-", text).strip("-")[:80].strip("-")
    if not slug:
        raise ScoutError("--query needs at least one letter or number.", EXIT_USAGE)
    return f"{slug}-shorts" if WINDOWS_RESERVED.fullmatch(slug) else slug


def resolve_output(value: str | None, slug: str) -> Path:
    path = (PROJECT_ROOT / (value or f"{DEFAULT_OUTPUT_DIR}/{slug}.json")).resolve()
    if not any(path.is_relative_to(PROJECT_ROOT / name) for name in ALLOWED_ROOTS):
        raise ScoutError(f"Path must be inside data/ or outputs/: {path}", EXIT_USAGE)
    if path.suffix.lower() != ".json":
        raise ScoutError(f"--output must end in .json: {path}", EXIT_USAGE)
    if path.is_dir():
        raise ScoutError(f"--output is a folder: {path}", EXIT_USAGE)
    return path


def find_key(node: Any, key: str) -> Iterator[Any]:
    """Yield every value stored under key, at any depth."""
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield value
            else:
                yield from find_key(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from find_key(item, key)


def parse_views(text: str) -> int | None:
    match = VIEWS_PATTERN.search(text)
    if not match:
        return None
    try:
        number = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(number * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[match.group(2).upper()])


def base_options() -> dict[str, Any]:
    return {
        "logger": SilentLogger(),
        "quiet": True,
        "noprogress": True,
        "cachedir": False,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 3,
        "extractor_retries": 2,
    }


def list_flat(url: str, count: int, yt_dlp: Any) -> list[dict[str, Any]]:
    options = {**base_options(), "extract_flat": True, "playlistend": count}
    with yt_dlp.YoutubeDL(options) as ydl:
        result = ydl.extract_info(url, download=False) or {}
        return [entry for entry in result.get("entries") or [] if entry]


def search_shorts(
    query: str, scan: int, min_views: int, yt_dlp: Any
) -> list[dict[str, Any]]:
    """Search with YouTube's Shorts filter, through yt-dlp's own API client.

    yt-dlp sends this search but does not parse the Shorts grid it returns.
    """
    found: dict[str, dict[str, Any]] = {}
    with yt_dlp.YoutubeDL(base_options()) as ydl:
        extractor = ydl.get_info_extractor("YoutubeSearchURL")
        extractor.initialize()
        request: dict[str, Any] = {"query": query, "params": SHORTS_FILTER}
        for _ in range(MAX_SEARCH_PAGES):
            page = extractor._extract_response(
                item_id=query, query=request, ep="search", check_get_keys=None
            )
            cards = list(find_key(page, "shortsLockupViewModel"))
            for card in cards:
                endpoint = next(find_key(card, "reelWatchEndpoint"), {})
                video_id = endpoint.get("videoId")
                if not video_id:
                    continue
                label = card.get("accessibilityText") or ""
                metadata = json.dumps(card.get("overlayMetadata"), ensure_ascii=False)
                views = parse_views(metadata)
                # These counts are rounded, so allow a margin; the exact check is later.
                if views is not None and views < min_views * 0.9:
                    continue
                title = next(find_key(card, "primaryText"), {}).get("content") or label
                found.setdefault(video_id, {"id": video_id, "title": title})
            tokens = [
                command["token"]
                for endpoint in find_key(page, "continuationEndpoint")
                for command in find_key(endpoint, "continuationCommand")
                if command.get("token")
            ]
            if len(found) >= scan or not cards or not tokens:
                break
            request = {"continuation": tokens[-1]}
    return list(found.values())[:scan]


def find_candidates(
    query: str, scan: int, min_views: int, yt_dlp: Any
) -> tuple[list[dict[str, Any]], str]:
    """Return candidate Shorts and the name of the method that found them."""
    hashtag = HASHTAG_PATTERN.fullmatch(query)
    if hashtag:
        url = f"https://www.youtube.com/hashtag/{quote(hashtag.group(1))}/shorts"
        entries, method = list_flat(url, scan, yt_dlp), "hashtag"
    else:
        entries, method = [], "shorts_search"
        try:
            entries = search_shorts(query, scan, min_views, yt_dlp)
        except (yt_dlp.utils.YoutubeDLError, AttributeError, KeyError, TypeError) as exc:
            print(f"  warning: Shorts search failed: {clean_message(exc)}", file=sys.stderr)
        if not entries:
            print("  Trying the standard yt-dlp search instead.", file=sys.stderr)
            method = "standard_search"
            entries = [
                entry
                for entry in list_flat(f"ytsearch{MAX_SCAN}:{query} #shorts", MAX_SCAN, yt_dlp)
                if (entry.get("duration") or math.inf) <= MAX_DURATION_SEC
            ][:scan]
    unique = {entry["id"]: entry for entry in entries if entry.get("id")}
    return list(unique.values()), method


def make_record(info: dict[str, Any]) -> dict[str, Any]:
    raw_date = str(info.get("upload_date") or "")
    date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}" if len(raw_date) == 8 else None
    views = info.get("view_count") or 0
    likes, comments = info.get("like_count"), info.get("comment_count")
    ratio = ((likes or 0) + (comments or 0) * 2) / max(views, 1)
    return {
        "id": info["id"],
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "upload_date": date,
        "duration": info.get("duration"),
        "view_count": views,
        "like_count": likes,
        "comment_count": comments,
        "engagement_ratio": round(ratio, 6),
        "rank_score": round(ratio * math.log10(views + 1), 6),
        "platform": "youtube",
        "original_url": f"https://www.youtube.com/shorts/{info['id']}",
        "transcript_status": "not_requested",
        "transcript_source": None,
        "transcript": None,
    }


def look_up(
    candidates: list[dict[str, Any]], yt_dlp: Any
) -> tuple[list[dict[str, Any]], int, bool]:
    """Fetch exact stats. Return the records, the failure count and a blocked flag."""
    options = {
        **base_options(),
        "ignore_no_formats_error": True,
        # Only the stats are needed, so skip the work that resolves media formats.
        "extractor_args": {"youtube": {"player_skip": ["js"], "skip": ["hls", "dash"]}},
    }
    local = threading.local()

    def fetch(video_id: str) -> dict[str, Any]:
        if not hasattr(local, "ydl"):
            local.ydl = yt_dlp.YoutubeDL(options)
        url = f"https://www.youtube.com/watch?v={video_id}"
        info = local.ydl.extract_info(url, download=False)
        if not info:
            raise yt_dlp.utils.DownloadError("no data returned")
        return make_record(info)

    records: list[dict[str, Any]] = []
    failures, blocked = 0, False
    pool = ThreadPoolExecutor(LOOKUP_WORKERS)
    try:
        futures = {pool.submit(fetch, item["id"]): item["id"] for item in candidates}
        for done, future in enumerate(as_completed(futures), start=1):
            try:
                records.append(future.result())
            except (yt_dlp.utils.YoutubeDLError, OSError, KeyError) as exc:
                failures += 1
                message = clean_message(exc)
                print(f"  skipped {futures[future]}: {message}", file=sys.stderr)
                if BLOCKED_PATTERN.search(message):
                    blocked = True
                    break
            if done % 10 == 0 or done == len(futures):
                print(f"  {done}/{len(futures)} checked", flush=True)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return records, failures, blocked


def add_transcripts(records: list[dict[str, Any]], api: Any) -> None:
    """Attach transcripts in place. A missing transcript never stops the run."""
    client = api.YouTubeTranscriptApi()
    blocked = False
    for record in records:
        if blocked:
            record["transcript_status"] = "blocked"
            continue
        try:
            available = list(client.list(record["id"]))
            if not available:
                record["transcript_status"] = "unavailable"
                continue
            # English first, then captions written by a person over automatic ones.
            chosen = min(
                available,
                key=lambda t: (not t.language_code.startswith("en"), t.is_generated),
            )
            fetched = chosen.fetch()
            segments = [
                {
                    "start_sec": round(part.start, 3),
                    "duration_sec": round(part.duration, 3),
                    "text": " ".join(part.text.split()),
                }
                for part in fetched
            ]
            text = " ".join(s["text"] for s in segments if s["text"])
            if not text:
                record["transcript_status"] = "empty"
                continue
            record["transcript"] = {
                "language": chosen.language_code,
                "is_generated": chosen.is_generated,
                "text": text,
                "segments": segments,
            }
            record["transcript_status"] = "ok"
            record["transcript_source"] = "youtube"
        except api.TranscriptsDisabled:
            record["transcript_status"] = "disabled"
        except api.NoTranscriptFound:
            record["transcript_status"] = "unavailable"
        except api.RequestBlocked:
            record["transcript_status"] = "blocked"
            blocked = True
            print("  warning: YouTube is blocking transcript requests; "
                  "skipping the rest.", file=sys.stderr)
        except Exception as exc:  # Transcripts are optional, whatever goes wrong.
            record["transcript_status"] = "error"
            print(f"  warning: no transcript for {record['id']}: "
                  f"{type(exc).__name__}", file=sys.stderr)


def remove_audio(video_id: str) -> None:
    """Delete every temporary file for this Short, including yt-dlp .part files."""
    for leftover in AUDIO_DIR.glob(f"{glob_escape(video_id)}.*"):
        try:
            leftover.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"  warning: could not delete {display_path(leftover)}: {exc}",
                  file=sys.stderr)


def glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


def download_audio(video_id: str, yt_dlp: Any) -> Path:
    """Download only the smallest audio stream of one Short into AUDIO_DIR."""
    options = {
        **base_options(),
        "skip_download": False,
        "format": AUDIO_FORMAT,
        "outtmpl": str(AUDIO_DIR / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "overwrites": True,
        "max_filesize": 20 * 1024 * 1024,
    }
    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True) or {}
    paths = [
        Path(item["filepath"])
        for item in info.get("requested_downloads") or []
        if item.get("filepath")
    ]
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        raise yt_dlp.utils.DownloadError("no audio file was saved")
    if not path.resolve().is_relative_to(AUDIO_DIR):
        path.unlink(missing_ok=True)
        raise ScoutError(f"yt-dlp wrote outside {display_path(AUDIO_DIR)}: {path}")
    return path


def decode_audio(path: Path) -> Any:
    """Decode to 16 kHz mono float32 with ffmpeg.

    faster-whisper's own decoder depends on a matching PyAV version; ffmpeg does not.
    """
    import numpy as np

    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", str(path), "-map", "0:a:0", "-vn",
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1",
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=120, check=False)
    except FileNotFoundError as exc:
        raise ScoutError(
            "ffmpeg is not on PATH, and --whisper-fallback needs it to decode audio.",
            EXIT_USAGE,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg took longer than 2 minutes") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise RuntimeError(f"ffmpeg failed: {' '.join(detail) or result.returncode}")
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def add_whisper_transcripts(
    records: list[dict[str, Any]], model_name: str, yt_dlp: Any
) -> None:
    """Transcribe locally every record that YouTube gave no usable transcript."""
    todo = [r for r in records if r["transcript_status"] in FALLBACK_STATUSES]
    if not todo:
        return
    print(f"Whisper fallback for {len(todo)} Shorts (model {model_name}, CPU)", flush=True)
    faster_whisper = import_faster_whisper()
    folder = find_local_model(model_name)
    if folder is None:
        print(f"  model '{model_name}' is not in {display_path(MODELS_DIR)}/; "
              "downloading it there", flush=True)
    try:
        model = faster_whisper.WhisperModel(
            folder or model_name, device="cpu", compute_type="int8",
            download_root=str(MODELS_DIR),
        )
    except Exception as exc:  # Hub, network and CTranslate2 errors share no base class.
        print(f"  warning: cannot load the '{model_name}' model, so no Whisper "
              f"transcripts: {exc}", file=sys.stderr)
        return

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    try:
        for done, record in enumerate(todo, start=1):
            video_id = record["id"]
            reason = record["transcript_status"]
            try:
                audio = download_audio(video_id, yt_dlp)
                size_kb = audio.stat().st_size / 1024
                try:
                    samples = decode_audio(audio)
                    remove_audio(video_id)  # Done with the file; free it at once.
                    if len(samples) < SAMPLE_RATE // 2:
                        raise ValueError("less than half a second of audio")
                    results, info = model.transcribe(
                        samples, vad_filter=True, condition_on_previous_text=False
                    )
                    segments = [
                        {
                            "start_sec": round(float(part.start), 3),
                            "duration_sec": round(float(part.end - part.start), 3),
                            "text": " ".join(part.text.split()),
                        }
                        for part in results
                    ]
                finally:
                    remove_audio(video_id)
            except yt_dlp.utils.YoutubeDLError as exc:
                message = clean_message(exc)
                print(f"  {done}/{len(todo)} {video_id}: audio download failed: {message}",
                      file=sys.stderr)
                if BLOCKED_PATTERN.search(message):
                    print("  warning: YouTube is blocking audio downloads; "
                          "skipping the rest.", file=sys.stderr)
                    break
                continue
            except (RuntimeError, ValueError, OSError) as exc:
                print(f"  {done}/{len(todo)} {video_id}: transcription failed: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            segments = [s for s in segments if s["text"]]
            if not segments:
                record["transcript_status"] = "no_speech"
                print(f"  {done}/{len(todo)} {video_id}: no speech ({size_kb:.0f} KB audio)")
                continue
            record["transcript"] = {
                "language": info.language,
                "language_probability": round(float(info.language_probability), 3),
                "is_generated": True,
                "model": model_name,
                "youtube_status": reason,
                "text": " ".join(s["text"] for s in segments),
                "segments": segments,
            }
            record["transcript_status"] = "ok"
            record["transcript_source"] = "whisper"
            print(f"  {done}/{len(todo)} {video_id}: {len(segments)} segments, "
                  f"{info.language} ({size_kb:.0f} KB audio, deleted)", flush=True)
    finally:
        for record in todo:
            remove_audio(record["id"])
        try:
            AUDIO_DIR.rmdir()
            AUDIO_DIR.parent.rmdir()
        except OSError:
            pass  # Not empty, or other tools use it.


def check_conflict(path: Path, force: bool) -> None:
    if path.exists() and not force:
        raise ScoutError(
            "This file already exists, so nothing can be written:\n"
            f"  {display_path(path)}\nPass --force to replace it.",
            EXIT_CONFLICT,
        )


def write_json(path: Path, payload: dict[str, Any], force: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        check_conflict(path, force)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> int:
    query = " ".join(args.query.split())
    output = resolve_output(args.output, slugify(query))
    scan = max(args.scan or min(max(args.limit * 3, 40), MAX_SCAN), args.limit)
    if not args.dry_run:
        check_conflict(output, args.force)
    yt_dlp = import_yt_dlp()
    transcript_api = import_transcript_api() if args.transcripts else None
    whisper = args.whisper_fallback and args.transcripts > 0
    if args.whisper_fallback and not whisper:
        print("  note: --whisper-fallback has no effect with --transcripts 0.",
              file=sys.stderr)
    if whisper:
        import_faster_whisper()  # Fail early, before any network work.
        if shutil.which("ffmpeg") is None:
            raise ScoutError(
                "ffmpeg is not on PATH, and --whisper-fallback needs it to decode audio.",
                EXIT_USAGE,
            )

    print(f"Searching YouTube Shorts for {query}", flush=True)
    try:
        candidates, method = find_candidates(query, scan, args.min_views, yt_dlp)
    except yt_dlp.utils.YoutubeDLError as exc:
        raise ScoutError(f"YouTube search failed: {clean_message(exc)}") from exc
    print(f"  {len(candidates)} candidates ({method})")

    if args.dry_run:
        for item in candidates[:10]:
            print(f"    {item['id']}  {item.get('title') or ''}")
        if len(candidates) > 10:
            print(f"    ... and {len(candidates) - 10} more")
        print(f"\nPlan: check each candidate, keep those of {MAX_DURATION_SEC} seconds or "
              f"less with at least {args.min_views:,} views,\n"
              f"  save the best {args.limit} and fetch transcripts for the top "
              f"{min(args.transcripts, args.limit)}.")
        if whisper:
            model = "ready" if find_local_model(args.whisper_model) else (
                f"NOT in {display_path(MODELS_DIR)}/, would be downloaded there")
            print(f"  Whisper fallback: for each of those without a usable YouTube "
                  f"transcript, download the smallest audio stream to\n"
                  f"    {display_path(AUDIO_DIR)}/<id>.<ext>, transcribe it on CPU, "
                  f"then delete it\n"
                  f"    model: {args.whisper_model} ({model})")
        else:
            print("  Whisper fallback: off")
        state = "new"
        if output.exists():
            state = "EXISTS, would be overwritten" if args.force else "EXISTS"
        print(f"  {display_path(output)} [{state}]\nDry run: nothing was written.")
        check_conflict(output, args.force)
        return EXIT_OK if candidates else EXIT_FAILED

    if not candidates:
        raise ScoutError("No Shorts found. Nothing was written.")
    records, failures, blocked = look_up(candidates, yt_dlp)
    if blocked:
        print("  warning: YouTube is blocking requests, so the scan stopped early. "
              "Wait a while before retrying.", file=sys.stderr)
    matches = [
        record for record in records
        if 0 < (record["duration"] or 0) <= MAX_DURATION_SEC
        and record["view_count"] >= args.min_views
    ]
    if not matches:
        raise ScoutError(
            f"None of the {len(records)} Shorts checked passed the filters. "
            "Nothing was written.\nTry a lower --min-views or a broader query."
        )
    matches.sort(key=lambda r: (r["rank_score"], r["view_count"]), reverse=True)
    results = matches[: args.limit]
    print(f"  {len(matches)} passed the filters, keeping {len(results)}")

    if transcript_api:
        top = results[: args.transcripts]
        print(f"Fetching transcripts for the top {len(top)}", flush=True)
        add_transcripts(top, transcript_api)
        fetched = sum(record["transcript_status"] == "ok" for record in top)
        print(f"  {fetched}/{len(top)} available from YouTube")
        if whisper:
            add_whisper_transcripts(top, args.whisper_model, yt_dlp)
            local = sum(record["transcript_source"] == "whisper" for record in top)
            print(f"  {local}/{len(top)} transcribed locally with Whisper")

    payload = {
        "query": query,
        "scouted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "search_method": method,
        "filters": {"max_duration_sec": MAX_DURATION_SEC, "min_views": args.min_views},
        "scanned_count": len(records),
        "failed_count": failures,
        "stopped_early": blocked,
        "result_count": len(results),
        "results": [{"rank": n, **r} for n, r in enumerate(results, start=1)],
    }
    write_json(output, payload, args.force)

    print("\nTop results:")
    for record in payload["results"][:5]:
        print(f"  {record['rank']}. {record['engagement_ratio']:.2%} engagement, "
              f"{record['view_count']:,} views  {record['title']}")
    print(f"Saved {len(results)} results to {display_path(output)}")
    return EXIT_OK


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    args = parse_args()
    try:
        return run(args)
    except ScoutError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("\nInterrupted. Nothing was written.", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
