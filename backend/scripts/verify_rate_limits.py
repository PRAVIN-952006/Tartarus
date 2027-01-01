"""Exercise a fresh local test instance with one repeated PNG."""

import argparse
import time
from io import BytesIO

import httpx
from PIL import Image


def retry_delay(response, scope):
    delay = response.headers.get("Retry-After", "")
    if (
        response.status_code != 429
        or not delay.isascii()
        or not delay.isdigit()
        or int(delay) < 1
        or response.json().get("scope") != scope
    ):
        raise ValueError(
            f"Expected {scope} 429 and positive Retry-After, got {response.status_code}, {delay!r}"
        )
    print(f"PASS {scope} limit, retry after {delay}s")
    return int(delay)


def verify(client, uploads, reads):
    image = BytesIO()
    Image.new("RGB", (16, 16), "blue").save(image, "PNG")
    files = {"file": ("test.png", image.getvalue(), "image/png")}
    for _ in range(uploads):
        result = client.post("/api/upload", files=files).raise_for_status()
        submission = result.json()["submission_id"]
    upload_wait = retry_delay(client.post("/api/upload", files=files), "upload")
    path = f"/api/submissions/{submission}"
    for _ in range(reads):
        client.get(path).raise_for_status()
    read_wait = retry_delay(client.get(path), "reads")
    client.get("/api/health").raise_for_status()
    print("PASS independent reads and health check")
    time.sleep(max(upload_wait, read_wait))
    client.post("/api/upload", files=files).raise_for_status()
    print("PASS upload recovered")
    client.get(path).raise_for_status()
    print("PASS reads recovered")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--uploads", default=10, type=int)
    parser.add_argument("--reads", default=120, type=int)
    args = parser.parse_args()
    if args.uploads < 1 or args.reads < 1:
        parser.error("--uploads and --reads must be positive")
    try:
        with httpx.Client(base_url=args.base_url, timeout=10) as api:
            verify(api, args.uploads, args.reads)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise SystemExit(f"FAIL {exc}") from exc
