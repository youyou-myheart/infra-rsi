import hashlib
import json

from django.contrib.auth.decorators import login_required as staff_member_required
from django.contrib.auth.models import Group
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import catalog, collaboration, engine, operations, readiness
from .models import AgentGroup, Artifact, Attempt, Comment, Machine, Task, Workflow


def visible(user, queryset):
    return catalog.scoped(user, queryset)


@staff_member_required
def board(request):
    board_error = ""
    launch_preview = None
    flows = catalog.flows(request.user).filter(published=True, archived=False).exclude(name="上下文记录")
    if request.method == "POST":
        flow = get_object_or_404(flows, pk=request.POST["workflow"]) if request.POST.get("workflow", "").isdigit() else None
        projects = Group.objects.all() if request.user.is_superuser else request.user.groups.all()
        project = None
        if request.POST.get("project"):
            project = get_object_or_404(projects, pk=request.POST["project"])
        elif request.workspace:
            project = request.workspace
        elif not request.user.is_superuser and projects.exists():
            project = projects.first()
        try:
            if flow is None:
                raise ValidationError("请选择当前工作区已发布的流程模板")
            values = json.loads(request.POST.get("inputs") or "{}")
            if not isinstance(values, dict):
                raise ValidationError("运行参数须为 JSON 对象")
            for key, field in flow.definition.get("fields", {}).items():
                raw = request.POST.get("field:" + key, "")
                if raw:
                    values[key] = int(raw) if field.get("type") == "integer" else raw
            assignment = {}
            if request.POST.get("assignment"):
                kind, ident = request.POST["assignment"].split(":", 1)
                if kind not in ("agent", "agent_group"):
                    raise ValidationError("执行者类型无效")
                assignment[kind] = int(ident)
            machine = get_object_or_404(visible(request.user, Machine.objects.all()), pk=request.POST["machine"]) if request.POST.get("machine") else None
            title = request.POST.get("title", "")
            if request.POST.get("op") == "preview":
                _, bindings = engine.prepare_task(flow, title, request.user.username, project, values, assignment, machine)
                launch_preview = readiness.preview(flow, project, bindings)
            else:
                task = engine.create_task(flow, title, request.POST.get("text", "") or flow.initial_text,
                                          request.user.username, inputs=values, owner=request.POST.get("owner", ""),
                                          project=project, assignment=assignment, machine=machine)
                return redirect("task", task.pk)
        except (ValueError, ValidationError) as exc:
            board_error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
    tasks = visible(request.user, Task.objects.exclude(status="document")).select_related("workflow").order_by("-pk")
    owners = tasks.exclude(owner="").order_by("owner").values_list("owner", flat=True).distinct()
    if request.GET.get("owner"):
        tasks = tasks.filter(owner=request.GET["owner"])
    if request.GET.get("q"):
        term = request.GET["q"].strip()
        tasks = tasks.filter(Q(title__icontains=term) | Q(node__icontains=term))
    lanes = {key: {"key": key, "label": label, "cards": []} for key, label in
             [("queue", "待执行"), ("run", "执行中"), ("check", "待处理"), ("closed", "已结束")]}
    groups = {}
    for task in tasks:
        groups.setdefault(task.node, {"label": task.node, "key": "custom", "cards": []})["cards"].append(task)
        key = {"queued": "queue", "running": "run", "judging": "run", "done": "closed", "failed": "closed"}
        lanes[key.get(task.status, "check")]["cards"].append(task)
    return render(request, "board.html", {"columns": groups.values() if request.GET.get("layout") == "node" and groups else lanes.values(),
                                         "lanes": lanes.values(), "task_count": len(tasks), "owners": owners, "flows": flows,
                                         "schemas": {f.pk: f.definition.get("fields", {}) for f in flows},
                                         "flow_texts": {f.pk: f.initial_text for f in flows},
                                         "assign_agents": catalog.agents(request.user).filter(enabled=True),
                                         "assign_groups": catalog.scoped(request.user, AgentGroup.objects.filter(enabled=True)),
                                         "projects": Group.objects.all() if request.user.is_superuser else request.user.groups.all(),
                                         "machines": visible(request.user, Machine.objects.all()),
                                         "launch_preview": launch_preview,
                                         "create_values": request.POST.dict() if board_error or launch_preview else {},
                                         "board_error": board_error}, status=400 if board_error else 200)


