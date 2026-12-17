---
name: kling-ai-generate-video
description: AI video generation with the Kling AI API. Text-to-video and image-to-video (bring a photo to life, start and end frame), 5–10 second clips in 16:9, 9:16 or 1:1, with camera moves. Submits the task, waits for it and downloads the MP4. Use when the user asks for an AI-generated video or an animated photo, in any language, e.g. "kling", "kling ai", "AI video yarat", "matndan video", "rasmni jonlantir", "rasmni harakatga keltir", "suratdan video qil", "text to video", "image to video", "animate this photo", "generate a video of ...". To edit or join existing photos and clips without AI, use video-mantaj.
---

# kling-ai-generate-video

Generates short videos with Kling AI through its official API. The tool is
`scripts/kling.py` (next to this file). It needs only Python 3.9+; `ffmpeg`/`ffprobe` are
optional and used for checking the result.

Reply in the user's language (often Uzbek). Keep flags and JSON out of the reply unless asked.

## Rules

- **Every `create` is a paid generation** and uses Kling credits. Make only as many as the user
  asked for. Never resubmit on your own after a timeout or a network error: the task keeps
  rendering on Kling's side, so continue it with `status` (the script prints the exact line).
  `list`, `status` and `--dry-run` are free.
- **Keys stay secret.** Never ask the user to paste keys into the chat, never print them, never
  write them into the repository. The repository's `.gitignore` excludes `.env` and `*.env`.
- Animate photos of real people only if they are the user's own or the user has the person's
  consent. Kling's content check refuses some prompts and images; rephrase, don't loop.

## Credentials

| Variable | Meaning |
|---|---|
| `KLING_ACCESS_KEY` + `KLING_SECRET_KEY` | key pair from the Kling AI developer console. The script signs a short-lived JWT (HS256, 30 min) for every request. |
| `KLING_API_KEY` | a single ready key or token, sent as `Authorization: Bearer ...` |
| `KLING_BASE_URL` | API host. Default `https://api-singapore.klingai.com`; `--region cn` = `https://api-beijing.klingai.com`. Older guides use `https://api.klingai.com`. |
| `KLING_MODEL` | default model name (otherwise `kling-v2-1-master`) |

Where the keys live:

- **The user's own computer:** exported in their shell profile, or in a file outside the
  repository (e.g. `~/.config/kling.env` with `KLING_ACCESS_KEY=...` lines) passed with
  `--env-file`.
- **Claude Code cloud session:** the API host must be allowed by the environment's network
  policy; otherwise the script stops with "the proxy refused this host". The proxy can inject a
  single static key, not a key pair (the pair has to sign a new token each time). With a single
  key, ask for it with the credential tool (host `api-singapore.klingai.com`, Bearer) and run with
  `KLING_API_KEY=placeholder`: the proxy replaces it with the real key. With only a key pair, run
  the skill on the user's computer.

Check access first; it is free: `python3 <skill-dir>/scripts/kling.py list --limit 1`

## Workflow

1. **Kind.** A photo given, or "jonlantir / harakatga keltir / animate" → image-to-video
   (`--image`). Start and end pictures → `--image` + `--image-tail`. Otherwise text-to-video.
2. **Prompt in English.** Kling follows English (and Chinese) best, so translate the user's
   idea and keep their wording in the reply. Formula: subject + action + setting + camera +
   light/mood + style. One clear action per 5 seconds. For image-to-video describe the
   **motion**, not what is already in the picture.
   - "tog'da quyosh chiqishi, kino kabi" → `Golden sunrise over snowy mountain peaks, low clouds drifting through the valley, slow aerial push-in, warm cinematic light, highly detailed`
   - photo of a person, "jonlantir" → `She slowly turns her head toward the camera and smiles, hair moving gently in the wind, soft natural light, subtle handheld camera`
   - useful negative prompt: `blurry, distorted face, extra fingers, warped hands, text, watermark, low quality`
3. **Settings.** Ask only if it matters and the request doesn't say:
   - Reels / Shorts / TikTok → `--aspect 9:16`; YouTube → `16:9` (default); Instagram feed → `1:1`
   - `--duration 5` (default) or `10` (about twice the credits)
   - `--mode std` cheaper and faster, `--mode pro` better quality (where the model has modes)
4. **Check access** with `list --limit 1` (free).
5. **Review the request** with `--dry-run` (free): model, prompt, duration, shape.
6. **Generate.** Rendering usually takes a few minutes, longer for `pro` and 10 seconds. Run it
   in the background (Bash `run_in_background`) or with a 600000 ms timeout. `task_id=...` is
   printed right after submitting; if the run stops early, continue with the printed
   `status <id> --kind <kind> --wait -o <file>` line instead of creating a new task.
7. **Check the result.** The JSON summary gives `output` and `probe` (size, length, audio).
   Look at it before delivering:
   `ffmpeg -v error -i out.mp4 -vf "fps=1,scale=360:-1,tile=5x1" -frames:v 1 sheet.jpg`,
   then open `sheet.jpg` with the Read tool. Mention visible defects (faces, hands, flicker).
