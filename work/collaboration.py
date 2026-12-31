from django.core.exceptions import ValidationError
from django.db import transaction

from . import engine
from .models import Comment, Task, Workflow


def root(task):
    while task.parent_id:
        task = task.parent
    return task


def family(task):
    ids = [root(task).pk]
    level = ids[:]
    while level:
        level = list(Task.objects.filter(parent_id__in=level).values_list("id", flat=True))
        ids.extend(level)
    return Task.objects.filter(pk__in=ids)


@transaction.atomic
def document(parent, title, text, author, source, topic="", owner=""):
    existing = Task.objects.filter(parent=parent, source=source).first()
    if existing:
        return existing
    flow, _ = Workflow.objects.get_or_create(name="上下文记录", version=1, defaults={
        "definition": {"start": "正文", "nodes": {"正文": {"kind": "human", "success": "done", "failure": "failed"}}}})
    doc = engine.create_task(flow, title[:240], text, author, parent)
    doc.source, doc.topic, doc.owner, doc.status = source, topic, owner, "document"
    doc.save()
    return doc


def locate_selection(task, comment):
    """Replay the selected range through every revision, never search for another quote."""
    if comment.base.task_id != task.pk:
        raise ValidationError("评论不属于当前文档")
    old = comment.base.text
    start, end = comment.start, comment.end
    if not 0 <= start < end <= len(old):
        raise ValidationError("评论选区无效，请重新选择")
    quote = old[start:end]
    number = comment.base.number
    changes = task.revisions.filter(number__gt=number, number__lte=task.revision).order_by("number")
    for revision in changes:
        if revision.number != number + 1:
            raise ValidationError("修订链不完整，请重新选择")
        new = revision.text
        if new != old:
            delta = len(new) - len(old)
            edit = revision.edit
            if edit.get("kind") == "replace":
                left, right = edit.get("start"), edit.get("end")
                if (type(left) is not int or type(right) is not int or
                        not 0 <= left <= right <= len(old) or right + delta < left or
                        old[:left] != new[:left] or old[right:] != new[right + delta:]):
                    raise ValidationError("修订位置记录无效，请重新选择")
                if end <= left:
                    pass
                elif start >= right:
                    start += delta
                    end += delta
                else:
                    raise ValidationError(f"原选区在 v{revision.number} 已被修改，请重新选择")
            else:
                # A whole-document save supplies no edit intent. Only map ranges in
                # non-overlapping unchanged edges; repeated boundary text is ambiguous.
                prefix = 0
                while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
                    prefix += 1
                suffix = 0
                while suffix < min(len(old), len(new)) and old[-suffix - 1] == new[-suffix - 1]:
                    suffix += 1
                safe_prefix = min(prefix, len(old) - suffix, len(new) - suffix)
                safe_suffix = min(suffix, len(old) - prefix, len(new) - prefix)
                if end <= safe_prefix:
                    pass
                elif start >= len(old) - safe_suffix:
                    start += delta
                    end += delta
                else:
                    raise ValidationError(f"v{revision.number} 的修改触及选区或定位不明确，请重新选择")
        if new[start:end] != quote:
            raise ValidationError("选区内容已变化，请重新选择")
        old, number = new, revision.number
    if number != task.revision:
        raise ValidationError("修订链不完整，请重新选择")
    return start, end


@transaction.atomic
def replace_selection(task, comment, replacement, base, author, child=None):
    task = engine.locked(task.pk)
    comment = Comment.objects.select_for_update().select_related("base", "child").get(pk=comment.pk)
    replacement = replacement.replace("\r\n", "\n")
    if comment.base.task_id != task.pk:
        raise ValidationError("评论不属于当前文档")
    if child is not None and comment.child_id != child:
        raise ValidationError("评论已有新的追问结果，请刷新后核对")
    if comment.status == "accept":
        applied = comment.application
        if applied.get("from_revision") == base and applied.get("replacement") == replacement:
            return
        raise ValidationError("这条评论已应用，不能再次覆盖正文")
    if comment.status != "open" or comment.child.status != "done":
        raise ValidationError("评论已关闭或子任务尚未完成")
    latest = engine.current(task)
    if latest.number != base:
        raise ValidationError("正文已更新，请刷新并核对修改预览")
    start, end = locate_selection(task, comment)
    engine.revise(task, base, latest.text[:start] + replacement + latest.text[end:], author,
                  edit={"kind": "replace", "start": start, "end": end, "comment": comment.pk})
    comment.status = "accept"
    comment.application = {"from_revision": base, "to_revision": task.revision,
                           "start": start, "end": end, "replacement": replacement,
                           "author": author, "child": comment.child_id}
    comment.save(update_fields=["status", "application"])


def inbox(task, actor):
    docs = family(task).filter(status="document").exclude(topic="").filter(owner__in=["", actor]).order_by("pk")
    return [{"id": doc.pk, "thread": doc.topic, "sender": engine.current(doc).author,
             "revision": doc.revision, "text": engine.current(doc).text} for doc in docs]
