"""Explain a queued task using current permissions and reported Runner capabilities."""
from datetime import timedelta

from django.utils import timezone

from . import catalog
from .models import AgentGroup, Attempt, Machine


def supports_node(machine, actions, spec, config, target=None, release=None):
    action = config.get("action", spec.get("action"))
    profile = config.get("profile")
    capability = machine.capabilities.get(action, {})
    if release:
        if not capability.get("verified_run"):
            return False
        if spec["kind"] == "agent" and capability.get("repositories", {}).get(profile or "") != release["repository"]:
            return False
        if spec["kind"] == "job" and capability.get("driver") != "pipeline":
            return False
    return (machine.pool == config.get("pool", spec.get("pool"))
            and (not target or machine.name == target)
            and action in actions and set(spec.get("labels", [])) <= set(machine.labels)
            and (not profile or profile in machine.capabilities.get(action, {}).get("profiles", [])))


def supports_shared_flow(machine, actions, task):
    return all(supports_node(machine, actions, spec, task.bindings.get(name, {}),
                             task.bindings.get("__machine__") or spec.get("machine"), task.workflow.definition.get("release"))
               for name, spec in task.workflow.definition["nodes"].items() if spec["kind"] != "human")


def preview(flow, project, bindings):
    machines = list(Machine.objects.filter(project=project, enabled=True, draining=False,
                    last_seen__gte=timezone.now() - timedelta(seconds=90)).order_by("name"))
    rows = []
    common = None
    for name, spec in flow.definition["nodes"].items():
        row = {"name": name, "success": spec["success"], "failure": spec["failure"]}
        rows.append(row)
        if spec["kind"] == "human":
            row["executor"] = "人工处理"
            continue
        config = bindings.get(name, {})
        pool = config.get("pool", spec.get("pool"))
        action = config.get("action", spec.get("action"))
        target = bindings.get("__machine__") or spec.get("machine")
        matches = {m.name for m in machines if supports_node(m, m.capabilities, spec, config, target, flow.definition.get("release"))}
        row.update(executor=config.get("name") or ("Agent CLI" if spec["kind"] == "agent" else "脚本"),
                   pool=pool, action=action, machines=sorted(matches))
        common = matches if common is None else common & matches
    return {"rows": rows, "shared": flow.definition.get("shared_workspace") and common is not None,
            "common": sorted(common or ()), "start": flow.definition["start"]}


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
        needs_shared = task.workflow.definition.get("shared_workspace") and not task.attempt_set.filter(machine__isnull=False).exists()
        for machine in machines:
            reason = []
            if not machine.enabled or machine.draining:
                reason.append("停用 / 排空")
            capability = machine.capabilities.get(job.action, {})
            if ((job.config.get("verify_access") and not capability.get("access_probe"))
                    or (task.workflow.definition.get("release") and not capability.get("verified_run"))):
                reason.append("需要升级 Runner 并重新上报能力")
            if not machine.last_seen or timezone.now() - machine.last_seen > timedelta(seconds=90):
                reason.append("离线")
            if job.action not in machine.capabilities:
                reason.append(f"未上报动作 {job.action}")
            elif job.config.get("profile") and job.config["profile"] not in machine.capabilities[job.action].get("profiles", []):
                reason.append("缺少运行配置 " + job.config["profile"])
            labels = task.workflow.definition["nodes"][job.node].get("labels", [])
            if not set(labels) <= set(machine.labels):
                reason.append("机器标签不匹配")
            if needs_shared and not reason and not supports_shared_flow(machine, machine.capabilities, task):
                reason.append("共享工程需要此机器支持后续自动节点，请在执行预览中核对动作与标签")
            if Attempt.objects.filter(machine=machine, status="running").count() >= machine.slots:
                reason.append("槽位已满")
            if reason:
                issues.append(machine.name + "：" + "；".join(reason))
            else:
                ready = True
        if ready:
            issues.append("已有匹配机器，等待 Runner 下一次领取。")
    return issues
