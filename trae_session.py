"""Normalize TRAE CLI exec JSONL and legacy --print JSON into run events."""
import json
import subprocess
import sys
import tempfile
import uuid


def result(document):
    if not isinstance(document, dict):
        raise ValueError("TRAE CLI 返回的 JSON 不是对象")
    session = document.get("session_id", "")
    if document.get("error"):
        return {"type": "result", "session_id": session, "result": str(document["error"])[:12000], "is_error": True}
    states = document.get("agent_states")
    if not isinstance(states, list):
        raise ValueError("TRAE CLI 未返回 agent_states；当前适配器需要 --print --json 协议")
    answers = []
    for state in states:
        if not isinstance(state, dict):
            continue
        for message in state.get("messages", []):
            if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("tool_calls"):
                continue
            content = message.get("content", "")
            if isinstance(content, list):
                content = "\n".join(part["text"] for part in content
                                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))
            if isinstance(content, str) and content.strip():
                answers.append(content)
    if not answers:
        raise ValueError("TRAE CLI 未返回可展示的助手答复")
    return {"type": "result", "session_id": session, "result": answers[-1][-65000:], "is_error": False}


def run_exec(spec, job):
    argv = [*spec["argv"], "exec", "--json", "--skip-git-repo-check", "--sandbox", spec.get("sandbox", "workspace-write"),
            "--color", "never", "-c", 'approval_policy="never"']
    if spec.get("model"):
        argv += ["--model", spec["model"]]
    argv += ["resume", job["resume"], "-"] if job.get("resume") else ["-"]
    prompt = json.dumps(job, ensure_ascii=False)
    session, answer, failure, completed = "", "", "", False
    # Keep diagnostics local; the event stream is normalized before logging.
    with tempfile.TemporaryFile() as diagnostics:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics, text=True)
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "thread.started":
                    session = event.get("thread_id", "")
                    print(json.dumps({"type": "session", "session_id": session}), flush=True)
                elif kind == "item.completed":
                    item = event.get("item", {})
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                        answer = item["text"][-65000:]
                elif kind == "turn.completed":
                    completed = True
                elif kind in ("error", "turn.failed"):
                    error = event.get("error", {})
                    failure = str(error.get("message") if isinstance(error, dict) and error.get("message")
                                  else event.get("message", "TRAE CLI 执行失败"))[:12000]
            code = proc.wait()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdout.close()
        if not failure and (code or not completed or not answer):
            failure = f"TRAE CLI 未成功完成答复（退出码 {code}）"
        return {"type": "result", "session_id": session or job.get("resume", ""),
                "result": failure or answer, "is_error": bool(failure)}


def run_legacy(spec, job):
    if spec.get("model"):
        raise ValueError("本机 TRAE CLI 的模型由 CLI 配置决定，请将 Agent 模型留空")
    session = job.get("resume") or str(uuid.uuid4())
    argv = [*spec["argv"], "--print", "--json", "--query-timeout", f"{job['timeout']}s"]
    argv += ["--resume", session] if job.get("resume") else ["--session-id", session]
    prompt = json.dumps(job, ensure_ascii=False)
    if len(prompt.encode()) > 120000:
        raise ValueError("任务输入过大，请缩短对话或拆分子任务")
    # Only normalized results are emitted. Raw output contains CLI instructions
    # and tool configuration and must never be copied to platform run logs.
    process = subprocess.run([*argv, prompt], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    try:
        parsed = result(json.loads(process.stdout))
    except (ValueError, TypeError) as exc:
        parsed = {"type": "result", "result": f"TRAE CLI 响应解析失败：{exc}", "is_error": True}
    parsed["session_id"] = parsed.get("session_id") or session
    if process.returncode:
        parsed["is_error"] = True
        parsed["result"] = f"TRAE CLI 退出码 {process.returncode}：{parsed['result']}"
    return parsed


def main():
    spec = json.loads(sys.argv[1])
    job = json.load(sys.stdin)
    parsed = run_exec(spec, job) if spec.get("protocol") == "exec" else run_legacy(spec, job)
    print(json.dumps(parsed, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as exc:
        print(json.dumps({"type": "result", "is_error": True, "result": str(exc)}, ensure_ascii=False), flush=True)
