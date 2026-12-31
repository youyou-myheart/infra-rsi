"""Read-only progress and operations endpoints, scoped to the current workspace."""
import json
import math
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from . import catalog
from .models import AuditLog, Machine, Task
from .readiness import explain


@login_required
@require_GET
def status(request, pk):
    task = get_object_or_404(catalog.scoped(request.user, Task.objects.all()), pk=pk)
    now = timezone.now()
    attempts, metrics, releases = [], [], {}
    for job in task.attempt_set.select_related("machine").order_by("sequence"):
        attempts.append({"id": job.pk, "node": job.node, "cycle": job.cycle, "status": job.status,
                         "machine": job.machine.name if job.machine else "待分配",
                         "seconds": round(((job.finished or now) - job.started).total_seconds()) if job.started else None,
                         "exit_code": job.exit_code, "output": job.output[-8000:]})
        try:
            report = json.loads(job.output)
        except (ValueError, TypeError):
            continue
        if not isinstance(report, dict):
            continue
        node = task.workflow.definition["nodes"].get(job.node, {})
        if task.workflow.definition.get("release") and node.get("settings", {}).get("release_step") and "baseline" in report:
            releases[job.cycle] = {k: report.get(k) for k in ("baseline", "candidate", "deployed", "tested", "merged", "accepted", "complete", "report")}
            if node["settings"]["release_step"] == "test":
                report = {"metrics": report.get("report", {})}
        values = report.get("metrics", {})
        if isinstance(values, dict):
            for name, value in values.items():
                if type(value) in (int, float) and math.isfinite(value):
                    metrics.append({"cycle": job.cycle, "node": job.node, "name": name, "value": value})
    guidance = {
        "awaiting_access": "请在原执行机器上完成 CLI 授权，刷新本页后点击「验证并继续」。",
        "review": "执行结果待核对。先检查部署与 Git 状态，再批准分支或重试；系统不会自动重放未知外部操作。",
        "waiting": "等待人工审批，通过后继续成功分支，拒绝后进入失败分支。",
        "failed": "流程已失败；查看最后节点的输出，修复原因后从执行记录重试。",
        "exhausted": "已达到节点或轮次预算。调整模板并创建新任务。",
    }.get(task.status, "")
    result = JsonResponse({"status": task.status, "label": task.state_label, "node": task.node,
                         "cycles": task.cycles, "steps": task.steps, "guidance": guidance,
                         "queue": explain(task), "attempts": attempts, "metrics": metrics, "releases": releases})
    result["Cache-Control"] = "no-store"
    return result


@require_GET
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


@login_required
@require_GET
def operations(request):
    machines = catalog.scoped(request.user, Machine.objects.all())
    tasks = catalog.scoped(request.user, Task.objects.all())
    cutoff = timezone.now() - timedelta(seconds=90)
    return render(request, "operations.html", {"offline": machines.filter(last_seen__lt=cutoff) | machines.filter(last_seen=None),
        "queued": tasks.filter(status="queued").count(), "review": tasks.filter(status__in=["waiting", "review"]).count(),
        "audit": catalog.scoped(request.user, AuditLog.objects.select_related("actor")).order_by("-pk")[:100]})
