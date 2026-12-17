#!/usr/bin/env python3
"""kling.py: generate AI videos with the Kling AI API (text-to-video, image-to-video).

Submits a task, waits until Kling has rendered it, and downloads the MP4.
Python 3.9+ standard library only.

Credentials come from the environment (or from a file given with --env-file):
  KLING_ACCESS_KEY + KLING_SECRET_KEY  key pair from the Kling developer console; a
                                       short-lived JWT is signed for every request
  KLING_API_KEY                        a ready bearer key or token, sent as it is
Optional: KLING_BASE_URL (API host), KLING_MODEL (default model).

Examples:
  python3 kling.py create "A red fox runs through fresh snow at sunrise, cinematic" -o fox.mp4
  python3 kling.py create "She smiles and turns to the camera" --image photo.jpg -o out.mp4
  python3 kling.py status TASK_ID --wait -o out.mp4
  python3 kling.py list

Exit codes: 0 ok, 1 error, 2 bad arguments, 3 still rendering at --timeout, 4 task failed.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URLS = {"global": "https://api-singapore.klingai.com", "cn": "https://api-beijing.klingai.com"}
DEFAULT_MODEL = "kling-v2-1-master"
KINDS = ("text2video", "image2video")
ASPECTS = ("16:9", "9:16", "1:1")
CAMERA_PRESETS = ("down_back", "forward_up", "right_turn_forward", "left_turn_forward")
CAMERA_AXES = ("horizontal", "vertical", "pan", "tilt", "roll", "zoom")
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MIN_IMAGE_SIDE = 300
MAX_IMAGE_RATIO = 2.5
MAX_PROMPT = 2500
USER_AGENT = "kling-skill/1.0"
EXIT_TIMEOUT, EXIT_FAILED = 3, 4
SUBMITTED: dict = {}  # the task being worked on, for the resume hint after an error


class ApiError(Exception):
    """An error answer from the API (non-zero "code" or HTTP error)."""

    def __init__(self, msg: str, code: int | None = None, status: int | None = None):
        super().__init__(msg)
        self.code, self.status = code, status

    @property
    def transient(self) -> bool:
        return (self.code in (1302, 1303) or (self.code or 0) >= 5000
                or self.status in (429, 500, 502, 503, 504))


class NetError(Exception):
    """The request did not get an answer (DNS, connection, timeout, proxy)."""

    @property
    def blocked(self) -> bool:  # a proxy refused the host: retrying cannot help
        return "Tunnel connection failed: 40" in str(self)


def die(msg: str, code: int = 1) -> None:
    print(f"kling: error: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def log(msg: str) -> None:
    print(f"kling: {msg}", file=sys.stderr, flush=True)


def hint(code: int | None, cmd: str = "") -> str:
    if code is None:
        return ""
    if cmd == "status" and 1200 <= code < 1300:
        return "the task id may be wrong, or the task was made with another --kind or --region"
    if 1000 <= code < 1100:
        if code in (1003, 1004):
            return "token time is off: check that this computer's clock is correct"
        return "authentication failed: check KLING_ACCESS_KEY / KLING_SECRET_KEY (or KLING_API_KEY)"
    if code == 1102:
        return "no credits left: the resource pack is used up or expired; top up in the Kling console"
    if 1100 <= code < 1200:
        return "account problem (arrears, no access to this model or feature); see the Kling console"
    if 1200 <= code < 1300:
        return "invalid request: check --model and whether it supports --mode/--duration/--camera/--cfg"
    if code == 1301:
        return "blocked by Kling's content-safety check: rephrase the prompt or use another image"
    if code in (1302, 1303):
        return "rate or concurrency limit: wait for running tasks to finish, then try again"
    if 1300 <= code < 1400:
        return "refused by Kling's platform policy"
    if code >= 5000:
        return "Kling server error: try again later"
    return ""


# ---------------------------------------------------------------- credentials

def load_env_file(path: str) -> None:
    """Read KLING_* lines (KEY=VALUE, optional 'export') without overriding the environment."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        die(f"cannot read --env-file {path}: {e.strerror}")
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = (s.strip() for s in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key.startswith("KLING_") and val and key not in os.environ:
            os.environ[key] = val


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt_token(access_key: str, secret_key: str, ttl: int = 1800) -> str:
    now = int(time.time())
    enc = lambda obj: b64url(json.dumps(obj, separators=(",", ":")).encode())  # noqa: E731
    signing_input = f"{enc({'alg': 'HS256', 'typ': 'JWT'})}.{enc({'iss': access_key, 'exp': now + ttl, 'nbf': now - 5})}"
    sig = hmac.new(secret_key.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64url(sig)}"


def auth_header() -> str:
    ak = os.environ.get("KLING_ACCESS_KEY", "").strip()
    sk = os.environ.get("KLING_SECRET_KEY", "").strip()
    if ak and sk:
        return "Bearer " + jwt_token(ak, sk)
    if ak or sk:
        die("set both KLING_ACCESS_KEY and KLING_SECRET_KEY (only one of them is set)")
    key = os.environ.get("KLING_API_KEY", "").strip()
    if key:
        return key if key.lower().startswith("bearer ") else "Bearer " + key
    die("no credentials: set KLING_ACCESS_KEY and KLING_SECRET_KEY (or KLING_API_KEY), "
        "or pass --env-file FILE")
    return ""  # unreachable


# ---------------------------------------------------------------- HTTP

def net_reason(e: Exception) -> str:
    reason = getattr(e, "reason", e)
    text = str(reason)
    if "Tunnel connection failed: 40" in text:
        text += "\n  hint: the proxy refused this host; allow it in the network settings or run elsewhere"
    return text


def api(method: str, url: str, body: dict | None = None, timeout: float = 60) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": auth_header(), "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise NetError(net_reason(e)) from None
    try:
        payload = json.loads(raw or b"null")
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get("code") not in (None, 0):
        code = payload.get("code")
        code = code if isinstance(code, int) else None
        msg = f"API code {payload.get('code')}: {payload.get('message', '')}"
        if payload.get("request_id"):
            msg += f" (request_id {payload['request_id']})"
        raise ApiError(msg, code=code, status=status)
    if status >= 400 or not isinstance(payload, dict):
        snippet = raw[:300].decode("utf-8", "replace").strip()
        raise ApiError(f"HTTP {status} from {urllib.parse.urlsplit(url).netloc}: {snippet}", status=status)
    return payload


def api_retry(method: str, url: str, tries: int = 5) -> dict:
    """GET with retries on network errors, rate limits and server errors (never used for POST)."""
    for attempt in range(1, tries + 1):
        try:
            return api(method, url)
        except (NetError, ApiError) as e:
            if (not e.transient if isinstance(e, ApiError) else e.blocked) or attempt == tries:
                raise
            wait = min(60, 5 * 2 ** (attempt - 1))
            log(f"{e}; retrying in {wait}s ({attempt}/{tries - 1})")
            time.sleep(wait)
    raise AssertionError("unreachable")


def download(url: str, path: str, tries: int = 3) -> None:
    tmp = path + ".part"
    for attempt in range(1, tries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            os.replace(tmp, path)
            return
        except (urllib.error.URLError, OSError) as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            if attempt == tries or "Tunnel connection failed: 40" in str(getattr(e, "reason", e)):
                raise NetError(f"download failed: {net_reason(e)}") from None
            log(f"download failed ({net_reason(e)}); retrying")
            time.sleep(5 * attempt)


# ---------------------------------------------------------------- inputs

def image_size(path: str) -> tuple[int, int] | None:
    """Width and height of a PNG or JPEG from its header, or None if unknown."""
    with open(path, "rb") as f:
        head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
            return struct.unpack(">II", head[16:24])
        if head[:2] != b"\xff\xd8":
            return None
        f.seek(2)
        while True:
            b = f.read(1)
            while b and b != b"\xff":
                b = f.read(1)
            while b == b"\xff":
                b = f.read(1)
            if not b:
                return None
            marker = b[0]
            if marker == 0x01 or 0xD0 <= marker <= 0xD9:
                continue
            seg = f.read(2)
            if len(seg) < 2:
                return None
            seglen = struct.unpack(">H", seg)[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                sof = f.read(5)
                if len(sof) < 5:
                    return None
                h, w = struct.unpack(">HH", sof[1:5])
                return w, h
            f.seek(seglen - 2, 1)


def image_field(src: str, label: str) -> str:
    """A URL is passed through; a local file is checked and sent as raw base64."""
    if re.match(r"(?i)https?://", src):
        return src
    if not os.path.isfile(src):
        die(f"{label}: file not found: {src}")
    ext = os.path.splitext(src)[1].lower()
    if ext not in IMAGE_EXT:
        die(f"{label}: Kling takes JPG or PNG images, not '{ext or 'no extension'}' "
            f"(convert first, e.g. ffmpeg -i {os.path.basename(src)} out.jpg)")
    size = os.path.getsize(src)
    if size > MAX_IMAGE_BYTES:
        die(f"{label}: {size / 1e6:.1f} MB is over Kling's 10 MB limit; resize or recompress it")
    dims = image_size(src)
    if dims:
        w, h = dims
        if min(w, h) < MIN_IMAGE_SIDE:
            die(f"{label}: {w}x{h} is too small; Kling needs at least {MIN_IMAGE_SIDE}px on each side")
        if max(w, h) / min(w, h) > MAX_IMAGE_RATIO:
            die(f"{label}: {w}x{h} is too narrow; Kling accepts aspect ratios between 1:2.5 and 2.5:1")
    with open(src, "rb") as f:
        return base64.b64encode(f.read()).decode()


def camera_field(spec: str) -> dict:
    if spec in CAMERA_PRESETS:
        return {"type": spec}
    m = re.fullmatch(r"([a-z]+)=(-?\d+(?:\.\d+)?)", spec.strip())
    if not m or m.group(1) not in CAMERA_AXES:
        die(f"--camera: use one of {', '.join(CAMERA_PRESETS)}, or AXIS=VALUE with AXIS in "
            f"{', '.join(CAMERA_AXES)} (e.g. zoom=5)")
    value = float(m.group(2))
    if value == 0 or abs(value) > 10:
        die("--camera: the value must be non-zero and between -10 and 10")
    config = {axis: 0 for axis in CAMERA_AXES}
    config[m.group(1)] = int(value) if value.is_integer() else value
    return {"type": "simple", "config": config}


def build_body(a: argparse.Namespace, kind: str) -> dict:
    body: dict = {"model_name": a.model}
    if a.prompt:
        body["prompt"] = a.prompt
    if a.negative:
        body["negative_prompt"] = a.negative
    if a.mode:
        body["mode"] = a.mode
    body["duration"] = str(a.duration)
    if kind == "text2video":
        body["aspect_ratio"] = a.aspect or "16:9"
    else:
        body["image"] = image_field(a.image, "--image")
        if a.image_tail:
            body["image_tail"] = image_field(a.image_tail, "--image-tail")
    if a.cfg is not None:
        body["cfg_scale"] = a.cfg
    if a.camera:
        body["camera_control"] = camera_field(a.camera)
    if a.extra:
        try:
            extra = json.loads(a.extra)
        except ValueError as e:
            die(f"--extra is not valid JSON: {e}")
        if not isinstance(extra, dict):
            die("--extra must be a JSON object, e.g. '{\"sound\": \"on\"}'")
        body.update(extra)
    return body


def redacted(body: dict) -> dict:
    out = dict(body)
    for key in ("image", "image_tail"):
        val = out.get(key)
        if isinstance(val, str) and not re.match(r"(?i)https?://", val):
            out[key] = f"<base64, {len(val)} chars>"
    return out


# ---------------------------------------------------------------- tasks

def base_url(a: argparse.Namespace) -> str:
    url = a.base_url or os.environ.get("KLING_BASE_URL") or BASE_URLS[a.region]
    return url.rstrip("/")


def task_url(base: str, kind: str, task_id: str = "") -> str:
    url = f"{base}/v1/videos/{kind}"
    return f"{url}/{urllib.parse.quote(task_id, safe='')}" if task_id else url


def wait_task(base: str, kind: str, task_id: str, timeout: float, poll: float) -> dict:
    start, last = time.time(), None
    while True:
        data = api_retry("GET", task_url(base, kind, task_id))["data"]
        status = data.get("task_status")
        if status != last:
            log(f"status: {status} ({time.time() - start:.0f}s)")
            last = status
        if status in ("succeed", "failed"):
            return data
        if time.time() - start >= timeout:
            return data
        time.sleep(poll)


def find_task(base: str, kind: str, task_id: str) -> tuple[str, dict]:
    """Query a task; with kind 'auto' try text2video first, then image2video."""
    kinds = KINDS if kind == "auto" else (kind,)
    for i, k in enumerate(kinds):
        try:
            return k, api_retry("GET", task_url(base, k, task_id))["data"]
        except ApiError as e:
            if i == len(kinds) - 1:
                raise
            log(f"not found as {k} ({e}); trying {kinds[i + 1]}")
    raise AssertionError("unreachable")


def output_paths(output: str, n: int) -> list[str]:
    stem, ext = os.path.splitext(output)
    return [output] + [f"{stem}_{i}{ext or '.mp4'}" for i in range(2, n + 1)]


def probe(path: str) -> dict | None:
    if not shutil.which("ffprobe"):
        return None
    res = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "format=duration:stream=codec_type,width,height", "-of", "json", path],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        return {"error": res.stderr.strip()[-300:]}
    info = json.loads(res.stdout or "{}")
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    return {"width": video.get("width"), "height": video.get("height"),
            "duration": round(float(info.get("format", {}).get("duration") or 0), 2),
            "has_audio": any(s.get("codec_type") == "audio" for s in info.get("streams", []))}


def resume_cmd(task_id: str, kind: str, output: str | None) -> str:
    cmd = f"python3 {sys.argv[0]} status {task_id} --kind {kind} --wait"
    return cmd + (f" -o {output}" if output else "")


def finish(kind: str, task_id: str, data: dict, output: str | None, started: float) -> int:
    status = data.get("task_status")
    videos = (data.get("task_result") or {}).get("videos") or []
    summary: dict = {"task_id": task_id, "kind": kind, "status": status}
    if data.get("task_status_msg"):
        summary["message"] = data["task_status_msg"]
    rc = 0
    if status == "succeed" and videos:
        items = []
        paths = output_paths(output, len(videos)) if output else [None] * len(videos)
        for v, path in zip(videos, paths):
            item = {"url": v.get("url"), "duration": v.get("duration")}
            if path:
                log(f"downloading -> {path}")
                download(v["url"], path)
                item["output"] = path
                p = probe(path)
                if p:
                    item["probe"] = p
            items.append(item)
        summary["videos"] = items
        if output:
            summary["output"] = paths[0]
    elif status == "failed":
        rc = EXIT_FAILED
    elif status == "succeed":
        summary["message"] = "task succeeded but returned no video"
        rc = EXIT_FAILED
    elif started:
        rc = EXIT_TIMEOUT
    summary["elapsed_sec"] = round(time.time() - started) if started else None
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if rc == EXIT_TIMEOUT:
        log(f"still '{status}' at the time limit; Kling keeps rendering. "
            f"Resume with: {resume_cmd(task_id, kind, output)}")
    elif rc == EXIT_FAILED:
        log(f"task failed: {summary.get('message') or 'no reason given'}")
    return rc


# ---------------------------------------------------------------- commands

def cmd_create(a: argparse.Namespace) -> int:
    kind = "image2video" if a.image else "text2video"
    a.prompt = (a.prompt or "").strip()
    if kind == "text2video" and not a.prompt:
        die("a prompt is required for text-to-video (or pass --image)", 2)
    if len(a.prompt) > MAX_PROMPT or len(a.negative or "") > MAX_PROMPT:
        die(f"prompts are limited to {MAX_PROMPT} characters", 2)
    if a.image_tail and not a.image:
        die("--image-tail needs --image (start frame)", 2)
    if kind == "image2video" and a.aspect:
        log("note: --aspect is ignored for image-to-video; the video keeps the image's shape")
    body = build_body(a, kind)
    base = base_url(a)
    if a.dry_run:
        print(json.dumps({"endpoint": "POST " + task_url(base, kind), "body": redacted(body)},
                         indent=2, ensure_ascii=False))
        return 0
    if a.output and os.path.exists(a.output) and not a.overwrite:
        die(f"{a.output} already exists; choose another -o or pass --overwrite", 2)
    if a.output:
        os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
    log(f"submitting {kind} task (model {body['model_name']}, {body['duration']}s)")
    started = time.time()
    resp = api("POST", task_url(base, kind), body)  # never retried: a resend could be billed twice
    task_id = str(resp["data"]["task_id"])
    SUBMITTED.update(task_id=task_id, kind=kind, output=a.output)
    log(f"task_id={task_id} kind={kind}")
    if a.no_wait:
        print(json.dumps({"task_id": task_id, "kind": kind,
                          "status": resp["data"].get("task_status")}, indent=2))
        return 0
    data = wait_task(base, kind, task_id, a.timeout, a.poll)
    return finish(kind, task_id, data, a.output, started)


def cmd_status(a: argparse.Namespace) -> int:
    if a.output and os.path.exists(a.output) and not a.overwrite:
        die(f"{a.output} already exists; choose another -o or pass --overwrite", 2)
    base = base_url(a)
    kind, data = find_task(base, a.kind, a.task_id)
    SUBMITTED.update(task_id=a.task_id, kind=kind, output=a.output)
    if a.wait and data.get("task_status") not in ("succeed", "failed"):
        started = time.time()
        data = wait_task(base, kind, a.task_id, a.timeout, a.poll)
        return finish(kind, a.task_id, data, a.output, started)
    return finish(kind, a.task_id, data, a.output, 0)


def cmd_list(a: argparse.Namespace) -> int:
    base = base_url(a)
    kinds = KINDS if a.kind == "all" else (a.kind,)
    rows = []
    for kind in kinds:
        url = task_url(base, kind) + f"?pageNum=1&pageSize={a.limit}"
        for t in api_retry("GET", url).get("data") or []:
            created = t.get("created_at")
            if isinstance(created, (int, float)):
                created = dt.datetime.fromtimestamp(created / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            videos = (t.get("task_result") or {}).get("videos") or []
            rows.append({"task_id": t.get("task_id"), "kind": kind, "status": t.get("task_status"),
                         "created": created, "url": videos[0].get("url") if videos else None})
    print(json.dumps(rows, indent=2, ensure_ascii=False))
    log(f"credentials OK, {len(rows)} task(s) listed")
    return 0


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", help="file with KLING_* KEY=VALUE lines (never commit it)")
    common.add_argument("--region", choices=sorted(BASE_URLS), default="global",
                        help="API host: global (Singapore) or cn (Beijing)")
    common.add_argument("--base-url", help="explicit API base URL (overrides --region and KLING_BASE_URL)")

    waiting = argparse.ArgumentParser(add_help=False)
    waiting.add_argument("-o", "--output", help="where to save the MP4")
    waiting.add_argument("--overwrite", action="store_true", help="replace an existing output file")
    waiting.add_argument("--timeout", type=float, default=1800, help="max seconds to wait (default 1800)")
    waiting.add_argument("--poll", type=float, default=10, help="seconds between status checks")

    ap = argparse.ArgumentParser(description="Generate videos with the Kling AI API.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("create", parents=[common, waiting], help="submit a task, wait, download")
    c.add_argument("prompt", nargs="?", help="what should happen in the video (English works best)")
    c.add_argument("--image", help="start frame (JPG/PNG path or URL) -> image-to-video")
    c.add_argument("--image-tail", help="end frame (JPG/PNG path or URL), with --image")
    c.add_argument("--negative", help="negative prompt: what to avoid")
    c.add_argument("--model", default=os.environ.get("KLING_MODEL") or DEFAULT_MODEL,
                   help=f"model_name (default: $KLING_MODEL or {DEFAULT_MODEL})")
    c.add_argument("--mode", choices=["std", "pro"], help="std = faster/cheaper, pro = higher quality")
    c.add_argument("--duration", type=int, default=5, help="seconds, usually 5 or 10 (default 5)")
    c.add_argument("--aspect", choices=ASPECTS, help="text-to-video frame shape (default 16:9)")
    c.add_argument("--cfg", type=float, help="cfg_scale 0..1: prompt adherence (not all models)")
    c.add_argument("--camera", help=f"{'|'.join(CAMERA_PRESETS)} or AXIS=VALUE, e.g. zoom=5")
    c.add_argument("--extra", help="JSON object merged into the request body, e.g. '{\"sound\":\"on\"}'")
    c.add_argument("--no-wait", action="store_true", help="only submit and print the task id")
    c.add_argument("--dry-run", action="store_true", help="print the request without sending it")
    c.set_defaults(func=cmd_create)

    s = sub.add_parser("status", parents=[common, waiting], help="check a task; download it with -o")
    s.add_argument("task_id")
    s.add_argument("--kind", choices=("auto",) + KINDS, default="auto")
    s.add_argument("--wait", action="store_true", help="wait until the task finishes")
    s.set_defaults(func=cmd_status)

    ls = sub.add_parser("list", parents=[common], help="recent tasks (also a free credentials check)")
    ls.add_argument("--kind", choices=("all",) + KINDS, default="all")
    ls.add_argument("--limit", type=int, default=10)
    ls.set_defaults(func=cmd_list)

    a = ap.parse_args()
    if a.env_file:
        load_env_file(a.env_file)
    if getattr(a, "poll", 1) <= 0 or getattr(a, "timeout", 1) <= 0:
        die("--poll and --timeout must be positive", 2)
    if getattr(a, "duration", 5) <= 0:
        die("--duration must be positive", 2)
    try:
        rc = a.func(a)
    except (ApiError, NetError, KeyboardInterrupt) as e:
        if isinstance(e, ApiError):
            h = hint(e.code, a.cmd)
            msg = f"{e}" + (f"\n  hint: {h}" if h else "")
        elif isinstance(e, NetError):
            msg = f"network: {e}"
        else:
            msg = "interrupted"
        if SUBMITTED:
            msg += (f"\n  task {SUBMITTED['task_id']} is on Kling's side and may still finish; resume with: "
                    + resume_cmd(SUBMITTED["task_id"], SUBMITTED["kind"], SUBMITTED.get("output")))
        die(msg, 130 if isinstance(e, KeyboardInterrupt) else 1)
    sys.exit(rc)


if __name__ == "__main__":
    main()
