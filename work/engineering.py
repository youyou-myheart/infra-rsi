"""Build a reviewable engineering workflow from ordinary form fields."""
from django import forms
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db.models import Max
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render

from . import catalog, engine
from .models import Agent, AgentGroup, Workflow


class EngineeringForm(forms.Form):
    name = forms.CharField(label="工程模板名称", max_length=120, initial="工程持续优化")
    project = forms.ModelChoiceField(label="所属工作区", queryset=Group.objects.none(), required=False)
    agent = forms.ModelChoiceField(label="执行 Agent", queryset=Agent.objects.none(), required=False)
    agent_group = forms.ModelChoiceField(label="或指定 Agent 组", queryset=AgentGroup.objects.none(), required=False)
    pool = forms.CharField(label="执行机器池", max_length=120, initial="dev")
    action = forms.CharField(label="脚本 Runner 动作", max_length=120, initial="pipeline")
    fixed = forms.BooleanField(label="固定候选提交并按测试报告合入", required=False, initial=True)
    repository = forms.CharField(label="Runner 上的仓库名称", required=False, max_length=120,
        help_text="对应 Agent 动作 repo 路径的目录名。运行时创建专用仓库和 rsi/task-任务号 分支。")
    baseline = forms.CharField(label="基线提交或引用", initial="HEAD", required=False, max_length=160)
    accept = forms.CharField(label="本轮合入条件", required=False, widget=forms.Textarea,
        help_text="对 case 最后一行 JSON 判定，每行一个条件，全部满足才合入。例如 head_ok == true")
    stop = forms.CharField(label="最终停止条件", required=False, widget=forms.Textarea,
        help_text="合入后检查同一份报告。支持布尔值及数值阈值，例如 latency_ms <= 20。")
    goal = forms.CharField(label="最终目标与验收证据", widget=forms.Textarea, help_text="写清目标值、测试方法、不能退化的指标和停止条件。")
    max_cycles = forms.IntegerField(label="最多尝试轮数", min_value=1, max_value=100, initial=5)
    approve_deploy = forms.BooleanField(label="部署前人工审批", required=False, initial=True)
    approve_merge = forms.BooleanField(label="合入前人工审批", required=False, initial=True)
    deploy = forms.CharField(label="部署脚本", widget=forms.Textarea, initial="set -euo pipefail\n./ci/deploy.sh")
    cases = forms.CharField(label="流水线 case 脚本", widget=forms.Textarea, initial="set -euo pipefail\n./ci/run-cases.sh")
    merge = forms.CharField(label="合入脚本", widget=forms.Textarea, initial="set -euo pipefail\n./ci/merge.sh")
    rollback = forms.CharField(label="回滚脚本", widget=forms.Textarea, initial="set -euo pipefail\n./ci/rollback.sh")

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and self.data.get("fixed"):
            for key in ("merge", "rollback", "deploy"):
                self.fields[key].required = False
        self.fields["project"].queryset = Group.objects.all() if user.is_superuser else user.groups.all()
        self.fields["project"].required = user.groups.exists() and not user.is_superuser
        self.fields["agent"].queryset = catalog.agents(user).filter(enabled=True)
        self.fields["agent_group"].queryset = catalog.scoped(user, AgentGroup.objects.filter(enabled=True))
        self.initial["project"] = getattr(user, "active_workspace", None)

    def clean(self):
        data = super().clean()
        if data.get("fixed"):
            from verified_run import conditions
            for key in ("repository", "baseline"):
                if not data.get(key):
                    self.add_error(key, "固定候选模式需要此项")
            for key in ("accept", "stop"):
                try:
                    conditions(data.get(key, ""))
                except ValueError as exc:
                    self.add_error(key, str(exc))
        if bool(data.get("agent")) == bool(data.get("agent_group")):
            raise ValidationError("请选择一个 Agent 或 Agent 组")
        obj = data.get("agent") or data.get("agent_group")
        if obj.project_id != getattr(data.get("project"), "pk", None):
            raise ValidationError("执行者必须属于所选工作区")
        return data


