# clip-finder

Finds the loud moments, scene cuts and speech in a YouTube video or finished stream, then helps you turn the good parts into 1080x1920 clips. A FastAPI dashboard on `127.0.0.1` runs the scans and exports, and Claude Code picks the clips in between.

[How it works](docs/HOW_IT_WORKS.md) · [Field guide](docs/FIELD_GUIDE.md) · [Build log](docs/BUILD_LOG.md) · [Licence](LICENSE)

Jump to: [Steps](#the-three-steps) · [Quickstart](#quickstart) · [Layout](#layout) · [Limitations](#limitations)

I built it to avoid paying a hosted clipping service by the minute. The video files, the FFmpeg trimming and the Remotion rendering all stay on my own machine.

## Demo

There is no screenshot yet. When there is, it goes in [`docs/assets/`](docs/assets/):

- `docs/assets/dashboard.png`: the dashboard after a scan, with the `example` playbook selected
- `docs/assets/demo.gif`: a short trim and export

Use footage you own, and crop out the browser's address bar, bookmarks and any local file paths. To show the image, replace this section's text with `![Dashboard after a scan](docs/assets/dashboard.png)`.

## The three steps

1. **Scan.** `scan_stream.py` downloads the video with yt-dlp (720p by default), transcribes it on your machine with faster-whisper, finds scene cuts with ffmpeg and scores loudness spikes from 0 to 100. The result is `data/downloads/<video_id>/signals.json`.
2. **Pick.** The `visual-clip-picker` skill has Claude Code read those signals next to a niche playbook, look at three keyframes per shortlisted window, and save up to 8 ranked clips in `outputs/<video_id>_clip_candidates.json`.
3. **Export.** You trim, retitle and render from the dashboard. `export_clips.py` uses FFmpeg alone. `render_clips.py` uses Remotion and adds face tracking, a split-screen layout and three caption styles.

Each exported clip comes with `.upload.txt` and `.upload.json` files holding a title, description and hashtags. Nothing is uploaded for you.

A playbook is a Markdown and JSON pair describing what Shorts in one niche have in common: hooks, length, pacing, title patterns. `niche-shorts-scout` collects the Shorts and `viral-pattern-extractor` builds the playbook from them. One synthetic example ships in `data/playbooks/`, so a new install has something to select. Its titles and figures are made up; replace it before you rely on the advice.

### What leaves your machine

The dashboard and scripts don't call a hosted AI API. Transcription, face detection and rendering all run locally. You still need a connection for:

- YouTube, through yt-dlp and `youtube-transcript-api`. `download_media.py` also accepts Instagram Reels and TikTok URLs.
- The Whisper model, downloaded on first use into `data/models/`.
- The YuNet face model from `github.com/opencv/opencv_zoo`, and Chrome Headless Shell for Remotion, both on first use.
- Claude Code, for the pick step and for building playbooks. It reads transcripts, and for picking it also reads keyframes, so that material leaves your machine.

## Quickstart

You need Python 3.10 or newer, `ffmpeg` and `ffprobe` on `PATH` (built with `libass` for captions), and Claude Code. Node.js 18 or newer is only needed for Remotion renders. The commands below are for PowerShell, run from the project root.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

For Remotion renders, install its packages once:

```powershell
npm install --prefix ".claude/skills/remotion-clip-renderer/remotion-renderer"
```

Check that both FFmpeg programs are found:

```powershell
ffmpeg -version
ffprobe -version
```

If `ffmpeg -version` lists `--enable-libass` in its configuration line, captions will work. If PowerShell can't find the command, open a new window after installing FFmpeg so it picks up the new `PATH`.

Start the dashboard:

```powershell
uvicorn dashboard.app:app
```

It is ready when the log says `Application startup complete`. For a quick check from a second window:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/playbooks | ConvertTo-Json -Depth 4
```

A new install answers with the `example` playbook. If port 8000 is taken, add `--port 8765` to the `uvicorn` command.

Open <http://127.0.0.1:8000>, paste a YouTube URL, choose the `example` playbook and press **Scan Stream**. You get a dry run first, which writes nothing. The button for the real run appears once that succeeds.

When the scan ends, open Claude Code in the project folder and ask it to run `visual-clip-picker` on the video id. Refresh the page to trim and export.

**Replace the example playbook** when you want advice based on real Shorts:

```powershell
python .claude/skills/niche-shorts-scout/scripts/scout_shorts.py --query "ai coding" --dry-run
python .claude/skills/niche-shorts-scout/scripts/scout_shorts.py --query "ai coding"
```

Then ask Claude Code to run `viral-pattern-extractor` on `data/benchmarks/ai-coding.json`. It saves `ai-coding_playbook.md` and `ai-coding_playbook.json` in `data/playbooks/`, and the dashboard lists them after a refresh. Delete the two `example_playbook` files when you no longer need them. Git ignores every other playbook, because real ones quote other people's titles.

You can also scan without the dashboard or a playbook:

```powershell
python .claude/skills/stream-signal-scanner/scripts/scan_stream.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --dry-run
```

There are no API keys or environment variables to set.

## Layout

The pipeline scripts live under `.claude/skills/` because they double as Claude Code skills. Don't move them: each one finds the project root by counting parent folders.

| Path | Contents |
| --- | --- |
| `dashboard/app.py`, `dashboard/index.html` | The FastAPI server and its single-page UI |
| `.claude/skills/social-media-downloader/` | `download_media.py`, a yt-dlp wrapper |
| `.claude/skills/stream-signal-scanner/` | `scan_stream.py`: transcript, scene cuts, loudness spikes |
| `.claude/skills/niche-shorts-scout/` | `scout_shorts.py` and `merge_benchmarks.py` |
| `.claude/skills/viral-pattern-extractor/` | `build_playbook.py` |
| `.claude/skills/visual-clip-picker/` | `extract_keyframes.py` and `write_candidates.py` |
| `.claude/skills/auto-clip-exporter/` | `export_clips.py`, the FFmpeg renderer |
| `.claude/skills/remotion-clip-renderer/` | `track_subject.py`, `render_clips.py` and the Remotion project |
| `.claude/agents/clip-evaluator.md` | Read-only agent that scores sections of long transcripts |
| `CLAUDE.md` | The `clip_candidates.json` schema and the rules every script follows |
| `data/playbooks/example_playbook.md`, `.json` | The synthetic example playbook |
| `data/`, `outputs/` | Working folders. Git ignores everything else in them |

Every script has `--dry-run`, and stops rather than overwrite a file unless you pass `--force`. Options are listed in each skill's `SKILL.md`. For the internals, see [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md). The [build log](docs/BUILD_LOG.md) lists what was checked for this release.

## Limitations

Don't read too much into the scores. They rank clips within one video and say nothing about views. The weights behind `viral_score` are a starting guess that hasn't been measured against results. The spike detector only hears volume, so it can't tell laughter from shouting, music or a game sound.

The dashboard can't pick clips or build playbooks, because both need Claude Code. Choosing a playbook there doesn't change the scan either. It sets the default file name prefix, and the rules inside it only count when `visual-clip-picker` runs.

A few practical things:

- FFmpeg exports don't track faces. `auto` gives a blurred background and `crop` is a plain centre crop. Use Remotion for split-screen and caption styles.
- One job runs at a time. Job history and dry-run approvals are kept in memory, so a restart clears them.
- Captions repeat whatever Whisper misheard. The FFmpeg renderer also expects Arial.
- Python packages aren't pinned. When a download fails, try updating yt-dlp first, because YouTube changes often break it.
- There are no automated tests.

Built and tested on Windows 11. The checks for this version are listed in the build log. macOS is untested.

Only download or republish footage you have the rights to, and follow the terms of the site it comes from.

## Licence

[MIT](LICENSE) for this repository. Remotion has its own licence, which is free for individuals and small companies but not for every organisation. Check [its terms](https://www.remotion.dev/docs/license) before using that renderer at work.
