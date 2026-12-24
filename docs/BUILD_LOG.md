# Build log

The first commit is the finished tool, so there's no earlier history to read. These notes come from the code and its comments.

I started it because hosted clipping services charge by the minute. Keeping the video, the trimming and the rendering on my own PC avoids that. It isn't an offline tool, though. yt-dlp and the model downloads need a connection, and Claude Code reads the transcripts and keyframes when it picks clips or builds a playbook.

## Decisions worth knowing

Loudness is scored against the rest of the same video. If you scale every peak by the loudest one, a single scream flattens everything else, so `robust_z()` in `scan_stream.py` works from the median absolute deviation.

The model doesn't do any sums. It labels the Shorts, then `build_playbook.py` checks that the quoted lines are really in the transcript and works out the figures. `write_candidates.py` does a similar job for clips: if a time or score doesn't match the scan, the draft is rejected.

Remotion's compositor failed on 60 fps sources, so `cut_video()` resamples to 30 fps before Remotion sees the clip.

The dashboard makes you do a dry run first. The server compares a hash of the command, so editing a trim means checking the plan again.

## Changed for the public version

I left out the downloaded videos, transcripts, benchmarks, playbooks, models and renders. The `example_playbook` files were built by `build_playbook.py` from four invented Shorts, and the Markdown one says so at the top.

`download_media.py` and its `SKILL.md` used to mention a planned Apify fallback. It was never built, so those notes are gone.

## Checked in a Linux container

- All ten scripts answer `--help`.
- The dashboard serves its page and lists the example playbook. It turns away an unexpected `Host` header, and it won't do a real run without a dry run.
- A synthetic video went through the FFmpeg export and came out at 1080x1920, 30 fps, with sound.

A live YouTube scan, the Claude Code steps and a Remotion render still need repeating on this version.

## Checked on Windows 11

24 December 2026: FFmpeg 9.1 was found on `PATH` with libass. The dashboard started, served its page, listed the example playbook and refused an unexpected `Host` header with a 403. No scan or export was run.
