#!/usr/bin/env python3
"""Track faces in clip windows and choose a vertical layout for each segment.

Writes outputs/clips/<video_id>/.tracking/<clip_id>.json with smoothed crop
boxes (source pixels, clip-relative times) for the Remotion ShortClip
composition. Layout modes:

  talking-head  one dominant face: a 9:16 crop that follows the face
  split-screen  a corner facecam: top 35% zoomed on the cam, bottom 65% on the action
  blur-bg       no reliable face: the whole picture over a blurred copy
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[4]
EXPORTER_PATH = (PROJECT_ROOT / ".claude" / "skills" / "auto-clip-exporter" / "scripts"
                 / "export_clips.py")


def load_exporter() -> Any:
    """Import auto-clip-exporter so that both skills share validation, naming and loudnorm."""
    if "export_clips" in sys.modules:
        return sys.modules["export_clips"]
    if not EXPORTER_PATH.is_file():
        print(f"Error: {EXPORTER_PATH} is missing; this skill reuses auto-clip-exporter.",
              file=sys.stderr)
        sys.exit(2)
    spec = importlib.util.spec_from_file_location("export_clips", EXPORTER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["export_clips"] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


ex = load_exporter()
ExportError = ex.ExportError

try:
    import cv2
    import numpy as np
except ModuleNotFoundError:
    print("Error: opencv-python and numpy are needed. Run:\n"
          "    python -m pip install -r requirements.txt", file=sys.stderr)
    sys.exit(2)

# --- Settings ---------------------------------------------------------------

MODEL_NAME = "face_detection_yunet_2023mar.onnx"
MODEL_URL = ("https://github.com/opencv/opencv_zoo/raw/main/models/"
             "face_detection_yunet/" + MODEL_NAME)
MODEL_PATH = PROJECT_ROOT / "data" / "models" / MODEL_NAME
MODEL_MIN_BYTES = 100_000

LAYOUTS = {"auto": None, "split": "split-screen", "crop": "talking-head", "blur": "blur-bg"}
MODES = ("talking-head", "split-screen", "blur-bg")

DETECT_WIDTH = 640        # Faces are found on a copy this wide.
SCORE_MIN = 0.7           # YuNet confidence needed to count a face.
DEFAULT_SAMPLE_EVERY = 4  # Run the detector on every Nth frame.

FACECAM_OFFSET = 0.20     # Face centre this far (fraction of width) from the middle = facecam.
FACECAM_MAX_H = 0.40      # A face taller than this fraction of the frame is never a facecam.
MIN_FACE_H = 0.06         # Smaller central faces are too small to crop on.
FACECAM_DRIFT = 0.05      # A facecam overlay stays put: faces further than this (fraction of
                          # width/height) from the median facecam position are not the cam.
FACECAM_STABLE = 0.6      # Below this share of steady facecam hits there is no overlay at all
                          # (IRL footage with off-centre passers-by), so they are people.
WINDOW_SEC = 2.0          # Layout is voted in windows this long.
MIN_DETECT_RATE = 0.4     # A window with fewer face hits than this is blur-bg.
MIN_SEGMENT_SEC = 3.0     # Shorter layout segments are merged into a neighbour.

SMOOTH_WINDOW = 5         # Centred moving average, in samples, before the EMA.
FACE_ALPHA = 0.15         # Forward-backward EMA for the talking-head crop.
CONTENT_ALPHA = 0.08      # Slower for the action crop: hands move a lot.

OUT_W, OUT_H = 1080, 1920
TOP_H = round(OUT_H * 0.35)   # 672: facecam panel
BOTTOM_H = OUT_H - TOP_H      # 1248: action panel
GRAD_W = 320                  # Width of the map used to find the facecam frame.
MOTION_W = 160                # Width of the map used to find the action.


# --- Model ------------------------------------------------------------------


def model_status() -> str:
    return "present" if MODEL_PATH.is_file() and MODEL_PATH.stat().st_size > MODEL_MIN_BYTES \
        else "missing"


def ensure_model() -> Path:
    """Download the YuNet face model into data/models/ on first use."""
    if model_status() == "present":
        return MODEL_PATH
    target = ex.require_allowed(MODEL_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading the face model (about 230 KB) to {ex.display_path(target)}\n"
          f"  from {MODEL_URL}", flush=True)
    # OpenCV picks the model format from the extension, so the partial file keeps .onnx.
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".part.onnx")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with urllib.request.urlopen(MODEL_URL, timeout=60) as response, tmp.open("wb") as out:
            out.write(response.read())
        if tmp.stat().st_size < MODEL_MIN_BYTES:
            raise ExportError(f"The face model download is too small ({tmp.stat().st_size} "
                              f"bytes); check the network and try again.")
        cv2.FaceDetectorYN.create(str(tmp), "", (320, 320))  # fails on a bad file
        os.replace(tmp, target)
    except OSError as exc:
        raise ExportError(f"Cannot download the face model: {exc}\n  Download {MODEL_URL}\n"
                          f"  and save it as {ex.display_path(target)}") from exc
    except cv2.error as exc:
        raise ExportError(f"The downloaded face model does not load: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return target


# --- Smoothing --------------------------------------------------------------


def fill_gaps(values: list[float | None], default: float) -> list[float]:
    """Linear interpolation over missing samples; hold the first and last known values."""
    known = [i for i, v in enumerate(values) if v is not None]
    if not known:
        return [default] * len(values)
    out: list[float] = []
    for i, v in enumerate(values):
        if v is not None:
            out.append(float(v))
            continue
        before = max((k for k in known if k < i), default=None)
        after = min((k for k in known if k > i), default=None)
        if before is None:
            out.append(float(values[after]))
        elif after is None:
            out.append(float(values[before]))
        else:
            f = (i - before) / (after - before)
            out.append(float(values[before]) * (1 - f) + float(values[after]) * f)
    return out


def smooth(values: list[float], alpha: float) -> list[float]:
    """Centred moving average, then a forward and a backward EMA, so there is no lag or jitter."""
    if len(values) < 2:
        return list(values)
    half = SMOOTH_WINDOW // 2
    avg = [statistics.fmean(values[max(0, i - half):i + half + 1]) for i in range(len(values))]
    fwd = avg[:]
    for i in range(1, len(fwd)):
        fwd[i] = fwd[i - 1] + alpha * (fwd[i] - fwd[i - 1])
    back = fwd[:]
    for i in range(len(back) - 2, -1, -1):
        back[i] = back[i + 1] + alpha * (back[i] - back[i + 1])
    return back


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high)) if high >= low else (low + high) / 2


def fit_box(cx: float, cy: float, w: float, h: float, bounds: tuple[float, float, float, float]
            ) -> list[float]:
    """A w x h box centred as near to (cx, cy) as the bounds allow."""
    bx, by, bw, bh = bounds
    x = clamp(cx - w / 2, bx, bx + bw - w)
    y = clamp(cy - h / 2, by, by + bh - h)
    return [round(x, 1), round(y, 1), round(w, 1), round(h, 1)]


# --- Detection --------------------------------------------------------------


class FaceDetector:
    def __init__(self, model: Path, width: int, height: int) -> None:
        self.scale = min(1.0, DETECT_WIDTH / width)
        self.size = (max(1, round(width * self.scale)), max(1, round(height * self.scale)))
        self.detector = cv2.FaceDetectorYN.create(str(model), "", self.size, SCORE_MIN, 0.3, 50)

    def largest(self, frame: np.ndarray) -> list[float] | None:
        """The biggest confident face as [x, y, w, h, score] in source pixels."""
        small = frame if self.scale == 1.0 else cv2.resize(frame, self.size,
                                                           interpolation=cv2.INTER_AREA)
        _, faces = self.detector.detect(small)
        if faces is None or len(faces) == 0:
            return None
        best = max(faces, key=lambda f: f[2] * f[3] * f[14])
        s = self.scale
        return [float(best[0] / s), float(best[1] / s), float(best[2] / s),
                float(best[3] / s), float(best[14])]


def classify(face: list[float] | None, width: int, height: int) -> str:
    if face is None:
        return "none"
    x, _, w, h, _ = face
    if abs(x + w / 2 - width / 2) > FACECAM_OFFSET * width and h < FACECAM_MAX_H * height:
        return "facecam"
    if h < MIN_FACE_H * height:
        return "none"
    return "talking-head"


def steady_facecam(faces: list[list[float] | None], classes: list[str], width: int,
                   height: int) -> list[str]:
    """Keep "facecam" only for faces that sit where a fixed overlay would be.

    A streamer's facecam is a static overlay, so its face barely moves in the frame.
    Off-centre faces in handheld IRL footage wander, and must not trigger split-screen.
    """
    cams = [(f[0] + f[2] / 2, f[1] + f[3] / 2)
            for f, c in zip(faces, classes) if c == "facecam" and f is not None]
    if not cams:
        return classes
    mx = statistics.median(x for x, _ in cams)
    my = statistics.median(y for _, y in cams)

    def steady(f: list[float]) -> bool:
        return (abs(f[0] + f[2] / 2 - mx) <= FACECAM_DRIFT * width
                and abs(f[1] + f[3] / 2 - my) <= FACECAM_DRIFT * height)

    keep = sum(1 for f, c in zip(faces, classes) if c == "facecam" and f is not None and steady(f))
    no_overlay = keep / len(cams) < FACECAM_STABLE
    out = []
    for f, c in zip(faces, classes):
        if c == "facecam" and (no_overlay or not steady(f)):
            c = "talking-head" if f[3] >= MIN_FACE_H * height else "none"
        out.append(c)
    return out


# --- Facecam frame ----------------------------------------------------------


def edge_search(profile: np.ndarray, lo: int, hi: int) -> int | None:
    """Index of a strong, lasting edge in profile[lo:hi], or None."""
    lo, hi = max(lo, 0), min(hi, len(profile))
    if hi - lo < 3:
        return None
    part = profile[lo:hi]
    peak = int(np.argmax(part))
    base = float(np.median(profile)) + 1e-6
    return lo + peak if part[peak] > 2.5 * base else None


def facecam_box(face: list[float], gx: np.ndarray, gy: np.ndarray, width: int, height: int
                ) -> list[float]:
    """Estimate the facecam overlay around a face from edges that stay put across samples."""
    k = gx.shape[1] / width  # source px -> map px
    fx, fy, fw, fh = (v * k for v in face[:4])
    rows = slice(max(int(fy - 0.5 * fh), 0), min(int(fy + 1.5 * fh), gx.shape[0]))
    cols = slice(max(int(fx - 0.5 * fw), 0), min(int(fx + 1.5 * fw), gy.shape[1]))
    col_profile = gx[rows, :].mean(axis=0)
    row_profile = gy[:, cols].mean(axis=1)

    left = edge_search(col_profile, int(fx - 3 * fw), int(fx - 0.3 * fw))
    right = edge_search(col_profile, int(fx + 1.3 * fw), int(fx + 4 * fw))
    top = edge_search(row_profile, int(fy - 2.5 * fh), int(fy - 0.2 * fh))
    bottom = edge_search(row_profile, int(fy + 1.4 * fh), int(fy + 4 * fh))

    map_w, map_h = gx.shape[1], gx.shape[0]
    x0 = left if left is not None else max(fx - 1.2 * fw, 0)
    x1 = right if right is not None else min(fx + 2.2 * fw, map_w)
    y0 = top if top is not None else max(fy - 0.8 * fh, 0)
    y1 = bottom if bottom is not None else min(fy + 2.5 * fh, map_h)
    return [round(v / k, 1) for v in (x0, y0, x1 - x0, y1 - y0)]


def top_crop(face: list[float], cam: list[float], width: int, height: int) -> list[float]:
    """The 1080x672 panel's crop: the facecam, zoomed so the face is the subject."""
    aspect = OUT_W / TOP_H
    fx, fy, fw, fh = face[:4]
    cx, cy, cw, ch = cam
    w = cw
    h = w / aspect
    if h > ch:                 # A tall cam: fit its height instead.
        h = ch
        w = h * aspect
    if h < 1.6 * fh:           # Never crop tighter than a head and shoulders.
        h = 1.6 * fh
        w = h * aspect
    w, h = min(w, width), min(h, height)
    centre_x = cx + cw / 2 if w >= fw * 1.5 else fx + fw / 2
    centre_y = fy + 0.35 * fh  # Above the box centre: hair and hats sit above it.
    return fit_box(centre_x, centre_y, w, h, (0, 0, width, height))


