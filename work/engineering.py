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
        self.fields["project"].queryset = Group.objects.all() if user.is_superuser else user.groups.all()
        self.fields["project"].required = user.groups.exists() and not user.is_superuser
        self.fields["agent"].queryset = catalog.agents(user).filter(enabled=True)
        self.fields["agent_group"].queryset = catalog.scoped(user, AgentGroup.objects.filter(enabled=True))
        self.initial["project"] = getattr(user, "active_workspace", None)

    def clean(self):
        data = super().clean()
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
        if preset == "python":
            form.initial.update(name="Python 工程优化", cases="set -euo pipefail\npython3 -m unittest discover -s tests",
                                goal="全部测试通过；记录每轮耗时与回归证据。")
        elif preset == "node":
            form.initial.update(name="Node 工程优化", cases="set -euo pipefail\nnpm ci\nnpm test\nnpm run build",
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
