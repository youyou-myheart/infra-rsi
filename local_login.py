"""Bounded official CLI login; credentials stay with the CLI's own account store."""
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit

HOSTS = {"trae": {"www.trae.cn", "trae.cn", "www.trae.ai", "trae.ai"},
         "codex": {"auth.openai.com", "chatgpt.com"}}


def official_url(text, provider):
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
    for candidate in re.findall(r'https://[^\s<>"\x1b]+', text):
        try:
            url = urlsplit(candidate)
            if url.hostname in HOSTS[provider] and not url.username and not url.password and url.port in (None, 443):
                return candidate
        except ValueError:
            continue
    return ""


def main(provider, cli, folder):
    if provider not in HOSTS:
        raise ValueError("Unsupported login provider")
    folder = Path(folder)
    os.umask(0o077)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "login.lock").open("a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        pipe = folder / "login-input"
        pipe.unlink(missing_ok=True)
        os.mkfifo(pipe, mode=0o600)
        def save(data):
            temp = folder / "login.tmp"
            temp.write_text(json.dumps(data))
            temp.replace(folder / "login.json")
        save({"phase": "waiting"})
        fd = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
        # The child's stdin must block while it waits for a pasted TRAE authorization code.
        os.set_blocking(fd, True)
        proc = None
        try:
            with (folder / "login.log").open("w") as log:
                proc = subprocess.Popen([cli, "login"] + (["--personal"] if provider == "trae" else []),
                    stdin=fd, stdout=log, stderr=log, start_new_session=True)
                deadline = time.monotonic() + 600
                while proc.poll() is None and time.monotonic() < deadline:
                    with (folder / "login.log").open("rb") as current:
                        current.seek(max(0, current.seek(0, 2) - 65536))
                        text = current.read().decode(errors="replace")
                    save({"phase": "waiting", "url": official_url(text, provider)})
                    time.sleep(.4)
                save({"phase": "complete" if proc.poll() == 0 else "ended"})
        finally:
            if proc and proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            os.close(fd)
            pipe.unlink(missing_ok=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
