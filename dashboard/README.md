# clip-finder dashboard

A local web UI for the whole pipeline. It runs the existing skill scripts with `subprocess`, listens on `127.0.0.1` only, and never calls the Anthropic API.

## Launch

From the project root:

```powershell
uvicorn dashboard.app:app --reload
```

Then open <http://127.0.0.1:8000>. Install the packages first with `python -m pip install -r requirements.txt`.

## What it does

| Step | Script it runs |
| --- | --- |
| Scan Stream | `stream-signal-scanner/scripts/scan_stream.py` |
| Export (FFmpeg) | `auto-clip-exporter/scripts/export_clips.py` |
| Export (Remotion) | `remotion-clip-renderer/scripts/render_clips.py` |

Choosing clip candidates still needs Claude Code: after a scan, ask it to run `visual-clip-picker` with the chosen playbook, then refresh the dashboard.

## Rules it keeps

- Every scan and export runs with `--dry-run` first. The log shows the planned paths, and **Run for real** appears only after a dry run with the same settings. The server refuses a real run without one.
- Existing files are never replaced unless you tick **Overwrite existing files**, which passes `--force`.
- Trims are passed as `--trim CLIP=START:END`; `clip_candidates.json` is never edited. An edited title is passed through a temporary copy in `outputs/.dashboard/`, deleted when the job ends.
- One job runs at a time. **Cancel** stops the script and its child processes.
- FFmpeg has no split layout or caption styles; `auto` renders as `blur-bg` and `crop` as `center-crop`. Remotion supports all layouts and caption styles.

The playbook picked for a scan is remembered in `outputs/.dashboard/projects.json` and used as the default file name prefix for that video's exports.
