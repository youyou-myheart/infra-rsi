import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Attempt, Comment, Machine, Revision, Task, Workflow


def validate_flow(graph):
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), dict):
        raise ValidationError("缺少 nodes")
    nodes = graph["nodes"]
    if "release" in graph:
        from verified_run import conditions
        from pipeline_actions import validate_script
        release = graph["release"]
        if not graph.get("shared_workspace") or not isinstance(release, dict):
            raise ValidationError("固定候选模板必须使用共享工程目录")
        try:
            for key in ("accept", "stop"):
                conditions(release[key])
            validate_script(release["cases"])
            if not isinstance(release["repository"], str) or not release["repository"].strip():
                raise ValueError("请选择目标仓库")
        except (TypeError, AttributeError, ValueError, KeyError) as exc:
            raise ValidationError(f"固定候选模板配置错误：{exc}")
    if not nodes or graph.get("start") not in nodes or {"done", "failed"} & nodes.keys():
        raise ValidationError("起始节点无效或使用了保留节点名")
    for name, node in nodes.items():
        if not name or len(name) > 120 or not isinstance(node, dict):
            raise ValidationError("节点无效")
        if node.get("kind") not in ("human", "job", "agent"):
            raise ValidationError("执行类型须为 human、job 或 agent")
        for edge in ("success", "failure"):
            if node.get(edge) not in {*nodes, "done", "failed"}:
                raise ValidationError("目标节点不存在")
        if node.get("agent") and (type(node["agent"]) is not int or node["kind"] != "agent"):
            raise ValidationError("Agent 引用须为整数，且执行类型须为 agent")
        if node.get("agent_group") and (type(node["agent_group"]) is not int or node["kind"] != "agent" or node.get("agent")):
            raise ValidationError("Agent 组引用须为整数，与 Agent 二选一")
        if node["kind"] != "human" and not node.get("agent") and not node.get("agent_group"):
            for key in ("pool", "action"):
                if not isinstance(node.get(key), str) or not 0 < len(node[key]) <= 120:
                    raise ValidationError("执行节点需要 pool 与 action")
        if type(node.get("timeout", 480)) is not int or not 1 <= node.get("timeout", 480) <= 86400:
            raise ValidationError("节点超时须在 1 到 86400 秒内")
        if node.get("decision", "auto") not in ("auto", "human", "agent", "result"):
            raise ValidationError("decision 须为 auto、human 或 agent")
        if node.get("decision") == "agent" and not node.get("judge"):
            raise ValidationError("须指定 judge 动作")
    if type(graph.get("budget", 32)) is not int or not 1 <= graph.get("budget", 32) <= 1000:
        raise ValidationError("节点执行预算须为 1 到 1000")
    if "max_cycles" in graph and (type(graph["max_cycles"]) is not int or not 1 <= graph["max_cycles"] <= 100):
        raise ValidationError("最大轮数须为 1 到 100")
    required = graph.get("required", [])
    reachable, pending = set(), [graph["start"]]
    while pending:
        name = pending.pop()
        if name in reachable or name not in nodes:
            continue
        reachable.add(name)
        pending.extend(nodes[name][edge] for edge in ("success", "failure"))
    if set(nodes) - reachable:
        raise ValidationError("存在无法从起点到达的节点：" + "、".join(sorted(set(nodes) - reachable)))
    if not isinstance(required, list) or not all(isinstance(f, str) and f for f in required):
        raise ValidationError("required 须为字段名列表")
    fields = graph.get("fields", {})
    if not isinstance(fields, dict) or any(not isinstance(f, dict) or f.get("type", "text") not in ("text", "integer")
                                           for f in fields.values()):
        raise ValidationError("fields 应为文本或整数字段定义")
    for spec in nodes.values():
        labels = spec.get("labels", [])
        if not isinstance(labels, list) or not all(isinstance(v, str) for v in labels):
            raise ValidationError("labels 须为字符串列表")
        if spec.get("same_machine_as") and spec["same_machine_as"] not in nodes:
            raise ValidationError("机器依赖节点无效")
        if not isinstance(spec.get("settings", {}), dict):
            raise ValidationError("settings 须为对象")
        if "pipeline" in spec.get("settings", {}):
            from pipeline_actions import validate_script, validate_artifacts
            pipeline = spec["settings"]["pipeline"]
            if spec["kind"] != "job" or not isinstance(pipeline, dict):
                raise ValidationError("脚本流水线需要 job 节点和 pipeline 配置")
            try:
                validate_script(pipeline.get("script"))
                validate_artifacts(pipeline.get("artifacts", []))
            except ValueError as exc:
                raise ValidationError(str(exc))


