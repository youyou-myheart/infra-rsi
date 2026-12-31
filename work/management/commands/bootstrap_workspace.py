from django.contrib.auth import get_user_model
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError

from work.models import Agent, Automation, Skill, Workflow


class Command(BaseCommand):
    help = "Create an owned starter Agent, Skill, workflow and paused automation"

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, username, **options):
        try:
            user = get_user_model().objects.get(username=username, is_staff=True, is_active=True)
        except get_user_model().DoesNotExist:
            raise CommandError("需要一个已启用的 staff 用户")
        project = user.groups.first()
        skill, _ = Skill.objects.get_or_create(creator=user, name="证据复核指南", version=1, defaults={
            "project": project, "description": "核对事实、输出证据和可采纳建议",
            "content": "先核对任务中提供的证据。区分已验证事实与待验证假设；不要把推测写成执行结果。\n"
                       "需要修改文档时，返回 JSON：answer 说明结论，evidence 列出证据，replacement 给出建议文字或 null。"})
        agent, created = Agent.objects.get_or_create(creator=user, name="基础架构复核 Agent", defaults={
            "project": project, "description": "检查变更与执行证据，给出可采纳的修改建议", "pool": "dev", "action": "review",
            "instructions": "依据任务文档与上游执行结果复核。遇到缺失权限、证据不足或有歧义的要求时，明确列出需要人确认的事项。"})
        if created:
            agent.skills.add(skill)
        name = f"协作复核 · {username}"
        flow, _ = Workflow.objects.get_or_create(name=name, version=1, defaults={"creator": user, "project": project,
            "description": "Agent 分析后交由人验收，可退回重试", "initial_text": "目标：\n\n已有证据：\n\n完成条件：",
            "definition": {"start": "分析", "budget": 8, "nodes": {
                "分析": {"kind": "agent", "agent": agent.pk, "success": "验收", "failure": "failed"},
                "验收": {"kind": "human", "success": "done", "failure": "分析"}}}})
        Automation.objects.get_or_create(creator=user, name="每日基础架构巡检", defaults={"project": project,
            "workflow": flow, "title": "基础架构巡检", "kind": "interval", "interval_minutes": 1440,
            "daily_limit": 1, "enabled": False, "text": "检查已有证据，列出异常与待验证项。"})
        script = (Path(__file__).resolve().parents[3] / "examples/service-pipeline.sh").read_text()
        Workflow.objects.get_or_create(name=f"服务部署与 case · {username}", version=1, defaults={"creator": user, "project": project,
            "description": "脚本示例：启动本地 HTTP 服务、运行 smoke case 并清理；可复制后替换为真实部署命令。",
            "initial_text": "部署服务并运行流水线 case，收集测试报告和清理记录。", "definition": {
                "mode": "script", "start": "流水线", "budget": 3,
                "fields": {"suite": {"type": "text", "label": "Case 集", "default": "smoke"}},
                "nodes": {"流水线": {"kind": "job", "pool": "dev", "action": "pipeline", "timeout": 120,
                    "decision": "human", "success": "done", "failure": "failed", "settings": {"pipeline": {
                        "script": script, "artifacts": ["reports/results.json", "reports/cases.log", "reports/cleanup.log"]}}}}}})
        self.stdout.write("已创建起步配置；自动化保持停用。请配置真实 Runner 后使用。")
