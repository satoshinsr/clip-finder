---
name: remotion-clip-renderer
description: Renders clips from outputs/<video_id>_clip_candidates.json as 1080x1920 YouTube Shorts with Remotion instead of static FFmpeg blur-bg exports. Tracks faces with OpenCV to pick a layout per segment (talking-head crop that follows the face, split-screen with the corner facecam on top and the action below, or blur-bg fallback), adds animated word-synced captions (active-pop, highlight-box or word-pop) inside the Shorts safe zone, and normalises audio to -14 LUFS. Use when the user wants Remotion renders, face tracking, split-screen facecam layouts or animated captions for their clips.
---

# remotion-clip-renderer

Renders clip candidates as vertical Shorts with a Remotion composition (`ShortClip`, 1080x1920, 30 fps). It is a drop-in replacement for `auto-clip-exporter`: same inputs, same `<genre>_clip<NN>_<slug>.mp4` names in `outputs/clips/<video_id>/`, same `.upload.txt` / `.upload.json` sidecars, same two-pass loudnorm. It imports `auto-clip-exporter/scripts/export_clips.py` for validation, naming and audio, so keep both skills together.

## Requirements

- Python packages from `requirements.txt` (`opencv-python`, `numpy`, `pydantic`).
- `ffmpeg` and `ffprobe` on `PATH`.
- Node.js 18 or newer. Check with `node --version`; install with `winget install --id OpenJS.NodeJS.LTS -e`.
- The Remotion packages, installed once (about 270 MB):

```powershell
npm install --prefix ".claude/skills/remotion-clip-renderer/remotion-renderer"
```

Downloaded on first use: the YuNet face model (227 KB, from github.com/opencv/opencv_zoo, saved to `data/models/`) and Chrome Headless Shell for Remotion (about 131 MB, kept in the Remotion project's `node_modules`). Tell the user before the first run.

## Usage

Always run `--dry-run` first. It prints the clips, output paths (marking ones that exist), the face model state and any missing setup, and writes nothing.

```powershell
python .claude/skills/remotion-clip-renderer/scripts/render_clips.py --candidates outputs/<video_id>_clip_candidates.json --dry-run
```

```powershell
python .claude/skills/remotion-clip-renderer/scripts/render_clips.py --candidates outputs/<video_id>_clip_candidates.json --clips 1,3 --caption-style highlight-box
```

| Option | Meaning |
| --- | --- |
| `--candidates` | `outputs/<video_id>_clip_candidates.json` (required, validated against the CLAUDE.md schema) |
| `--clips` | Comma-separated 1-based ranks or ids; default all |
| `--caption-style` | `active-pop` (default): the short phrase is visible and the spoken word pops on a spring in the highlight colour. `highlight-box`: a rounded pill slides behind the spoken word. `word-pop`: one big word at a time, for high-energy reactions |
| `--no-captions` | Render without captions |
| `--highlight-color` | Active word / pill colour, default `#FFE600` |
| `--layout` | `auto` (default) picks per segment from face tracking; `split`, `crop` or `blur` force split-screen, talking-head crop or blurred background |
| `--trim CLIP=START:END` | Override a clip's bounds in source seconds without editing the candidates file; repeatable |
| `--genre` | File name prefix; default as in auto-clip-exporter (playbook in the candidates `.md`, else a playbook hashtag, else `general`) |
| `--output-dir` | Default `outputs/clips/<video_id>/`; must be under `outputs/` or `data/` |
| `--sample-every N` | Run face detection on every Nth frame (default 4) |
| `--reuse-tracking` | Use existing `.tracking/<clip_id>.json` files instead of tracking again |
| `--concurrency` | Remotion render threads |
| `--dry-run` | Show the plan, write nothing. Wins over `--force` |
| `--force` | Replace files this run produces. Only when the user asks |

Exit codes: 0 done, 1 render failed, 2 bad input or missing setup, 3 a target exists (nothing written), 130 interrupted.

Every clip from `auto-clip-exporter` already uses the same names, so a re-render into the default folder needs `--force`. To compare the two side by side without replacing anything, pass `--output-dir outputs/clips/<video_id>/remotion`.

## Face tracking on its own

`scripts/track_subject.py` writes only the layout plan, so it can be checked before rendering and then reused with `--reuse-tracking`. It takes `--candidates`, `--clips`, `--trim`, `--layout`, `--sample-every`, `--output-dir`, `--dry-run` and `--force`.

```powershell
python .claude/skills/remotion-clip-renderer/scripts/track_subject.py --candidates outputs/<video_id>_clip_candidates.json --clips 2 --dry-run
```

Output: `outputs/clips/<video_id>/.tracking/<clip_id>.json`, with clip-relative times and source-pixel boxes:

- `segments`: `{start_sec, end_sec, mode}`; split-screen segments add `facecam_box` and `top_crop`.
- `samples`: one per detected frame, with the raw `face` box and score, its `class`, the smoothed 9:16 `crop` and the smoothed split-screen `content` crop.

How the layout is chosen:

- YuNet finds the largest face on every Nth frame. A face whose centre is more than 20% of the width from the middle (and under 40% of the frame tall) counts as a facecam; a central face is a talking head.
- Faces are voted in 2-second windows: under 40% face hits is `blur-bg`, else the majority of facecam or talking head. Segments shorter than 3 seconds merge into a neighbour, so the layout never flickers.
- `talking-head`: the face centre is gap-filled, put through a centred moving average and a forward-backward EMA (no lag, no jitter), and the 9:16 crop follows it.
- `split-screen`: the facecam frame is found from edges that stay in place across samples; the top 35% (1080x672) is a fixed crop on it, so it never moves. The bottom 65% (1080x1248) follows the motion centroid of the rest of the picture, pulled towards its centre and smoothed more slowly.

## Captions and audio

- Words come from `data/downloads/<video_id>/transcript.json` and are passed to Remotion in `@remotion/captions` `Caption` format, then paged with `createTikTokStyleCaptions` and split to at most 3 words or 20 characters.
- Captions stay above y=1450 (bottom anchor at y=1390) and between x=110 and x=910, clear of the Shorts title bar and the button column. In split-screen they sit on the seam between the two panels.
- Audio: two-pass `loudnorm` to -14 LUFS, -1.5 dBTP, 48 kHz AAC, muxed onto Remotion's silent render. The final loudness is printed for each clip.

## Files

| Path | Purpose |
| --- | --- |
| `scripts/render_clips.py` | CLI: validate, track, cut, render with Remotion, mux audio, write sidecars |
| `scripts/track_subject.py` | Face tracking and layout plan; also a CLI |
| `remotion-renderer/src/ShortClip.tsx` | The composition: picks the layout per frame and draws the captions |
| `remotion-renderer/src/Layouts.tsx` | `TalkingHead`, `SplitScreen`, `BlurBg` |
| `remotion-renderer/src/captions/` | `ActivePop`, `HighlightBox`, `WordPop`, paging and the safe-zone styles |
| `remotion-renderer/render.mjs` | Bundles once and renders every job in `jobs.json` |

Work files go to `outputs/clips/<video_id>/.partial-remotion/` and are removed at the end; nothing is moved into place until every clip has rendered.
