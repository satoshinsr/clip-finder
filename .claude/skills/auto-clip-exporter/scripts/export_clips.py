#!/usr/bin/env python3
"""Render clip candidates as 1080x1920 Shorts with normalised audio and burnt-in captions."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

try:
    from pydantic import (BaseModel, ConfigDict, Field, StrictFloat, StrictInt,
                          TypeAdapter, ValidationError)
except ModuleNotFoundError:
    print("Error: pydantic is not installed. Run:\n"
          "    python -m pip install -r requirements.txt", file=sys.stderr)
    sys.exit(2)

# <root>/.claude/skills/auto-clip-exporter/scripts/export_clips.py
PROJECT_ROOT = Path(__file__).resolve().parents[4]
ALLOWED_ROOTS = ("data", "outputs")
DOWNLOADS_DIR = PROJECT_ROOT / "data" / "downloads"
CLIPS_DIR = PROJECT_ROOT / "outputs" / "clips"
PLAYBOOKS_DIR = PROJECT_ROOT / "data" / "playbooks"
OUTPUTS_DIR = PROJECT_ROOT / "outputs"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_INTERRUPTED = 130

TOLERANCE_SEC = 0.01
MIN_CLIP_SEC = 1.0
MAX_TITLE_CHARS = 100  # YouTube's limit

# Output picture
OUT_W, OUT_H = 1080, 1920
FPS = 30
BLUR_SIGMA = 40
BLUR_FG_LIFT = 120  # Raise the sharp video in blur-bg mode to leave room for captions.

# Audio: YouTube plays Shorts at about -14 LUFS.
LOUDNESS_I = -14.0
LOUDNESS_TP = -1.5
LOUDNESS_LRA = 11.0
AUDIO_RATE = 48000

# Captions, in the 1080x1920 frame. The Shorts UI covers roughly the bottom
# 400 px (title, channel, music) and a column of buttons on the right from
# about y=900 down, so captions sit above y=1420 with wide side margins.
CAPTION_FONT = "Arial"
CAPTION_SIZE = 74
CAPTION_MARGIN_V = 500
CAPTION_MARGIN_LR = 150
CAPTION_MAX_WORDS = 3
CAPTION_MAX_CHARS = 18
CAPTION_GAP_SEC = 0.5   # A pause this long starts a new caption.
CAPTION_HOLD_SEC = 0.6  # How long the last caption stays after its word ends.
WHITE = "&H00FFFFFF"
YELLOW = "&H0000E5FF"   # ASS colours are &HAABBGGRR
BLACK = "&H00000000"

DEFAULT_HASHTAG = "#shorts"

# File names: <genre>_clip<NN>_<title-slug>.mp4
DEFAULT_GENRE = "general"
TITLE_SLUG_MAX = 55
# Filler words left out of title slugs to keep them short.
SLUG_STOPWORDS = frozenset("a an the of on in at to for and or by with from".split())

FFMPEG_HINT = (
    "ffmpeg and ffprobe are needed but are not on PATH.\n"
    "  Install them, then open a new terminal:\n"
    "    winget install --id Gyan.FFmpeg -e"
)


class ExportError(Exception):
    """An expected failure with a message that is safe to show to the user."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


# --- Schemas ----------------------------------------------------------------

Number = StrictInt | StrictFloat


