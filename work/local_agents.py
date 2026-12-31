"""Explicitly enabled control of administrator-installed local CLIs."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import engine
from .models import Agent, LocalConnection, Machine, Workflow

PROVIDERS = {"trae": ("TRAE CLI", "traecli"), "codex": ("Codex CLI", "codex")}


def permitted(user):
    return user.is_active and user.is_staff and user.username in settings.LOCAL_OPERATORS


def executable(provider):
    if provider not in PROVIDERS:
        raise ValidationError("请选择支持的 CLI")
    name = PROVIDERS[provider][1]
    found = shutil.which(name)
    if found:
        return found
    for folder in (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        candidate = folder / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def private_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(text)


def state(connection):
    if connection.legacy_state:
        return settings.BASE_DIR / ".runner/local-trae"
    return settings.BASE_DIR / ".runner/connections" / str(connection.pk)


def locked(path):
    if not path.exists():
        return False
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def checked_token(machine, folder):
    try:
        token = (folder / "token").read_text().strip()
    except OSError:
        raise ValidationError("本机 Runner 令牌缺失，请由管理员核对注册信息")
    if hashlib.sha256(token.encode()).hexdigest() != machine.token_hash:
        raise ValidationError("本机 Runner 令牌与注册信息不一致，未自动覆盖")
    return token


def connection_for(user, provider):
    return LocalConnection.objects.select_related("machine", "agent", "workflow", "probe").filter(
        owner=user, provider=provider).first()


@transaction.atomic
def connect(user, provider, name, project):
    cli = executable(provider)
    if not cli:
        raise ValidationError("未发现此 CLI，请先在运行控制面的电脑安装，再点击重新检测")
    existing = connection_for(user, provider)
    if existing:
        return existing
    # Adopt the earlier command-line setup without rotating its credential or changing its Agent.
    old = Machine.objects.filter(name="本机 TRAE Runner", creator=user).first() if provider == "trae" else None
    legacy = settings.BASE_DIR / ".runner/local-trae"
    if old:
        if old.project_id != getattr(project, "pk", None):
            raise ValidationError("已有本机 TRAE 属于其他项目，请选择原项目后接管")
        checked_token(old, legacy)
        agent = Agent.objects.filter(creator=user, pool=old.pool, action="trae", project=project).first()
        flow = Workflow.objects.filter(creator=user, name=f"本机 TRAE 对话 · {user.username}", version=1).first()
        if not agent or not flow or not any(n.get("agent") == agent.pk for n in flow.definition.get("nodes", {}).values()):
            raise ValidationError("已有机器的 Agent 或流程不匹配，请先核对原配置")
        return LocalConnection.objects.create(owner=user, provider=provider, machine=old, agent=agent,
                                              workflow=flow, legacy_state=True)
    help_result = subprocess.run([cli, "--help"], capture_output=True, text=True, timeout=10)
    if provider == "trae" and "Run TRAE CLI non-interactively" not in help_result.stdout:
        raise ValidationError("页面接管需要 TRAE CLI 2.0，请先升级本机 CLI")
    token = secrets.token_urlsafe(32)
    pool = f"local-{provider}-{user.pk}"
    machine = Machine.objects.create(name=f"本机 {PROVIDERS[provider][0]} Runner · {user.pk}", creator=user,
        project=project, pool=pool, labels=["local"], token_hash=hashlib.sha256(token.encode()).hexdigest())
    agent = Agent.objects.create(name=name or f"本机 {PROVIDERS[provider][0]}", creator=user, project=project,
        action=provider, pool=pool, shared=False, description="由本机 CLI 执行，登录和默认模型沿用 CLI 配置。",
        instructions="根据任务对话和 Skill 执行。明确区分已验证结果与待验证事项，不要猜测执行成功。")
    flow = Workflow.objects.create(name=f"本机 {PROVIDERS[provider][0]} 对话 · {user.pk}", version=1, creator=user,
        project=project, definition={"start": "Agent 回复", "budget": 8, "nodes": {"Agent 回复": {
            "kind": "agent", "agent": agent.pk, "success": "done", "failure": "failed", "timeout": 90}}})
    connection = LocalConnection.objects.create(owner=user, provider=provider, machine=machine, agent=agent, workflow=flow)
    private_write(state(connection) / "token", token)
    spec = {"driver": provider, "argv": [cli]}
    if provider == "trae":
        spec["protocol"] = "exec"
    private_write(state(connection) / "actions.json", json.dumps({provider: spec}))
    return connection


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("RSI_")}


def start(connection):
    folder = state(connection)
    token = checked_token(connection.machine, folder)
    dest = urlsplit(settings.LOCAL_RUNNER_URL)
    if dest.scheme not in ("http", "https") or dest.hostname not in ("localhost", "127.0.0.1", "::1") or dest.username:
        raise ValidationError("管理员需将 RSI_LOCAL_URL 配置为此控制面的本机地址")
    if not executable(connection.provider):
        raise ValidationError("本机 CLI 已不可用，请重新安装后连接")
    if connection.agent.pool != connection.machine.pool or connection.agent.action != connection.provider:
        raise ValidationError("Agent 的机器池或动作已改变，请先恢复本机接管配置")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "launch.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if not locked(folder / "lock"):
            private_write(folder / "runner.log", "")
            with (folder / "runner.log").open("ab") as log:
                proc = subprocess.Popen([sys.executable, str(settings.BASE_DIR / "runner.py"),
                    "--url", settings.LOCAL_RUNNER_URL, "--actions", str(folder / "actions.json"),
                    "--state", str(folder), "--workers", str(connection.machine.slots)],
                    env={**clean_env(), "RSI_RUNNER_TOKEN": token}, cwd=settings.BASE_DIR,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
                for _ in range(40):
                    if locked(folder / "lock"):
                        break
                    if proc.poll() is not None:
                        raise ValidationError("Runner 启动失败，请由管理员检查本机 Runner 日志")
                    time.sleep(.05)
                else:
                    raise ValidationError("Runner 正在启动，请稍后刷新状态再验证")
    connection.machine.enabled = True
    connection.machine.draining = False
    connection.machine.save(update_fields=["enabled", "draining"])


def check_login(connection):
    cli = executable(connection.provider)
    status = "未安装 CLI"
    if cli:
        try:
            result = subprocess.run([cli, "login", "status"], capture_output=True, text=True, timeout=5, env=clean_env())
            output = (result.stdout + result.stderr).lower()
            status = "已登录" if result.returncode == 0 else "未登录"
            if "unexpected argument" in output or "unknown" in output:
                status = "版本不支持登录检测"
        except (OSError, subprocess.TimeoutExpired):
            status = "检查超时或失败"
    connection.login_status = status
    connection.checked_at = timezone.now()
    connection.save(update_fields=["login_status", "checked_at"])


@transaction.atomic
def verify(connection):
    connection = LocalConnection.objects.select_for_update().select_related("machine", "workflow", "owner").get(pk=connection.pk)
    if not connection.machine.enabled or connection.machine.draining:
        raise ValidationError("请先恢复接管，再验证模型")
    if connection.probe_id:
        recent = connection.probe.attempt_set.order_by("-pk").first()
        if recent and recent.status in ("queued", "running"):
            return connection.probe
        created = connection.probe.revisions.order_by("pk").first()
        if created and timezone.now() - created.created < timedelta(seconds=15):
            raise ValidationError("刚刚已发起验证，请稍后再试")
    task = engine.create_task(connection.workflow, f"{connection.agent.name} · 接入验证",
        "这是接入验证。不要调用任何工具，不要读取或修改文件。只回复 RSI_AGENT_OK。",
        connection.owner.username, project=connection.machine.project)
    task.source = "local-agent-check"
    task.save(update_fields=["source"])
    connection.probe = task
    connection.save(update_fields=["probe"])
    return task


def probe_status(connection):
    if not connection.probe_id:
        return "尚未验证", "连接后会运行一次简短模型请求，结果会保留在对话中。"
    task = connection.probe
    attempt = task.attempt_set.order_by("-pk").first()
    output = attempt.output if attempt else ""
    if "会员可使用 CLI" in output or "请升级权益" in output:
        return "账号权益不足", "登录已配置，但当前账号没有 CLI 使用权益。请在官方账号开通权益或切换账号后重新验证。"
    if "401" in output or "invalid token" in output.lower() or "unauthorized" in output.lower():
        return "需要重新登录", "模型服务拒绝了当前认证。请通过官方登录重新授权，再验证。"
    if task.status == "done" and attempt and attempt.exit_code == 0 and "RSI_AGENT_OK" in output:
        return "验证通过", "已收到模型回复，可以用此 Agent 创建对话任务。"
    if task.status in ("queued", "running"):
        return "等待执行" if task.status == "queued" else "正在验证", "验证会产生一次模型请求；可打开验证对话查看执行过程。"
    if task.status == "done":
        return "回复需要核对", "模型请求完成，但没有返回预期验证文本，请查看验证对话。"
    return "验证未通过", "请打开验证对话查看具体原因；修复后点击重新验证。"


def begin_login(connection):
    cli = executable(connection.provider)
    if not cli:
        raise ValidationError("请先安装 CLI")
    folder = state(connection)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "login-launch.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if locked(folder / "login.lock"):
            return
        with open(os.devnull, "wb") as output:
            proc = subprocess.Popen([sys.executable, str(settings.BASE_DIR / "local_login.py"),
                connection.provider, cli, str(folder)], env=clean_env(), stdin=subprocess.DEVNULL,
                stdout=output, stderr=output, start_new_session=True)
        for _ in range(40):
            if locked(folder / "login.lock"):
                return
            if proc.poll() is not None:
                raise ValidationError("登录进程未能启动，请重新检查 CLI")
            time.sleep(.05)
        raise ValidationError("登录正在启动，请稍后刷新")


def login_info(connection):
    folder = state(connection)
    try:
        info = json.loads((folder / "login.json").read_text())
    except (OSError, ValueError):
        return {}
    if not locked(folder / "login.lock") and info.get("phase") == "waiting":
        info = {"phase": "ended"}
    return info


def submit_code(connection, code):
    if connection.provider != "trae" or not code or len(code) > 4000 or any(c.isspace() for c in code):
        raise ValidationError("请输入官方页面提供的完整授权码")
    if not locked(state(connection) / "login.lock"):
        raise ValidationError("登录会话已结束，请重新发起官方登录")
    try:
        fd = os.open(state(connection) / "login-input", os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, (code + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        raise ValidationError("登录进程尚未等待授权码，请稍后重试")
