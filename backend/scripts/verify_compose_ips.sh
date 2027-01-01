#!/bin/sh
# Run against a fresh Compose stack with UPLOAD_RATE_LIMIT=1/minute.
set -eu

# These containers have different source IPs on the proxy network. Each
# must reach validation once, then be throttled despite a changed header.
probe() {
    docker compose "$@" python - <<'PY'
from http.client import HTTPConnection
from socket import gethostbyname

web = gethostbyname("web")
for index, expected in enumerate((422, 429)):
    conn = HTTPConnection(web, 5173, timeout=10)
    conn.connect()
    source = conn.sock.getsockname()[0]
    conn.request("POST", "/api/upload", body=b"", headers={
        "X-Forwarded-For": f"192.0.2.{index+1}",
    })
    response = conn.getresponse()
    response.read()
    conn.close()
    if response.status != expected:
        raise SystemExit(f"{source}: expected {expected}, got {response.status}")
    print(f"{source}: HTTP {response.status}")
PY
}

probe exec -T api
probe run --rm --no-deps -T api
