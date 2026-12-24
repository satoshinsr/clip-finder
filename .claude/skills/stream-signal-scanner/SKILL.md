---
name: stream-signal-scanner
description: Scans a YouTube stream, VOD or video for clip-worthy signals and saves them in data/downloads/<video_id>/. Fetches the 720p video if needed and extracts its audio locally with ffmpeg, transcribes with faster-whisper (word-level timestamps), logs scene cuts with ffmpeg and scores loudness spikes such as shouting, laughter and hype moments from 0 to 100. Use when the user gives a YouTube URL and wants to scan, analyse or transcribe a stream, find loud or hype moments or scene cuts, or produce signals.json before choosing clips.
---

# Stream signal scanner

Run `scripts/scan_stream.py` from the project root. It measures signals only. It does not choose clips or write `clip_candidates.json`.

## Workflow

1. Run with `--dry-run` first. Check the title, duration, download size and output paths.

   ```powershell
   python .claude/skills/stream-signal-scanner/scripts/scan_stream.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --dry-run
   ```

2. Tell the user if the model has to be downloaded (`base` is about 140 MB). Then run the same command without `--dry-run`. Run long streams in the background.
3. Report the saved paths, the number of segments, cuts and spikes, and the top spikes.

Pass `--force` only when the user asks to replace existing results. Always quote URLs.

To change the scene or spike settings without transcribing again:

```powershell
python .claude/skills/stream-signal-scanner/scripts/scan_stream.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --scene-threshold 0.25 --reuse-transcript --force
```

## Arguments

| Argument | Meaning |
| --- | --- |
| `--url` | One YouTube video, Short or finished stream. Required |
| `--model` | `tiny`, `base` (default), `small`, `medium`, `large-v3` or `turbo`. Larger is more accurate and slower |
| `--language` | Language code such as `en`. Default: detect from the first part that contains speech |
| `--device` | `cpu` (default) or `cuda` |
| `--scene-threshold` | ffmpeg scene score that counts as a cut. Default `0.35`. Lower finds more |
| `--top-spikes` | Maximum number of loudness spikes to keep. Default `50` |
| `--reuse-transcript` | Use the existing `transcript.json` instead of transcribing again |
| `--cookies-from-browser` | Passed to `social-media-downloader`. Use the user's login only with their agreement |
| `--dry-run` | Show the plan and write nothing |
| `--force` | Replace existing output files. Downloaded media is still reused |

## Output

Everything is saved in `data/downloads/<video_id>/`:

| File | Contents |
| --- | --- |
| `youtube_<id>_720p.mp4` | The video, with a `.meta.json` sidecar. Any other `*.mp4` already in the folder, such as `<genre>_<title>_<id>.mp4` from `social-media-downloader --genre`, is used instead of downloading. The audio is decoded from it locally, so no separate audio file is downloaded |
| `transcript.json` | `segments`, each with `words` (`word`, `start_sec`, `end_sec`, `probability`) |
| `signals.json` | All signals combined |

Media already in that folder or directly in `data/downloads/` is reused, including 1080p and `best` video. Models are kept in `data/models/`.

`signals.json` contains the video details and settings, plus:

| Key | Contents |
| --- | --- |
| `segments` | Transcript segments with `text` and their signals |
| `timeline` | The whole video in 10-second windows with their signals, `word_count` and `segment_ids`. Covers moments without speech |
| `scene_cuts` | `time_sec` and `scene_score` (0 to 1) of every cut |
| `audio_spikes` | `start_sec`, `peak_sec`, `end_sec`, `loudness_dbfs`, `above_baseline_db`, `robust_z`, `percentile` and `audio_spike_score` |

The signals on each segment and window are `audio_spike_score` (strongest overlapping spike, 0 if none), `audio_spike_ids`, `scene_cut_count` and `scene_cuts_per_min` (measured over at least 30 seconds around it).

## Reading the scores

- A spike is at least 3 dB louder than both the surrounding minute and the typical level of the whole video.
- `robust_z` is how far a spike rises above the typical level of the whole video, in robust spreads (median and median absolute deviation, at least 3 dB). One very loud moment does not lower the scores of quieter hype moments.
- `audio_spike_score` is `robust_z / 3 × 100`, capped at 100. Several spikes can score 100.
- `percentile` is the share of this video's spikes that are no louder than this one. Use it to rank spikes within the video.
- Scores are relative to the same video. Do not compare them between videos, or with scans made before this scoring was introduced (`settings.spike_scoring` is missing from those).
- Loudness cannot tell laughter from shouting, music or a game sound. Check the transcript and the clip before calling a spike a reaction.
- A strict threshold misses soft cuts and fades. A static webcam stream may have no cuts.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Download, ffmpeg or transcription failed |
| 2 | Invalid arguments, or a dependency is missing |
| 3 | Target files already exist. Nothing was written |
| 130 | Interrupted |

## Troubleshooting

- **ffmpeg is missing:** run `winget install --id Gyan.FFmpeg -e`, then open a new terminal.
- **A Python package is missing:** run `python -m pip install -r requirements.txt`.
- **The wrong language is detected:** pass `--language`.
- **Words are wrong or missing:** use `--model small` or larger with `--force`.
- **Download errors:** see the troubleshooting section of `social-media-downloader`.
- **Disk space:** the scan needs about 115 MB of temporary space per hour of audio, as well as the media.

Tell the user before installing or updating any package.
