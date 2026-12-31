"""Explain a queued task using current permissions and reported Runner capabilities."""
from datetime import timedelta

from django.utils import timezone

from . import catalog
from .models import AgentGroup, Attempt, Machine


def explain(task):
    job = task.attempt_set.filter(status="queued").order_by("-sequence").first()
    if not job:
        return []
    issues = []
    actor = task.requested_by
    if actor and (not actor.is_active or (task.project_id and not actor.is_superuser and not actor.groups.filter(pk=task.project_id).exists())):
        issues.append("任务创建者已停用或已离开工作区。")
    if job.agent_id:
        if not job.agent.enabled or not actor or not catalog.agents(actor).filter(pk=job.agent_id).exists():
            issues.append("Agent 已停用或任务创建者不再有使用权限。")
        if job.config.get("group") and not AgentGroup.objects.filter(pk=job.config["group"], enabled=True, members=job.agent).exists():
            issues.append("Agent 已离开所选组，或该组已停用。")
        if Attempt.objects.filter(agent=job.agent, status="running").count() >= job.agent.concurrency:
            issues.append("Agent 已达到并发上限，等待在途任务完成。")
    machines = Machine.objects.filter(project=task.project, pool=job.pool)
    if job.target:
        machines = machines.filter(name=job.target)
    if not machines.exists():
        issues.append(f"机器池 {job.pool} 尚无匹配机器，请注册 Runner。")
    else:
        ready = False
        for machine in machines:
            reason = []
            if not machine.enabled or machine.draining:
                reason.append("停用 / 排空")
            if not machine.last_seen or timezone.now() - machine.last_seen > timedelta(seconds=90):
                reason.append("离线")
            if job.action not in machine.capabilities:
                reason.append(f"未上报动作 {job.action}")
            elif job.config.get("profile") and job.config["profile"] not in machine.capabilities[job.action].get("profiles", []):
                reason.append("缺少运行配置 " + job.config["profile"])
            labels = task.workflow.definition["nodes"][job.node].get("labels", [])
            if not set(labels) <= set(machine.labels):
                reason.append("机器标签不匹配")
            if Attempt.objects.filter(machine=machine, status="running").count() >= machine.slots:
                reason.append("槽位已满")
            if reason:
                issues.append(machine.name + "：" + "；".join(reason))
            else:
                ready = True
        if ready:
            issues.append("已有匹配机器，等待 Runner 下一次领取。")
    return issues