def enter(task, node):
    task.node = node
    if node in ("done", "failed"):
        task.status = node
    elif task.steps >= task.workflow.definition.get("budget", 32):
        task.status = "exhausted"
    elif (node == task.workflow.definition["start"] and task.workflow.definition.get("max_cycles")
          and task.cycles >= task.workflow.definition["max_cycles"]):
        task.status = "exhausted"
    else:
        task.steps += 1
        if node == task.workflow.definition["start"]:
            task.cycles += 1
        spec = task.workflow.definition["nodes"][node]
        task.status = "waiting" if spec["kind"] == "human" else "queued"
        if task.status == "queued":
            target = spec.get("machine", "")
            assigned_machine = task.bindings.get("__machine__")
            if assigned_machine:
                target = assigned_machine
            if task.workflow.definition.get("shared_workspace"):
                first = task.attempt_set.filter(machine__isnull=False).order_by("sequence").first()
                if first:
                    target = first.machine.name
            if spec.get("same_machine_as"):
                prior = task.attempt_set.filter(node=spec["same_machine_as"], machine__isnull=False).last()
                if prior is None:
                    task.status = "review"
                    task.save()
                    return
                target = prior.machine.name
            config = task.bindings.get(node, {})
            Attempt.objects.create(task=task, node=node, sequence=task.steps,
                                   cycle=task.cycles,
                                   pool=config.get("pool", spec.get("pool", "")),
                                   action=config.get("action", spec.get("action", "")),
                                   agent_id=config.get("id"), config=config,
                                   context=current(task), target=target)
    task.save()
    if node in ("done", "failed") and task.decision_for_id:
        resolve_decision(task)


def resolve_decision(task):
    parent = locked(task.parent_id)
    previous = task.decision_for
    if parent.status != "judging" or parent.steps != previous.sequence:
        return
    result = task.attempt_set.order_by("-sequence").first()
    try:
        choice = json.loads(result.output)["decision"] if result and task.status == "done" else None
    except (ValueError, TypeError, KeyError):
        choice = None
    if choice in ("success", "failure") and parent.revision == previous.context.number:
        enter(parent, parent.workflow.definition["nodes"][previous.node][choice])
    else:
        parent.status = "review"
        parent.save(update_fields=["status"])


def current(task):
    return Revision.objects.get(task=task, number=task.revision)


def validate_inputs(workflow, inputs):
    if not isinstance(inputs, dict):
        raise ValidationError("任务输入须为 JSON 对象")
    for key, field in workflow.definition.get("fields", {}).items():
        if key not in inputs and "default" in field:
            inputs[key] = field["default"]
        if field.get("required") and key not in inputs:
            raise ValidationError(f"缺少输入：{key}")
        expected = int if field.get("type") == "integer" else str
        if key in inputs and type(inputs[key]) is not expected:
            raise ValidationError(f"字段类型不符：{key}")
    for key in workflow.definition.get("required", []):
        if key not in inputs:
            raise ValidationError(f"缺少输入：{key}")
    if "promote_workflow" in inputs and not Workflow.objects.filter(pk=inputs["promote_workflow"]).exists():
        raise ValidationError("待晋升模板版本不存在")


def prepare_task(workflow, title, author, project, inputs, assignment=None, machine=None, parent=None):
    validate_flow(workflow.definition)
    from .catalog import snapshot
    actor, bindings = snapshot(workflow, project, author, parent, assignment)
    if machine:
        if machine.project_id != getattr(project, "pk", None) or not machine.enabled or machine.draining:
            raise ValidationError("指定机器不属于当前工作区或已停用 / 排空")
        for name, spec in workflow.definition["nodes"].items():
            if spec["kind"] != "human" and bindings.get(name, {}).get("pool", spec.get("pool")) != machine.pool:
                raise ValidationError(f"节点 {name} 与指定机器的机器池不匹配")
        bindings["__machine__"] = machine.name
    if workflow.definition.get("shared_workspace"):
        pools = {bindings.get(name, {}).get("pool", spec.get("pool")) for name, spec in workflow.definition["nodes"].items() if spec["kind"] != "human"}
        if len(pools) > 1:
            raise ValidationError("共享工程目录的所有节点必须使用同一个机器池")
        targets = {spec["machine"] for spec in workflow.definition["nodes"].values() if spec.get("machine")}
        if len(targets) > 1 or (machine and targets and targets != {machine.name}):
            raise ValidationError("共享工程目录不能指定多台机器")
        if targets and not machine:
            bindings["__machine__"] = targets.pop()
    if not title.strip() or len(title) > 240:
        raise ValidationError("标题不能为空或超过 240 字")
    validate_inputs(workflow, inputs)
    return actor, bindings


