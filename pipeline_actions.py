"""Execute a published template script in a Runner workspace."""
import json
import os
from pathlib import Path, PurePosixPath
import signal
import subprocess
import sys
import tempfile


def validate_script(script):
    if not isinstance(script, str) or not script.strip() or len(script) > 65536 or "\0" in script:
        raise ValueError("脚本不能为空、包含 NUL 或超过 65536 字符")
    result = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True, timeout=5)
    if result.returncode:
        raise ValueError("Bash 语法错误：" + result.stderr[:2000])
    return script


def validate_artifacts(paths):
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths) or len(paths) > 30:
        raise ValueError("产物须为最多 30 项的相对路径列表")
    cleaned = [p.strip() for p in paths if p.strip()]
    if any(PurePosixPath(p).is_absolute() or ".." in PurePosixPath(p).parts or "\0" in p for p in cleaned):
        raise ValueError("产物路径必须位于工作目录内")
    if len({PurePosixPath(p).name for p in cleaned}) != len(cleaned):
        raise ValueError("产物文件名不可重复")
    return cleaned


def main():
    job = json.load(sys.stdin)
    script = validate_script(job["settings"]["pipeline"]["script"])
    # The supervisor stays alive until Bash has run its termination/EXIT traps.
    signal.signal(signal.SIGTERM, lambda *_: None)
    with tempfile.TemporaryDirectory(prefix="rsi-pipeline-") as temp:
        root = Path(temp)
        source = root / "pipeline.sh"
        source.write_text(script)
        task = root / "task.json"
        task.write_text(json.dumps(job, ensure_ascii=False))
        env = {**os.environ, "RSI_TASK_FILE": str(task), "RSI_INPUTS_JSON": json.dumps(job["inputs"], ensure_ascii=False),
               "RSI_WORKSPACE": os.getcwd()}
        result = subprocess.run(["bash", "-e", "-u", "-o", "pipefail", str(source)], stdin=subprocess.DEVNULL, env=env)
        return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
