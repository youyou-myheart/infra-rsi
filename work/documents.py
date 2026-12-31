"""Readable, independently versioned conversation blocks."""
import json

from . import engine
from .models import Task


def readable(text):
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return text
    if isinstance(value, dict):
        for key in ("answer", "result", "text"):
            if isinstance(value.get(key), str):
                return value[key]
    return text


def feed(task):
    blocks = []
    documents = list(Task.objects.filter(parent=task, status="document").order_by("pk"))
    indexed = {doc.source: doc for doc in documents}
    for doc in documents:
        if doc.source.startswith(("output:", "event:", "revision:")):
            continue
        revision = engine.current(doc)
        blocks.append({"task_id": doc.pk, "title": doc.title, "author": revision.author,
                       "text": revision.text, "version": revision.number, "kind": "对话记录"})
    # Replies and workflow runs share the same document surface.
    replies = Task.objects.filter(parent=task, source="conversation").order_by("pk")
    for owner in [task, *replies]:
        for job in owner.attempt_set.order_by("sequence"):
            scripted = "pipeline" in owner.workflow.definition["nodes"][job.node].get("settings", {})
            channels = ["tool", "stdout", "stderr"] if scripted else ["tool"]
            for event in job.event_set.filter(channel__in=channels).order_by("sequence"):
                revision_doc = indexed.get(f"event:{event.pk}") if owner == task else None
                # Technical events remain collapsed but can be revised and commented.
                blocks.append({"task_id": revision_doc.pk if revision_doc else None,
                               "parent_id": owner.pk, "attempt_id": job.pk, "event_id": event.pk,
                               "title": f"{job.action} · {'运行日志' if scripted else '工具记录'}", "author": job.action, "kind": "过程记录",
                               "text": engine.current(revision_doc).text if revision_doc else event.text,
                               "version": revision_doc.revision if revision_doc else 1, "collapsed": True})
            if job.exit_code is None:
                blocks.append({"title": owner.title if owner != task else job.node, "author": job.action,
                               "kind": "Agent", "pending": True, "status": job.status})
                continue
            doc = indexed.get(f"output:{job.pk}") if owner == task else Task.objects.filter(
                parent=owner, source=f"output:{job.pk}").first()
            blocks.append({"task_id": doc.pk if doc else None, "parent_id": owner.pk,
                           "attempt_id": job.pk, "title": job.node, "author": job.action, "kind": "Agent 回复",
                           "text": engine.current(doc).text if doc else readable(job.output), "artifacts": list(job.artifact_set.all()),
                           "version": doc.revision if doc else 1})
    return blocks