class Candidate(BaseModel):
    """The clip_candidates.json schema from CLAUDE.md."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    source_url: str = Field(pattern=r"^https://")
    start_sec: Annotated[Number, Field(ge=0)]
    end_sec: Annotated[Number, Field(gt=0)]
    duration_sec: Annotated[Number, Field(gt=0)]
    hook_text: str = Field(min_length=1)
    suggested_title: str = Field(min_length=1)
    viral_score: Annotated[Number, Field(ge=0, le=100)]
    visual_score: Annotated[Number, Field(ge=0, le=100)]
    audio_spike_score: Annotated[Number, Field(ge=0, le=100)]
    reasoning: str = Field(min_length=1)
    keyframe_paths: list[Annotated[str, Field(min_length=1)]]


class Word(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    word: str
    start_sec: float
    end_sec: float


class Segment(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    start_sec: float
    end_sec: float
    text: str = ""
    words: list[Word] = []


class Transcript(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    segments: list[Segment]


@dataclass
class Job:
    number: int
    candidate: Candidate
    start: float
    end: float
    trimmed: bool
    video: Path
    sidecar_txt: Path
    sidecar_json: Path
    genre: str = DEFAULT_GENRE
    legacy_video: Path | None = None
    words: list[Word] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def targets(self) -> list[Path]:
        return [self.video, self.sidecar_txt, self.sidecar_json]


# --- Helpers ----------------------------------------------------------------


def display_path(path: Path) -> str:
    try:
        return path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def require_allowed(value: str | Path) -> Path:
    """Resolve a path from the project root and reject anything outside data/ and outputs/."""
    resolved = (PROJECT_ROOT / value).resolve()
    if not any(resolved.is_relative_to(PROJECT_ROOT / name) for name in ALLOWED_ROOTS):
        raise ExportError(f"Path must be inside data/ or outputs/: {resolved}", EXIT_USAGE)
    return resolved


def format_errors(exc: ValidationError) -> str:
    return "\n".join(
        f"  {'.'.join(map(str, error['loc'])) or '(file)'}: {error['msg']}"
        for error in exc.errors()
    )


def fmt_time(seconds: float) -> str:
    seconds = max(seconds, 0.0)
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", stdin=subprocess.DEVNULL, check=False,
    )


def parse_bool(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in {"true", "yes", "1", "on"}:
        return True
    if lowered in {"false", "no", "0", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"expected true or false, not {value!r}")


# --- File names -------------------------------------------------------------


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


def known_genres() -> dict[str, str]:
    """Playbook genres from data/playbooks/<genre>_playbook.*, keyed without hyphens."""
    genres: dict[str, str] = {}
    if PLAYBOOKS_DIR.is_dir():
        for path in PLAYBOOKS_DIR.glob("*_playbook.*"):
            genre = slugify_genre(path.name.split("_playbook.")[0])
            if genre:
                genres[genre.replace("-", "")] = genre
    return genres


def playbook_genre(video_id: str, genres: dict[str, str]) -> str | None:
    """The one playbook named in outputs/<video_id>_clip_candidates.md, if any."""
    notes = OUTPUTS_DIR / f"{video_id}_clip_candidates.md"
    try:
        text = notes.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    found = {
        slugify_genre(m) for m in re.findall(r"([A-Za-z0-9-]+)_playbook\b", text)
    } & set(genres.values())
    return found.pop() if len(found) == 1 else None


def hashtag_genre(title: str, genres: dict[str, str]) -> str | None:
    """The first hashtag in the title that names a playbook genre."""
    for tag in re.findall(r"#(\w+)", title):
        key = "".join(ascii_words(tag))
        if key in genres:
            return genres[key]
    return None


# --- Loading ----------------------------------------------------------------


def load_candidates(path: Path) -> list[Candidate]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ExportError(f"Cannot read {display_path(path)}: {exc}", EXIT_USAGE) from exc
    try:
        candidates = TypeAdapter(list[Candidate]).validate_json(raw)
    except ValidationError as exc:
        raise ExportError(
            f"{display_path(path)} does not match the clip_candidates schema:\n"
            f"{format_errors(exc)}", EXIT_USAGE,
        ) from exc
    errors: list[str] = []
    seen: set[str] = set()
    for n, c in enumerate(candidates, 1):
        if c.end_sec <= c.start_sec:
            errors.append(f"clip {n} ({c.id}): end_sec must be greater than start_sec")
        elif abs(c.duration_sec - (c.end_sec - c.start_sec)) > TOLERANCE_SEC:
            errors.append(f"clip {n} ({c.id}): duration_sec does not equal end_sec - start_sec")
        if c.id in seen:
            errors.append(f"clip {n}: id {c.id} appears more than once")
        seen.add(c.id)
    if not candidates:
        errors.append("the file has no candidates")
    if errors:
        raise ExportError(
            f"{display_path(path)} breaks the CLAUDE.md rules:\n  " + "\n  ".join(errors),
            EXIT_USAGE,
        )
    return candidates


def video_id_from(path: Path, candidates: list[Candidate]) -> str:
    match = re.fullmatch(r"(.+)_clip_candidates\.json", path.name)
    if not match:
        raise ExportError(
            f"Expected a file named <video_id>_clip_candidates.json, not {path.name}",
            EXIT_USAGE,
        )
    video_id = match[1]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", video_id):
        raise ExportError(f"Invalid video id in the file name: {video_id}", EXIT_USAGE)
    return video_id


def find_source_video(video_id: str) -> Path:
    folder = require_allowed(DOWNLOADS_DIR / video_id)
    videos = sorted(v for v in folder.glob("*.mp4") if v.is_file() and v.stat().st_size) \
        if folder.is_dir() else []
    if not videos:
        raise ExportError(
            f"No .mp4 in {display_path(folder)}/. Run stream-signal-scanner first.",
            EXIT_USAGE,
        )
    if len(videos) == 1:
        return videos[0]
    # Several files: take the tallest picture.
    return max(videos, key=lambda v: probe_video(v)[1])


def probe_video(path: Path) -> tuple[int, int, float]:
    """Return width, height and duration of the first video stream."""
    result = run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", str(path),
    ])
    try:
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        return int(stream["width"]), int(stream["height"]), float(data["format"]["duration"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        detail = result.stderr.strip() or "no video stream"
        raise ExportError(f"Cannot read {display_path(path)}: {detail}") from exc


def has_audio(path: Path) -> bool:
    result = run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "csv=p=0", str(path),
    ])
    return result.returncode == 0 and result.stdout.strip() != ""


def load_transcript(video_id: str) -> list[Word]:
    path = require_allowed(DOWNLOADS_DIR / video_id / "transcript.json")
    if not path.is_file():
        raise ExportError(
            f"{display_path(path)} is missing. Run stream-signal-scanner first, "
            "or pass --no-captions.", EXIT_USAGE,
        )
    try:
        transcript = TypeAdapter(Transcript).validate_json(path.read_text(encoding="utf-8-sig"))
    except ValidationError as exc:
        raise ExportError(
            f"{display_path(path)} is not a valid transcript:\n{format_errors(exc)}",
            EXIT_USAGE,
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise ExportError(f"Cannot read {display_path(path)}: {exc}", EXIT_USAGE) from exc
    words: list[Word] = []
    for seg in transcript.segments:
        if seg.words:
            words.extend(w for w in seg.words if w.word.strip())
        elif seg.text.strip():
            # No word timings: spread the segment's words evenly.
            parts = seg.text.split()
            step = (seg.end_sec - seg.start_sec) / len(parts)
            words.extend(
                Word(word=p, start_sec=seg.start_sec + i * step,
                     end_sec=seg.start_sec + (i + 1) * step)
                for i, p in enumerate(parts)
            )
    words.sort(key=lambda w: w.start_sec)
    return words


# --- Selection --------------------------------------------------------------


def select(candidates: list[Candidate], spec: str | None) -> list[tuple[int, Candidate]]:
    numbered = list(enumerate(candidates, 1))
    if not spec:
        return numbered
    by_id = {c.id: (n, c) for n, c in numbered}
    chosen: list[tuple[int, Candidate]] = []
    errors: list[str] = []
    for token in (t.strip() for t in spec.split(",")):
        if not token:
            continue
        if token.isdigit():
            index = int(token)
            if not 1 <= index <= len(candidates):
                errors.append(f"{token}: there are only {len(candidates)} clips")
                continue
            item = numbered[index - 1]
        elif token in by_id:
            item = by_id[token]
        else:
            errors.append(f"{token}: no clip has this id")
            continue
        if item not in chosen:
            chosen.append(item)
    if errors:
        raise ExportError("Invalid --clips:\n  " + "\n  ".join(errors), EXIT_USAGE)
    if not chosen:
        raise ExportError("--clips selected nothing", EXIT_USAGE)
    return chosen


def parse_trims(values: list[str], candidates: list[Candidate]) -> dict[str, tuple[float | None, float | None]]:
    """Parse CLIP=START:END. CLIP is an index or id; either time may be left empty."""
    trims: dict[str, tuple[float | None, float | None]] = {}
    for value in values:
        match = re.fullmatch(r"\s*([^=\s]+)\s*=\s*([\d.]*)\s*:\s*([\d.]*)\s*", value)
        if not match or not (match[2] or match[3]):
            raise ExportError(
                f"Invalid --trim {value!r}. Use CLIP=START:END in source seconds, "
                "for example 6=1198: or 8=1286.9:", EXIT_USAGE,
            )
        key, start, end = match[1], match[2], match[3]
        try:
            start_v = float(start) if start else None
            end_v = float(end) if end else None
        except ValueError as exc:
            raise ExportError(f"Invalid number in --trim {value!r}", EXIT_USAGE) from exc
        if key.isdigit():
            index = int(key)
            if not 1 <= index <= len(candidates):
                raise ExportError(f"--trim {value!r}: there are only {len(candidates)} clips",
                                  EXIT_USAGE)
            key = candidates[index - 1].id
        elif key not in {c.id for c in candidates}:
            raise ExportError(f"--trim {value!r}: no clip has this id", EXIT_USAGE)
        trims[key] = (start_v, end_v)
    return trims


# --- Captions ---------------------------------------------------------------


def ass_time(seconds: float) -> str:
    cs = max(int(round(seconds * 100)), 0)
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_escape(text: str) -> str:
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").strip()


def clip_words(words: list[Word], start: float, end: float) -> list[Word]:
    """Words that overlap the clip, shifted to clip time and clamped to it."""
    out = []
    duration = end - start
    for w in words:
        mid = (w.start_sec + w.end_sec) / 2
        if not start <= mid < end:
            continue
        s = min(max(w.start_sec - start, 0.0), duration)
        e = min(max(w.end_sec - start, s + 0.05), duration)
        out.append(Word(word=w.word.strip(), start_sec=s, end_sec=e))
    return out


def chunk_words(words: list[Word]) -> list[list[Word]]:
    chunks: list[list[Word]] = []
    current: list[Word] = []
    for w in words:
        text = " ".join(x.word for x in current + [w])
        if current and (
            len(current) >= CAPTION_MAX_WORDS
            or len(text) > CAPTION_MAX_CHARS
            or w.start_sec - current[-1].end_sec > CAPTION_GAP_SEC
            or re.search(r"[.!?,;:]$", current[-1].word)
        ):
            chunks.append(current)
            current = []
        current.append(w)
    if current:
        chunks.append(current)
    return chunks


def build_ass(words: list[Word], duration: float) -> str:
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {OUT_W}
PlayResY: {OUT_H}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{CAPTION_FONT},{CAPTION_SIZE},{WHITE},{WHITE},{BLACK},&H96000000,-1,0,0,0,100,100,0,0,1,7,3,2,{CAPTION_MARGIN_LR},{CAPTION_MARGIN_LR},{CAPTION_MARGIN_V},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    chunks = chunk_words(words)
    for ci, chunk in enumerate(chunks):
        chunk_end = chunk[-1].end_sec + CAPTION_HOLD_SEC
        if ci + 1 < len(chunks):
            chunk_end = min(chunk_end, chunks[ci + 1][0].start_sec)
        chunk_end = min(max(chunk_end, chunk[-1].end_sec), duration)
        for wi, w in enumerate(chunk):
            # Each word lights up from its start until the next word starts.
            start = chunk[0].start_sec if wi == 0 else w.start_sec
            end = chunk[wi + 1].start_sec if wi + 1 < len(chunk) else chunk_end
            if end - start < 0.01:
                continue
            parts = [
                f"{{\\c{YELLOW}&}}{ass_escape(x.word)}{{\\c{WHITE}&}}" if xi == wi
                else ass_escape(x.word)
                for xi, x in enumerate(chunk)
            ]
            lines.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,"
                + " ".join(parts)
            )
    return header + "\n".join(lines) + "\n"


# --- Upload text ------------------------------------------------------------


def upload_info(job: Job, video_id: str) -> dict[str, Any]:
    c = job.candidate
    hashtags = list(dict.fromkeys(re.findall(r"#\w+", c.suggested_title)))
    if DEFAULT_HASHTAG.lower() not in (h.lower() for h in hashtags):
        hashtags.append(DEFAULT_HASHTAG)
    plain_title = re.sub(r"\s*#\w+", "", c.suggested_title).strip()
    title = c.suggested_title.strip()
    if len(title) > MAX_TITLE_CHARS:
        title = plain_title[:MAX_TITLE_CHARS].rstrip()
    sep = "&" if "?" in c.source_url else "?"
    source_at = f"{c.source_url}{sep}t={int(job.start)}s"
    hook = c.hook_text.strip()
    if abs(job.start - float(c.start_sec)) > 0.5:
        # The clip no longer opens on the candidate's hook: use its real first sentence.
        opening: list[str] = []
        for w in job.words:
            opening.append(w.word)
            if len(opening) >= 25 or re.search(r"[.!?]$", w.word):
                break
        hook = " ".join(opening) or plain_title
    description = f"{hook}\n\nFull video: {source_at}\n\n{' '.join(hashtags)}"
    return {
        "id": c.id,
        "rank": job.number,
        "file": job.video.name,
        "genre": job.genre,
        "title": title,
        "title_without_hashtags": plain_title,
        "description": description,
        "hashtags": hashtags,
        "source_url": c.source_url,
        "video_id": video_id,
        "start_sec": round(job.start, 3),
        "end_sec": round(job.end, 3),
        "duration_sec": round(job.duration, 3),
        "trimmed_from_candidate": job.trimmed,
    }


def upload_text(info: dict[str, Any]) -> str:
    return (
        f"TITLE\n{info['title']}\n\n"
        f"DESCRIPTION\n{info['description']}\n\n"
        f"HASHTAGS\n{' '.join(info['hashtags'])}\n"
    )


# --- Rendering --------------------------------------------------------------


def video_filter(mode: str, src_w: int, src_h: int, captions: bool) -> str:
    if mode == "center-crop":
        chain = (
            f"[0:v]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={OUT_W}:{OUT_H},setsar=1[base]"
        )
    else:
        fg_h = min(OUT_H, round(src_h * OUT_W / src_w / 2) * 2)
        y = max((OUT_H - fg_h) // 2 - BLUR_FG_LIFT, 0)
        chain = (
            "[0:v]split=2[bgsrc][fgsrc];"
            f"[bgsrc]scale={OUT_W // 4}:{OUT_H // 4}:force_original_aspect_ratio=increase,"
            f"crop={OUT_W // 4}:{OUT_H // 4},gblur=sigma={BLUR_SIGMA // 4},"
            f"eq=brightness=-0.12:saturation=1.1,scale={OUT_W}:{OUT_H},setsar=1[bg];"
            f"[fgsrc]scale={OUT_W}:{fg_h}:flags=lanczos,setsar=1[fg];"
            f"[bg][fg]overlay=0:{y}[base]"
        )
    tail = ",ass=captions.ass" if captions else ""
    return f"{chain};[base]fps={FPS}{tail},format=yuv420p[v]"


def measure_loudness(source: Path, job: Job) -> dict[str, str]:
    result = run_cmd([
        "ffmpeg", "-hide_banner", "-nostdin", "-ss", f"{job.start:.3f}", "-i", str(source),
        "-t", f"{job.duration:.3f}", "-map", "0:a:0", "-vn",
        "-af", f"loudnorm=I={LOUDNESS_I}:TP={LOUDNESS_TP}:LRA={LOUDNESS_LRA}:print_format=json",
        "-f", "null", "-",
    ])
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", result.stderr)
    if result.returncode != 0 or not match:
        raise ExportError(f"Loudness measurement failed for {job.candidate.id}:\n"
                          f"{result.stderr.strip()[-800:]}")
    return json.loads(match[0])


def loudnorm_filter(measured: dict[str, str]) -> str:
    def num(key: str) -> str:
        value = measured[key]
        # Silence reports -inf; loudnorm cannot take it, so fall back to one pass.
        return value if re.fullmatch(r"-?\d+(\.\d+)?", value) else ""

    base = f"loudnorm=I={LOUDNESS_I}:TP={LOUDNESS_TP}:LRA={LOUDNESS_LRA}"
    keys = {"measured_I": "input_i", "measured_TP": "input_tp",
            "measured_LRA": "input_lra", "measured_thresh": "input_thresh",
            "offset": "target_offset"}
    values = {k: num(v) for k, v in keys.items()}
    if any(not v for v in values.values()):
        return base
    return base + ":" + ":".join(f"{k}={v}" for k, v in values.items()) + ":linear=true"


def render(job: Job, source: Path, mode: str, src_w: int, src_h: int,
           captions: bool, audio: bool, work: Path) -> None:
    if captions:
        (work / "captions.ass").write_text(build_ass(job.words, job.duration), encoding="utf-8")
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-ss", f"{job.start:.3f}", "-i", str(source), "-t", f"{job.duration:.3f}",
        "-filter_complex", video_filter(mode, src_w, src_h, captions),
        "-map", "[v]",
    ]
    if audio:
        measured = measure_loudness(source, job)
        cmd += ["-map", "0:a:0", "-af", f"{loudnorm_filter(measured)},aresample={AUDIO_RATE}",
                "-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE), "-ac", "2"]
    cmd += [
        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-profile:v", "high",
        "-pix_fmt", "yuv420p", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-colorspace", "bt709", "-movflags", "+faststart", "-shortest",
        "out.mp4",
    ]
    # Run inside the working folder so that the .ass path needs no escaping.
    result = run_cmd(cmd, cwd=work)
    out = work / "out.mp4"
    if result.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise ExportError(f"ffmpeg failed on {job.candidate.id}:\n{result.stderr.strip()[-1500:]}")


def move_into_place(source: Path, target: Path, force: bool) -> None:
    if force:
        os.replace(source, target)
        return
    if target.exists():
        raise ExportError(
            f"{display_path(target)} appeared during the run, so it was not replaced.",
            EXIT_CONFLICT,
        )
    os.rename(source, target)


# --- Main -------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render clip candidates as 1080x1920 Shorts with loudness-normalised "
        "audio, word-synced captions and an upload sidecar per clip."
    )
    parser.add_argument("--candidates", required=True,
                        help="outputs/<video_id>_clip_candidates.json")
    parser.add_argument("--clips", help="comma-separated 1-based ranks or ids, e.g. 1,2,3")
    parser.add_argument("--mode", choices=("blur-bg", "center-crop"), default="blur-bg",
                        help="blur-bg keeps the whole 16:9 picture (default); "
                        "center-crop fills the frame and cuts the sides")
    parser.add_argument("--captions", nargs="?", const=True, default=True, type=parse_bool,
                        metavar="true|false", help="burn in word-synced captions (default true)")
    parser.add_argument("--no-captions", dest="captions", action="store_false",
                        help="same as --captions false")
    parser.add_argument("--trim", action="append", default=[], metavar="CLIP=START:END",
                        help="override a clip's bounds in source seconds without editing the "
                        "candidates file; either side may be empty, e.g. 8=1286.9: "
                        "(repeatable)")
    parser.add_argument("--output-dir", help="default outputs/clips/<video_id>/")
    parser.add_argument("--genre",
                        help="file name prefix, e.g. pokemontcg (default: the playbook named "
                        "in the candidates .md, else a playbook hashtag in the title, "
                        f"else {DEFAULT_GENRE})")
    parser.add_argument("--naming", choices=("readable", "rank-id"), default="readable",
                        help="readable: <genre>_clip<NN>_<title-slug>.mp4 (default); "
                        "rank-id: the old <NN>_<id>.mp4")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and write nothing")
    parser.add_argument("--force", action="store_true",
                        help="replace existing files that this run produces")
    args = parser.parse_args(argv)
    if args.genre is not None:
        genre = slugify_genre(args.genre)
        if not genre:
            parser.error(f"--genre {args.genre!r} has no letters or digits")
        args.genre = genre
    return args


def run(args: argparse.Namespace) -> int:
    candidates_path = require_allowed(args.candidates)
    if not candidates_path.is_file():
        raise ExportError(f"{display_path(candidates_path)} does not exist", EXIT_USAGE)
    candidates = load_candidates(candidates_path)
    video_id = video_id_from(candidates_path, candidates)
    chosen = select(candidates, args.clips)
    trims = parse_trims(args.trim, candidates)
    unused = set(trims) - {c.id for _, c in chosen}
    if unused:
        print(f"Note: --trim given for clips that are not selected: {', '.join(sorted(unused))}")

    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise ExportError(FFMPEG_HINT, EXIT_USAGE)
    source = find_source_video(video_id)
    src_w, src_h, src_duration = probe_video(source)
    audio = has_audio(source)
    # Captions need the transcript; without them it only improves the upload text.
    transcript_file = DOWNLOADS_DIR / video_id / "transcript.json"
    words = load_transcript(video_id) if args.captions or transcript_file.is_file() else []

    out_dir = require_allowed(args.output_dir or CLIPS_DIR / video_id)
    if out_dir.exists() and not out_dir.is_dir():
        raise ExportError(f"{display_path(out_dir)} exists and is not a folder", EXIT_USAGE)

    genres = known_genres()
    run_genre, genre_source = args.genre, "--genre"
    if run_genre is None:
        run_genre = playbook_genre(video_id, genres)
        genre_source = f"playbook named in outputs/{video_id}_clip_candidates.md"

    jobs: list[Job] = []
    errors: list[str] = []
    for number, cand in chosen:
        start, end = float(cand.start_sec), float(cand.end_sec)
        trimmed = cand.id in trims
        if trimmed:
            t_start, t_end = trims[cand.id]
            start = t_start if t_start is not None else start
            end = t_end if t_end is not None else end
        if end > src_duration + TOLERANCE_SEC:
            errors.append(f"clip {number} ({cand.id}): ends at {end:g}s, after the video "
                          f"ends at {src_duration:.2f}s")
        end = min(end, src_duration)
        if end - start < MIN_CLIP_SEC:
            errors.append(f"clip {number} ({cand.id}): {start:g}s to {end:g}s is too short")
        genre = run_genre or hashtag_genre(cand.suggested_title, genres) or DEFAULT_GENRE
        legacy_stem = f"{number:02d}_{cand.id}"
        if args.naming == "rank-id":
            stem = legacy_stem
        else:
            slug = slugify_title(cand.suggested_title) or slugify_title(cand.id) or "untitled"
            stem = f"{genre}_clip{number:02d}_{slug}"
        job = Job(number, cand, start, end, trimmed,
                  out_dir / f"{stem}.mp4", out_dir / f"{stem}.upload.txt",
                  out_dir / f"{stem}.upload.json", genre=genre,
                  legacy_video=out_dir / f"{legacy_stem}.mp4")
        job.words = clip_words(words, start, end)
        jobs.append(job)
    if errors:
        raise ExportError("Invalid clips:\n  " + "\n  ".join(errors), EXIT_USAGE)

    print(f"Video {video_id}: {display_path(source)} ({src_w}x{src_h}, "
          f"{'with' if audio else 'NO'} audio)")
    if args.naming == "readable":
        source_note = genre_source if run_genre else (
            "playbook hashtag in each title, else " + DEFAULT_GENRE)
        print(f"Genre: {run_genre or ', '.join(sorted({j.genre for j in jobs}))} "
              f"(from {source_note})")
    print(f"Mode: {args.mode}; captions: {'on' if args.captions else 'off'}; "
          f"output {OUT_W}x{OUT_H} at {FPS} fps, audio {LOUDNESS_I:g} LUFS / "
          f"{LOUDNESS_TP:g} dBTP")
    for job in jobs:
        trim_note = (f"  [trimmed from {float(job.candidate.start_sec):g}-"
                     f"{float(job.candidate.end_sec):g}s]" if job.trimmed else "")
        cap_note = f", {len(job.words)} caption words" if args.captions else ""
        print(f"\n{job.number}. {job.candidate.id}  {fmt_time(job.start)} to {fmt_time(job.end)} "
              f"({job.start:g}s to {job.end:g}s, {job.duration:.2f}s{cap_note}){trim_note}")
        print(f"   {job.candidate.suggested_title}")
        if args.captions and not job.words:
            print("   Note: no transcript words in this window, so it will have no captions.")
        for target in job.targets:
            mark = "  [EXISTS]" if target.exists() else ""
            print(f"   {display_path(target)}{mark}")
        if (job.legacy_video and job.legacy_video != job.video
                and job.legacy_video.exists()):
            print(f"   Note: already exported under the old name "
                  f"{display_path(job.legacy_video)} (left as it is)")

    conflicts = [t for job in jobs for t in job.targets if t.exists()]
    work_root = out_dir / ".partial"
    print(f"\nWorking folder: {display_path(work_root)}/ (removed afterwards)")

    if conflicts and not args.force:
        print("\nThese files already exist, so nothing can be written:", file=sys.stderr)
        for path in conflicts:
            print(f"  {display_path(path)}", file=sys.stderr)
        print("Pass --force to replace them.", file=sys.stderr)
        if args.dry_run:
            print("\nDry run: nothing was written.")
        return EXIT_CONFLICT
    if args.dry_run:
        print("\nDry run: nothing was written.")
        if conflicts:
            print(f"--force would overwrite {len(conflicts)} existing file(s).")
        return EXIT_OK

    work_root.mkdir(parents=True, exist_ok=True)
    try:
        # Render everything first, so that a failure saves nothing.
        staged: list[tuple[Path, Path]] = []
        for i, job in enumerate(jobs, 1):
            print(f"\nRendering {i}/{len(jobs)}: {job.candidate.id} ...", flush=True)
            work = work_root / job.candidate.id
            work.mkdir(parents=True, exist_ok=True)
            render(job, source, args.mode, src_w, src_h, args.captions, audio, work)
            info = upload_info(job, video_id)
            (work / "upload.json").write_text(
                json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (work / "upload.txt").write_text(upload_text(info), encoding="utf-8")
            staged += [(work / "out.mp4", job.video), (work / "upload.txt", job.sidecar_txt),
                       (work / "upload.json", job.sidecar_json)]
        for src, target in staged:
            move_into_place(src, target, args.force)
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    print(f"\nSaved {len(jobs)} clip(s) with upload text in {display_path(out_dir)}/")
    for job in jobs:
        print(f"  {display_path(job.video)}")
    return EXIT_OK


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
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("\nInterrupted. Run the same command again.", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
