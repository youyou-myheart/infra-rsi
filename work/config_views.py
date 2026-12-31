import hashlib
import json
import secrets
from datetime import timedelta

from django.contrib.auth.decorators import login_required as staff_member_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import automations, catalog, config_forms as forms, engine
from .models import Agent, AgentGroup, Automation, Comment, Machine, Skill, Task, Trigger, Workflow


CATALOG = {
    "agent-groups": (AgentGroup, forms.AgentGroupForm, "Agent 组", "按职责组织 Agent，任务可指定单个 Agent 或由组内成员承接。"),
    "agents": (Agent, forms.AgentForm, "Agent", "把职责、模型和执行位置组合成可复用的协作者。"),
    "skills": (Skill, forms.SkillForm, "Skill", "将团队经验保存为有版本的执行指导，并挂载到 Agent。"),
    "machines": (Machine, forms.MachineForm, "机器池", "注册 Runner，查看实际能力并控制并发和排空。"),
    "automations": (Automation, forms.AutomationForm, "自动化", "按时间或外部事件创建任务，沿已发布模板执行。"),
    "workflows": (Workflow, forms.FlowForm, "流程模板", "定义输入、执行节点、验收和失败去向，发布后即可创建任务。"),
}


def rows(user, kind):
    if kind == "agents":
        return catalog.agents(user)
    if kind == "workflows":
        return catalog.flows(user).exclude(name="上下文记录")
    return catalog.scoped(user, CATALOG[kind][0].objects.all())


def stamp(obj):
    return hashlib.sha256(json.dumps({f.name: getattr(obj, f.attname) for f in obj._meta.fields},
                                    sort_keys=True, default=str).encode()).hexdigest() if obj.pk else ""


def token_response(request, obj, kind, token):
    response = render(request, "config_secret.html", {"object": obj, "kind": kind, "token": token,
        "endpoint": request.build_absolute_uri(f"/hooks/{obj.pk}/") if kind == "automations" else request.build_absolute_uri("/")})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "same-origin"
    return response


def issue_token(obj):
    token = secrets.token_urlsafe(32)
    obj.token_hash = hashlib.sha256(token.encode()).hexdigest()
    return token


@staff_member_required
def listing(request, kind):
    if kind not in CATALOG:
        return HttpResponseBadRequest("未知配置类型")
    model, _, title, intro = CATALOG[kind]
    items = rows(request.user, kind).order_by("-pk")
    if request.GET.get("q"):
        items = items.filter(name__icontains=request.GET["q"])
    now = timezone.now()
    for obj in items:
        obj.can_edit = catalog.editable(request.user, obj)
        if kind == "agents":
            compatible = Machine.objects.filter(project=obj.project, pool=obj.pool, enabled=True, draining=False)
            obj.ready = sum(1 for m in compatible if m.last_seen and now - m.last_seen < timedelta(seconds=90)
                            and obj.action in m.capabilities and (not obj.profile or
                            obj.profile in m.capabilities[obj.action].get("profiles", [])))
        if kind == "machines":
            obj.online = bool(obj.last_seen and now - obj.last_seen < timedelta(seconds=90))
        if kind == "automations":
            obj.recent = Trigger.objects.filter(automation=obj).select_related("task").order_by("-pk")[:3]
    return render(request, "config_list.html", {"kind": kind, "title": title, "intro": intro, "items": items})


@staff_member_required
def edit(request, kind, pk=None):
    if kind not in CATALOG:
        return HttpResponseBadRequest("未知配置类型")
    if kind == "workflows":
        return workflow(request, pk)
    model, form_class, title, intro = CATALOG[kind]
    with transaction.atomic():
        obj = get_object_or_404(rows(request.user, kind).select_for_update(), pk=pk) if pk else model(creator=request.user)
        permitted = not pk or catalog.editable(request.user, obj)
        original_stamp = stamp(obj)
        data = request.POST if request.method == "POST" else None
        form = form_class(data, instance=obj, user=request.user)
        error = ""
        if data is not None:
            if not permitted:
                return HttpResponseForbidden("仅创建者可以修改配置")
            if pk and data.get("stamp") != original_stamp:
                error = "配置已有新版本，请刷新后核对"
            else:
                op = data.get("op", "save")
                if op == "rotate" and pk and kind in ("machines", "automations"):
                    token = issue_token(obj)
                    obj.save(update_fields=["token_hash"])
                    return token_response(request, obj, kind, token)
                if op == "archive" and pk and kind == "skills":
                    obj.archived = not obj.archived
                    obj.save(update_fields=["archived"])
                    return redirect("config_list", kind)
                if form.is_valid():
                    try:
                        obj = form.save(commit=False)
                        if kind == "agents":
                            if pk and form.cleaned_data["version"] != obj.version:
                                raise ValidationError("Agent 已被修改，请刷新后重试")
                            obj.version = obj.version + 1 if pk else 1
                        elif kind == "skills":
                            obj.pk = None
                            obj.archived = False
                            obj.version = (Skill.objects.filter(creator=obj.creator, name=obj.name)
                                           .aggregate(v=Max("version"))["v"] or 0) + 1
                        elif kind == "automations":
                            obj.next_due = timezone.now() + timedelta(minutes=obj.interval_minutes)
                        token = issue_token(obj) if kind in ("machines", "automations") and not pk else None
                        with transaction.atomic():
                            obj.save()
                            form.save_m2m()
                        if token:
                            return token_response(request, obj, kind, token)
                        return redirect("config_list", kind)
                    except (ValidationError, IntegrityError) as exc:
                        error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "名称或版本冲突，请刷新后重试"
        return render(request, "config_edit.html", {"kind": kind, "title": title, "intro": intro,
            "object": obj, "form": form, "can_edit": permitted, "stamp": original_stamp, "error": error,
            "known_machines": catalog.scoped(request.user, Machine.objects.filter(enabled=True))},
            status=400 if error or (data is not None and form.errors) else 200)


