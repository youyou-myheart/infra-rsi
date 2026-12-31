"""Line-oriented adapters for administrator-installed coding CLIs."""
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=128)
def version(executable):
    path = shutil.which(executable)
    if not path:
        return None
    try:
        result = subprocess.run([path, "--version"], capture_output=True, timeout=4, text=True)
        return (result.stdout or result.stderr).strip()[:200]
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def config(action):
    return {"driver": "command", "argv": action} if isinstance(action, list) else action


def access_error(output):
    if "会员可使用 CLI" in output or "请升级权益" in output:
        return "账号权益不足"
    if any(term in output.lower() for term in ("invalid token", "unauthorized", "401 unauthorized")):
        return "需要重新登录"
    return ""


def capabilities(actions):
    result = {}
    for name, action in actions.items():
        spec = config(action)
        driver = spec.get("driver", "command")
        exe = "bash" if driver == "pipeline" else spec.get("argv", ["traecli" if driver == "trae" else driver])[0]
        if shutil.which(exe) or driver in {"deploy", "rollback", "merge", "revert", "benchmark"}:
            result[name] = {"driver": driver, "version": version(exe) if driver in ("codex", "claude", "trae") else None,
                            "profiles": list(spec.get("profiles", {})), "model": spec.get("model", ""),
                            "resume": driver in ("codex", "claude", "trae"), "steer": driver in ("codex", "claude", "stdio")}
    return result


def pump(stream, channel, events):
    try:
        for line in iter(lambda: stream.readline(65536), b""):
            events.put((channel, line.decode(errors="replace")))
    finally:
        events.put((channel, None))


def run(spec, job, cwd, call):
    driver = spec.get("driver", "command")
    is_agent = driver in ("claude", "codex", "trae")
    argv = list(spec.get("argv", ["traecli" if driver == "trae" else driver]))
    if driver == "trae":
        adapter = str(Path(__file__).with_name("trae_session.py").resolve())
        argv = [sys.executable, adapter, json.dumps({**spec, "argv": argv})]
    if driver == "codex":
        argv += ["app-server", "--listen", "stdio://"]
    if driver == "claude":
        argv += ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        if job.get("resume"):
            argv += ["--resume", job["resume"]]
        if spec.get("model"):
            argv += ["--model", spec["model"]]
    env = {k: v for k, v in os.environ.items() if k not in ("RSI_RUNNER_TOKEN", "RSI_SECRET_KEY")}
    if spec.get("review_cache"):
        env["PYTHONPYCACHEPREFIX"] = spec["review_cache"]
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, env=env, start_new_session=True)
    lines = queue.Queue(maxsize=1024)
    for channel in ("stdout", "stderr"):
        threading.Thread(target=pump, args=(getattr(proc, channel), channel, lines), daemon=True).start()

    def send(value):
        proc.stdin.write((json.dumps(value, ensure_ascii=False) + "\n").encode())
        proc.stdin.flush()

    def rpc(i, method, params):
        send({"id": i, "method": method, "params": params})

    def user_message(text):
        return {"type": "user", "message": {"role": "user", "content": text}}

    prompt = json.dumps(job, ensure_ascii=False)
    session, turn, final = "", "", None
    stdout, stderr = "", ""
    started = time.monotonic()
    heartbeat = started
    seq = 0
    cursor = max((m["id"] for m in job.get("messages", [])), default=0)
    pending = []
    open_streams = 2
    code = None
    try:
        if driver == "codex":
            rpc(1, "initialize", {"clientInfo": {"name": "infra-rsi", "version": "1"}})
        elif driver == "claude":
            send(user_message(prompt))
        else:
            send(job)
            if driver != "stdio":
                proc.stdin.close()
        while code is None:
            now = time.monotonic()
            if now - started > job["timeout"]:
                return 124, "执行超时"
            if now >= heartbeat or len(pending) >= 16:
                ack = call("pulse", {"id": job["id"], "session": session, "cursor": cursor, "events": pending})
                pending = []
                heartbeat = now + 1
                if ack["cancel"]:
                    return 130, "执行已取消或租约已失效"
                for msg in ack["messages"]:
                    text = msg["text"]
                    if driver == "claude":
                        send(user_message(text))
                    elif driver == "codex" and turn:
                        rpc(1000 + msg["id"], "turn/steer", {"threadId": session, "expectedTurnId": turn,
                                                              "input": [{"type": "text", "text": text}]})
                    elif driver == "stdio":
                        send({"message": msg})
                    else:
                        continue
                    cursor = msg["id"]
            try:
                channel, line = lines.get(timeout=.15)
            except queue.Empty:
                if not open_streams and proc.poll() is not None:
                    code = proc.returncode
                continue
            if line is None:
                open_streams -= 1
                continue
            seq += 1
            event = {"sequence": seq, "channel": channel, "text": line}
            pending.append(event)
            if channel == "stderr":
                stderr = (stderr + line)[-64000:]
                continue
            stdout = (stdout + line)[-64000:]
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if driver == "codex":
                params, result = msg.get("params", {}), msg.get("result", {})
                method = msg.get("method")
                if "error" in msg:
                    return 1, str(msg["error"])
                if msg.get("id") == 1 and "result" in msg:
                    send({"method": "initialized"})
                    options = {"cwd": str(cwd), "approvalPolicy": "never", "sandbox": spec.get("sandbox", "read-only")}
                    if spec.get("model"):
                        options["model"] = spec["model"]
                    if job.get("resume"):
                        options["threadId"] = job["resume"]
                    rpc(2, "thread/resume" if job.get("resume") else "thread/start", options)
                elif msg.get("id") == 2 and "result" in msg:
                    session = result["thread"]["id"]
                    rpc(3, "turn/start", {"threadId": session, "input": [{"type": "text", "text": prompt}]})
                elif msg.get("id") == 3 and "result" in msg:
                    turn = result["turn"]["id"]
                elif method == "item/completed":
                    item = params["item"]
                    if item["type"] == "agentMessage":
                        final = item.get("text", "")
                    else:
                        event["channel"] = "tool"
                elif method == "thread/tokenUsage/updated":
                    event["channel"] = "usage"
                elif method == "turn/completed":
                    code = 0 if params["turn"]["status"] == "completed" else 1
                elif method and "id" in msg:
                    send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported server request"}})
            elif driver in ("claude", "trae"):
                session = msg.get("session_id", session)
                if msg.get("type") == "result":
                    final = msg.get("result", "")
                    code = 1 if msg.get("is_error") else 0
                    event["channel"] = "usage"
            if msg.get("type") == "rsi.message" and driver in ("command", "stdio"):
                call("message", {"id": job["id"], "sequence": seq, "thread": msg["thread"],
                                 "text": msg["text"], "to": msg.get("to", "")})
        if pending or session:
            call("pulse", {"id": job["id"], "session": session, "cursor": cursor, "events": pending})
        if is_agent and code == 0 and final is None:
            return 1, "CLI 未返回完成事件"
        return code, (final if final is not None else (stderr if code and stderr else stdout))[-65000:]
    finally:
        if spec.get("pipeline"):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()
