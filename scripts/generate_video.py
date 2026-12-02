#!/usr/bin/env python3
"""Generate a video with Azure AI Foundry (Sora 2) and save it to a file.

Usage:
  generate_video.py --prompt "PROMPT" --out FILE.mp4 [--size WxH] [--seconds N]
  generate_video.py "PROMPT" FILE.mp4              # positional shorthand

Options:
  --prompt, -p    Text prompt describing the video (required)
  --out, -o       Output file path. Extension .mp4 is added if missing (required)
  --size, -s      WxH resolution: 720x1280 (portrait, default) or 1280x720 (landscape)
  --seconds, -n   Clip length in seconds: 4 (default), 8, or 12
  --timeout, -t   Max seconds to wait for the job (default 900)

Authentication: Microsoft Entra ID token from the signed-in Azure CLI (`az login`);
the identity needs Cognitive Services User (or Foundry User) on the resource. No API key.

Config (env, auto-sourced from ~/ai-models-out/foundry.env, with sensible defaults):
  AZURE_OPENAI_VIDEO_ENDPOINT        default https://paul-ai-models.openai.azure.com/
                                     (Sora lives on the openai.azure.com host; if only
                                     AZURE_OPENAI_ENDPOINT is set, its host is swapped in)
  AZURE_OPENAI_VIDEO_DEPLOYMENT      default sora-2
  AZURE_OPENAI_VIDEO_API_VERSION     default preview
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error

FOUNDRY_ENV = os.path.expanduser("~/ai-models-out/foundry.env")
TERMINAL = ("succeeded", "completed", "failed", "cancelled")
TOKEN_RESOURCE = "https://cognitiveservices.azure.com"
_token = {"value": "", "expires_on": 0.0}


def get_token():
    """Return a cached Microsoft Entra ID token from the Azure CLI, refreshed near expiry."""
    if time.time() < _token["expires_on"] - 300:
        return _token["value"]
    cmd = ["az", "account", "get-access-token", "--resource", TOKEN_RESOURCE,
           "--query", "{token:accessToken,expires_on:expires_on}", "--output", "json"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        sys.exit(f"ERROR: could not run the Azure CLI (az) for an Entra ID token: {e}")
    if result.returncode != 0:
        sys.exit("ERROR: could not get an Entra ID token from the Azure CLI; run 'az login'.\n"
                 + result.stderr.strip())
    data = json.loads(result.stdout)
    _token["value"], _token["expires_on"] = data["token"], float(data["expires_on"])
    return _token["value"]


def load_env_file(path):
    if not os.path.isfile(path):
        return
    pat = re.compile(r'^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*"?([^"\n]*)"?\s*$')
    with open(path) as fh:
        for line in fh:
            m = pat.match(line)
            if m and m.group(1) not in os.environ:
                os.environ[m.group(1)] = m.group(2)


def parse_args(argv):
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--prompt", "-p")
    ap.add_argument("--out", "-o", "--output")
    ap.add_argument("--size", "-s", default="720x1280")
    ap.add_argument("--seconds", "-n", type=int, default=4)
    ap.add_argument("--timeout", "-t", type=int, default=900)
    ap.add_argument("--image", "-i", help="starting reference image (image->video); must match --size")
    ap.add_argument("--remix", help="video_... id of a prior generation to remix (video->video)")
    ap.add_argument("pos", nargs="*", help="positional: PROMPT OUTFILE")
    a = ap.parse_args(argv)
    if not a.prompt and len(a.pos) >= 1:
        a.prompt = a.pos[0]
    if not a.out and len(a.pos) >= 2:
        a.out = a.pos[1]
    if not a.prompt or not a.out:
        ap.error("both a prompt and an output filename are required")
    if not os.path.splitext(a.out)[1]:
        a.out += ".mp4"
    m = re.fullmatch(r"(\d+)\s*[xX]\s*(\d+)", a.size.strip())
    if not m:
        ap.error("--size must be WxH, e.g. 720x1280")
    a.width, a.height = int(m.group(1)), int(m.group(2))
    return a


def http_json(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {get_token()}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR: HTTP {e.code} from {method} {url}\n{e.read().decode(errors='replace')}")
    except urllib.error.URLError as e:
        sys.exit(f"ERROR: could not reach endpoint: {e.reason}")


def http_bytes(url):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {get_token()}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR: HTTP {e.code} downloading video\n{e.read().decode(errors='replace')}")
    except urllib.error.URLError as e:
        sys.exit(f"ERROR: could not download video: {e.reason}")


def guess_mime(path):
    ext = os.path.splitext(path)[1].lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".webp": "image/webp"}.get(ext, "application/octet-stream")


def http_multipart(url, fields, filename, filedata, filemime):
    boundary = "----agencyLazyVideo" + os.urandom(12).hex()
    body = bytearray()
    for k, v in fields.items():
        body += (f"--{boundary}\r\n"
                 f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode()
    body += (f"--{boundary}\r\n"
             f'Content-Disposition: form-data; name="input_reference"; filename="{filename}"\r\n'
             f"Content-Type: {filemime}\r\n\r\n").encode()
    body += filedata + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        url, data=bytes(body),
        headers={"Authorization": f"Bearer {get_token()}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR: HTTP {e.code} creating video\n{e.read().decode(errors='replace')}")
    except urllib.error.URLError as e:
        sys.exit(f"ERROR: could not reach endpoint: {e.reason}")


def main(argv):
    args = parse_args(argv)
    load_env_file(FOUNDRY_ENV)

    video_endpoint = os.environ.get("AZURE_OPENAI_VIDEO_ENDPOINT")
    if not video_endpoint:
        base = os.environ.get("AZURE_OPENAI_ENDPOINT", "https://paul-ai-models.openai.azure.com/")
        video_endpoint = base.replace(".cognitiveservices.azure.com", ".openai.azure.com") \
                             .replace(".services.ai.azure.com", ".openai.azure.com")
    endpoint = video_endpoint.rstrip("/")
    deployment = os.environ.get("AZURE_OPENAI_VIDEO_DEPLOYMENT", "sora-2")
    api_version = os.environ.get("AZURE_OPENAI_VIDEO_API_VERSION", "preview")

    create_url = f"{endpoint}/openai/v1/videos?api-version={api_version}"
    size = f"{args.width}x{args.height}"
    if args.image:
        if not os.path.isfile(args.image):
            sys.exit(f"ERROR: image not found: {args.image}")
        with open(args.image, "rb") as fh:
            img = fh.read()
        job = http_multipart(
            create_url,
            {"model": deployment, "prompt": args.prompt, "seconds": str(args.seconds), "size": size},
            os.path.basename(args.image), img, guess_mime(args.image),
        )
        mode = f"image->video from {os.path.basename(args.image)}"
    elif args.remix:
        remix_url = f"{endpoint}/openai/v1/videos/{args.remix}/remix?api-version={api_version}"
        job = http_json(remix_url, method="POST", body={"prompt": args.prompt})
        mode = f"remix of {args.remix}"
    else:
        job = http_json(create_url, method="POST", body={
            "model": deployment, "prompt": args.prompt,
            "seconds": str(args.seconds), "size": size,
        })
        mode = "text->video"
    job_id = job.get("id")
    if not job_id:
        sys.exit("ERROR: no job id in response:\n" + json.dumps(job)[:800])
    detail = mode if args.remix else f"{size}, {args.seconds}s, {mode}"
    print(f"job {job_id} created ({detail}); waiting...", file=sys.stderr)

    status_url = f"{endpoint}/openai/v1/videos/{job_id}?api-version={api_version}"
    deadline = time.time() + args.timeout
    status = None
    info = {}
    while status not in TERMINAL:
        if time.time() > deadline:
            sys.exit(f"ERROR: timed out after {args.timeout}s (last status: {status})")
        time.sleep(6)
        info = http_json(status_url)
        new = info.get("status")
        if new != status:
            extra = f" ({info.get('progress')}%)" if info.get("progress") else ""
            print(f"  status: {new}{extra}", file=sys.stderr)
        status = new

    if status not in ("succeeded", "completed"):
        err = info.get("error") or info.get("failure_reason") or json.dumps(info)[:600]
        sys.exit(f"ERROR: job {status}: {err}")

    video_url = f"{endpoint}/openai/v1/videos/{job_id}/content?api-version={api_version}"
    content = http_bytes(video_url)

    out = os.path.abspath(os.path.expanduser(args.out))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "wb") as fh:
        fh.write(content)

    size_kb = os.path.getsize(out) // 1024
    print(f"OK: saved {args.width}x{args.height} {args.seconds}s video -> {out} ({size_kb} KB)")


if __name__ == "__main__":
    main(sys.argv[1:])
