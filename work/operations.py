import base64
import hashlib
import json
import uuid
from pathlib import PurePath

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import collaboration, engine, experiments
from .models import Artifact, Attempt, Comment, Event, Task, Workflow


def payload(job):
    spec = job.task.workflow.definition["nodes"][job.node]
    history = list(job.task.attempt_set.filter(sequence__lt=job.sequence).order_by("sequence")
                   .values("id", "node", "status", "output"))
    for row in history:
        edited = Task.objects.filter(parent=job.task, source=f'output:{row["id"]}').first()
        if edited:
            row["output"] = engine.current(edited).text
    original = job
    while original.resume_id:
        original = original.resume
    return {"id": job.pk, "task": job.task_id, "cycle": job.cycle, "action": job.action, "node": job.node,
            "verify_access": job.config.get("verify_access", False),
            "legacy_access": job.config.get("legacy_access", False),
            "expected_head": job.config.get("expected_head"),
            "release": job.task.workflow.definition.get("release"),
            "handoff_format": {"messages": [{"thread": "主题", "to": "接收动作名或空串", "text": "交接内容"}]},
            "context": job.context.text, "revision": job.context.number, "prior_results": history,
            "messages": collaboration.inbox(job.task, job.action), "inputs": job.task.inputs,
            "timeout": spec.get("timeout", 480),
            "settings": {**spec.get("settings", {}), **{k: job.config[k] for k in ("model", "profile") if job.config.get(k)}},
            "agent": job.config,
            "resume": job.resume.session if job.resume_id else "", "workspace": f"task-{job.task_id}" if job.task.workflow.definition.get("shared_workspace") else job.config.get("access_workspace", original.pk)}


def access_attempt(task):
    if task.status == "awaiting_access":
        return task.attempt_set.filter(sequence=task.steps, status="error").first()
    # Older runners queued rollback on an initial entitlement error. Only recover
    # it before any rollback is claimed, and recheck the original tree on-host.
    if task.status == "queued" and task.node == "回滚" and task.steps == 2 and task.workflow.definition.get("shared_workspace"):
        from cli_sessions import access_error
        first = task.attempt_set.filter(sequence=1, status="error", machine__isnull=False, exit_code=1).first()
        if first and first.node == task.workflow.definition["start"] and access_error(first.output):
            return first
    return None


@transaction.atomic
def pulse(machine, data):
    job = Attempt.objects.get(pk=data["id"], machine=machine)
    if job.status != "running" or job.deadline <= timezone.now() or job.cancel:
        return {"cancel": True, "messages": []}
    if data.get("session"):
        session = data["session"]
        experiments.require(isinstance(session, str) and len(session) <= 180, "会话无效")
        job.session = session
        job.save(update_fields=["session"])
    for record in data.get("events", []):
        n, channel, text = record["sequence"], record["channel"], record["text"]
        experiments.require(type(n) is int and n > 0 and channel in ("stdout", "stderr", "tool", "usage")
                            and isinstance(text, str) and len(text) <= 65536, "事件无效")
        event, created = Event.objects.get_or_create(attempt=job, sequence=n, defaults={"channel": channel, "text": text})
        experiments.require(created or (event.text == text and event.channel == channel), "事件序号重复")
    messages = [msg for msg in collaboration.inbox(job.task, job.action) if msg["id"] > data.get("cursor", 0)]
    return {"cancel": False, "messages": messages}


@transaction.atomic
def save_artifact(machine, data):
    job = Attempt.objects.get(pk=data["id"], machine=machine, status="running", cancel=False)
    experiments.require(job.deadline > timezone.now(), "执行已过期")
    name = data["name"]
    experiments.require(name and name == PurePath(name).name and len(name) <= 180, "制品名无效")
    content = base64.b64decode(data["content"], validate=True)
    experiments.require(len(content) <= 1024 * 1024, "单个制品上限 1 MiB")
    digest = hashlib.sha256(content).hexdigest()
    artifact, _ = Artifact.objects.get_or_create(attempt=job, name=name, defaults={"digest": digest, "content": content})
    experiments.require(artifact.digest == digest, "制品已存在且内容不同")
    return {"artifact": artifact.pk, "sha256": digest}