@staff_member_required
def detail(request, pk):
    task = get_object_or_404(visible(request.user, Task.objects.all()), pk=pk)
    interactive = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    if request.method == "GET" and interactive and request.GET.get("history") == "1":
        revisions = task.revisions.order_by("-number").values("number", "author", "created", "text")
        return JsonResponse({"revisions": list(revisions)})
    if request.method == "GET" and interactive and request.GET.get("feed") == "1":
        from .documents import feed
        return JsonResponse({"html": render_to_string("document_feed.html", {"document_blocks": feed(task)}, request=request)})
    if request.method == "POST":
        try:
            with transaction.atomic():
                task = engine.locked(pk)
                data = request.POST
                op = data["op"]
                base = int(data.get("base", task.revision))
                if op == "edit":
                    engine.revise(task, base, data["text"], request.user.username)
                elif op == "ask":
                    engine.ask(task, base, int(data["start"]), int(data["end"]), data["question"],
                               request.user.username, quote=data.get("quote"), workflow=data.get("workflow"))
                elif op in ("accept", "close"):
                    comment = get_object_or_404(Comment, pk=data["comment"], base__task=task)
                    if op == "accept":
                        collaboration.replace_selection(task, comment, data["replacement"], base, request.user.username,
                                                        child=int(data["child"]) if data.get("child") else None)
                    else:
                        if comment.status != "open":
                            raise ValidationError("评论已处理，请刷新后查看")
                        comment.status = "close"
                        comment.save(update_fields=["status"])
                elif op in ("success", "failure"):
                    if (task.status not in ("waiting", "review") or task.revision != base
                            or task.steps != int(data["step"])):
                        raise ValidationError("任务已流转，请刷新后重试")
                    spec = task.workflow.definition["nodes"][task.node]
                    if spec.get("approver") and spec["approver"] != request.user.username:
                        raise ValidationError("此节点须由指定审批人确认")
                    if spec.get("wait_children") and Task.objects.filter(parent=task).exclude(status__in=["done", "document"]).exists():
                        raise ValidationError("请先完成子任务")
                    collaboration.document(task, f"节点决定：{task.node}", f"{op} → {spec[op]}，依据正文 v{base}",
                                           request.user.username, f"decision:{task.steps}:{task.revision}")
                    engine.enter(task, spec[op])
                else:
                    destination = operations.apply_action(task, data, request.user.username)
                    if not interactive:
                        return redirect("task", destination.pk)
                    if op == "evidence":
                        task = destination
        except (ValidationError, KeyError, ValueError, ObjectDoesNotExist) as exc:
            if interactive:
                return JsonResponse({"error": "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)}, status=409)
            return HttpResponseBadRequest(str(exc), content_type="text/plain")
        if not interactive:
            return redirect("task", pk)
    task.refresh_from_db()
    latest = engine.current(task)
    comments = list(Comment.objects.filter(base__task=task).select_related("base", "child"))
    for comment in comments:
        comment.quote = comment.base.text[comment.start:comment.end]
        if comment.status == "open":
            try:
                a, b = collaboration.locate_selection(task, comment)
                comment.target_start, comment.target_end = a, b
                comment.prefix = latest.text[max(0, a - 60):a]
                comment.suffix = latest.text[b:b + 60]
                comment.paragraph = latest.text.count("\n", 0, a) + 1
            except ValidationError as exc:
                comment.anchor_error = "; ".join(exc.messages)
        last = comment.child.attempt_set.order_by("-sequence").first()
        comment.answer = last.output if last else ""
        comment.suggestion = comment.answer
        comment.has_suggestion = bool(comment.answer)
        try:
            parsed = json.loads(comment.answer)
            if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
                comment.answer = parsed["answer"]
                comment.suggestion = parsed.get("replacement") if isinstance(parsed.get("replacement"), str) else ""
                comment.has_suggestion = isinstance(parsed.get("replacement"), str)
                comment.evidence = parsed.get("evidence")
        except ValueError:
            pass
    if interactive:
        task.refresh_from_db()
        rev = engine.current(task)
        html = render_to_string("comments.html", {"task": task, "rev": rev, "comments": comments}, request=request)
        return JsonResponse({"html": html, "revision": rev.number, "text": rev.text, "task_id": task.pk})
    from .documents import feed
    from .readiness import explain
    return render(request, "task.html", {"task": task, "rev": engine.current(task), "comments": comments,
                                         "queue_reasons": explain(task), "access_attempt": operations.access_attempt(task),
                                         "opening": task.revisions.get(number=1),
                                         "document_blocks": feed(task),
                                         "children": Task.objects.filter(parent=task),
                                         "flows": catalog.flows(request.user).filter(published=True, archived=False).exclude(name="上下文记录")})


@staff_member_required
def events(request, pk):
    job = get_object_or_404(Attempt, pk=pk, task__in=visible(request.user, Task.objects.all()))
    try:
        after = int(request.GET.get("after", 0))
    except ValueError:
        return HttpResponseBadRequest("无效事件游标")
    rows = job.event_set.filter(pk__gt=after).order_by("pk").values("id", "channel", "text")[:100]
    return JsonResponse({"status": job.status, "events": list(rows)})


@staff_member_required
def artifact(request, pk):
    obj = get_object_or_404(Artifact, pk=pk, attempt__task__in=visible(request.user, Task.objects.all()))
    response = HttpResponse(bytes(obj.content), content_type="application/octet-stream")
    response["Content-Disposition"] = "attachment"
    return response


@csrf_exempt
@require_POST
def runner_api(request, operation):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return JsonResponse({"error": "missing bearer"}, status=403)
    digest = hashlib.sha256(auth[7:].encode()).hexdigest()
    machine = Machine.objects.filter(token_hash=digest, enabled=True).first()
    if machine is None:
        return JsonResponse({"error": "unknown runner"}, status=403)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError("expected object")
        if operation == "claim":
            actions = data["actions"]
            if not isinstance(actions, list) or len(actions) > 100 or not all(isinstance(a, str) for a in actions):
                raise ValueError("invalid actions")
            if "capabilities" in data and isinstance(data["capabilities"], dict):
                Machine.objects.filter(pk=machine.pk).update(capabilities=data["capabilities"])
            job = engine.claim(machine, actions)
            if not job:
                return JsonResponse({"job": None})
            return JsonResponse({"job": operations.payload(job)})
        if operation == "pulse":
            return JsonResponse(operations.pulse(machine, data))
        if operation == "artifact":
            return JsonResponse(operations.save_artifact(machine, data))
        if operation == "message":
            with transaction.atomic():
                job = Attempt.objects.get(pk=data["id"], machine=machine, status="running", cancel=False)
                if job.deadline <= timezone.now():
                    raise ValidationError("作业已过期")
                msg = collaboration.document(job.task, data["thread"], data["text"], job.action,
                                             f"message:{job.pk}:{int(data['sequence'])}", data["thread"], data.get("to", ""))
            return JsonResponse({"message": msg.pk})
        if operation == "finish":
            if type(data["code"]) is not int or not isinstance(data["output"], str) or len(data["output"]) > 65536:
                raise ValueError("invalid result")
            engine.finish(machine, int(data["id"]), data["code"], data["output"])
            return JsonResponse({"ok": True})
        return JsonResponse({"error": "unknown operation"}, status=404)
    except (ValueError, TypeError, KeyError, ObjectDoesNotExist, ValidationError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
