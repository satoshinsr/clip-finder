"""Local web dashboard for the clip-finder pipeline.

Run from the project root:

    uvicorn dashboard.app:app --reload

It binds to 127.0.0.1 only and runs the existing skill scripts with subprocess
(argument lists, never a shell). It never calls the Anthropic API.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

# --- Paths -----------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = ROOT / "dashboard"
DATA_DIR = ROOT / "data"
OUTPUTS_DIR = ROOT / "outputs"
DOWNLOADS_DIR = DATA_DIR / "downloads"
PLAYBOOKS_DIR = DATA_DIR / "playbooks"
CLIPS_DIR = OUTPUTS_DIR / "clips"
STATE_DIR = OUTPUTS_DIR / ".dashboard"
STATE_FILE = STATE_DIR / "projects.json"
SKILLS = ROOT / ".claude" / "skills"
SCAN_SCRIPT = SKILLS / "stream-signal-scanner" / "scripts" / "scan_stream.py"
EXPORT_SCRIPT = SKILLS / "auto-clip-exporter" / "scripts" / "export_clips.py"
REMOTION_SCRIPT = SKILLS / "remotion-clip-renderer" / "scripts" / "render_clips.py"

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
GENRE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PREVIEW_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".mp4"}
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]"}

# Dashboard layout name -> script argument.
FFMPEG_LAYOUTS = {"auto": "blur-bg", "blur-bg": "blur-bg", "crop": "center-crop"}
REMOTION_LAYOUTS = {"auto": "auto", "split": "split", "crop": "crop", "blur-bg": "blur"}

EXIT_MEANINGS = {
    0: "success",
    1: "the script failed; nothing was saved",
    2: "invalid arguments or missing input/dependency",
    3: "target files already exist; nothing was written (tick Overwrite to replace them)",
    130: "interrupted",
}


def inside(path: Path, *roots: Path) -> bool:
    """True if path resolves inside one of roots (guards against ../ and symlinks)."""
    resolved = path.resolve()
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


def rel(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def file_url(path: Path) -> str:
    return "/files/" + rel(path)


def check_video_id(video_id: str) -> str:
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(400, "Invalid video id")
    return video_id


def read_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def load_state() -> dict[str, Any]:
    try:
        data = read_json(STATE_FILE)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    if not inside(STATE_FILE, OUTPUTS_DIR):
        raise RuntimeError("state file escapes outputs/")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def parse_youtube_id(url: str) -> str | None:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    path = [p for p in parts.path.split("/") if p]
    candidate = None
    if host in ("youtu.be", "www.youtu.be"):
        candidate = path[0] if path else None
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        if path[:1] == ["watch"]:
            candidate = (parse_qs(parts.query).get("v") or [None])[0]
        elif len(path) >= 2 and path[0] in ("shorts", "live", "embed", "v"):
            candidate = path[1]
    return candidate if candidate and YT_ID_RE.fullmatch(candidate) else None


# --- Jobs ------------------------------------------------------------------


@dataclass
class Job:
    id: str
    kind: str
    title: str
    commands: list[list[str]]
    dry_run: bool
    fingerprint: str
    cleanup: list[Path] = field(default_factory=list)
    # Work folders the scripts remove themselves, unless they are killed by Cancel.
    cancel_cleanup: list[Path] = field(default_factory=list)
    on_success: Any = None
    lines: list[str] = field(default_factory=list)
    status: str = "queued"  # queued, running, done, failed, cancelled
    exit_code: int | None = None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    proc: subprocess.Popen | None = None
    cancel_requested: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def log(self, text: str) -> None:
        with self.lock:
            self.lines.append(text.rstrip("\r\n"))

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "title": self.title, "status": self.status,
            "dry_run": self.dry_run, "exit_code": self.exit_code,
            "exit_meaning": EXIT_MEANINGS.get(self.exit_code) if self.exit_code is not None else None,
            "started": self.started, "finished": self.finished, "line_count": len(self.lines),
        }


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
# Fingerprints of dry runs that finished cleanly (exit 0) or found conflicts (exit 3).
DRY_RUNS_SEEN: set[str] = set()


def display_command(cmd: list[str]) -> str:
    shown = []
    for part in cmd:
        if part == sys.executable:
            part = "python"
        else:
            try:
                part = Path(part).resolve().relative_to(ROOT).as_posix() if os.path.isabs(part) else part
            except ValueError:
                pass
        shown.append(f'"{part}"' if " " in part else part)
    return " ".join(shown)


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        proc.terminate()


def run_job(job: Job) -> None:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    job.status = "running"
    code = 0
    worst = 0
    try:
        for index, cmd in enumerate(job.commands, 1):
            if job.cancel_requested:
                code = 130
                break
            prefix = f"[{index}/{len(job.commands)}] " if len(job.commands) > 1 else ""
            job.log(f"$ {prefix}{display_command(cmd)}")
            try:
                proc = subprocess.Popen(
                    cmd, cwd=ROOT, env=env, shell=False,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as exc:
                job.log(f"Could not start the script: {exc}")
                code = 2
                break
            job.proc = proc
            assert proc.stdout is not None
            for line in proc.stdout:
                job.log(line)
            code = proc.wait()
            job.proc = None
            if job.cancel_requested:
                code = 130
            job.log(f"Exit code {code}: {EXIT_MEANINGS.get(code, 'unknown')}")
            if job.dry_run and code == 3 and not job.cancel_requested:
                # Keep planning the other groups so every conflict is listed at once.
                worst = 3
                code = 0
                continue
            if code != 0:
                break
        if code == 0 and worst:
            code = worst
        if code == 0 and not job.dry_run and job.on_success:
            try:
                job.on_success()
            except Exception as exc:  # noqa: BLE001 - reported to the user, not fatal
                job.log(f"Warning: post-run step failed: {exc}")
    except Exception as exc:  # noqa: BLE001
        job.log(f"Dashboard error: {exc}")
        code = 1
    finally:
        for path in job.cleanup:
            if inside(path, STATE_DIR) and path.exists():
                shutil.rmtree(path, ignore_errors=True)
        if job.cancel_requested:
            for path in job.cancel_cleanup:
                if inside(path, OUTPUTS_DIR, DATA_DIR) and path.is_dir():
                    # Killed processes can hold their files for a moment on Windows.
                    for _ in range(20):
                        shutil.rmtree(path, ignore_errors=True)
                        if not path.exists():
                            break
                        time.sleep(0.5)
                    if path.exists():
                        job.log(f"Could not remove the unfinished work folder {rel(path)}/")
                    else:
                        job.log(f"Removed the unfinished work folder {rel(path)}/")
        job.exit_code = code
        if job.cancel_requested:
            job.status = "cancelled"
        else:
            job.status = "done" if code == 0 else "failed"
        if job.dry_run and code in (0, 3):
            DRY_RUNS_SEEN.add(job.fingerprint)
        job.finished = time.time()


def fingerprint(commands: list[list[str]], extra: str = "") -> str:
    """Identity of a run, ignoring --dry-run/--force and per-job staging paths."""
    cleaned = []
    for cmd in commands:
        cleaned.append([re.sub(r"job-[0-9a-f]+", "job", p) for p in cmd
                        if p not in ("--dry-run", "--force")])
    return hashlib.sha256(json.dumps([cleaned, extra]).encode()).hexdigest()


def start_job(kind: str, title: str, commands: list[list[str]], dry_run: bool,
              print_fp: str, cleanup: list[Path] | None = None, on_success: Any = None,
              job_id: str | None = None, preface: list[str] | None = None,
              cancel_cleanup: list[Path] | None = None) -> Job:
    with JOBS_LOCK:
        busy = [j for j in JOBS.values() if j.status in ("queued", "running")]
        if busy:
            for path in cleanup or []:
                shutil.rmtree(path, ignore_errors=True)
            raise HTTPException(409, f"Another job is running: {busy[0].title}. Wait or cancel it.")
        if not dry_run and print_fp not in DRY_RUNS_SEEN:
            for path in cleanup or []:
                shutil.rmtree(path, ignore_errors=True)
            raise HTTPException(409, "Run a dry run with these exact settings first.")
        job = Job(id=job_id or uuid.uuid4().hex[:12], kind=kind, title=title, commands=commands,
                  dry_run=dry_run, fingerprint=print_fp, cleanup=cleanup or [],
                  on_success=on_success, lines=list(preface or []),
                  cancel_cleanup=cancel_cleanup or [])
        JOBS[job.id] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return job


# --- App -------------------------------------------------------------------

app = FastAPI(title="clip-finder dashboard", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def local_only(request: Request, call_next):
    """Refuse anything that is not a same-machine request (DNS rebinding, CSRF)."""
    client = request.client.host if request.client else ""
    if client not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return JSONResponse({"detail": "Local requests only"}, status_code=403)
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
    if host not in ALLOWED_HOSTS and host != "testserver":
        return JSONResponse({"detail": "Unexpected Host header"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin:
            o_host = (urlsplit(origin).hostname or "").lower()
            if o_host not in {"127.0.0.1", "localhost", "::1"}:
                return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
    return await call_next(request)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(DASHBOARD_DIR / "index.html", media_type="text/html",
                        headers={"Cache-Control": "no-store"})


@app.get("/files/{file_path:path}", include_in_schema=False)
def serve_file(file_path: str) -> FileResponse:
    """Previews: keyframes and rendered clips under outputs/ only."""
    if "\x00" in file_path or "\\" in file_path:
        raise HTTPException(400, "Bad path")
    target = (ROOT / file_path)
    if not inside(target, OUTPUTS_DIR) or inside(target, STATE_DIR):
        raise HTTPException(404, "Not found")
    if target.suffix.lower() not in PREVIEW_SUFFIXES or not target.is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(target.resolve())


@app.get("/media/source/{video_id}", include_in_schema=False)
def serve_source(video_id: str) -> FileResponse:
    """The downloaded source video, so trims can be previewed before rendering."""
    video = source_video(check_video_id(video_id))
    if not video:
        raise HTTPException(404, "No source video")
    return FileResponse(video, media_type="video/mp4")


def source_video(video_id: str) -> Path | None:
    folder = DOWNLOADS_DIR / video_id
    if not inside(folder, DOWNLOADS_DIR) or not folder.is_dir():
        return None
    videos = [v for v in folder.glob("*.mp4") if v.is_file() and v.stat().st_size and inside(v, folder)]
    return max(videos, key=lambda v: v.stat().st_size) if videos else None


# --- Playbooks and projects --------------------------------------------------


def list_playbooks() -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    if PLAYBOOKS_DIR.is_dir():
        for path in sorted(PLAYBOOKS_DIR.glob("*_playbook.*")):
            if path.suffix not in (".md", ".json"):
                continue
            genre = path.name.rsplit("_playbook", 1)[0]
            item = items.setdefault(genre, {"genre": genre, "files": []})
            item["files"].append(rel(path))
            if path.suffix == ".md":
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                    item["summary"] = next((ln for ln in lines[1:] if ln.strip()), "")[:300]
                except OSError:
                    pass
    return list(items.values())


@app.get("/api/playbooks")
def api_playbooks() -> dict[str, Any]:
    return {"playbooks": list_playbooks()}


def video_title(video_id: str) -> tuple[str | None, float | None]:
    folder = DOWNLOADS_DIR / video_id
    for meta in sorted(folder.glob("*.meta.json")):
        try:
            data = read_json(meta)
            if data.get("title"):
                return data["title"], data.get("duration")
        except (OSError, ValueError, AttributeError):
            continue
    return None, None


@app.get("/api/projects")
def api_projects() -> dict[str, Any]:
    state = load_state()
    ids: set[str] = set()
    if DOWNLOADS_DIR.is_dir():
        ids |= {p.name for p in DOWNLOADS_DIR.iterdir() if p.is_dir() and VIDEO_ID_RE.fullmatch(p.name)}
    ids |= {p.name[: -len("_clip_candidates.json")] for p in OUTPUTS_DIR.glob("*_clip_candidates.json")
            if VIDEO_ID_RE.fullmatch(p.name[: -len("_clip_candidates.json")])}
    projects = []
    for vid in sorted(ids):
        folder = DOWNLOADS_DIR / vid
        cand = OUTPUTS_DIR / f"{vid}_clip_candidates.json"
        count = None
        if cand.is_file():
            try:
                count = len(read_json(cand))
            except (OSError, ValueError):
                count = None
        title, duration = video_title(vid) if folder.is_dir() else (None, None)
        renders = list((CLIPS_DIR / vid).rglob("*.mp4")) if (CLIPS_DIR / vid).is_dir() else []
        projects.append({
            "video_id": vid,
            "title": title,
            "duration_sec": duration,
            "has_video": source_video(vid) is not None,
            "has_transcript": (folder / "transcript.json").is_file(),
            "has_signals": (folder / "signals.json").is_file(),
            "candidates_path": rel(cand) if cand.is_file() else None,
            "candidate_count": count,
            "rendered_count": len([r for r in renders if ".partial" not in r.as_posix()]),
            "playbook": (state.get(vid) or {}).get("playbook"),
            "modified": max((p.stat().st_mtime for p in [folder, cand] if p.exists()), default=0),
        })
    projects.sort(key=lambda p: p["modified"], reverse=True)
    return {"projects": projects}


def collect_renders(video_id: str) -> dict[str, list[dict[str, Any]]]:
    """Map candidate id -> rendered clips, newest first, from the .upload.json sidecars."""
    out: dict[str, list[dict[str, Any]]] = {}
    base = CLIPS_DIR / video_id
    if not base.is_dir():
        return out
    for sidecar in base.rglob("*.upload.json"):
        if ".partial" in sidecar.as_posix() or not inside(sidecar, base):
            continue
        try:
            info = read_json(sidecar)
        except (OSError, ValueError):
            continue
        video = sidecar.with_name(info.get("file") or sidecar.name.replace(".upload.json", ".mp4"))
        if not video.is_file() or not inside(video, base):
            continue
        folder = video.parent.relative_to(base).as_posix()
        out.setdefault(str(info.get("id")), []).append({
            "url": file_url(video),
            "path": rel(video),
            "file": video.name,
            "folder": "" if folder == "." else folder,
            "renderer": "remotion" if "remotion" in folder else "ffmpeg",
            "title": info.get("title"),
            "start_sec": info.get("start_sec"),
            "end_sec": info.get("end_sec"),
            "trimmed": info.get("trimmed_from_candidate"),
            "modified": video.stat().st_mtime,
            "size_mb": round(video.stat().st_size / 1e6, 1),
        })
    for items in out.values():
        items.sort(key=lambda r: r["modified"], reverse=True)
    return out


@app.get("/api/candidates/{video_id}")
def api_candidates(video_id: str) -> dict[str, Any]:
    check_video_id(video_id)
    path = OUTPUTS_DIR / f"{video_id}_clip_candidates.json"
    if not path.is_file():
        raise HTTPException(404, f"No outputs/{video_id}_clip_candidates.json yet. "
                                 "Run visual-clip-picker on this scan first.")
    try:
        data = read_json(path)
    except (OSError, ValueError) as exc:
        raise HTTPException(500, f"Could not read candidates: {exc}") from exc
    if not isinstance(data, list):
        raise HTTPException(500, "Candidates file is not a JSON array")
    renders = collect_renders(video_id)
    title, duration = video_title(video_id)
    if duration is None:
        signals = DOWNLOADS_DIR / video_id / "signals.json"
        try:
            duration = read_json(signals).get("duration_sec") if signals.is_file() else None
        except (OSError, ValueError):
            duration = None
    clips = []
    for rank, cand in enumerate(data, 1):
        if not isinstance(cand, dict):
            continue
        keyframes = []
        for kp in cand.get("keyframe_paths") or []:
            kpath = ROOT / str(kp)
            if inside(kpath, OUTPUTS_DIR) and kpath.is_file():
                keyframes.append(file_url(kpath))
        clips.append({
            "rank": rank,
            "id": cand.get("id"),
            "start_sec": cand.get("start_sec"),
            "end_sec": cand.get("end_sec"),
            "duration_sec": cand.get("duration_sec"),
            "hook_text": cand.get("hook_text"),
            "suggested_title": cand.get("suggested_title"),
            "viral_score": cand.get("viral_score"),
            "visual_score": cand.get("visual_score"),
            "audio_spike_score": cand.get("audio_spike_score"),
            "reasoning": cand.get("reasoning"),
            "source_url": cand.get("source_url"),
            "keyframe_urls": keyframes,
            "renders": renders.get(str(cand.get("id")), []),
        })
    notes = OUTPUTS_DIR / f"{video_id}_clip_candidates.md"
    return {
        "video_id": video_id,
        "title": title,
        "source_duration_sec": duration,
        "source_video_url": f"/media/source/{video_id}" if source_video(video_id) else None,
        "candidates_path": rel(path),
        "notes_path": rel(notes) if notes.is_file() else None,
        "playbook": (load_state().get(video_id) or {}).get("playbook"),
        "clips": clips,
    }


# --- Scan ------------------------------------------------------------------


class ScanRequest(BaseModel):
    url: str = Field(min_length=10, max_length=300)
    playbook: str | None = None
    model: Literal["tiny", "base", "small", "medium", "large-v3", "turbo"] = "base"
    language: str | None = Field(default=None, max_length=8)
    reuse_transcript: bool = False
    dry_run: bool = True
    force: bool = False

    @field_validator("language")
    @classmethod
    def _lang(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if not re.fullmatch(r"[a-z]{2,3}(-[A-Za-z]{2,4})?", v):
            raise ValueError("language must be a code such as en")
        return v


@app.post("/api/scan")
def api_scan(req: ScanRequest) -> dict[str, Any]:
    video_id = parse_youtube_id(req.url)
    if not video_id:
        raise HTTPException(400, "Paste a single YouTube video, Short or stream URL")
    genres = {p["genre"] for p in list_playbooks()}
    if req.playbook and req.playbook not in genres:
        raise HTTPException(400, f"Unknown playbook: {req.playbook}")
    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [sys.executable, str(SCAN_SCRIPT), f"--url={url}", "--model", req.model]
    if req.language:
        cmd += ["--language", req.language]
    if req.reuse_transcript:
        cmd.append("--reuse-transcript")
    if req.dry_run:
        cmd.append("--dry-run")
    if req.force:
        cmd.append("--force")

    def remember_playbook() -> None:
        if req.playbook:
            state = load_state()
            state.setdefault(video_id, {})["playbook"] = req.playbook
            save_state(state)

    fp = fingerprint([cmd], "scan")
    job = start_job("scan", f"{'Dry run: ' if req.dry_run else ''}scan {video_id}", [cmd],
                    req.dry_run, fp, on_success=remember_playbook,
                    cancel_cleanup=[DOWNLOADS_DIR / video_id / ".partial" / "scan"])
    return {"job": job.summary(), "video_id": video_id}


# --- Export ----------------------------------------------------------------


class ClipSpec(BaseModel):
    id: str
    title: str | None = Field(default=None, max_length=200)
    start_sec: float | None = Field(default=None, ge=0)
    end_sec: float | None = Field(default=None, gt=0)
    layout: Literal["auto", "split", "crop", "blur-bg"] = "auto"
    caption_style: Literal["active-pop", "highlight-box", "word-pop"] = "active-pop"

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not CLIP_ID_RE.fullmatch(v):
            raise ValueError("invalid clip id")
        return v


class ExportRequest(BaseModel):
    video_id: str
    clips: list[ClipSpec] = Field(min_length=1, max_length=50)
    renderer: Literal["ffmpeg", "remotion"] = "ffmpeg"
    captions: bool = True
    genre: str | None = None
    output_folder: Literal["main", "renderer"] = "main"
    dry_run: bool = True
    force: bool = False


def format_sec(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


@app.post("/api/export")
def api_export(req: ExportRequest) -> dict[str, Any]:
    video_id = check_video_id(req.video_id)
    cand_path = OUTPUTS_DIR / f"{video_id}_clip_candidates.json"
    if not cand_path.is_file():
        raise HTTPException(404, "No candidates file for this video")
    try:
        candidates = read_json(cand_path)
    except (OSError, ValueError) as exc:
        raise HTTPException(500, f"Could not read candidates: {exc}") from exc
    by_id = {c.get("id"): c for c in candidates if isinstance(c, dict)}
    if req.genre and not GENRE_RE.fullmatch(req.genre):
        raise HTTPException(400, "Invalid genre")
    if req.renderer == "ffmpeg":
        bad = [c.id for c in req.clips if c.layout not in FFMPEG_LAYOUTS]
        if bad:
            raise HTTPException(400, "The FFmpeg renderer has no split-screen layout. "
                                     "Choose Remotion or another layout for: " + ", ".join(bad))
    seen: set[str] = set()
    for spec in req.clips:
        if spec.id not in by_id:
            raise HTTPException(400, f"No clip with id {spec.id}")
        if spec.id in seen:
            raise HTTPException(400, f"Clip {spec.id} listed twice")
        seen.add(spec.id)
        cand = by_id[spec.id]
        start = spec.start_sec if spec.start_sec is not None else cand["start_sec"]
        end = spec.end_sec if spec.end_sec is not None else cand["end_sec"]
        if end - start < 1:
            raise HTTPException(400, f"Clip {spec.id}: end must be at least 1 s after start")
        if spec.title is not None and not spec.title.strip():
            raise HTTPException(400, f"Clip {spec.id}: title cannot be empty")

    job_id = uuid.uuid4().hex[:12]
    cleanup: list[Path] = []
    candidates_arg = cand_path
    edited = {s.id: s.title.strip() for s in req.clips
              if s.title is not None and s.title.strip() != by_id[s.id].get("suggested_title")}
    if edited:
        # The scripts take titles from the candidates file, which must never be edited.
        # Give them a temporary copy with the new titles; it is removed when the job ends.
        stage = STATE_DIR / f"job-{job_id}"
        if not inside(stage, OUTPUTS_DIR):
            raise HTTPException(500, "Staging path escapes outputs/")
        stage.mkdir(parents=True, exist_ok=True)
        copy = [dict(c, suggested_title=edited.get(c.get("id"), c.get("suggested_title")))
                if isinstance(c, dict) else c for c in candidates]
        candidates_arg = stage / cand_path.name
        candidates_arg.write_text(json.dumps(copy, indent=2, ensure_ascii=False), encoding="utf-8")
        cleanup.append(stage)

    out_dir = None
    if req.output_folder == "renderer":
        out_dir = CLIPS_DIR / video_id / req.renderer
        if not inside(out_dir, OUTPUTS_DIR):
            raise HTTPException(400, "Output folder escapes outputs/")

    # Group clips that share settings: each script takes one layout/caption style per run.
    groups: dict[tuple[str, str], list[ClipSpec]] = {}
    for spec in req.clips:
        key = (spec.layout, spec.caption_style if req.renderer == "remotion" else "-")
        groups.setdefault(key, []).append(spec)

    commands: list[list[str]] = []
    for (layout, style), specs in groups.items():
        if req.renderer == "ffmpeg":
            cmd = [sys.executable, str(EXPORT_SCRIPT), "--candidates", str(candidates_arg),
                   "--mode", FFMPEG_LAYOUTS[layout]]
            if not req.captions:
                cmd.append("--no-captions")
        else:
            cmd = [sys.executable, str(REMOTION_SCRIPT), "--candidates", str(candidates_arg),
                   "--layout", REMOTION_LAYOUTS[layout]]
            if req.captions:
                cmd += ["--caption-style", style]
            else:
                cmd.append("--no-captions")
        cmd += ["--clips", ",".join(s.id for s in specs)]
        for spec in specs:
            cand = by_id[spec.id]
            new_start = spec.start_sec if spec.start_sec is not None and \
                abs(spec.start_sec - cand["start_sec"]) > 0.005 else None
            new_end = spec.end_sec if spec.end_sec is not None and \
                abs(spec.end_sec - cand["end_sec"]) > 0.005 else None
            if new_start is not None or new_end is not None:
                cmd += ["--trim", f"{spec.id}="
                        f"{format_sec(new_start) if new_start is not None else ''}:"
                        f"{format_sec(new_end) if new_end is not None else ''}"]
        if req.genre:
            cmd += ["--genre", req.genre]
        if out_dir is not None:
            cmd += ["--output-dir", str(out_dir)]
        if req.dry_run:
            cmd.append("--dry-run")
        if req.force:
            cmd.append("--force")
        commands.append(cmd)

    notes = []
    if req.renderer == "ffmpeg":
        if any(s.layout == "auto" for s in req.clips):
            notes.append("FFmpeg has no face tracking: 'auto' renders as blur-bg.")
        if req.captions:
            notes.append("FFmpeg uses its own caption style; the caption style setting is Remotion only.")
    fp = fingerprint(commands, json.dumps(edited, sort_keys=True))
    label = f"{'Dry run: ' if req.dry_run else ''}{req.renderer} export of " \
            f"{len(req.clips)} clip{'s' if len(req.clips) != 1 else ''} ({video_id})"
    work_base = out_dir or CLIPS_DIR / video_id
    job = start_job("export", label, commands, req.dry_run, fp, cleanup=cleanup, job_id=job_id,
                    preface=[f"Note: {n}" for n in notes],
                    cancel_cleanup=[work_base / ".partial", work_base / ".partial-remotion"])
    return {"job": job.summary()}


# --- Job endpoints ----------------------------------------------------------


def get_job(job_id: str) -> Job:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "No such job")
    return job


@app.get("/api/jobs")
def api_jobs() -> dict[str, Any]:
    jobs = sorted(JOBS.values(), key=lambda j: j.started, reverse=True)[:20]
    return {"jobs": [j.summary() for j in jobs]}


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str, since: int = 0) -> dict[str, Any]:
    job = get_job(job_id)
    with job.lock:
        lines = job.lines[max(since, 0):]
    return {"job": job.summary(), "lines": lines, "next": max(since, 0) + len(lines)}


@app.get("/api/jobs/{job_id}/stream")
def api_job_stream(job_id: str) -> StreamingResponse:
    """Server-sent events: one 'log' event per output line, then a 'done' event."""
    job = get_job(job_id)

    def events() -> Iterator[str]:
        sent = 0
        idle = 0.0
        while True:
            with job.lock:
                new = job.lines[sent:]
            for line in new:
                yield f"event: log\ndata: {json.dumps(line)}\n\n"
            sent += len(new)
            if job.status not in ("queued", "running") and sent >= len(job.lines):
                yield f"event: done\ndata: {json.dumps(job.summary())}\n\n"
                return
            time.sleep(0.25)
            idle = 0.0 if new else idle + 0.25
            if idle >= 15:
                idle = 0.0
                yield ": keep-alive\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if job.status not in ("queued", "running"):
        return {"job": job.summary()}
    job.cancel_requested = True
    if job.proc:
        kill_tree(job.proc)
    job.log("Cancel requested.")
    return {"job": job.summary()}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("dashboard.app:app", host="127.0.0.1", port=8000)
