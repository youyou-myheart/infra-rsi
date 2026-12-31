"""Project scoping and execution snapshots shared by UI and scheduler."""
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q, Count

from .models import Agent, AgentGroup, Workflow


def scoped(user, queryset):
    if user.is_superuser:
        active = getattr(user, "active_workspace", None)
        return queryset.filter(project=active) if active else queryset
    groups = user.groups.all()
    active = getattr(user, "active_workspace", None)
    if active:
        return queryset.filter(project=active, project__in=groups)
    return queryset.filter(project__in=groups) if groups.exists() else queryset.filter(project=None)


def flows(user):
    accessible = scoped(user, Workflow.objects.all()).values("pk")
    return Workflow.objects.filter(Q(pk__in=accessible) | Q(project=None, creator=None))


def agents(user):
    rows = scoped(user, Agent.objects.all())
    if not user.is_superuser:
        rows = rows.filter(Q(shared=True) | Q(creator=user) | Q(allowed_users=user))
    return rows.distinct()


def editable(user, obj):
    from .permissions import can_write, role
    return can_write(user, obj.project) and (role(user, obj.project) == "admin" or obj.creator_id == user.pk)


def snapshot(flow, project, author, parent=None, assignment=None):
    actor = get_user_model().objects.filter(username=author, is_active=True).first()
    if actor is None and parent:
        actor = parent.requested_by
    if not flow.published or flow.archived:
        raise ValidationError("请选择已发布且未归档的模板")
    if flow.project_id != getattr(project, "pk", None) and flow.creator_id is not None:
        raise ValidationError("模板与任务项目不一致")
    if actor and flow.pk and not flows(actor).filter(pk=flow.pk).exists():
        raise ValidationError("无权使用此模板")
    if actor and project and not actor.is_superuser and not actor.groups.filter(pk=project.pk).exists():
        raise ValidationError("无权访问此工作区")
    from .permissions import can_write
    if actor and not can_write(actor, project):
        raise ValidationError("只读成员不能执行任务")
    assignment = assignment or {}
    if assignment and not any(n["kind"] == "agent" for n in flow.definition["nodes"].values()):
        raise ValidationError("此模板没有 Agent 节点，无需指定 Agent")
    result = {}
    for name, spec in flow.definition["nodes"].items():
        chosen = assignment if spec["kind"] == "agent" and assignment else spec
        if not chosen.get("agent") and not chosen.get("agent_group"):
            continue
        group = None
        available = agents(actor).filter(enabled=True, project=project) if actor else Agent.objects.none()
        if chosen.get("agent_group"):
            group = AgentGroup.objects.filter(pk=chosen["agent_group"], project=project, enabled=True).first()
            available = available.filter(agentgroup=group) if group else available.none()
            agent = available.annotate(load=Count("attempt", filter=Q(attempt__status__in=["queued", "running"]))).order_by("load", "pk").first()
        else:
            agent = available.filter(pk=chosen["agent"]).first()
        if agent is None or agent.project_id != getattr(project, "pk", None):
            raise ValidationError(f"节点 {name} 的 Agent 已停用或不可用")
        result[name] = {"id": agent.pk, "name": agent.name, "version": agent.version,
                        "action": agent.action, "pool": agent.pool, "instructions": agent.instructions,
                        "model": agent.model, "profile": agent.profile,
                        "skills": list(agent.skills.values("id", "name", "version", "content"))}
        if group:
            result[name]["group"] = group.pk
            result[name]["group_name"] = group.name
    return actor, result
