#!/usr/bin/env python3
"""Download video, audio or metadata from YouTube, Instagram Reels and TikTok."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# <root>/.claude/skills/social-media-downloader/scripts/download_media.py
PROJECT_ROOT = Path(__file__).resolve().parents[4]
ALLOWED_ROOTS = ("data", "outputs")
DEFAULT_OUTPUT_DIR = "data/downloads/"
DOWNLOADS_DIR = PROJECT_ROOT / "data" / "downloads"
DEFAULT_GENRE = "general"
TITLE_SLUG_MAX = 55
# Filler words left out of title slugs to keep them short.
SLUG_STOPWORDS = frozenset("a an the of on in at to for and or by with from".split())
PARTIAL_DIR_NAME = ".partial"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_INTERRUPTED = 130

PLATFORM_DOMAINS = {
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "instagram.com": "instagram",
    "tiktok.com": "tiktok",
}

FFMPEG_HINT = (
    "ffmpeg is needed for this download but is not on PATH.\n"
    "  Install it, then open a new terminal:\n"
    "    winget install --id Gyan.FFmpeg -e"
)

JS_HINT = (
    "YouTube's JavaScript challenge was not solved, so some formats may be missing.\n"
    "  Node 22+ or Deno is needed, plus the solver scripts:\n"
    '    python -m pip install -U "yt-dlp[default]"'
)
JS_PATTERN = re.compile(
    r"challenge solv|JavaScript runtime|/wiki/EJS", re.IGNORECASE
)
BLOCKED_PATTERN = re.compile(
    r"log ?in|sign in|cookies|rate.?limit|too many requests|empty media response"
    r"|not granting access|blocked|captcha|http error (?:401|403|429)"
    r"|unable to extract|unexpected response|status code|restricted",
    re.IGNORECASE,
)
COOKIE_READ_PATTERN = re.compile(
    r"dpapi|could not copy .*cookie|could not find .*cookies? database"
    r"|failed to (?:decrypt|load) .*cookie|failed to load cookies",
    re.IGNORECASE,
)
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;]*m")


class DownloaderError(Exception):
    """An expected failure with a message that is safe to show to the user."""


@dataclass
class Plan:
    """One resolved URL and the files it will produce."""

    url: str
    platform: str
    info: dict[str, Any]
    stem: str
    media_path: Path | None
    meta_path: Path
    partial_dir: Path

    @property
    def targets(self) -> list[Path]:
        return [p for p in (self.media_path, self.meta_path) if p is not None]


class QuietLogger:
    """Drop yt-dlp chatter, keep warnings. Errors are raised and reported once."""

    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def __init__(self) -> None:
        self.js_hint_shown = False

    def warning(self, message: str) -> None:
        if JS_PATTERN.search(message):
            if not self.js_hint_shown:
                self.js_hint_shown = True
                print(f"  warning: {JS_HINT}", file=sys.stderr)
            return
        print(f"  warning: {clean_message(message)}", file=sys.stderr)

    def error(self, message: str) -> None:
        pass


class ProgressPrinter:
    """Print progress in 10% steps so that logs stay short."""

    def __init__(self) -> None:
        self.filename: str | None = None
        self.last_step = -1

    def __call__(self, status: dict[str, Any]) -> None:
        if status.get("status") != "downloading":
            return
        if status.get("filename") != self.filename:
            self.filename = status.get("filename")
            self.last_step = -1
        total = status.get("total_bytes") or status.get("total_bytes_estimate")
        done = status.get("downloaded_bytes")
        if not total or done is None:
            return
        step = min(int(done * 10 / total), 10)
        if step > self.last_step:
            self.last_step = step
            print(f"  {step * 10:3d}% of {format_size(total)}", flush=True)


def clean_message(message: object) -> str:
    text = ANSI_PATTERN.sub("", str(message)).strip()
    return re.sub(r"^(?:ERROR|WARNING):\s*", "", text)


def format_size(size: float | None) -> str:
    if not size:
        return "unknown size"
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} GiB"


def display_path(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


def ascii_words(text: str) -> list[str]:
    """Lowercase ASCII words, with hashtags, emojis and punctuation removed."""
    text = re.sub(r"#\w*", " ", text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text.lower())  # 1,500 -> 1500
    text = re.sub(r"'", "", text)  # didn't -> didnt
    return re.findall(r"[a-z0-9]+", text)


def slugify_title(text: str, max_len: int = TITLE_SLUG_MAX) -> str:
    """Windows-safe, lowercase, hyphenated slug of whole words, at most max_len chars."""
    words = ascii_words(text)
    words = [w for w in words if w not in SLUG_STOPWORDS] or words
    slug = ""
    for word in words:
        candidate = f"{slug}-{word}" if slug else word
        if len(candidate) > max_len:
            if not slug:
                slug = word[:max_len]
            break
        slug = candidate
    return slug


def slugify_genre(text: str) -> str:
    return "-".join(ascii_words(text))


def import_yt_dlp() -> Any:
    try:
        import yt_dlp
    except ImportError as exc:
        raise DownloaderError(
            "yt-dlp is not installed. Run:\n"
            "    python -m pip install -r requirements.txt"
        ) from exc
    return yt_dlp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download YouTube, Instagram Reels and TikTok media with yt-dlp."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="one video URL")
    source.add_argument(
        "--batch-file",
        type=Path,
        help="text file with one URL per line; blank lines and # comments are ignored",
    )
    parser.add_argument(
        "--mode", choices=("video", "audio", "metadata"), default="video",
        help="what to save (default: %(default)s)",
    )
    parser.add_argument(
        "--quality", choices=("720p", "1080p", "best"), default="1080p",
        help="target video resolution, ignored by other modes (default: %(default)s)",
    )
    parser.add_argument(
        "--cookies-from-browser", metavar="BROWSER[:PROFILE]",
        help="use the login from a local browser, e.g. firefox, edge or chrome",
    )
    parser.add_argument(
        "--output-dir",
        help="folder under data/ or outputs/, relative to the project root "
        f"(default: {DEFAULT_OUTPUT_DIR} for --naming id, "
        f"{DEFAULT_OUTPUT_DIR}<video_id>/ for --naming readable)",
    )
    parser.add_argument(
        "--naming", choices=("id", "readable"),
        help="id: <platform>_<id>_<quality>.mp4; readable: "
        "<genre>_<title-slug>_<id>.mp4 (default: readable if --genre is given, else id)",
    )
    parser.add_argument(
        "--genre",
        help=f"genre prefix for readable names, e.g. pokemontcg (default: {DEFAULT_GENRE}); "
        "implies --naming readable",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="look up the media and print the plan without writing anything",
    )
    parser.add_argument(
        "--force", action="store_true", help="replace existing target files"
    )
    args = parser.parse_args(argv)
    if args.naming == "id" and args.genre is not None:
        parser.error("--genre only applies to --naming readable")
    args.naming = args.naming or ("readable" if args.genre is not None else "id")
    if args.genre is not None:
        genre = slugify_genre(args.genre)
        if not genre:
            parser.error(f"--genre {args.genre!r} has no letters or digits")
        args.genre = genre
    elif args.naming == "readable":
        args.genre = DEFAULT_GENRE
    return args


def require_allowed(path: Path) -> Path:
    """Resolve a path and reject anything outside data/ and outputs/."""
    resolved = path.resolve()
    if not any(resolved.is_relative_to(PROJECT_ROOT / name) for name in ALLOWED_ROOTS):
        raise DownloaderError(f"Path must be inside data/ or outputs/: {resolved}")
    return resolved


def resolve_output_dir(value: str | Path) -> Path:
    output_dir = require_allowed(PROJECT_ROOT / value)
    if output_dir.exists() and not output_dir.is_dir():
        raise DownloaderError(f"--output-dir is not a folder: {output_dir}")
    return output_dir


def parse_url(url: str) -> tuple[str, str]:
    """Return the https URL and its platform, or raise."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise DownloaderError(f"Invalid URL: {exc}") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise DownloaderError("URL must start with https://")
    for domain, platform in PLATFORM_DOMAINS.items():
        if host == domain or host.endswith(f".{domain}"):
            return urlunsplit(parts._replace(scheme="https")), platform
    raise DownloaderError(
        f"Unsupported site: {host}. Use YouTube, Instagram or TikTok."
    )