@transaction.atomic
def create_task(workflow, title, text, author, parent=None, inputs=None, owner="", project=None, assignment=None, machine=None):
    project = parent.project if parent else project
    inputs = {} if inputs is None else inputs
    actor, bindings = prepare_task(workflow, title, author, project, inputs, assignment, machine, parent)
    task = Task.objects.create(workflow=workflow, title=title, parent=parent, inputs=inputs, owner=owner,
                               project=project, requested_by=actor, bindings=bindings)
    if "experiment" in inputs:
        from .experiments import start
        if not isinstance(inputs["experiment"], dict):
            raise ValidationError("实验计划须为对象")
        start(task, inputs["experiment"])
    Revision.objects.create(task=task, number=1, text=text.replace("\r\n", "\n"), author=author)
    enter(task, workflow.definition["start"])
    return task


def locked(task_id):
    return Task.objects.select_for_update().get(pk=task_id)


def revise(task, base, text, author, edit=None):
    if task.revision != base:
        raise ValidationError("正文已有新版本，请刷新后核对")
    text = text.replace("\r\n", "\n")
    task.revision += 1
    Revision.objects.create(task=task, number=task.revision, text=text, author=author, edit=edit or {})
    task.save(update_fields=["revision"])
    from .models import Experiment
    Experiment.objects.filter(task=task, promoted=False, verdict="passed").update(verdict="stale")


@transaction.atomic
def ask(task, base, start, end, question, author, quote=None, workflow=None):
    rev = current(task)
    if rev.number != base or not 0 <= start < end <= len(rev.text) or not question.strip():
        raise ValidationError("请重新选择原文并填写问题")
    if quote is not None and rev.text[start:end] != quote:
        raise ValidationError("选中文字与文档不一致，请刷新并重新选择")
    flow = Workflow.objects.get(pk=workflow) if workflow else Workflow.objects.get(name="选区复核", version=1)
    prompt = (f"问题：{question}\n选区：{rev.text[start:end]}\n正文 v{base}：\n{rev.text}\n"
              '返回 JSON：answer 为解释，evidence 为证据引用，replacement 为建议替换文字（可为 null）。')
    child = create_task(flow, question[:240], prompt, author, task)
    return Comment.objects.create(base=rev, start=start, end=end, question=question, child=child)


@transaction.atomic
def claim(machine, actions):
    machine = Machine.objects.select_for_update().get(pk=machine.pk, enabled=True)
    Machine.objects.filter(pk=machine.pk).update(last_seen=timezone.now())
    expired = Attempt.objects.filter(machine=machine, status="running", deadline__lte=timezone.now())
    Task.objects.filter(pk__in=expired.values("task_id")).update(status="review")
    expired.update(status="review")
    if machine.draining:
        return None
    active = Attempt.objects.filter(machine=machine, status="running").count()
    if active >= machine.slots:
        return None
    jobs = Attempt.objects.filter(status="queued", pool=machine.pool, task__project=machine.project,
                                  target__in=["", machine.name],
                                  action__in=actions).order_by("pk")
    job = None
    from .catalog import agents
    from .readiness import supports_shared_flow
    from .models import Agent
    for candidate in jobs:
        capability = machine.capabilities.get(candidate.action, {})
        if candidate.config.get("verify_access") and not capability.get("access_probe"):
            continue
        if candidate.task.workflow.definition.get("release") and not capability.get("verified_run"):
            continue
        profile = candidate.config.get("profile")
        if profile and profile not in machine.capabilities.get(candidate.action, {}).get("profiles", []):
            continue
        actor = candidate.task.requested_by
        from .permissions import can_write
        if actor and not can_write(actor, candidate.task.project):
            continue
        if actor and (not actor.is_active or (candidate.task.project_id and not actor.is_superuser and
                     not actor.groups.filter(pk=candidate.task.project_id).exists())):
            continue
        if not set(candidate.task.workflow.definition["nodes"][candidate.node].get("labels", [])) <= set(machine.labels):
            continue
        if (candidate.task.workflow.definition.get("shared_workspace")
                and not candidate.task.attempt_set.filter(machine__isnull=False).exists()
                and not supports_shared_flow(machine, actions, candidate.task)):
            continue
        if candidate.agent_id:
            agent = Agent.objects.select_for_update().get(pk=candidate.agent_id)
            actor = candidate.task.requested_by
            if not agent.enabled or not actor or not actor.is_active or not agents(actor).filter(pk=agent.pk).exists():
                continue
            if candidate.config.get("group"):
                from .models import AgentGroup
                if not AgentGroup.objects.filter(pk=candidate.config["group"], enabled=True, members=agent,
                                                  project=candidate.task.project).exists():
                    continue
            if Attempt.objects.filter(agent=agent, status="running").count() >= agent.concurrency:
                continue
        job = candidate
        break
    if job:
        job.machine = machine
        job.status = "running"
        job.started = timezone.now()
        job.deadline = timezone.now() + timedelta(seconds=job.task.workflow.definition["nodes"][job.node].get("timeout", 480) + 120)
        job.save()
        Task.objects.filter(pk=job.task_id).update(status="running")
    return job


