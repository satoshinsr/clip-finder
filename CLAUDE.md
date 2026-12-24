# clip-finder

Finds and extracts viral short-form clips from YouTube streams.

## Layout

| Path | Purpose |
| --- | --- |
| `data/benchmarks/` | Reference data on clips that performed well |
| `data/downloads/` | Source video, audio and transcripts |
| `data/playbooks/` | Notes and rules on what makes a clip work |
| `outputs/` | `clip_candidates.json`, keyframes and rendered clips |
| `.claude/skills/` | Project skills |
| `.claude/agents/` | Project agents |

## Setup

```powershell
python -m pip install -r requirements.txt
```

The `ffmpeg` executable must be on `PATH`. The `ffmpeg-python` package is only a wrapper and does not include it.

## Shared schema: `clip_candidates.json`

Every skill that reads or writes `clip_candidates.json` must use this schema exactly. The file is a UTF-8 JSON array of candidates. All fields are required, no extra fields are allowed, and numbers must not be written as strings.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "clip_candidates",
  "type": "array",
  "items": {
    "type": "object",
    "additionalProperties": false,
    "required": [
      "id",
      "source_url",
      "start_sec",
      "end_sec",
      "duration_sec",
      "hook_text",
      "suggested_title",
      "viral_score",
      "visual_score",
      "audio_spike_score",
      "reasoning",
      "keyframe_paths"
    ],
    "properties": {
      "id": { "type": "string", "pattern": "^[A-Za-z0-9_-]+$" },
      "source_url": { "type": "string", "pattern": "^https://" },
      "start_sec": { "type": "number", "minimum": 0 },
      "end_sec": { "type": "number", "exclusiveMinimum": 0 },
      "duration_sec": { "type": "number", "exclusiveMinimum": 0 },
      "hook_text": { "type": "string", "minLength": 1 },
      "suggested_title": { "type": "string", "minLength": 1 },
      "viral_score": { "type": "number", "minimum": 0, "maximum": 100 },
      "visual_score": { "type": "number", "minimum": 0, "maximum": 100 },
      "audio_spike_score": { "type": "number", "minimum": 0, "maximum": 100 },
      "reasoning": { "type": "string", "minLength": 1 },
      "keyframe_paths": {
        "type": "array",
        "items": { "type": "string", "minLength": 1 }
      }
    }
  }
}
```

| Field | Meaning |
| --- | --- |
| `id` | Unique within the file and safe to use in a filename |
| `source_url` | URL of the source YouTube stream |
| `start_sec`, `end_sec` | Clip bounds in seconds from the start of the source |
| `duration_sec` | Clip length in seconds |
| `hook_text` | The opening line or moment that grabs attention |
| `suggested_title` | Proposed title for the short |
| `viral_score` | Overall potential, 0 to 100 |
| `visual_score` | Visual interest, 0 to 100 |
| `audio_spike_score` | Strength of audio peaks, 0 to 100 |
| `reasoning` | Why this moment was chosen |
| `keyframe_paths` | Keyframe images, relative to the project root with forward slashes; `[]` if none |

JSON Schema cannot express these rules, so skills must check them in code:

- `end_sec` is greater than `start_sec`.
- `duration_sec` equals `end_sec - start_sec`, within 0.01 seconds.
- Each `id` appears only once in the file.

Example:

```json
[
  {
    "id": "example_001",
    "source_url": "https://www.youtube.com/watch?v=VIDEO_ID",
    "start_sec": 120.5,
    "end_sec": 155.0,
    "duration_sec": 34.5,
    "hook_text": "Wait, did that actually just work?",
    "suggested_title": "He did not expect this to work",
    "viral_score": 82,
    "visual_score": 74,
    "audio_spike_score": 91,
    "reasoning": "Clear set-up, a sudden loud reaction and a self-contained payoff.",
    "keyframe_paths": ["outputs/keyframes/example_001_01.jpg"]
  }
]
```

Validate before writing. If validation fails, report the errors and write nothing. Change the schema here first, then update every skill that uses it.

## Rules for every skill

1. **Provide `--dry-run`, and run it first.** It prints the planned actions and the exact output paths, marking any that already exist. It must not write, download, render or delete anything.
2. **Save only under `data/` or `outputs/`.** Resolve each path and reject anything outside those folders.
3. **Never overwrite by default.** If any target exists, stop with a non-zero exit code before writing anything, and list the conflicts.
4. **Overwrite only with `--force`.** Pass it only when the user asks for it, and replace only the files that run produces.
5. **`--dry-run` wins.** With both flags, show what would be overwritten and write nothing.
