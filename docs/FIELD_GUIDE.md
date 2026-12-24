# Field guide

A walk through the code for someone who has just cloned this and wants to change it. [How it works](HOW_IT_WORKS.md) has more detail on the scoring and the layouts. The [build log](BUILD_LOG.md) lists what was checked.

Script paths below are relative to `.claude/skills/` unless they start with `dashboard/`, `data/` or `outputs/`.

## What it does

A long stream may hold only a few minutes worth posting. Finding them means watching all of it, or paying a hosted clipping service by the minute. This tool does the first pass on your own PC: it transcribes the video, finds the cuts and the loud moments, and leaves you a list of times to look at.

Choosing the clips needs judgement, so that step is handed to Claude Code, which reads the transcript and a few stills. You then trim and render from a local web page. Nothing is uploaded to YouTube or anywhere else for you.

## How it is built

There is no central program. Each step is a script that reads JSON and writes JSON, and the files on disk are the only link between them.

| File | Job |
| --- | --- |
| `social-media-downloader/scripts/download_media.py` | Wraps yt-dlp |
| `stream-signal-scanner/scripts/scan_stream.py` | Transcript, scene cuts and loudness spikes |
| `niche-shorts-scout/scripts/scout_shorts.py` | Collects example Shorts for a niche |
| `viral-pattern-extractor/scripts/build_playbook.py` | Turns labelled examples into a playbook |
| `visual-clip-picker/scripts/extract_keyframes.py` | Saves stills for each shortlisted window |
| `visual-clip-picker/scripts/write_candidates.py` | Checks and saves the final clip list |
| `auto-clip-exporter/scripts/export_clips.py` | Renders with FFmpeg |
| `remotion-clip-renderer/scripts/render_clips.py` | Renders with Remotion, using `track_subject.py` for faces |
| `dashboard/app.py`, `dashboard/index.html` | Local web page that runs the scripts |

The clip list format is defined once, in `CLAUDE.md` at the project root. Two Python models follow it: `Candidate` in `write_candidates.py` and `Candidate` in `export_clips.py`. If you change the schema, change all three.

### Choices that shape the code

**Loudness is measured against the video itself.** `detect_spikes()` compares each moment with the median of the minute around it and the median of the whole video, and uses whichever is higher. `robust_z()` turns the difference into a score. The rejected version divided every peak by the loudest one, which let a single scream push everything else to the bottom.

**The model labels and the script counts.** `check_notes()` and `place_beats()` in `build_playbook.py` check the labels and find each quoted line in the transcript. The script then works out the figures. `check()` in `write_candidates.py` recalculates the clip id and `audio_spike_score` from `signals.json` and refuses a draft that disagrees.

**Every write can be previewed.** The scripts take `--dry-run`, and stop with exit code 3 if a target file exists. The dashboard goes further: `start_job()` refuses a real run until a dry run with the same settings has been seen.

**Remotion gets 30 fps video.** Its compositor failed on 60 fps sources, so `cut_video()` in `render_clips.py` converts the frame rate first.

An Apify fallback for downloads was planned and never built. The notes about it were removed.

## What happens when you run it

### 1. Start the dashboard

`uvicorn dashboard.app:app` serves the page on `127.0.0.1:8000`. `local_only()` checks every request and turns away other machines, unknown `Host` headers and cross-site writes.

### 2. Scan

Pressing **Scan Stream** calls `api_scan()`. It takes the video id from the URL, builds a command line and passes it to `start_job()`. `run_job()` starts the script and collects its output, and `api_job_stream()` sends that to the browser.

In `scan_stream.py`, `run()` does this:

1. `find_media()` looks for a video that is already downloaded. If there isn't one, `download()` fetches it.
2. `decode_audio()` writes 16 kHz mono audio to a working folder.
3. `detect_spikes()` and `detect_scene_cuts()` analyse the sound and the picture.
4. `transcribe()` runs faster-whisper, with long audio split at quiet points by `chunk_bounds()`.
5. `combine()` joins the three sets of results.

The output is `transcript.json` and `signals.json` in `data/downloads/<video_id>/`. The working folder is deleted whether or not the scan succeeds.

### 3. Pick