def content_region(cam: list[float] | None, width: int, height: int
                   ) -> tuple[float, float, float, float]:
    """Where the main action can be: the frame minus a side facecam."""
    if cam is None or cam[3] < 0.4 * height:
        return (0, 0, width, height)
    cx, _, cw, _ = cam
    if cx + cw / 2 > width / 2:
        return (0, 0, max(cx, width * 0.4), height)
    left = min(cx + cw, width * 0.6)
    return (left, 0, width - left, height)


# --- Tracking ---------------------------------------------------------------


def vote_segments(classes: list[str], times: list[float], duration: float) -> list[dict]:
    windows: list[dict] = []
    t = 0.0
    while t < duration - 1e-6:
        end = min(t + WINDOW_SEC, duration)
        picks = [c for c, s in zip(classes, times) if t <= s < end]
        hits = [c for c in picks if c != "none"]
        if not picks or len(hits) / len(picks) < MIN_DETECT_RATE:
            mode = "blur-bg"
        elif hits.count("facecam") >= hits.count("talking-head"):
            mode = "split-screen"
        else:
            mode = "talking-head"
        windows.append({"start_sec": t, "end_sec": end, "mode": mode})
        t = end
    return merge_segments(windows)


def merge_segments(segments: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for seg in segments:
        if merged and merged[-1]["mode"] == seg["mode"]:
            merged[-1]["end_sec"] = seg["end_sec"]
        else:
            merged.append(dict(seg))
    # Absorb short segments into the longer neighbour so the layout does not flicker.
    while len(merged) > 1:
        short = [i for i, s in enumerate(merged) if s["end_sec"] - s["start_sec"] < MIN_SEGMENT_SEC]
        if not short:
            break
        i = min(short, key=lambda j: merged[j]["end_sec"] - merged[j]["start_sec"])
        neighbours = [j for j in (i - 1, i + 1) if 0 <= j < len(merged)]
        j = max(neighbours, key=lambda n: merged[n]["end_sec"] - merged[n]["start_sec"])
        merged[i]["mode"] = merged[j]["mode"]
        again: list[dict] = []
        for seg in merged:
            if again and again[-1]["mode"] == seg["mode"]:
                again[-1]["end_sec"] = seg["end_sec"]
            else:
                again.append(seg)
        merged = again
    return merged


def blur_only(source: Path, start: float, end: float, clip_id: str, video_id: str
              ) -> dict[str, Any]:
    """--layout blur needs no detection: one blur-bg segment."""
    width, height, _ = ex.probe_video(source)
    return {
        "version": 1, "clip_id": clip_id, "video_id": video_id,
        "source": {"path": ex.display_path(source), "width": width, "height": height,
                   "fps": None},
        "start_sec": round(start, 3), "end_sec": round(end, 3),
        "duration_sec": round(end - start, 3), "layout_requested": "blur",
        "detector": None, "sample_every_frames": None, "face_detection_rate": 0.0,
        "facecam_face": None, "warnings": [],
        "segments": [{"start_sec": 0.0, "end_sec": round(end - start, 3), "mode": "blur-bg"}],
        "samples": [],
    }


def track_clip(source: Path, start: float, end: float, *, layout: str = "auto",
               sample_every: int = DEFAULT_SAMPLE_EVERY, clip_id: str = "",
               video_id: str = "") -> dict[str, Any]:
    """Detect faces in source[start:end] and return the tracking document."""
    if layout == "blur":
        return blur_only(source, start, end, clip_id, video_id)
    model = ensure_model()
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        raise ExportError(f"OpenCV cannot open {ex.display_path(source)}")
    try:
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        detector = FaceDetector(model, width, height)
        cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000.0)
        total = max(1, int(round((end - start) * fps)))
        grad_size = (GRAD_W, max(1, round(height * GRAD_W / width)))
        motion_size = (MOTION_W, max(1, round(height * MOTION_W / width)))
        gx_sum = np.zeros((grad_size[1], grad_size[0]), np.float64)
        gy_sum = np.zeros_like(gx_sum)
        times: list[float] = []
        faces: list[list[float] | None] = []
        motion_maps: list[np.ndarray | None] = []
        prev_small: np.ndarray | None = None
        for i in range(total):
            if i % sample_every:
                if not cap.grab():
                    break
                continue
            ok, frame = cap.read()
            if not ok:
                break
            times.append(i / fps)
            faces.append(detector.largest(frame))
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            g = cv2.resize(gray, grad_size, interpolation=cv2.INTER_AREA).astype(np.float32)
            gx_sum += np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3))
            gy_sum += np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3))
            small = cv2.resize(gray, motion_size, interpolation=cv2.INTER_AREA).astype(np.int16)
            motion_maps.append(None if prev_small is None else np.abs(small - prev_small))
            prev_small = small
    finally:
        cap.release()
    if not times:
        raise ExportError(f"No frames could be read from {ex.display_path(source)} at {start:g}s")

    duration = end - start
    n = len(times)
    gx, gy = gx_sum / n, gy_sum / n
    classes = steady_facecam(faces, [classify(f, width, height) for f in faces],
                             width, height)
    detected = [f for f in faces if f is not None]
    cam_faces = [f for f, c in zip(faces, classes) if c == "facecam"]
    warnings: list[str] = []

    forced = LAYOUTS[layout]
    if forced is None:
        segments = vote_segments(classes, times, duration)
    else:
        mode = forced
        if forced == "split-screen" and not detected:
            warnings.append("--layout split found no face, so blur-bg was used")
            mode = "blur-bg"
        segments = [{"start_sec": 0.0, "end_sec": duration, "mode": mode}]

    # Facecam box and top crop, from the median facecam face (or any face if forced).
    cam_source = cam_faces or detected
    cam: list[float] | None = None
    top: list[float] | None = None
    face_med: list[float] | None = None
    if cam_source and any(s["mode"] == "split-screen" for s in segments):
        face_med = [statistics.median(f[k] for f in cam_source) for k in range(4)]
        cam = facecam_box(face_med, gx, gy, width, height)
        top = top_crop(face_med, cam, width, height)

    # Talking-head: a 9:16 crop that follows the face centre.
    crop_w = min(width, height * 9 / 16)
    crop_h = min(height, crop_w * 16 / 9)
    centres = smooth(fill_gaps(
        [f[0] + f[2] / 2 if f is not None and c == "talking-head" else None
         for f, c in zip(faces, classes)]
        if any(c == "talking-head" for c in classes)
        else [f[0] + f[2] / 2 if f is not None else None for f in faces],
        width / 2), FACE_ALPHA)
    face_ys = smooth(fill_gaps([f[1] + f[3] / 2 if f is not None else None for f in faces],
                               height / 2), FACE_ALPHA)

    # Split-screen bottom panel: follow the motion centroid outside the facecam.
    region = content_region(cam, width, height)
    bottom_aspect = OUT_W / BOTTOM_H
    content_h = min(height, region[2] / bottom_aspect)
    content_w = content_h * bottom_aspect
    mx: list[float | None] = []
    my: list[float | None] = []
    k = MOTION_W / width
    for m in motion_maps:
        if m is None:
            mx.append(None)
            my.append(None)
            continue
        weights = np.where(m > 12, m, 0).astype(np.float64)
        rx, ry, rw, rh = (int(v * k) for v in region)
        mask = np.zeros_like(weights)
        mask[ry:ry + rh, rx:rx + rw] = 1.0
        weights *= mask
        total_w = weights.sum()
        if total_w < 200:  # Too little movement to trust.
            mx.append(None)
            my.append(None)
            continue
        ys, xs = np.indices(weights.shape)
        mx.append(float((weights * xs).sum() / total_w / k))
        my.append(float((weights * ys).sum() / total_w / k))
    region_cx = region[0] + region[2] / 2
    region_cy = region[1] + region[3] / 2
    # Pull the centroid halfway to the middle of the region: cards are held there.
    motion_x = smooth([(v + region_cx) / 2 for v in fill_gaps(mx, region_cx)], CONTENT_ALPHA)
    motion_y = smooth([(v + region_cy) / 2 for v in fill_gaps(my, region_cy)], CONTENT_ALPHA)

    samples = []
    for i, t in enumerate(times):
        face = faces[i]
        samples.append({
            "t": round(t, 3),
            "face": [round(v, 1) for v in face[:4]] + [round(face[4], 3)] if face else None,
            "class": classes[i],
            "crop": fit_box(centres[i], face_ys[i], crop_w, crop_h, (0, 0, width, height)),
            "content": fit_box(motion_x[i], motion_y[i], content_w, content_h, region)
            if top is not None else None,
        })

    for seg in segments:
        seg["start_sec"] = round(seg["start_sec"], 3)
        seg["end_sec"] = round(seg["end_sec"], 3)
        if seg["mode"] == "split-screen":
            seg["facecam_box"] = cam
            seg["top_crop"] = top

    return {
        "version": 1,
        "clip_id": clip_id,
        "video_id": video_id,
        "source": {"path": ex.display_path(source), "width": width, "height": height,
                   "fps": round(fps, 3)},
        "start_sec": round(start, 3),
        "end_sec": round(end, 3),
        "duration_sec": round(duration, 3),
        "layout_requested": layout,
        "detector": f"opencv-yunet ({MODEL_NAME}), score >= {SCORE_MIN}",
        "sample_every_frames": sample_every,
        "face_detection_rate": round(len(detected) / n, 3),
        "facecam_face": [round(v, 1) for v in face_med] if face_med else None,
        "warnings": warnings,
        "segments": segments,
        "samples": samples,
    }


