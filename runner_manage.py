"""Local Runner diagnostics, user service installation and verified bundle upgrades."""
import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import cli_sessions


def diagnose(root):
    issues = []
    try:
        actions = json.loads((root / "actions.json").read_text())
        if not isinstance(actions, dict) or not actions:
            raise ValueError("actions.json 必须包含动作")
        for name, action in actions.items():
            spec = cli_sessions.config(action)
            executable = spec.get("argv", [spec.get("driver", "")])[0]
            if spec.get("driver") in ("trae", "codex", "claude", "command", "stdio") and not shutil.which(executable):
                issues.append(f"{name}: 找不到命令 {executable}")
            if spec.get("repo") and not Path(spec["repo"]).is_dir():
                issues.append(f"{name}: 仓库目录不存在")
        dest = urlsplit((root / "control-url").read_text().strip())
        if dest.scheme != "https" and not (dest.scheme == "http" and dest.hostname in ("localhost", "127.0.0.1", "::1")):
            issues.append("远端控制面必须 HTTPS")
        token = root / "machine-token"
        if not token.read_text().strip():
            issues.append("机器令牌为空")
        if token.stat().st_mode & 0o077:
            issues.append("机器令牌权限应为 600")
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        issues.append(str(exc))
    print(json.dumps({"ready": not issues, "issues": issues, "python": sys.version.split()[0]}, ensure_ascii=False))
    return not issues


def install_service(root):
    if not diagnose(root):
        raise ValueError("请先修复诊断问题")
    if sys.platform == "darwin":
        path = Path.home() / "Library/LaunchAgents/local.infra-rsi.runner.plist"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise ValueError("服务已安装；先使用 launchctl bootout 停止旧服务")
        path.write_bytes(plistlib.dumps({"Label": "local.infra-rsi.runner", "ProgramArguments": ["/bin/bash", str(root / "run.sh")],
            "WorkingDirectory": str(root), "RunAtLoad": True, "KeepAlive": True,
            "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            "StandardOutPath": str(root / "runner.log"), "StandardErrorPath": str(root / "runner-error.log")}))
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], check=True)
    elif sys.platform.startswith("linux"):
        path = Path.home() / ".config/systemd/user/infra-rsi-runner.service"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise ValueError("服务已安装；请先停止旧服务后升级")
        quoted = str(root).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        path.write_text(f'[Unit]\nDescription=Infra RSI Runner\nAfter=network-online.target\n[Service]\nWorkingDirectory="{quoted}"\nExecStart=/bin/bash "{quoted}/run.sh"\nRestart=on-failure\nRestartSec=5\nUMask=0077\n[Install]\nWantedBy=default.target\n')
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", "infra-rsi-runner"], check=True)
    else:
        raise ValueError("仅支持 Linux 和 macOS 用户服务")
    print("Runner 用户服务已启动。")


def upgrade(root, archive):
    state = root / ".state"
    state.mkdir(exist_ok=True)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if list(state.glob("*.inflight")) or list(state.glob("result*.json")):
            raise ValueError("仍有待核对执行或未回传结果，暂不能升级")
        with zipfile.ZipFile(archive) as bundle:
            manifest = json.loads(bundle.read("rsi-runner/manifest.json"))
            allowed = {"runner.py", "runner_manage.py", "cli_sessions.py", "trae_session.py", "pipeline_actions.py", "release_actions.py", "verified_run.py", "run.sh", "install.sh", "README.txt", "actions.example.json", "pipeline.actions.example.json", "trae.actions.example.json"}
            if not isinstance(manifest, dict) or set(manifest) != allowed:
                raise ValueError("升级包文件清单不匹配")
            contents = {name: bundle.read("rsi-runner/" + name) for name in allowed}
            if any(hashlib.sha256(value).hexdigest() != manifest[name] for name, value in contents.items()):
                raise ValueError("升级包校验失败")
        backup = Path(tempfile.mkdtemp(prefix="upgrade-backup-", dir=root))
        for name in allowed:
            if (root / name).exists():
                shutil.copy2(root / name, backup / name)
        try:
            for name, value in contents.items():
                tmp = root / (name + ".upgrade")
                tmp.write_bytes(value)
                tmp.replace(root / name)
        except OSError:
            for name in allowed:
                if (backup / name).exists():
                    shutil.copy2(backup / name, root / name)
            raise
        print(f"升级完成；配置和令牌已保留。旧文件：{backup}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["diagnose", "install-service", "upgrade"])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--bundle", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.operation == "diagnose":
            sys.exit(0 if diagnose(args.root) else 1)
        elif args.operation == "install-service":
            install_service(args.root.resolve())
        elif not args.bundle:
            parser.error("upgrade 需要 --bundle")
        else:
            upgrade(args.root.resolve(), args.bundle)
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
