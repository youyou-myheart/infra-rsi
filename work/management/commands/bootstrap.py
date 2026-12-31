from django.core.management.base import BaseCommand

from work.models import Workflow


class Command(BaseCommand):
    help = "Create starter workflow versions"

    def handle(self, *args, **options):
        for name, nodes in [
            ("机器验证", {"验证": {"kind": "job", "pool": "dev", "action": "check", "success": "验收", "failure": "failed"},
                        "验收": {"kind": "human", "success": "done", "failure": "验证"}}),
            ("选区复核", {"回答": {"kind": "agent", "pool": "dev", "action": "review", "success": "done", "failure": "failed"}})
        ]:
            Workflow.objects.get_or_create(name=name, version=1,
                                           defaults={"definition": {"start": next(iter(nodes)), "nodes": nodes}})
        def job(action, success, failure, **extra):
            return {"kind": "job", "action": action, "pool": "release",
                    "success": success, "failure": failure, **extra}

        nodes = {
            "评审": {"kind": "human", "success": "合入", "failure": "failed"},
            "合入": job("merge", "灰度", "failed"),
            "灰度": job("canary", "对照评估", "恢复灰度"),
            "对照评估": job("benchmark", "扩批", "恢复灰度", evaluate=True),
            "扩批": job("expand", "验收", "恢复扩批"),
            "验收": {"kind": "human", "success": "done", "failure": "恢复扩批"},
            "恢复扩批": job("undo-expand", "恢复灰度", "恢复核对", same_machine_as="扩批"),
            "恢复灰度": job("undo-canary", "回退代码", "恢复核对", same_machine_as="灰度"),
            "回退代码": job("revert", "failed", "恢复核对", same_machine_as="合入"),
            "恢复核对": {"kind": "human", "success": "failed", "failure": "恢复扩批"},
        }
        Workflow.objects.get_or_create(name="基础设施灰度实验", version=1, defaults={"definition": {
            "required": ["experiment"], "start": "评审", "nodes": nodes}})