8. **Deliver** the MP4 (send the file if a send-file tool exists) with one line: length, shape,
   model, what it shows. Kling's video URLs expire after a while, so keep the downloaded file.
9. **Longer films:** generate several 5-second clips (each one is paid) and join them with the
   video-mantaj skill, which adds music, titles and transitions.

## kling.py reference

```bash
python3 <skill-dir>/scripts/kling.py create "PROMPT" -o out.mp4 [options]   # submit, wait, download
python3 <skill-dir>/scripts/kling.py status TASK_ID [--wait] [-o out.mp4]   # check or continue a task
python3 <skill-dir>/scripts/kling.py list [--limit 10]                      # recent tasks, free key check
```

| `create` option | Default | Meaning |
|---|---|---|
| `PROMPT` | | what happens in the video (up to 2500 characters; optional with `--image`) |
| `--image FILE\|URL` | none | start frame → image-to-video (JPG/PNG) |
| `--image-tail FILE\|URL` | none | end frame, together with `--image` |
| `--negative TEXT` | none | what to avoid |
| `--model NAME` | `$KLING_MODEL` or `kling-v2-1-master` | Kling `model_name` |
| `--mode std\|pro` | model default | speed and price versus quality |
| `--duration N` | `5` | seconds (usually 5 or 10) |
| `--aspect` | `16:9` | `16:9`, `9:16`, `1:1`; text-to-video only |
| `--cfg 0..1` | model default | how strictly to follow the prompt (not every model) |
| `--camera` | none | `down_back`, `forward_up`, `right_turn_forward`, `left_turn_forward`, or one axis `horizontal\|vertical\|pan\|tilt\|roll\|zoom=VALUE` (-10..10), e.g. `zoom=5` (not every model) |
| `--extra JSON` | none | fields merged into the request body for options the script doesn't know, e.g. `'{"sound":"on"}'` where the API docs list it |
| `-o FILE` | none | save the MP4 here; several results become `out.mp4`, `out_2.mp4` |
| `--overwrite` | off | replace an existing output (otherwise the script refuses) |
| `--no-wait` | off | only submit and print the task id |
| `--timeout` / `--poll` | `1800` / `10` | seconds to wait in total / between checks |
| `--dry-run` | off | print the request (images shortened) without sending it |
| `--region`, `--base-url`, `--env-file` | | API host and key file; also on `status` and `list` |

`status` takes `--kind auto|text2video|image2video` (auto tries both), `--wait`, `-o`.

Exit codes: `0` done, `1` error (API, network, keys), `2` bad arguments, `3` still rendering
at `--timeout` (continue with `status --wait`), `4` Kling marked the task failed (the
`message` says why, often the content check).

## Models

Model names change as Kling releases new versions, and each account sees its own list. Known
names include `kling-v1-6`, `kling-v2-master`, `kling-v2-1`, `kling-v2-1-master` and
`kling-v2-5-turbo`; newer ones are listed in the API documentation in the Kling developer
console. Not every model supports `--mode`, `--cfg`, `--camera` or both kinds of task. If
`create` fails with a 12xx code, the model name or an option it doesn't support is the usual
cause: drop the option or pick another model.

## Errors

| Code | Meaning | What to do |
|---|---|---|
| 1000–1099 | authentication | wrong or missing keys; 1003/1004 also when the computer clock is wrong |
| 1102 | no credits | the resource pack is used up or expired; the user tops up in the console |
| 1100–1199 | account | arrears or no access to this model/feature |
| 1200–1299 | invalid request | model name, option or task id; with `status`, try the other `--kind` or `--region` |
| 1301 | content check | rephrase the prompt or use another image |
| 1302, 1303 | rate / concurrency limit | wait for running tasks; queries retry automatically, `create` never does |
| 5000+ | Kling server | try again later |

## Pitfalls

- Images must be JPG/PNG, at most 10 MB, at least 300 px on each side, with an aspect ratio
  between 1:2.5 and 2.5:1. The script checks local files before sending. Enlarge a small
  picture: `ffmpeg -i in.jpg -vf "scale=-2:720:flags=lanczos" big.jpg`.
- Image-to-video keeps the photo's shape; `--aspect` is ignored. Crop first for Reels:
  `ffmpeg -i in.jpg -vf "crop=ih*9/16:ih" vertical.jpg` (landscape photo → 9:16 centre crop).
- HEIC/WEBP photos: convert to JPG first (`ffmpeg -i in.webp out.jpg`).
- Tasks belong to a region: query them with the same `--region`/`--base-url` they were made in.
- The finished video is served from a CDN host, not the API host; in a restricted network the
  download can be blocked even when the API works. The summary still prints the `url`.
- Generated clips usually have no sound. Add music with video-mantaj or
  `ffmpeg -i clip.mp4 -i song.mp3 -map 0:v -map 1:a -c:v copy -shortest out.mp4`.