def summary(doc: dict[str, Any]) -> str:
    parts = [f"{s['mode']} {s['start_sec']:g}-{s['end_sec']:g}s" for s in doc["segments"]]
    return (f"faces in {doc['face_detection_rate'] * 100:.0f}% of {len(doc['samples'])} "
            f"samples; " + ", ".join(parts))


def tracking_path(out_dir: Path, clip_id: str) -> Path:
    return out_dir / ".tracking" / f"{clip_id}.json"


def write_json(doc: dict[str, Any], target: Path, force: bool) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".part")
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(doc, out, ensure_ascii=False, indent=1)
        out.write("\n")
    try:
        ex.move_into_place(Path(tmp_name), target, force)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


# --- CLI --------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Track faces in clip windows and save the layout plan per clip.")
    parser.add_argument("--candidates", required=True,
                        help="outputs/<video_id>_clip_candidates.json")
    parser.add_argument("--clips", help="comma-separated 1-based ranks or ids, e.g. 1,2,3")
    parser.add_argument("--trim", action="append", default=[], metavar="CLIP=START:END",
                        help="override a clip's bounds in source seconds (repeatable)")
    parser.add_argument("--layout", choices=tuple(LAYOUTS), default="auto",
                        help="auto picks per segment; split, crop or blur force one layout")
    parser.add_argument("--sample-every", type=int, default=DEFAULT_SAMPLE_EVERY,
                        metavar="N", help="detect faces on every Nth frame (1-15, default 4)")
    parser.add_argument("--output-dir", help="default outputs/clips/<video_id>/")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and write nothing")
    parser.add_argument("--force", action="store_true",
                        help="replace tracking files that this run produces")
    args = parser.parse_args(argv)
    if not 1 <= args.sample_every <= 15:
        parser.error("--sample-every must be between 1 and 15")
    return args


