"""Machine-local Git integration, versioned release directories and paired benchmarks."""
import fcntl
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                   stderr=subprocess.STDOUT, timeout=90).strip()


def commit(repo, value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ValueError("发布输入须为完整 Git 提交 ID")
    if git(repo, "rev-parse", value + "^{commit}") != value:
        raise ValueError("提交不存在")
    return value


def checkout(repo, revision, directory):
    # A local clone isolates indexes, hooks and writable refs between tasks.
    subprocess.run(["git", "clone", "--no-local", "--no-checkout", "--", str(repo), str(directory)],
                   capture_output=True, check=True, timeout=90)
    git(directory, "checkout", "--detach", revision)


def write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(obj, stream)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def deployment(spec, job, repo, baseline, candidate):
    root = Path(spec["root"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = root / "current"
        before = os.readlink(current) if current.is_symlink() else None
        identity = f"{job['task']}-{job.get('cycle', 0)}"
        journal = root / f"task-{identity}.json"
        record = json.loads(journal.read_text()) if journal.exists() else None
        if record and (record.get("baseline"), record.get("candidate")) != (baseline, candidate):
            raise ValueError("本轮发布输入与已有记录不同")
        if spec["driver"] == "rollback":
            if not record:
                return "该任务尚未部署"
            if before == record["before"]:
                return "已恢复"
            if before != record["after"]:
                raise ValueError("当前部署已被后续变更替换")
            dest = record["before"]
        else:
            dest = f"release-{identity}-{candidate}"
            if before == dest and record and record["after"] == dest:
                return dest
            if before and git(current.resolve(), "rev-parse", "HEAD") != baseline:
                raise ValueError("实装版本与冻结基线不符")
            if record and before != record["before"]:
                raise ValueError("发布前版本不匹配")
            if not (root / dest).exists():
                with tempfile.TemporaryDirectory(dir=root) as tmp:
                    stage = Path(tmp) / "tree"
                    checkout(repo, candidate, stage)
                    stage.rename(root / dest)
            write_json(journal, {"before": before, "after": dest, "baseline": baseline, "candidate": candidate})
        if dest is None:
            current.unlink(missing_ok=True)
        else:
            link = root / ".switch"
            link.unlink(missing_ok=True)
            link.symlink_to(dest)
            link.replace(current)
        return json.dumps({"previous": before, "current": dest})


def integrate(spec, job, repo, before, candidate):
    if git(repo, "rev-parse", "--is-bare-repository") != "true":
        raise ValueError("合入动作要求专用 bare 集成仓库")
    branch = "refs/heads/" + spec["branch"]
    guard = f"refs/rsi/tasks/{job['task']}/{job.get('cycle', 0)}/merged"
    reverted_guard = guard.rsplit("/", 1)[0] + "/reverted"
    def read_ref(ref):
        result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
                                capture_output=True, text=True, timeout=15)
        if result.returncode not in (0, 1):
            raise ValueError("无法读取合入记录")
        return result.stdout.strip() if result.returncode == 0 else None
    merged, reverted = read_ref(guard), read_ref(reverted_guard)
    if spec["driver"] == "merge":
        if reverted:
            raise ValueError("本轮已回退，请创建新一轮")
        if merged:
            if merged != candidate or git(repo, "rev-parse", branch) != candidate:
                raise ValueError("合入记录或当前分支不匹配，需人工核对")
            return candidate
        # A candidate must incorporate the reviewed base before fast-forward.
        git(repo, "merge-base", "--is-ancestor", before, candidate)
        commands = f"update {branch} {candidate} {before}\ncreate {guard} {candidate}\n"
    else:
        if reverted:
            if merged != candidate or git(repo, "rev-parse", branch) != reverted:
                raise ValueError("回退后分支已改变，需人工核对")
            return reverted
        if merged != candidate:
            raise ValueError("缺少本任务的合入记录")
        reverted = git(repo, "commit-tree", git(repo, "rev-parse", before + "^{tree}"), "-p", candidate,
                       "-m", f"Revert RSI task {job['task']}")
        commands = f"update {branch} {reverted} {candidate}\ncreate {reverted_guard} {reverted}\n"
    subprocess.run(["git", "-C", str(repo), "update-ref", "--stdin"], input=commands,
                   text=True, capture_output=True, check=True, timeout=15)
    return git(repo, "rev-parse", branch)


def execute(spec, job):
    repo = Path(spec["repo"]).resolve()
    plan = job["inputs"].get("experiment", job["inputs"])
    before, after = (commit(repo, plan[k]) for k in ("baseline", "candidate"))
    kind = spec["driver"]
    if kind in ("deploy", "rollback"):
        return deployment(spec, job, repo, before, after)
    if kind in ("merge", "revert"):
        return integrate(spec, job, repo, before, after)
    policy = plan["policy"]
    groups = {}
    with tempfile.TemporaryDirectory() as tmp:
        dirs = [Path(tmp) / name for name in ("baseline", "candidate")]
        for rev, directory in zip((before, after), dirs):
            checkout(repo, rev, directory)
        for group in policy["groups"]:
            rows = []
            for sample in range(policy["samples"]):
                values = []
                for directory in dirs:
                    p = subprocess.run(spec["benchmark"], cwd=directory, capture_output=True, text=True,
                                       input=json.dumps({"group": group, "sample": sample}),
                                       timeout=spec.get("sample_timeout", 60), check=True)
                    values.append(json.loads(p.stdout))
                rows.append({"before": values[0]["value"], "after": values[1]["value"],
                             "checks_ok": all(v["checks_ok"] is True for v in values)})
            groups[group] = rows
    return json.dumps({"baseline": before, "candidate": after, "groups": groups})


if __name__ == "__main__":
    import sys
    job = json.load(sys.stdin)
    print(execute(json.loads(sys.argv[1]), job))