def read_batch_file(path: Path) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise DownloaderError(f"Cannot read batch file {path}: {exc.strerror}") from exc
    # Windows PowerShell redirection can produce UTF-16.
    is_utf16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    try:
        text = raw.decode("utf-16" if is_utf16 else "utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DownloaderError(f"Batch file must be UTF-8 or UTF-16: {path}") from exc
    lines = (line.strip() for line in text.splitlines())
    urls = list(dict.fromkeys(x for x in lines if x and not x.startswith("#")))
    if not urls:
        raise DownloaderError(f"Batch file contains no URLs: {path}")
    return urls


def parse_browser(value: str | None, yt_dlp: Any) -> tuple[str, str | None] | None:
    if value is None:
        return None
    browser, _, profile = value.partition(":")
    browser = browser.lower()
    supported = sorted(yt_dlp.cookies.SUPPORTED_BROWSERS)
    if browser not in supported:
        raise DownloaderError(
            f"Unsupported browser '{browser}'. Choose from: {', '.join(supported)}"
        )
    return browser, profile or None


def build_options(
    mode: str, quality: str, browser: tuple[str, str | None] | None, has_ffmpeg: bool
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "logger": QuietLogger(),
        "quiet": True,
        "noprogress": True,
        "cachedir": False,
        "noplaylist": True,
        # Enough to tell a single item from a playlist without listing it all.
        "playlist_items": "1:2",
        "js_runtimes": {"deno": {}, "node": {}},
        "socket_timeout": 30,
        "retries": 10,
        "fragment_retries": 10,
        # A long VOD with silent gaps would break clip timings.
        "skip_unavailable_fragments": False,
        "concurrent_fragment_downloads": 4,
    }
    if browser:
        options["cookiesfrombrowser"] = browser
    if mode == "audio":
        options["format"] = "ba[ext=m4a]/ba/b"
        if has_ffmpeg:
            options["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}
            ]
    elif mode == "video":
        options["format"] = "bv*+ba/b"
        options["merge_output_format"] = "mp4"
        if quality != "best":
            # "res" is the shorter side, so vertical videos are handled correctly.
            options["format_sort"] = [
                f"res:{quality.removesuffix('p')}", "fps", "vcodec:h264", "acodec:aac",
            ]
        if has_ffmpeg:
            options["postprocessors"] = [
                {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}
            ]
    return options


def explain_error(exc: Exception, platform: str, used_cookies: bool) -> str:
    message = clean_message(exc)
    if COOKIE_READ_PATTERN.search(message):
        return (
            f"{message}\n"
            "  Hint: the browser's cookies could not be read. Close the browser fully\n"
            "  and retry. Chrome and Edge often block this on Windows, so signing in\n"
            "  with Firefox and passing --cookies-from-browser firefox is more reliable."
        )
    if not BLOCKED_PATTERN.search(message):
        return message
    if used_cookies:
        hint = (
            "  Hint: cookies were supplied but access was still refused. Check that the\n"
            "  browser is signed in and can play this URL, then retry later."
        )
    else:
        hint = (
            f"  Hint: {platform} may be blocking unauthenticated requests. Sign in with a\n"
            "  local browser, then retry with --cookies-from-browser firefox\n"
            "  (or edge / chrome)."
        )
    return f"{message}\n{hint}"


def probe(url: str, options: dict[str, Any], mode: str, yt_dlp: Any) -> dict[str, Any]:
    """Fetch information about one item without downloading it."""
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
    if info and info.get("_type") in ("playlist", "multi_video"):
        entries = [entry for entry in info.get("entries") or [] if entry]
        if len(entries) != 1 or entries[0].get("_type") in ("playlist", "multi_video"):
            raise DownloaderError(
                "This URL is a playlist, channel or multi-item post. "
                "Pass the URL of a single video."
            )
        info = entries[0]
    if not info or not info.get("id"):
        raise DownloaderError("No media was found at this URL.")
    if mode != "metadata" and info.get("is_live"):
        raise DownloaderError("This stream is still live. Retry once it has ended.")
    return info


def check_ffmpeg(info: dict[str, Any], mode: str) -> None:
    """Raise if the selected formats cannot be saved without ffmpeg."""
    if mode == "video":
        needed = len(info.get("requested_formats") or []) > 1 or info.get("ext") != "mp4"
    else:
        needed = info.get("ext") != "m4a"
    if needed:
        raise DownloaderError(FFMPEG_HINT)


def make_plan(
    url: str, platform: str, info: dict[str, Any], args: argparse.Namespace,
    output_dir: Path | None,
) -> Plan:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(info["id"]))
    if output_dir is None:
        # Readable names default to the per-video folder the other skills read.
        output_dir = resolve_output_dir(DOWNLOADS_DIR / safe_id)
    media_path = None
    if args.naming == "readable":
        slug = slugify_title(str(info.get("title") or "")) or "untitled"
        stem = f"{args.genre}_{slug}_{safe_id}"
        if args.mode == "audio":
            stem += "_audio"  # Keeps its .meta.json apart from the video's.
    else:
        stem = f"{platform}_{safe_id}"
        if args.mode == "video":
            stem += f"_{args.quality}"
        elif args.mode == "audio":
            stem += "_audio"
    if args.mode == "video":
        media_path = require_allowed(output_dir / f"{stem}.mp4")
    elif args.mode == "audio":
        media_path = require_allowed(output_dir / f"{stem}.m4a")
    return Plan(
        url=url,
        platform=platform,
        info=info,
        stem=stem,
        media_path=media_path,
        meta_path=require_allowed(output_dir / f"{stem}.meta.json"),
        partial_dir=require_allowed(output_dir / PARTIAL_DIR_NAME / stem),
    )


