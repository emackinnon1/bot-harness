#!/bin/sh
set -eu

vnc_pid=""
web_pid=""
cleanup() {
    if [ -n "$web_pid" ]; then kill "$web_pid" 2>/dev/null || true; fi
    if [ -n "$vnc_pid" ]; then kill "$vnc_pid" 2>/dev/null || true; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

attempt=0
until xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 50 ]; then
        echo "Manual browser display failed to start" >&2
        exit 1
    fi
    sleep 0.1
done

x11vnc -display "$DISPLAY" -localhost -rfbport 5900 -nopw -forever -shared &
vnc_pid=$!
websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 &
web_pid=$!

python - <<'PY'
import socket
import time

for port in (5900, 6080):
    deadline = time.monotonic() + 10
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Manual browser viewer failed to start on port {port}") from None
            time.sleep(0.1)
PY

echo "Viewer: http://localhost:6080/vnc.html"
echo "Use an SSH tunnel; do not expose port 6080 to the network."
"$@"
kill -0 "$vnc_pid"
kill -0 "$web_pid"
