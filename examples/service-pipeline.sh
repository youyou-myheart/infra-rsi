#!/usr/bin/env bash
set -euo pipefail

# Runnable local example: deploy an HTTP service, check it, then clean it up.
# Replace these steps with your project's deployment and case commands.
mkdir -p reports
service_pid=""
cleanup() {
    rc=$?
    trap - EXIT
    if [[ -n "$service_pid" ]]; then
        kill "$service_pid" 2>/dev/null || true
        wait "$service_pid" 2>/dev/null || true
    fi
    printf 'cleanup complete\n' > reports/cleanup.log
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' TERM INT

echo '[deploy] starting local service'
rm -f service.port
python3 -u - <<'SERVICE' > reports/service.log 2>&1 &
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ready")

server = HTTPServer(("127.0.0.1", 0), Handler)
Path("service.port").write_text(str(server.server_port))
server.serve_forever()
SERVICE
service_pid=$!

echo '[ready] waiting for the service'
for ((i=0; i<100; i++)); do
    [[ -s service.port ]] && break
    kill -0 "$service_pid"
    sleep 0.05
done
[[ -s service.port ]]

echo '[cases] running HTTP smoke case'
python3 - <<'CASES' 2>&1 | tee reports/cases.log
import json
import os
from pathlib import Path
from urllib.request import urlopen

inputs = json.loads(os.environ["RSI_INPUTS_JSON"])
port = int(Path("service.port").read_text())
with urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
    assert response.status == 200 and response.read() == b"ready"
report = {"suite": inputs.get("suite", "smoke"), "passed": 1, "failed": 0}
Path("reports/results.json").write_text(json.dumps(report))
print(json.dumps(report))
CASES
echo '[done] all cases passed'