def definition(data):
    binding = {"agent": data["agent"].pk} if data.get("agent") else {"agent_group": data["agent_group"].pk}
    def agent(success, failure, instruction, result=False):
        return {"kind": "agent", **binding, "success": success, "failure": failure, "timeout": 1800,
                "decision": "result" if result else "auto", "settings": {"instruction": instruction}}
    def script(key, success, failure):
        return {"kind": "job", "pool": data["pool"], "action": data["action"], "success": success,
                "failure": failure, "timeout": 1800, "settings": {"pipeline": {"script": data[key], "artifacts": []}}}
    judge = '仅返回 JSON 对象，decision 为 success 或 failure，reason 解释结论，evidence 列出真实证据；证据不足不得返回 success。'
    graph = {"mode": "nodes", "start": "代码修改", "shared_workspace": True, "max_cycles": data["max_cycles"],
        "budget": min(data["max_cycles"] * 12, 1000), "fields": {"goal": {"type": "text", "label": "最终目标", "required": True, "default": data["goal"]}},
        "nodes": {
            "代码修改": agent("代码审查", "回滚", "根据任务目标和上轮证据修改代码，保留可核对的 diff；失败后应修正方案再试。"),
            "代码审查": agent("部署", "回滚", "审查本轮代码质量与正确性。" + judge, True),
            "部署": script("deploy", "流水线 case", "回滚"),
            "流水线 case": script("cases", "优化评估", "回滚"),
            "优化评估": agent("代码合入", "回滚", "检查本轮优化是否合格、case 是否全部通过；比较指标与回归结果。" + judge, True),
            "代码合入": script("merge", "目标判断", "恢复核对"),
            "目标判断": agent("done", "代码修改", "基于已合入的版本判断最终目标是否达成；未达到则继续下一轮。" + judge, True),
            "回滚": script("rollback", "代码修改", "恢复核对"),
            "恢复核对": {"kind": "human", "success": "代码修改", "failure": "failed"},
        }}
    if data.get("fixed"):
        graph["release"] = {key: data[key] for key in ("repository", "cases", "accept", "stop")}
        graph["fields"]["commit"] = {"type":"text", "label":"基线提交或引用", "required":True, "default":data["baseline"]}
        nodes = graph["nodes"]
        nodes["代码修改"]["settings"]["instruction"] += " 仅修改工作树，提交由平台在下一步固定。"
        nodes["代码审查"]["settings"]["instruction"] += " 审查当前 HEAD 相对本轮基线的变更，保持候选工作树干净。"
        nodes["代码修改"]["success"] = "固定候选"
        nodes["固定候选"] = {"success":"代码审查", "failure":"恢复核对"}
        for name, step in (("固定候选","freeze"), ("部署","deploy"), ("流水线 case","test"),
                           ("优化评估","accept"), ("代码合入","merge"), ("目标判断","goal"), ("回滚","rollback")):
            old = nodes[name]
            nodes[name] = {"kind":"job", "pool":data["pool"], "action":data["action"], "timeout":1800,
                           "success":old["success"], "failure":old["failure"], "settings":{"release_step":step},
                           "decision":"result" if step in ("accept","goal") else "auto"}
    for flag, previous, following, name in (("approve_deploy", "代码审查", "部署", "部署审批"),
                                           ("approve_merge", "优化评估", "代码合入", "合入审批")):
        if data.get(flag):
            graph["nodes"][previous]["success"] = name
            graph["nodes"][name] = {"kind": "human", "success": following, "failure": "回滚"}
    return graph


@login_required
@transaction.atomic
def create(request):
    form = EngineeringForm(request.POST or None, user=request.user)
    if request.method == "GET":
        preset = request.GET.get("preset", "service")
        if preset == "self":
            form.initial.update(name="infra-rsi 健康探针自优化", repository="infra-rsi", accept="head_ok == true",
                stop="head_ok == true\nno_store == true", baseline="HEAD",
                goal="修改 work/progress.py 的健康探针：支持 GET/HEAD，拒绝 POST；健康响应须禁止缓存。根据上一轮 case 继续改进。",
                cases="""RSI_SECRET_KEY=local-probe RSI_DB=:memory: python3 manage.py shell -c '
import json
from django.test import Client
c = Client(HTTP_HOST="localhost")
g,h,p = c.get("/health/"),c.head("/health/"),c.post("/health/")
print(json.dumps({"head_ok":g.status_code==200 and g.json()=={"status":"ok"} and h.status_code==200 and not h.content and p.status_code==405, "no_store":all("no-store" in r.get("Cache-Control","").split(", ") for r in (g,h))}))'""")
        elif preset == "python":
            form.initial.update(name="Python 工程优化", fixed=False, cases="set -euo pipefail\npython3 -m unittest discover -s tests",
                                goal="全部测试通过；记录每轮耗时与回归证据。")
        elif preset == "node":
            form.initial.update(name="Node 工程优化", fixed=False, cases="set -euo pipefail\nnpm ci\nnpm test\nnpm run build",
                                goal="测试与构建全部通过；记录每轮指标与回归证据。")
    if request.method == "POST" and form.is_valid():
        try:
            graph = definition(form.cleaned_data)
            engine.validate_flow(graph)
            name = form.cleaned_data["name"]
            flow = Workflow(name=name, version=(Workflow.objects.filter(name=name).aggregate(v=Max("version"))["v"] or 0) + 1,
                            creator=request.user, project=form.cleaned_data["project"], definition=graph, published=False,
                            description="代码修改 → review → 部署 → case → 评估 → 合入 → 判断目标；失败回滚后重试。",
                            initial_text=form.cleaned_data["goal"])
            # Validate permissions and pool compatibility before persisting a draft.
            flow.published = True
            _, bindings = catalog.snapshot(flow, flow.project, request.user.username)
            if any(config["pool"] != form.cleaned_data["pool"] for config in bindings.values()):
                raise ValidationError("Agent 与脚本必须位于同一机器池，以共享工程目录")
            flow.published = False
            with transaction.atomic():
                flow.save()
            return redirect("config_edit", "workflows", flow.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
        except IntegrityError:
            form.add_error(None, "模板名称或版本已被使用，请刷新后重试")
    return render(request, "engineering.html", {"form": form})