def workflow(request, pk):
    with transaction.atomic():
        obj = get_object_or_404(rows(request.user, "workflows").select_for_update(), pk=pk) if pk else Workflow(
            creator=request.user, published=False, definition={})
        original_stamp = stamp(obj)
        permitted = not pk or catalog.editable(request.user, obj)
        data = request.POST if request.method == "POST" else None
        if data is not None and data.get("op") == "clone":
            obj.pk = None
            obj.creator = request.user
            if obj.project_id is None and request.user.groups.exists():
                obj.project = request.workspace or request.user.groups.first()
            obj.version = (Workflow.objects.filter(name=obj.name).aggregate(v=Max("version"))["v"] or 0) + 1
            obj.published, obj.archived = False, False
            obj.save()
            return redirect("config_edit", "workflows", obj.pk)
        if data is not None and not permitted:
            return HttpResponseForbidden("仅创建者可以修改模板；可复制为自己的草稿")
        graph = obj.definition
        script_node = graph.get("nodes", {}).get(graph.get("start"), {}) if graph.get("mode") == "script" else {}
        pipeline = script_node.get("settings", {}).get("pipeline", {})
        form = forms.FlowForm(data, instance=obj, user=request.user, initial={"mode": graph.get("mode", "nodes"),
            "shared_workspace": graph.get("shared_workspace", False), "max_cycles": graph.get("max_cycles"),
            "start": graph.get("start", "开始"), "budget": graph.get("budget", 32), "script": pipeline.get("script", ""),
            "script_pool": script_node.get("pool", "dev"), "script_action": script_node.get("action", "pipeline"),
            "script_timeout": script_node.get("timeout", 1800), "script_review": script_node.get("decision", "human") == "human",
            "script_artifacts": "\n".join(pipeline.get("artifacts", []))})
        scripted = data is not None and data.get("mode") == "script"
        nodes = forms.Nodes(None if scripted else data, prefix="nodes", form_kwargs={"user": request.user}, initial=[
            {**node, "name": name, "script": node.get("settings", {}).get("pipeline", {}).get("script", ""), "labels": ", ".join(node.get("labels", []))} for name, node in graph.get("nodes", {}).items()])
        inputs = forms.Inputs(data, prefix="inputs", initial=[{**field, "name": name} for name, field in graph.get("fields", {}).items()])
        error = ""
        if data is not None:
            if pk and data.get("stamp") != original_stamp:
                error = "模板已被修改，请刷新后重试"
            elif data.get("op") == "archive" and pk:
                obj.archived = not obj.archived
                obj.save(update_fields=["archived"])
                return redirect("config_list", "workflows")
            elif obj.published:
                error = "已发布的模板不可修改，请复制新版本"
            else:
                valid = form.is_valid() & (scripted or nodes.is_valid()) & inputs.is_valid()
                if valid:
                    try:
                        definition = forms.graph_from_forms(form, nodes, inputs, graph)
                        if data.get("op") == "publish":
                            engine.validate_flow(definition)
                        obj = form.save(commit=False)
                        obj.definition = definition
                        if not pk:
                            obj.version = (Workflow.objects.filter(name=obj.name).aggregate(v=Max("version"))["v"] or 0) + 1
                        obj.published = data.get("op") == "publish"
                        if obj.published:
                            catalog.snapshot(obj, obj.project, request.user.username)
                        with transaction.atomic():
                            obj.save()
                        return redirect("config_edit", "workflows", obj.pk)
                    except (ValidationError, IntegrityError) as exc:
                        error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "模板版本冲突，请刷新后重试"
        return render(request, "config_workflow.html", {"kind": "workflows", "object": obj, "form": form,
            "nodes": nodes, "inputs": inputs, "can_edit": permitted and not obj.published,
            "can_manage": permitted, "stamp": original_stamp, "error": error},
            status=400 if error or (data is not None and (form.errors or (not scripted and nodes.errors) or inputs.errors)) else 200)


@staff_member_required
def inbox(request):
    tasks = catalog.scoped(request.user, Task.objects.all())
    actionable = tasks.filter(status__in=["waiting", "review", "failed", "exhausted"]).select_related("workflow").order_by("-pk")
    if request.GET.get("mine"):
        actionable = actionable.filter(Q(owner=request.user.username) | Q(requested_by=request.user))
    comments = Comment.objects.filter(base__task__in=tasks, status="open", child__status="done").select_related("base__task", "child")
    return render(request, "config_inbox.html", {"tasks": actionable, "comments": comments})


@csrf_exempt
@require_POST
def webhook(request, pk):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return JsonResponse({"error": "missing bearer"}, status=403)
    obj = Automation.objects.filter(pk=pk, kind="webhook", token_hash=hashlib.sha256(auth[7:].encode()).hexdigest()).first()
    if obj is None:
        return JsonResponse({"error": "unknown automation"}, status=403)
    try:
        task, created = automations.trigger(obj.pk, request.headers.get("Idempotency-Key", ""))
        return JsonResponse({"task": task.pk, "created": created})
    except ValidationError as exc:
        Automation.objects.filter(pk=pk).update(last_error="; ".join(exc.messages))
        return JsonResponse({"error": "; ".join(exc.messages)}, status=409)
