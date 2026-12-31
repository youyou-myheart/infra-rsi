"""Pull and run administrator-defined actions. One process per registered machine."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor

import cli_sessions
import pipeline_actions
import release_actions
import verified_run
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def post(url, token, operation, payload):
    request = Request(url.rstrip("/") + "/runner/" + operation + "/",
                      data=json.dumps(payload).encode(), headers={
                          "Content-Type": "application/json", "Authorization": "Bearer " + token})
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        return json.load(response)


BUILTINS = {"deploy", "rollback", "merge", "revert", "benchmark"}


def execute(action, job, state, call):
    spec = dict(cli_sessions.config(action))
    profile = job["settings"].get("profile")
    if profile:
        spec.update(spec["profiles"][profile])
    if job["settings"].get("model"):
        spec["model"] = job["settings"]["model"]
    pipeline = job["settings"].get("pipeline")
    if pipeline is not None and spec.get("driver") != "pipeline":
        raise ValueError("此 Runner 动作未启用 pipeline 驱动，不能执行模板脚本")
    if spec.get("driver") == "pipeline" and not (job.get("release") and job["settings"].get("release_step")):
        if not isinstance(pipeline, dict):
            raise ValueError("缺少脚本流水线配置")
        pipeline_actions.validate_script(pipeline.get("script"))
        artifacts = list(dict.fromkeys([*spec.get("artifacts", []), *pipeline.get("artifacts", [])]))
        spec["artifacts"] = pipeline_actions.validate_artifacts(artifacts)
    workspace = (state / "workspaces" / str(job["workspace"])).resolve()
    workspace.parent.mkdir(parents=True, exist_ok=True)
    if job.get("legacy_access") and not workspace.is_dir():
        return 125, "原任务工作目录缺失，请先核对现场"
    verified = job.get("release") is not None
    if verified:
        root = state / "releases" / f"task-{job['task']}"
        verified_run.prepare(spec.get("repo"), workspace, root, job)
    elif not workspace.exists():
        if spec.get("repo") and spec.get("driver") not in BUILTINS:
            repo = Path(spec["repo"]).resolve()
            ref = job["inputs"].get("commit") or spec.get("ref", "HEAD")
            revision = release_actions.git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
            release_actions.git(repo, "worktree", "add", "--detach", str(workspace), revision)
        else:
            workspace.mkdir()
    if verified and job["settings"].get("release_step"):
        if spec.get("driver") != "pipeline":
            raise ValueError("固定候选发布需要 pipeline 动作")
        spec = {"driver": "command", "argv": [sys.executable, str(Path(verified_run.__file__).resolve()), str(root)], "pipeline": True}
    elif spec.get("driver") in BUILTINS:
        script = str(Path(__file__).with_name("release_actions.py").resolve())
        spec = {"driver": "command", "argv": [sys.executable, script, json.dumps(spec)]}
    elif spec.get("driver") == "pipeline":
        script = str(Path(__file__).with_name("pipeline_actions.py").resolve())
        spec = {**spec, "driver": "command", "argv": [sys.executable, script], "pipeline": True}
    model_cli = spec.get("driver") in ("codex", "claude", "trae")
    def clean_head():
        if model_cli and (workspace / ".git").exists() and not release_actions.git(workspace, "status", "--porcelain", "--untracked-files=all"):
            return release_actions.git(workspace, "rev-parse", "HEAD")
        return None
    before = clean_head()
    if job.get("verify_access"):
        if not model_cli or not before or (job.get("expected_head") and before != job["expected_head"]) or (job.get("legacy_access") and (not spec.get("repo") or
                before != release_actions.git(spec["repo"], "rev-parse", "--verify", "--end-of-options",
                                              job["inputs"].get("commit", spec.get("ref", "HEAD")) + "^{commit}"))):
            return 125, "原任务工作目录或基线无法确认，请先核对现场。"
        with tempfile.TemporaryDirectory() as directory:
            probe = {**job, "context": "Only reply RSI_AGENT_OK", "resume": "", "messages": [],
                     "prior_results": [], "agent": {}, "inputs": {}, "settings": {}}
            def probe_pulse(op, data):
                if op != "pulse":
                    return {}
                ack = call("pulse", {"id":job["id"], "events":[]})
                return {"cancel":ack["cancel"], "messages":[]}
            code, output = cli_sessions.run({**spec, "sandbox": "read-only"}, probe, Path(directory), probe_pulse)
        if code or output.strip() != "RSI_AGENT_OK":
            return 77, "RSI_ACCESS: " + (cli_sessions.access_error(output) or "模型验证未通过") + "\nHEAD " + before
    if verified and job["node"] == "代码审查":
        record = json.loads((root / f"cycle-{job['cycle']}.json").read_text())
        with tempfile.TemporaryDirectory(dir=root) as directory:
            review_tree = Path(directory) / "review"
            release_actions.checkout(root / "repository.git", record["candidate"], review_tree)
            review_spec = {**spec, "sandbox":"read-only", "review_cache":str(Path(directory) / "bytecode")}
            code, output = cli_sessions.run(review_spec, job, review_tree, call)
    else:
        code, output = cli_sessions.run(spec, job, workspace, call)
    if code and model_cli and (workspace / ".git").exists() and cli_sessions.access_error(output):
        if before and clean_head() == before:
            return 77, "RSI_ACCESS: " + cli_sessions.access_error(output) + "\nHEAD " + before
        return 125, "模型认证失败，工程目录存在改动或无法核实，请先核对现场。"
    if not code and spec.get("driver") in ("codex", "claude", "trae"):
        try:
            response = json.loads(output)
        except ValueError:
            response = None
        if isinstance(response, dict):
            for index, msg in enumerate(response.get("messages", []), 1):
                call("message", {"id": job["id"], "sequence": index, "thread": msg["thread"],
                                 "text": msg["text"], "to": msg.get("to", "")})
    if spec.get("repo") and (workspace / ".git").exists():
        release_actions.git(workspace, "add", "-N", "--", ".")
        patch = subprocess.check_output(["git", "-C", str(workspace), "diff", "--binary", "HEAD"])
        if patch and len(patch) <= 1024 * 1024:
            call("artifact", {"id": job["id"], "name": "changes.patch",
                              "content": base64.b64encode(patch).decode()})
    for name in spec.get("artifacts", []):
        if code == 130 and spec.get("pipeline"):
            break
        path = (workspace / name).resolve()
        if code and spec.get("pipeline") and not path.exists():
            continue
        if not path.is_relative_to(workspace) or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError(f"制品缺失、越界或过大：{name}")
        call("artifact", {"id": job["id"], "name": path.name, "content": base64.b64encode(path.read_bytes()).decode()})
    return code, output


def run_once(url, token, actions, receipt):
    inflight = receipt.with_suffix(".inflight")
    if receipt.exists():
        result = json.loads(receipt.read_text())
    elif inflight.exists():
        job = json.loads(inflight.read_text())
        result = {"id": job["id"], "code": 125,
                  "output": "Runner 在上次执行期间退出；外部操作状态未知，请核对部署和 Git 记录后恢复。"}
        release_actions.write_json(receipt, result)
    else:
        caps = cli_sessions.capabilities(actions)
        for name, cap in caps.items():
            cap["verified_run"] = True
            cap["access_probe"] = True
            spec = cli_sessions.config(actions[name])
            cap["repositories"] = {profile: Path(config.get("repo") or spec.get("repo") or "").name.removesuffix(".git")
                                   for profile, config in {"":{}, **spec.get("profiles", {})}.items()}
        for name, action in actions.items():
            if cli_sessions.config(action).get("driver") in BUILTINS:
                caps[name] = {"driver": action["driver"], "resume": False, "steer": False}
        job = post(url, token, "claim", {"actions": list(caps), "capabilities": caps})["job"]
        if not job:
            return False
        release_actions.write_json(inflight, {"id": job["id"], "task": job["task"], "node": job["node"]})
        def call(operation, data):
            return post(url, token, operation, data)
        try:
            code, output = execute(actions[job["action"]], job, receipt.parent, call)
        except URLError as exc:
            code, output = 125, f"运行状态须核对：{exc}"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            code = 125 if job.get("release") or job.get("verify_access") else 1
            output = str(exc)[:65000]
        result = {"id": job["id"], "code": code, "output": output}
        release_actions.write_json(receipt, result)
    post(url, token, "finish", result)
    inflight.unlink(missing_ok=True)
    receipt.unlink()
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--actions", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=Path(".runner"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.workers <= 64:
        parser.error("并发槽位须为 1 至 64")
    dest = urlsplit(args.url)
    if dest.scheme != "https" and (dest.scheme != "http" or dest.hostname not in ("localhost", "127.0.0.1", "::1")):
        parser.error("远端控制面需要 HTTPS")
    actions = json.loads(args.actions.read_text())
    for name, action in actions.items():
        spec = cli_sessions.config(action)
        driver = spec.get("driver", "command")
        if driver not in BUILTINS | {"command", "stdio", "codex", "claude", "trae", "pipeline"}:
            parser.error(f"未知驱动：{name}")
        if driver in ("command", "stdio") and not (isinstance(spec.get("argv"), list) and spec["argv"]
                and all(isinstance(v, str) and v for v in spec["argv"])):
            parser.error(f"动作参数无效：{name}")
    os.umask(0o077)
    args.state.mkdir(parents=True, exist_ok=True)
    def worker(slot):
        receipt = args.state / ("result.json" if slot == 0 else f"result-{slot}.json")
        while True:
            try:
                worked = run_once(args.url, os.environ["RSI_RUNNER_TOKEN"], actions, receipt)
            except (URLError, TimeoutError) as exc:
                if args.once:
                    raise
                print(f"控制面请求失败：{exc}", file=sys.stderr, flush=True)
                worked = False
            if args.once:
                return
            if not worked:
                time.sleep(3)

    with (args.state / "lock").open("a") as lock, ThreadPoolExecutor(args.workers) as pool:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        list(pool.map(worker, range(args.workers)))


if __name__ == "__main__":
    main()