def build_metadata(plan: Plan, genre: str | None = None) -> dict[str, Any]:
    info = plan.info
    upload_date = info.get("upload_date")
    if upload_date and re.fullmatch(r"\d{8}", upload_date):
        upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
    metadata: dict[str, Any] = {
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "upload_date": upload_date,
        "duration": info.get("duration"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "platform": plan.platform,
        "original_url": plan.url,
    }
    if genre is not None:
        metadata["genre"] = genre
    return metadata


def print_plan(plan: Plan, mode: str) -> None:
    info = plan.info
    print(f"\n{info.get('title') or plan.stem}")
    print(f"  url:      {plan.url}")
    duration = info.get("duration_string")
    if duration and ":" not in duration:
        duration += "s"
    print(f"  duration: {duration or 'unknown'}")
    if mode == "video":
        print(f"  source:   {info.get('resolution') or 'unknown resolution'}")
    if mode != "metadata":
        size = info.get("filesize") or info.get("filesize_approx")
        print(f"  size:     {format_size(size)} (estimate)")
    for target in plan.targets:
        marker = "  [EXISTS]" if target.exists() else ""
        print(f"  output:   {display_path(target)}{marker}")
    if plan.media_path and plan.media_path.parent.is_dir():
        # The same video under another name, e.g. the old id-based one.
        video_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(info["id"]))
        for other in sorted(plan.media_path.parent.glob(f"*{plan.media_path.suffix}")):
            if other != plan.media_path and f"_{video_id}" in other.stem:
                print(f"  note:     already saved here as {display_path(other)}")
    if mode != "metadata":
        print(f"  working:  {display_path(plan.partial_dir)}/ (removed on success)")


