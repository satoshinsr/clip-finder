---
name: social-media-downloader
description: Downloads video, audio or metadata from YouTube (videos, Shorts, long VODs), Instagram Reels and TikTok with yt-dlp, and saves a .meta.json sidecar with title, uploader, date, duration and engagement counts. Use when the user gives one of these URLs, or a text file of them, and wants to download, save, grab or rip it, extract its audio, or fetch its views, likes or other stats.
---

# Social media downloader

Run `scripts/download_media.py` from the project root. Use it for one URL or a batch file.

## Workflow

1. Pick the mode: `video`, `audio` (m4a) or `metadata` (stats only, no media).
2. Run with `--dry-run` first. It contacts the site but writes nothing. Check the title, duration, size and output paths.
3. Run the same command without `--dry-run`.
4. Report the saved paths and any failed URLs.

Pass `--force` only when the user asks to replace existing files. Always quote URLs, because `&` breaks unquoted ones in PowerShell.

## Examples

Preview, then download one video:

```powershell
python .claude/skills/social-media-downloader/scripts/download_media.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --quality 1080p --dry-run
python .claude/skills/social-media-downloader/scripts/download_media.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --quality 1080p
```

Readable name in `data/downloads/VIDEO_ID/`, ready for the scanner:

```powershell
python .claude/skills/social-media-downloader/scripts/download_media.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --quality 720p --genre pokemontcg --dry-run
```

Audio only, for transcribing a long VOD:

```powershell
python .claude/skills/social-media-downloader/scripts/download_media.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --mode audio
```

Stats only, saved as benchmark data:

```powershell
python .claude/skills/social-media-downloader/scripts/download_media.py --url "https://www.tiktok.com/@USER/video/VIDEO_ID" --mode metadata --output-dir data/benchmarks/
```

Instagram Reel using a browser login:

```powershell
python .claude/skills/social-media-downloader/scripts/download_media.py --url "https://www.instagram.com/reel/REEL_ID/" --cookies-from-browser firefox
```

Batch file, with one URL per line (blank lines and lines starting with `#` are ignored):

```powershell
python .claude/skills/social-media-downloader/scripts/download_media.py --batch-file data/downloads/urls.txt --mode video --dry-run
python .claude/skills/social-media-downloader/scripts/download_media.py --batch-file data/downloads/urls.txt --mode video
```

If the user pastes several URLs, write them to a new `.txt` file under `data/downloads/` and use `--batch-file`.

## Arguments

| Argument | Meaning |
| --- | --- |
| `--url` | One URL. Either this or `--batch-file` is required |
| `--batch-file` | Text file of URLs |
| `--mode` | `video` (default), `audio` or `metadata` |
| `--quality` | `720p`, `1080p` (default) or `best`. Video mode only. Uses the shorter side, so vertical video works. Picks the closest available resolution |
| `--cookies-from-browser` | `firefox`, `edge`, `chrome` and others, optionally `BROWSER:PROFILE` |
| `--output-dir` | Folder under `data/` or `outputs/`. Default `data/downloads/`, or `data/downloads/<id>/` with `--naming readable` |
| `--naming` | `id` (default) or `readable`. Readable names are `<genre>_<title-slug>_<id>` |
| `--genre` | Prefix for readable names, e.g. `pokemontcg`. Implies `--naming readable`. Default `general` |
| `--dry-run` | Show the plan and write nothing |
| `--force` | Replace existing target files |

## Output

| Mode | Files |
| --- | --- |
| `video` | `<platform>_<id>_<quality>.mp4` and `<platform>_<id>_<quality>.meta.json` |
| `audio` | `<platform>_<id>_audio.m4a` and `<platform>_<id>_audio.meta.json` |
| `metadata` | `<platform>_<id>.meta.json` |

With `--genre` or `--naming readable`, the stem is `<genre>_<title-slug>_<id>` instead, for example `pokemontcg_30th-celebrations-hit-rates-are-not-what-you-think_4qVX569tZWI.mp4` with a matching `.meta.json`. Audio adds `_audio` so its sidecar does not clash with the video's. The slug drops hashtags, emojis, punctuation and filler words, is lowercase and hyphenated, and is at most 55 characters. The sidecar also gets a `genre` field. The dry run notes when the same video is already in the folder under another name.

`stream-signal-scanner` and `auto-clip-exporter` find any `*.mp4` in `data/downloads/<id>/`, so either naming works for them.

The sidecar contains `title`, `uploader`, `upload_date` (YYYY-MM-DD), `duration` (seconds), `view_count`, `like_count`, `comment_count`, `platform` and `original_url`. A value the site does not provide is `null`. Counts can be rounded by the site.

Unfinished downloads stay in `.partial/` inside the output folder. Run the same command again to resume.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Everything succeeded |
| 1 | At least one URL failed. The others were still saved |
| 2 | Invalid arguments, or yt-dlp is missing |
| 3 | Target files already exist. Nothing was written |
| 130 | Interrupted |

## Troubleshooting

- **Instagram or TikTok refuses the request:** ask the user which browser they are signed in with, then retry with `--cookies-from-browser`. Use their login only with their agreement.
- **Browser cookies cannot be read:** close the browser and retry. Chrome and Edge often block this on Windows, so prefer Firefox.
- **ffmpeg is missing:** run `winget install --id Gyan.FFmpeg -e`, then open a new terminal.
- **JavaScript challenge warning, or low YouTube resolution:** run `python -m pip install -U "yt-dlp[default]"`. This also needs Node 22+ or Deno.
- **Site errors that started recently:** update yt-dlp with the same command.
- **Playlists, channels, multi-item posts and live streams:** not supported. Pass individual video URLs, and wait for a stream to end.

Tell the user before installing or updating any package.
