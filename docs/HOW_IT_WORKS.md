# How it works

This is a set of command-line scripts that leave JSON files for each other in `data/` and `outputs/`. The dashboard only builds command lines and runs them. You can stop after any step, open the file it wrote and carry on later.

```text
YouTube URL
  -> scan_stream.py        data/downloads/<id>/transcript.json, signals.json
  -> visual-clip-picker    outputs/<id>_clip_candidates.json   (needs Claude Code and a playbook)
  -> export_clips.py       outputs/clips/<id>/*.mp4            (FFmpeg)
     or render_clips.py    outputs/clips/<id>/*.mp4            (Remotion)
```

Paths below that start with a skill name are relative to `.claude/skills/`.

## Scanning

`stream-signal-scanner/scripts/scan_stream.py` reuses a video already in `data/downloads/`, or fetches one through `social-media-downloader/scripts/download_media.py`. It then takes three measurements.

For speech, `decode_audio()` writes 16 kHz mono PCM. `transcribe()` runs faster-whisper on it with word timestamps and voice activity detection. Long audio is split into chunks of about 30 minutes, and `chunk_bounds()` moves each split to the quietest half-second in the last minute of the chunk. That keeps memory use flat and avoids cutting through a word.

For scene cuts, `detect_scene_cuts()` uses ffmpeg's `select='gt(scene,...)'` filter and records the time and score of each cut. Fades can slip under the threshold.

Loudness takes more care. `detect_spikes()` compares each moment with the higher of two baselines: the median of the surrounding minute and the median of the whole video. A peak has to rise at least 3 dB above that. `robust_z()` then converts the height into a score using the median absolute deviation, where three spreads or more is 100. Scaling by the loudest moment was the obvious alternative, but one scream would then have flattened every other score in the video. The comment above `MAD_TO_SD` records that reasoning.

`combine()` attaches the spikes and cuts to each transcript segment, and to fixed 10-second windows covering the whole video. The windows are there for moments when nobody speaks.

## Playbooks

`niche-shorts-scout/scripts/scout_shorts.py` searches YouTube Shorts by keyword or hashtag and ranks what it finds:

```text
engagement_ratio = (likes + 2 * comments) / views
rank_score       = engagement_ratio * log10(views + 1)
```

Claude Code reads the titles and transcripts and labels each Short: hook style, payoff, title formula and so on. `viral-pattern-extractor/scripts/build_playbook.py` checks those labels, including that each quoted beat really appears in the transcript, and works out the statistics itself. The model reads; the script counts.

The files in `data/playbooks/example_playbook.*` went through the same script with invented input, so they match the real format.

The sample contains only Shorts that already ranked well. A pattern in a playbook is common among them, which does not show that it caused anything.

## Picking clips

This step is a procedure in `visual-clip-picker/SKILL.md`, carried out by Claude Code. For long streams it can hand sections of the transcript to the `clip-evaluator` agent. It shortlists 12 to 15 windows of 15 to 60 seconds, and `extract_keyframes.py` saves three stills for each. The scoring guide is:

```text
viral_score = 0.50 * hook and payoff + 0.30 * visual_score + 0.20 * audio_spike_score
```

with up to 10 points either way for playbook fit. Those are judgements, not measurements.

`write_candidates.py` does the checking. A draft is rejected if its times, ids, source URL or `audio_spike_score` disagree with `signals.json`. `drop_overlaps()` removes any clip that shares more than 5 seconds with a better one, and more than 8 remaining clips is an error. The file format is defined in `CLAUDE.md`.

## Rendering

Both renderers produce 1080x1920 at 30 fps, with audio normalised to -14 LUFS by a two-pass `loudnorm`. `render_clips.py` imports `export_clips.py` for validation, file naming and loudness, so the two skill folders have to stay together.

### FFmpeg

`video_filter()` in `auto-clip-exporter/scripts/export_clips.py` builds one of two pictures. `blur-bg` puts the full frame over a blurred copy of itself; `center-crop` fills the screen and loses the sides. `build_ass()` groups words into captions of up to three and highlights the one being spoken. ffmpeg burns them in.

### Remotion

`track_subject.py` runs OpenCV's YuNet detector on every fourth frame and chooses a layout for each part of the clip:

| Layout | Chosen when | Picture |
| --- | --- | --- |
| `talking-head` | A central face is dominant | 9:16 crop that follows the face |
| `split-screen` | A small face sits off to one side and stays there | Facecam in the top 35%, action below |
| `blur-bg` | Faces are found in too few frames | Same idea as the FFmpeg version |

Layouts are voted on in 2-second windows, and segments under 3 seconds are merged into a neighbour so the picture does not flicker. The thresholds are constants at the top of the file.

`render_clips.py` cuts the clip, writes the tracking data and words as props, and calls `remotion-renderer/render.mjs`. Remotion renders without sound and ffmpeg adds the audio afterwards. `cut_video()` resamples to 30 fps first because, as its docstring notes, Remotion's compositor failed on 60 fps sources.

## The dashboard

`dashboard/app.py` starts each script with `subprocess.Popen`, an argument list and `shell=False`. `run_job()` collects the output, and `/api/jobs/{job_id}/stream` sends it to the browser as server-sent events.

The server enforces dry runs. `fingerprint()` hashes the command without `--dry-run` and `--force`. `start_job()` refuses a real run unless a dry run with the same fingerprint has finished in this server session. Changing a trim or a title changes the fingerprint, so you have to check the plan again.

Your candidates file is never edited. Trims go to the renderer as `--trim`. An edited title goes into a temporary copy under `outputs/.dashboard/`, which is deleted when the job ends.

Only your own machine can connect. The `local_only()` middleware rejects clients that are not on the same machine, unexpected `Host` headers, and cross-site writes. There is no login, so do not put it behind a proxy or expose it to a network. `serve_file()` only serves images and MP4s from inside `outputs/`.

Unsaved trims, titles and layout choices are kept in the browser's `localStorage`. They do not follow you to another browser.

## File safety

`CLAUDE.md` sets the rules for the scripts: write only under `data/` or `outputs/`, stop with exit code 3 if a target exists, and replace files only with `--force`. The renderers work in a temporary folder and move files into place after every clip has succeeded. If one clip fails, none from that run is saved.

Titles, transcripts and on-screen text all come from strangers on the internet. The skill files tell Claude Code to treat them as data. A model can ignore guidance like that, so don't think of it as a sandbox.