def run(args: argparse.Namespace) -> int:
    candidates_path = ex.require_allowed(args.candidates)
    if not candidates_path.is_file():
        raise ExportError(f"{ex.display_path(candidates_path)} does not exist", ex.EXIT_USAGE)
    candidates = ex.load_candidates(candidates_path)
    video_id = ex.video_id_from(candidates_path, candidates)
    chosen = ex.select(candidates, args.clips)
    trims = ex.parse_trims(args.trim, candidates)
    source = ex.find_source_video(video_id)
    out_dir = ex.require_allowed(args.output_dir or ex.CLIPS_DIR / video_id)

    plan = []
    for number, cand in chosen:
        start, end = float(cand.start_sec), float(cand.end_sec)
        if cand.id in trims:
            t_start, t_end = trims[cand.id]
            start = t_start if t_start is not None else start
            end = t_end if t_end is not None else end
        target = ex.require_allowed(tracking_path(out_dir, cand.id))
        plan.append((number, cand, start, end, target))

    print(f"Video {video_id}: {ex.display_path(source)}")
    print(f"Layout: {args.layout}; detector sample every {args.sample_every} frames")
    if args.layout != "blur":
        print(f"Face model: {ex.display_path(MODEL_PATH)} ({model_status()}"
              f"{', would be downloaded from ' + MODEL_URL if model_status() == 'missing' else ''})")
    for number, cand, start, end, target in plan:
        mark = "  [EXISTS]" if target.exists() else ""
        print(f"  {number}. {cand.id} {start:g}-{end:g}s -> {ex.display_path(target)}{mark}")

    conflicts = [p[4] for p in plan if p[4].exists()]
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
        return ex.EXIT_OK

    docs = []
    for number, cand, start, end, target in plan:
        print(f"\nTracking {cand.id} ...", flush=True)
        doc = track_clip(source, start, end, layout=args.layout,
                         sample_every=args.sample_every, clip_id=cand.id, video_id=video_id)
        print(f"  {summary(doc)}")
        for warning in doc["warnings"]:
            print(f"  Warning: {warning}")
        docs.append((doc, target))
    # Write only after every clip tracked, so a failure saves nothing.
    for doc, target in docs:
        write_json(doc, target, args.force)
        print(f"Saved {ex.display_path(target)}")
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
