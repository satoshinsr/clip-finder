"""Merge several niche-shorts-scout benchmark files into one genre benchmark.

Shorts are deduplicated by video id (the copy with a usable transcript and the
higher rank_score wins), sorted by rank_score (engagement_ratio x log10(views))
and capped at --top. The result keeps the scout's benchmark format, so
viral-pattern-extractor can read it unchanged.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[4]
ALLOWED_ROOTS = ("data", "outputs")
EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_CONFLICT = 0, 1, 2, 3


class MergeError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


def resolve(value: str) -> Path:
    path = (PROJECT_ROOT / value).resolve()
    if not any(path.is_relative_to(PROJECT_ROOT / name) for name in ALLOWED_ROOTS):
        raise MergeError(f"{value}: must be under data/ or outputs/", EXIT_USAGE)
    if path.suffix.lower() != ".json":
        raise MergeError(f"{value}: must be a .json file", EXIT_USAGE)
    return path


def show(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).as_posix()


def load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MergeError(f"{show(path)}: cannot read ({exc})", EXIT_USAGE) from exc
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise MergeError(f"{show(path)}: not a niche-shorts-scout benchmark", EXIT_FAILED)
    return data


def preference(record: dict[str, Any]) -> tuple[int, float]:
    has_transcript = int(record.get("transcript_status") == "ok")
    return has_transcript, float(record.get("rank_score") or 0)


def merge(sources: list[dict[str, Any]], top: int) -> dict[str, Any]:
    best: dict[str, dict[str, Any]] = {}
    for source in sources:
        for record in source["results"]:
            video_id = record.get("id")
            if not isinstance(video_id, str):
                continue
            if video_id not in best or preference(record) > preference(best[video_id]):
                best[video_id] = record
    ranked = sorted(best.values(), key=lambda r: float(r.get("rank_score") or 0), reverse=True)[:top]
    results = [dict(record, rank=index) for index, record in enumerate(ranked, start=1)]
    methods = sorted({s.get("search_method", "unknown") for s in sources})
    return {
        "query": " | ".join(s["query"] for s in sources),
        "scouted_at": max(s.get("scouted_at", "") for s in sources)
        or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "search_method": methods[0] if len(methods) == 1 else "+".join(methods),
        "filters": sources[0].get("filters", {}),
        "scanned_count": sum(int(s.get("scanned_count") or 0) for s in sources),
        "failed_count": sum(int(s.get("failed_count") or 0) for s in sources),
        "stopped_early": any(bool(s.get("stopped_early")) for s in sources),
        "result_count": len(results),
        "results": results,
    }


def write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temp = Path(handle.name)
    temp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", action="append", required=True, help="benchmark JSON; repeat for each query")
    parser.add_argument("--output", required=True, help="merged benchmark JSON under data/ or outputs/")
    parser.add_argument("--top", type=int, default=30, help="most Shorts to keep (default: 30)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and write nothing")
    parser.add_argument("--force", action="store_true", help="replace an existing output file")
    args = parser.parse_args(argv)
    try:
        if args.top < 1:
            raise MergeError("--top must be at least 1", EXIT_USAGE)
        inputs = [resolve(value) for value in args.input]
        output = resolve(args.output)
        if output in inputs:
            raise MergeError("--output must differ from every --input", EXIT_USAGE)
        merged = merge([load(path) for path in inputs], args.top)
        total = len(merged["results"])
        with_transcript = sum(1 for r in merged["results"] if r.get("transcript_status") == "ok")
        exists = output.exists()
        print(f"Merging {len(inputs)} files: " + ", ".join(show(p) for p in inputs))
        print(f"  {total} Shorts kept (top {args.top}), {with_transcript} with transcripts")
        print(f"  {show(output)} [{'exists' if exists else 'new'}]")
        if args.dry_run:
            print("Dry run: nothing was written.")
            return EXIT_OK
        if exists and not args.force:
            raise MergeError(f"{show(output)} already exists; pass --force to replace it", EXIT_CONFLICT)
        write(output, merged)
        print(f"Saved {show(output)}")
        return EXIT_OK
    except MergeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
