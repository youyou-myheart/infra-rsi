import hashlib
import json
from pathlib import Path
import secrets
import shutil
import subprocess

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from work import engine
from work.models import Agent, Machine, Task, Workflow


class Command(BaseCommand):
    help = "Register this computer's installed TRAE CLI and create its Agent and workflow"

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--cli", default=shutil.which("traecli"))

    def handle(self, username, cli, **options):
        if not cli or not Path(cli).is_file():
            raise CommandError("未找到 traecli，请通过 --cli 指定已安装的 CLI")
        help_result = subprocess.run([cli, "--help"], capture_output=True, text=True, timeout=10)
        modern = "Run TRAE CLI non-interactively" in help_result.stdout
        if not modern and ("--print" not in help_result.stdout or "--json" not in help_result.stdout):
            raise CommandError("此适配器需要 TRAE CLI --print --json 协议；不同版本需要对应适配器")
        try:
            user = get_user_model().objects.get(username=username, is_staff=True, is_active=True)
        except get_user_model().DoesNotExist:
            raise CommandError("请选择已启用的 staff 用户")
        state = settings.BASE_DIR / ".runner" / "local-trae"
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_path = state / "token"
        actions_path = state / "actions.json"
        with transaction.atomic():
            project = user.groups.first()
            machine = Machine.objects.filter(name="本机 TRAE Runner").first()
            if machine and (machine.creator_id != user.pk or machine.project_id != getattr(project, "pk", None)):
                raise CommandError("已有同名机器属于其他创建者或项目")
            if machine:
                if not token_path.exists() or hashlib.sha256(token_path.read_text().strip().encode()).hexdigest() != machine.token_hash:
                    raise CommandError("本机令牌与注册信息不一致，请先核对，未自动轮换")
            else:
                token = secrets.token_urlsafe(32)
                machine = Machine.objects.create(name="本机 TRAE Runner", creator=user, project=project, pool="local-trae",
                    slots=1, labels=["macos", "local"], token_hash=hashlib.sha256(token.encode()).hexdigest())
                token_path.touch(mode=0o600, exist_ok=False)
                token_path.write_text(token)
            if not actions_path.exists():
                actions_path.touch(mode=0o600, exist_ok=False)
                actions_path.write_text(json.dumps({"trae": {"driver": "trae", "protocol": "exec" if modern else "legacy",
                    "argv": [str(Path(cli).absolute())]}}, indent=2))
            agent, _ = Agent.objects.get_or_create(creator=user, name="本机 TRAE", defaults={"project": project, "pool": machine.pool,
                "action": "trae", "shared": False, "description": "使用这台计算机已安装的 traecli，模型和登录由本机 CLI 配置。",
                "instructions": "根据任务对话、上游结果和 Skill 执行。明确区分已验证结果与待验证事项；不要猜测执行成功。"})
            flow, _ = Workflow.objects.get_or_create(name=f"本机 TRAE 对话 · {username}", version=1, defaults={"creator": user,
                "project": project, "description": "由本机 TRAE CLI 回复，可在任务里重试或续接会话。", "definition": {
                    "start": "TRAE 回复", "budget": 8, "nodes": {"TRAE 回复": {"kind": "agent", "agent": agent.pk,
                        "success": "done", "failure": "failed", "timeout": 60}}}})
            check = Task.objects.filter(requested_by=user, source="trae-connect-check").first()
            if check is None:
                check = engine.create_task(flow, "本机 TRAE CLI 接入验证",
                    "这是接入验证。不要调用任何工具，不要读取或修改文件。只回复 RSI_TRAE_OK。", user.username, project=project)
                check.source = "trae-connect-check"
                check.save(update_fields=["source"])
        self.stdout.write(json.dumps({"machine": machine.pk, "agent": agent.pk, "workflow": flow.pk, "check_task": check.pk,
                                      "actions": str(actions_path), "token_file": str(token_path)}, ensure_ascii=False))
