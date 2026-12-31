from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import catalog, engine
from .models import Automation, Trigger


@transaction.atomic
def trigger(pk, key):
    Automation.objects.filter(pk=pk).update(last_error=F("last_error"))
    auto = Automation.objects.select_for_update().get(pk=pk)
    if not isinstance(key, str) or not key.strip() or len(key) > 180:
        raise ValidationError("触发标识须为 1 到 180 个字符")
    previous = Trigger.objects.filter(automation=auto, key=key).first()
    if previous:
        return previous.task, False
    if not auto.enabled or not auto.creator.is_active or not auto.creator.is_staff:
        raise ValidationError("自动化或创建者已停用")
    if not catalog.scoped(auto.creator, Automation.objects.all()).filter(pk=auto.pk).exists():
        raise ValidationError("创建者已不属于此项目")
    runs = Trigger.objects.filter(automation=auto)
    if runs.filter(created__gte=timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)).count() >= auto.daily_limit:
        raise ValidationError("今日任务预算已用完")
    if runs.exclude(task__status__in=["done", "failed", "exhausted"]).exists():
        raise ValidationError("上一项任务尚未结束，已跳过本次触发")
    task = engine.create_task(auto.workflow, auto.title, auto.text or auto.workflow.initial_text,
                              auto.creator.username, inputs=dict(auto.inputs), project=auto.project)
    Trigger.objects.create(automation=auto, key=key, task=task)
    auto.last_error = ""
    auto.save(update_fields=["last_error"])
    return task, True


def tick():
    now = timezone.now()
    count = 0
    for pk in Automation.objects.filter(enabled=True, kind="interval", next_due__lte=now).values_list("pk", flat=True):
        with transaction.atomic():
            Automation.objects.filter(pk=pk).update(last_error=F("last_error"))
            auto = Automation.objects.select_for_update().get(pk=pk)
            if not auto.enabled or auto.kind != "interval" or auto.next_due > now:
                continue
            key = "interval:" + auto.next_due.isoformat()
            try:
                _, created = trigger(pk, key)
                count += int(created)
            except ValidationError as exc:
                auto.last_error = "; ".join(exc.messages)
            else:
                auto.last_error = ""
            auto.next_due = now + timedelta(minutes=auto.interval_minutes)
            auto.save(update_fields=["next_due", "last_error"])
    return count