def move_into_place(source: Path, target: Path, force: bool) -> None:
    if force:
        os.replace(source, target)
        return
    if target.exists():
        raise DownloaderError(
            f"{display_path(target)} appeared during the run, so it was not replaced."
        )
    os.rename(source, target)


def execute(
    plan: Plan, options: dict[str, Any], force: bool, yt_dlp: Any, genre: str | None = None
) -> None:
    """Download into the working folder, then move finished files into place."""
    plan.partial_dir.mkdir(parents=True, exist_ok=True)
    if plan.media_path:
        template = str(plan.partial_dir).replace("%", "%%")
        run_options = {
            **options,
            "outtmpl": {"default": os.path.join(template, "%(format_id)s.%(ext)s")},
            "progress_hooks": [ProgressPrinter()],
        }
        with yt_dlp.YoutubeDL(run_options) as ydl:
            result = ydl.extract_info(plan.url, download=True)
        if result and result.get("entries"):
            result = next((entry for entry in result["entries"] if entry), None)
        downloads = (result or {}).get("requested_downloads") or []
        media = Path(downloads[0].get("filepath") or "") if downloads else None
        if media is None or not media.is_file() or media.stat().st_size == 0:
            raise DownloaderError("yt-dlp finished without producing a media file.")
        if media.suffix != plan.media_path.suffix:
            raise DownloaderError(
                f"Expected {plan.media_path.suffix} but got {media.suffix}. {FFMPEG_HINT}"
            )
        move_into_place(media, plan.media_path, force)
        print(f"  saved {display_path(plan.media_path)}")

    staged_meta = plan.partial_dir / "sidecar.meta.json"
    staged_meta.write_text(
        json.dumps(build_metadata(plan, genre), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    move_into_place(staged_meta, plan.meta_path, force)
    print(f"  saved {display_path(plan.meta_path)}")

    shutil.rmtree(plan.partial_dir, ignore_errors=True)
    try:
        plan.partial_dir.parent.rmdir()
    except OSError:
        pass  # Another unfinished download is still in there.


def run(args: argparse.Namespace) -> int:
    yt_dlp = import_yt_dlp()
    output_dir = (
        resolve_output_dir(args.output_dir) if args.output_dir is not None
        else None if args.naming == "readable" else resolve_output_dir(DEFAULT_OUTPUT_DIR)
    )
    browser = parse_browser(args.cookies_from_browser, yt_dlp)
    urls = [args.url] if args.url is not None else read_batch_file(args.batch_file)
    has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    options = build_options(args.mode, args.quality, browser, has_ffmpeg)
    expected_errors = (DownloaderError, yt_dlp.utils.YoutubeDLError, OSError)

    plans: list[Plan] = []
    failed: list[str] = []
    seen: set[Path] = set()

    def record_failure(url: str, platform: str, exc: Exception) -> None:
        failed.append(url)
        reason = explain_error(exc, platform, browser is not None)
        print(f"\nFAILED {url}\n  {reason}", file=sys.stderr)

    for number, raw_url in enumerate(urls, start=1):
        print(f"[{number}/{len(urls)}] Looking up {raw_url}", flush=True)
        platform = "unknown"
        try:
            url, platform = parse_url(raw_url)
            info = probe(url, options, args.mode, yt_dlp)
            if args.mode != "metadata" and not has_ffmpeg:
                check_ffmpeg(info, args.mode)
            plan = make_plan(url, platform, info, args, output_dir)
        except expected_errors as exc:
            record_failure(raw_url, platform, exc)
            continue
        if plan.meta_path in seen:
            print("  Skipped: same video as an earlier URL.")
            continue
        seen.add(plan.meta_path)
        plans.append(plan)

    if args.naming == "readable":
        print(f"\nNaming: readable, genre {args.genre}")
    for plan in plans:
        print_plan(plan, args.mode)

    conflicts = [t for plan in plans for t in plan.targets if t.exists()]
    if args.dry_run:
        print("\nDry run: nothing was written.")
        if conflicts and args.force:
            print(f"--force would overwrite {len(conflicts)} existing file(s).")
    if conflicts and not args.force:
        print("\nThese files already exist, so nothing can be written:", file=sys.stderr)
        for path in conflicts:
            print(f"  {display_path(path)}", file=sys.stderr)
        print("Pass --force to replace them.", file=sys.stderr)
        return EXIT_CONFLICT
    if args.dry_run:
        return EXIT_FAILED if failed else EXIT_OK

    saved = 0
    for plan in plans:
        print(f"\nSaving {plan.stem}", flush=True)
        try:
            execute(plan, options, args.force, yt_dlp,
                    args.genre if args.naming == "readable" else None)
            saved += 1
        except expected_errors as exc:
            record_failure(plan.url, plan.platform, exc)
            if plan.partial_dir.exists():
                print(
                    f"  Partial data kept in {display_path(plan.partial_dir)}/; "
                    "run the same command again to resume.",
                    file=sys.stderr,
                )

    print(f"\nDone: {saved} saved, {len(failed)} failed.")
    if failed:
        print("Failed URLs:", file=sys.stderr)
        for url in failed:
            print(f"  {url}", file=sys.stderr)
    return EXIT_FAILED if failed else EXIT_OK


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(
                encoding="utf-8", errors="replace", line_buffering=True
            )
    args = parse_args()
    try:
        return run(args)
    except DownloaderError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("\nInterrupted. Run the same command again to resume.", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