@transaction.atomic
def finish(machine, attempt_id, code, output):
    job = Attempt.objects.select_for_update().get(pk=attempt_id, machine=machine)
    if job.exit_code is not None:
        if (job.exit_code, job.output) != (code, output):
            raise ValidationError("结果和首次回传不一致")
        return
    if job.status in ("review", "cancelled"):
        job.exit_code, job.output = code, output
        job.finished = timezone.now()
        job.save(update_fields=["exit_code", "output", "finished"])
        return
    if job.status != "running":
        raise ValidationError("作业未在运行")
    task = locked(job.task_id)
    job.exit_code, job.output = code, output
    job.finished = timezone.now()
    spec = task.workflow.definition["nodes"][job.node]
    passed = code == 0
    job.status = "ok" if passed else "error"
    if code in (124, 125) or timezone.now() >= job.deadline or task.revision != job.context.number:
        job.status = "review"
    if job.cancel:
        job.status = "cancelled"
    if spec.get("evaluate"):
        from .models import Experiment
        Experiment.objects.filter(task=task).update(verdict="pending", evidence={})
    if passed and job.status == "ok" and spec.get("evaluate"):
        from .experiments import evaluate
        from .models import Experiment
        try:
            passed = evaluate(Experiment.objects.get(task=task), json.loads(output), job)
        except (ValueError, ValidationError, Experiment.DoesNotExist):
            passed = False
        if not passed:
            job.status = "error"
    job.save()
    if job.status == "error" and spec["kind"] == "agent" and code == 77 and output.startswith("RSI_ACCESS: "):
        task.status = "awaiting_access"
        task.save(update_fields=["status"])
        return
    if spec.get("decision") == "result" and job.status == "ok":
        try:
            choice = json.loads(output)["decision"]
        except (ValueError, TypeError, KeyError):
            choice = None
        if choice not in ("success", "failure"):
            job.status = "review"
            job.save(update_fields=["status"])
        else:
            passed = choice == "success"
            if not passed:
                job.status = "error"
                job.save(update_fields=["status"])
    if job.status == "cancelled":
        task.status = "review"
        task.save(update_fields=["status"])
        return
    if job.status == "review" or spec.get("decision") == "human":
        task.status = "review"
        task.save(update_fields=["status"])
    elif spec.get("decision") == "agent":
        task.status = "judging"
        task.save(update_fields=["status"])
        workflow, _ = Workflow.objects.get_or_create(name=f"判定/{spec['judge']}/{job.pool}", version=1,
            defaults={"definition": {"start": "判定", "nodes": {"判定": {"kind": "agent",
                "action": spec["judge"], "pool": job.pool, "success": "done", "failure": "failed"}}}})
        prompt = f"{current(task).text}\n退出码：{code}\n输出：{output}\n返回 JSON：decision 为 success 或 failure，并说明 reason。"
        child = create_task(workflow, f"判定：{task.title}"[:240], prompt, "workflow", task)
        child.decision_for = job
        child.save(update_fields=["decision_for"])
    else:
        target = spec["success" if passed else "failure"]
        if spec.get("wait_children") and Task.objects.filter(parent=task).exclude(status__in=["done", "document"]).exists():
            task.status = "review"
            task.save(update_fields=["status"])
        else:
            enter(task, target)
