"""Test and promote immutable Git candidates inside an isolated task repository."""
import json
import math
import operator
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from release_actions import checkout, commit, deployment, git, integrate, write_json


OPS = {"==": operator.eq, ">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt}


def conditions(text):
    rules = []
    for line in text.strip().splitlines():
        match = re.fullmatch(r"\s*([A-Za-z][A-Za-z0-9_]*)\s*(==|>=|<=|>|<)\s*(true|false|-?\d+(?:\.\d+)?)\s*", line)
        if not match:
            raise ValueError("条件每行填写一个，例如 head_ok == true 或 latency_ms <= 20")
        key, op, raw = match.groups()
        value = json.loads(raw)
        if isinstance(value, bool) and op != "==":
            raise ValueError("布尔值只支持 ==")
        rules.append((key, op, value))
    if not rules:
        raise ValueError("请填写验收条件")
    return rules


def passes(report, rules):
    results = []
    for key, op, target in rules:
        actual = report.get(key)
        if isinstance(target, bool):
            valid = isinstance(actual, bool)
        else:
            valid = type(actual) in (int, float) and math.isfinite(actual)
        if not valid:
            raise ValueError("测试报告字段缺失或类型不符：" + key)
        results.append(OPS[op](actual, target))
    return all(results)


def prepare(source, workspace, root, job):
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repository.git"
    if not repo.exists():
        if not source or job["node"] != "代码修改":
            raise ValueError("需要配置 Agent 动作的本机 Git 仓库")
        source = Path(source).resolve()
        if source.name.removesuffix(".git") != job["release"]["repository"]:
            raise ValueError("Runner Agent 仓库与模板指定的仓库名不同")
        revision = job["inputs"]["commit"]
        base = git(source, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            clone = Path(tmp) / "repository.git"
            subprocess.run(["git", "clone", "--bare", "--no-local", "--", str(source), str(clone)], check=True, capture_output=True)
            commit(clone, base)
            git(clone, "update-ref", f"refs/heads/rsi/task-{job['task']}", base, "0" * len(base))
            git(clone, "config", "user.name", "RSI Runner")
            git(clone, "config", "user.email", "runner@localhost")
            clone.rename(repo)
    ref = f"refs/heads/rsi/task-{job['task']}"
    record = root / f"cycle-{job['cycle']}.json"
    if not record.exists():
        if job["node"] != "代码修改":
            raise ValueError("缺少本轮基线记录")
        base = git(repo, "rev-parse", ref)
        if not workspace.exists():
            git(repo, "worktree", "add", "--detach", str(workspace), base)
        if git(workspace, "rev-parse", "HEAD") != base or git(workspace, "status", "--porcelain"):
            raise ValueError("新一轮工作区与基线不一致，请核对")
        write_json(record, {"baseline": base})
    return repo


def run(root, job, workspace):
    repo = root / "repository.git"
    path = root / f"cycle-{job['cycle']}.json"
    record = json.loads(path.read_text())
    base = record["baseline"]
    candidate = record.get("candidate")
    step = job["settings"]["release_step"]
    config = job["release"]
    branch = f"rsi/task-{job['task']}"
    stage = root / "deployment"
    if step == "freeze":
        if not candidate:
            if git(workspace, "rev-parse", "HEAD") != base:
                raise ValueError("Agent 改变了基线提交，请核对")
            git(workspace, "add", "-A")
            if not git(workspace, "diff", "--cached", "--name-only"):
                raise ValueError("本轮没有代码变更")
            git(workspace, "commit", "-qm", f"Task {job['task']} cycle {job['cycle']}")
            record["candidate"] = git(workspace, "rev-parse", "HEAD")
            git(repo, "update-ref", f"refs/heads/rsi/candidates/{job['task']}/{job['cycle']}",
                record["candidate"], "0" * len(base))
            write_json(path, record)
    elif step == "rollback":
        if git(repo, "rev-parse", "refs/heads/" + branch) != base:
            raise ValueError("目标分支已经改变，请人工核对")
        if candidate:
            deployment({"driver":"rollback", "root":stage}, job, repo, base, candidate)
        # This worktree belongs exclusively to this task's private clone.
        git(workspace, "checkout", "--detach", "--force", base)
        git(workspace, "clean", "-fdx")
    else:
        if not candidate or git(workspace, "rev-parse", "HEAD") != candidate or git(workspace, "status", "--porcelain"):
            raise ValueError("工作目录与已审查候选不一致")
        if step == "deploy":
            deployment({"driver":"deploy", "root":stage}, job, repo, base, candidate)
            record["deployed"] = candidate
        else:
            current = stage / "current"
            if record.get("deployed") != candidate or git(current, "rev-parse", "HEAD") != candidate or git(current, "status", "--porcelain"):
                raise ValueError("当前部署与候选版本不一致")
            if step == "test":
                if record.get("tested") == candidate:
                    return record
                with tempfile.TemporaryDirectory(dir=root) as tmp:
                    tree = Path(tmp) / "tree"
                    checkout(repo, candidate, tree)
                    with tempfile.TemporaryFile() as log:
                        env = {**os.environ, "PYTHONPYCACHEPREFIX": str(Path(tmp) / "bytecode")}
                        result = subprocess.run(["bash", "-eu", "-o", "pipefail", "-c", config["cases"]],
                                                cwd=tree, stdout=log, env=env)
                        log.seek(max(0, log.tell() - 32000))
                        tail = log.read().decode(errors="replace").strip()
                    if result.returncode:
                        print(tail[-2000:], file=sys.stderr)
                        sys.exit(1)
                    if git(tree, "rev-parse", "HEAD") != candidate or git(tree, "diff", "HEAD", "--name-only"):
                        raise ValueError("测试过程中受测源码发生变化")
                    report = json.loads(tail.splitlines()[-1])
                    if not isinstance(report, dict):
                        raise ValueError("测试命令最后一行须输出 JSON 对象")
                    record.update(tested=candidate, report=report,
                                  accepted=passes(report, conditions(config["accept"])),
                                  complete=passes(report, conditions(config["stop"])))
            elif step in ("accept", "merge", "goal"):
                if record.get("tested") != candidate:
                    raise ValueError("缺少对应候选的测试报告")
                if step == "merge":
                    if not record["accepted"]:
                        raise ValueError("本轮合入条件未达到")
                    record["merged"] = integrate({"driver":"merge", "branch":branch}, job, repo, base, candidate)
                elif step == "goal" and (record.get("merged") != candidate or git(repo, "rev-parse", "refs/heads/"+branch) != candidate):
                    raise ValueError("合入记录与分支不符")
                else:
                    return {**record, "decision": "success" if record["accepted" if step == "accept" else "complete"] else "failure"}
            else:
                raise ValueError("未知发布步骤")
        write_json(path, record)
    return record


if __name__ == "__main__":
    try:
        print(json.dumps(run(Path(sys.argv[1]), json.load(sys.stdin), Path.cwd()), ensure_ascii=False))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(125)