def apply_action(task, data, author):
    op = data["op"]
    if op == "verify_access":
        previous = access_attempt(task)
        experiments.require(previous and previous.pk == int(data["attempt"]), "任务状态已变化，请刷新")
        legacy = task.status == "queued"
        if legacy:
            updated = task.attempt_set.filter(sequence=task.steps, status="queued").update(status="cancelled", cancel=True)
            experiments.require(updated == 1, "回滚已被领取，请先核对现场")
        task.steps += 1
        task.node, task.status = previous.node, "queued"
        task.save(update_fields=["steps", "node", "status"])
        Attempt.objects.create(task=task, cycle=task.cycles, node=task.node, sequence=task.steps,
            agent=previous.agent, action=previous.action, pool=previous.pool, target=previous.machine.name,
            context=engine.current(task), config={**previous.config, "verify_access": True, "legacy_access": legacy or previous.config.get("legacy_access", False),
            "expected_head":previous.output.partition("\nHEAD ")[2] or previous.config.get("expected_head"),
            "access_workspace": previous.config.get("access_workspace", previous.pk)})
        return task
    if op == "converse":
        text = data["text"].strip()
        experiments.require(text, "请输入消息")
        from .documents import feed
        prior = "\n\n".join(f"{b['author']}：{b['text']}" for b in feed(task) if b.get("text") and not b.get("collapsed"))
        collaboration.document(task, "用户消息", text, author, uuid.uuid4().hex, "对话")
        workflow = Workflow.objects.get(pk=int(data["workflow"]))
        reply = engine.create_task(workflow, text[:240],
                                   engine.current(task).text + "\n\n" + prior + "\n\n用户：" + text,
                                   author, task)
        reply.source = "conversation"
        reply.save(update_fields=["source"])
        return task
    if op in ("message", "delegate"):
        if op == "delegate":
            flow = Workflow.objects.get(pk=int(data["workflow"]))
            return engine.create_task(flow, data["title"], engine.current(task).text + "\n\n" + data["text"],
                                      author, task, owner=data.get("recipient", ""))
        return collaboration.document(task, data["thread"], data["text"], author, uuid.uuid4().hex,
                                      data["thread"], data.get("recipient", ""))
    if op == "evidence":
        if data.get("revision"):
            revision = task.revisions.get(number=int(data["revision"]))
            return collaboration.document(task, f"正文 v{revision.number}", revision.text,
                                          revision.author, f"revision:{revision.pk}")
        job = task.attempt_set.get(pk=int(data["attempt"]))
        if data.get("event"):
            event = job.event_set.get(pk=int(data["event"]))
            source, text = f"event:{event.pk}", event.text
        else:
            experiments.require(job.exit_code is not None, "作业仍在执行")
            from .documents import readable
            source, text = f"output:{job.pk}", readable(job.output)
        return collaboration.document(task, source, text, job.action, source)
    if op == "followup":
        comment = Comment.objects.get(pk=int(data["comment"]), base__task=task, status="open")
        previous = comment.child
        result = previous.attempt_set.order_by("-sequence").first()
        question = data["question"].strip()
        experiments.require(question, "请输入追问")
        context = engine.current(previous).text + "\n上次答复：" + (result.output if result else "") + "\n追问：" + question
        comment.child = engine.create_task(previous.workflow, question[:240], context, author, previous)
        comment.save(update_fields=["child"])
        return comment.child
    if op == "promote":
        experiments.promote(task)
        return task
    if op == "next":
        exp = task.experiment
        experiments.require(exp.promoted, "先完成本轮晋升")
        inputs = dict(task.inputs)
        inputs["experiment"] = {**inputs["experiment"], "baseline": exp.scope.version, "candidate": data["candidate"]}
        template_id = task.inputs.get("promote_workflow")
        workflow = Workflow.objects.get(pk=template_id) if template_id else task.workflow
        return engine.create_task(workflow, data["title"], engine.current(task).text, author, task, inputs)
    job = task.attempt_set.get(pk=int(data["attempt"]), sequence=task.steps)
    if op == "cancel":
        experiments.require(job.status in ("running", "queued"), "任务已结束")
        job.cancel = True
        if job.status == "queued":
            job.status = "cancelled"
            task.status = "review"
            task.save(update_fields=["status"])
        job.save()
    elif op in ("retry", "resume"):
        experiments.require(job.status not in ("running", "queued") and task.status in ("review", "failed", "exhausted", "done")
                            and not getattr(getattr(task, "experiment", None), "promoted", False),
                            "当前任务不可重试")
        if op == "resume":
            experiments.require(job.session and job.machine_id, "缺少 CLI 会话")
        engine.enter(task, job.node)
        if op == "resume" and task.status == "queued":
            task.attempt_set.filter(sequence=task.steps).update(resume=job, target=job.machine.name)
    else:
        raise ValidationError("未知操作")
    return task