You ask Claude Code to run `visual-clip-picker`. It reads the signals and a playbook, shortlists windows, and calls `extract_keyframes.py` for stills. `write_candidates.py` checks the draft, drops overlapping clips with `drop_overlaps()`, and saves `outputs/<video_id>_clip_candidates.json` with a Markdown summary.

### 4. Export

`api_export()` groups the clips you ticked by layout and caption style, then runs one command per group. In `export_clips.py`, `run()` works out every output path and reports conflicts before it renders anything. `render()` calls ffmpeg for each clip. Finished files go through `move_into_place()` only after every clip in that run has worked.

You get an `.mp4`, an `.upload.txt` and an `.upload.json` per clip in `outputs/clips/<video_id>/`.

### When it goes wrong

The scan, export and render scripts share these exit codes. The dashboard prints the meaning in its log.

| Code | Meaning | What to do |
| --- | --- | --- |
| 1 | The script failed | Read the last lines of the log. For downloads, update yt-dlp first |
| 2 | Bad arguments, or a missing file or program | Often `ffmpeg` or `ffprobe` is not on `PATH` |
| 3 | An output file already exists | Rename it, or pass `--force` or tick **Overwrite** |
| 130 | Interrupted | Run it again |

Some problems don't come with an exit code:

- **"Run a dry run with these exact settings first."** You changed a trim, title or layout after the dry run, or restarted the server. Do the dry run again.
- **"Another job is running."** The dashboard runs one job at a time.
- **A draft is rejected in the pick step.** The times or scores don't match the scan. That is `check()` doing its job, so fix the draft, not the check.
- **A clip has no captions.** The transcript has no words in that window. `run()` prints a note about it.

A dashboard export with more than one layout or caption style runs as several commands. If a later one fails, clips from the earlier ones are already saved.

## Running, testing and extending

The [README](../README.md#quickstart) has the install steps. Two checks show that an install works. They download nothing.

```powershell
ffmpeg -version
uvicorn dashboard.app:app
```

The first proves that FFmpeg is on `PATH`; look for `--enable-libass` in its output. The second should log `Application startup complete`. Leave it running and ask for the playbook list from another window:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/playbooks | ConvertTo-Json -Depth 4
```

An answer means that FastAPI started, `local_only()` let you in, and `data/playbooks/` can be read. It says nothing about yt-dlp, Whisper or Remotion. Press Ctrl+C to stop the server.

To check a scan without writing anything:

```powershell
python .claude/skills/stream-signal-scanner/scripts/scan_stream.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --dry-run
```

There is no automated test suite. After a change, the useful manual checks are `--help` on the script you edited, a `--dry-run`, and one short export that you watch from start to finish.

**A new FFmpeg layout** goes in `video_filter()`. Add it to the `--mode` choices in `parse_args()` and to `FFMPEG_LAYOUTS` in `dashboard/app.py`.

**A new caption style** for Remotion goes in `remotion-clip-renderer/remotion-renderer/src/captions/`, with the matching option in `render_clips.py` and in `ClipSpec` in `dashboard/app.py`.

**A new script** should follow the rules at the end of `CLAUDE.md`: write only under `data/` or `outputs/`, offer `--dry-run`, and never overwrite without `--force`. Copy `require_allowed()` from an existing script for the path check.

Two things to leave alone unless you mean it. Don't move the skill folders, because the scripts find the project root by counting parents and `render_clips.py` imports `export_clips.py` by path. And don't bind the dashboard to a network address. It has no login, and `local_only()` is not a replacement for one.

## Limits, and what has not been tested

- Scores rank clips within one video. The weights behind `viral_score` have never been compared with real views.
- The spike detector hears volume only. Laughter, shouting and a loud sound effect look the same to it.
- The pick step and playbook building need Claude Code. It reads transcripts and stills, so that material leaves your PC.
- Packages in `requirements.txt` are not pinned, so a new release can change behaviour.
- The original was built and used on Windows 11. This public version was checked in a Linux container: `--help` on all ten scripts, the dashboard, and one FFmpeg export of a synthetic video.
- Not repeated on this version: a live YouTube scan, the pick step, and a Remotion render. On Windows 11, only `ffmpeg -version` and the dashboard start-up have been repeated. macOS has never been tried.
