from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db.models import Q

from . import catalog, engine
from .models import Agent, AgentGroup, Automation, Machine, Skill, Workflow


class ProjectForm(forms.ModelForm):
    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        projects = Group.objects.all() if user.is_superuser else user.groups.all()
        self.fields["project"].queryset = projects
        self.fields["project"].label = "所属项目"
        self.fields["project"].empty_label = "默认项目"
        self.fields["project"].required = False
        if not self.instance.pk and getattr(user, "active_workspace", None):
            self.initial["project"] = user.active_workspace.pk
        if projects.exists() and not user.is_superuser:
            self.fields["project"].required = True
            self.fields["project"].empty_label = None
            if not self.instance.pk and not self.initial.get("project"):
                self.initial["project"] = projects.first().pk
        if self.instance.pk:
            self.fields["project"].disabled = True
        for field in self.fields.values():
            if isinstance(field.widget, forms.Textarea):
                field.widget.attrs["rows"] = 4


class AgentForm(ProjectForm):
    version = forms.IntegerField(widget=forms.HiddenInput)
    concurrency = forms.IntegerField(label="最大同时执行数", min_value=1, max_value=64, initial=1)

    class Meta:
        model = Agent
        fields = ["name", "description", "project", "action", "pool", "model", "profile", "instructions",
                  "skills", "concurrency", "shared", "allowed_users", "enabled"]
        labels = {"name": "Agent 名称", "description": "职责摘要", "action": "Runner 动作名", "pool": "机器池",
                  "model": "模型", "profile": "运行配置", "instructions": "职责与执行要求", "skills": "Skill 版本",
                  "shared": "项目内共享", "allowed_users": "额外授权成员", "enabled": "启用"}
        help_texts = {"action": "必须与机器上 actions 文件中的动作名一致。", "model": "留空使用 Runner 默认模型。",
                      "profile": "可选；对应 Runner 动作中的 profiles。命令、凭据及 MCP 保留在机器本地。",
                      "allowed_users": "未共享时，仅创建者和指定成员可使用。", "skills": "按住 ⌘ / Ctrl 多选；固定具体版本。"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["version"] = self.instance.version or 1
        attached = self.instance.skills.values("pk") if self.instance.pk else []
        self.fields["skills"].queryset = catalog.scoped(self.user, Skill.objects.filter(Q(archived=False) | Q(pk__in=attached)))
        users = get_user_model().objects.filter(is_active=True)
        if not self.user.is_superuser:
            users = users.filter(groups__in=self.user.groups.all()).distinct() if self.user.groups.exists() else users.filter(groups=None)
        self.fields["allowed_users"].queryset = users
        for name in ("pool", "action", "profile"):
            self.fields[name].widget.attrs["list"] = "known-" + name

    def clean(self):
        data = super().clean()
        project = data.get("project")
        for skill in data.get("skills", []):
            if skill.project_id != getattr(project, "pk", None):
                self.add_error("skills", "Skill 必须属于同一个项目")
        for user in data.get("allowed_users", []):
            if (project and not user.groups.filter(pk=project.pk).exists()) or (not project and user.groups.exists()):
                self.add_error("allowed_users", "授权成员必须属于同一个项目")
        return data


class AgentGroupForm(ProjectForm):
    class Meta:
        model = AgentGroup
        fields = ["name", "description", "project", "members", "enabled"]
        labels = {"name": "组名称", "description": "分工与用途", "members": "Agent 成员", "enabled": "启用"}
        help_texts = {"members": "创建任务时从可用成员中选择负载较低者，并固定执行配置。按住 ⌘ / Ctrl 多选。"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["members"].queryset = catalog.agents(self.user).filter(enabled=True)
        self.fields["members"].required = True

    def clean(self):
        data = super().clean()
        for agent in data.get("members", []):
            if agent.project_id != getattr(data.get("project"), "pk", None):
                self.add_error("members", "组内 Agent 必须属于同一个工作区")
        return data


class SkillForm(ProjectForm):
    class Meta:
        model = Skill
        fields = ["name", "description", "project", "content"]
        labels = {"name": "Skill 名称", "description": "用途", "content": "执行指导"}
        help_texts = {"content": "填写适用场景、步骤、证据要求与完成条件。保存后成为固定版本。"}


class MachineForm(ProjectForm):
    slots = forms.IntegerField(label="并发槽位", min_value=1, max_value=64, initial=1)
    labels = forms.CharField(label="标签", required=False, help_text="逗号分隔，例如 linux,x86_64,staging")

    class Meta:
        model = Machine
        fields = ["name", "project", "pool", "slots", "labels", "enabled", "draining"]
        labels = {"name": "机器名称", "pool": "机器池", "enabled": "允许连接", "draining": "排空：停止领取新任务"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["labels"] = ", ".join(self.instance.labels)
            self.fields["name"].disabled = True

    def clean_labels(self):
        return list(dict.fromkeys(v.strip() for v in self.cleaned_data["labels"].split(",") if v.strip()))


class FlowForm(ProjectForm):
    shared_workspace = forms.BooleanField(label="在同一机器共享工程目录", required=False, help_text="代码修改、review、脚本节点使用同一工程目录；所有动作须在同一机器池。")
    max_cycles = forms.IntegerField(label="最多尝试轮数", min_value=1, max_value=100, required=False, help_text="每次进入起始节点计一轮；留空仅使用节点预算。")
    mode = forms.ChoiceField(label="模板类型", choices=[("nodes", "节点流程"), ("script", "脚本流水线")], required=False, initial="nodes")
    start = forms.CharField(label="起始节点", max_length=120, required=False)
    budget = forms.IntegerField(label="最多执行节点数", min_value=1, max_value=1000, initial=32)
    script = forms.CharField(label="流水线脚本（Bash）", required=False, max_length=65536,
                             widget=forms.Textarea(attrs={"rows": 18, "spellcheck": "false"}),
                             help_text="顺序部署服务、等待就绪并运行 case；命令失败即停止。用 trap 清理或回滚。参数从 RSI_INPUTS_JSON 读取。")
    script_pool = forms.CharField(label="执行机器池", max_length=120, required=False, initial="dev")
    script_action = forms.CharField(label="Runner 动作名", max_length=120, required=False, initial="pipeline",
                                   help_text="机器上须显式配置 pipeline 驱动；脚本在 Runner 的工作目录执行。")
    script_timeout = forms.IntegerField(label="流水线超时（秒）", min_value=1, max_value=86400, required=False, initial=1800)
    script_artifacts = forms.CharField(label="回收产物", required=False, widget=forms.Textarea(attrs={"rows": 3}),
                                      help_text="每行一个相对工作目录的文件路径，如 reports/junit.xml；单文件最大 1 MiB。")
    script_review = forms.BooleanField(label="执行后等待人工验收", required=False, initial=True)

    class Meta:
        model = Workflow
        fields = ["name", "description", "project", "initial_text"]
        labels = {"name": "模板名称", "description": "使用场景", "initial_text": "首条消息模板"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["script"].widget.attrs["rows"] = 22
        self.fields["script_artifacts"].widget.attrs["rows"] = 3

    def clean(self):
        data = super().clean()
        data["mode"] = data.get("mode") or "nodes"
        if data["mode"] == "script":
            for key in ("script", "script_pool", "script_action", "script_timeout"):
                if not data.get(key):
                    self.add_error(key, "脚本流水线需要填写此项")
            from pipeline_actions import validate_script, validate_artifacts
            try:
                if data.get("script"):
                    validate_script(data["script"])
                data["artifact_paths"] = validate_artifacts((data.get("script_artifacts") or "").splitlines())
            except ValueError as exc:
                self.add_error("script", str(exc))
        elif not data.get("start"):
            self.add_error("start", "请填写起始节点")
        return data


class NodeForm(forms.Form):
    name = forms.CharField(label="节点名称", max_length=120)
    kind = forms.ChoiceField(label="执行方式", choices=[("human", "人工确认"), ("agent", "Agent"), ("job", "流水线动作")])
    agent = forms.ModelChoiceField(label="Agent", queryset=Agent.objects.none(), required=False)
    agent_group = forms.ModelChoiceField(label="Agent 组", queryset=AgentGroup.objects.none(), required=False)
    action = forms.CharField(label="动作名", required=False, max_length=120)
    pool = forms.CharField(label="机器池", required=False, max_length=120)
    machine = forms.ModelChoiceField(label="指定机器", queryset=Machine.objects.none(), to_field_name="name", required=False,
                                     help_text="留空由池内机器领取；共享工程目录时沿用首个节点的机器。")
    success = forms.CharField(label="成功后", max_length=120, initial="done", help_text="填节点名称；done 表示完成。")
    failure = forms.CharField(label="失败后", max_length=120, initial="failed", help_text="填节点名称；failed 表示结束。")
    timeout = forms.IntegerField(label="超时（秒）", min_value=1, max_value=86400, initial=480)
    decision = forms.ChoiceField(label="结果判定", choices=[("auto", "按退出码"), ("human", "人工验收"), ("agent", "评判动作"), ("result", "读取结果 JSON decision")])
    script = forms.CharField(label="节点脚本（Bash）", required=False, widget=forms.Textarea(attrs={"rows": 8}), help_text="用于 job 节点；动作须启用 pipeline 驱动。与同一工程的其他步骤共享代码目录。")
    judge = forms.CharField(label="评判动作名", required=False, max_length=120)
    approver = forms.CharField(label="指定审批人", required=False, max_length=150)
    labels = forms.CharField(label="机器标签", required=False)
    same_machine_as = forms.CharField(label="沿用哪个节点的机器", required=False, max_length=120)
    wait_children = forms.BooleanField(label="等待子任务完成", required=False)
    evaluate = forms.BooleanField(label="执行 RSI 对照评估", required=False)
    settings = forms.JSONField(label="额外运行设置", required=False, initial=dict)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["agent"].queryset = catalog.agents(user).filter(enabled=True)
        self.fields["agent_group"].queryset = catalog.scoped(user, AgentGroup.objects.filter(enabled=True))
        self.fields["machine"].queryset = catalog.scoped(user, Machine.objects.filter(enabled=True))


class InputForm(forms.Form):
    name = forms.RegexField(label="参数名", regex=r"^[a-zA-Z][a-zA-Z0-9_]*$", max_length=120)
    label = forms.CharField(label="显示名称", max_length=120)
    type = forms.ChoiceField(label="类型", choices=[("text", "文本"), ("integer", "整数")])
    required = forms.BooleanField(label="必填", required=False)
    default = forms.CharField(label="默认值", required=False)


Nodes = forms.formset_factory(NodeForm, extra=0, can_delete=True, max_num=50, validate_max=True)
Inputs = forms.formset_factory(InputForm, extra=0, can_delete=True, max_num=50, validate_max=True)


def graph_from_forms(form, nodes, inputs, original):
    graph = {**original, "mode": form.cleaned_data["mode"], "start": form.cleaned_data["start"],
             "budget": form.cleaned_data["budget"], "nodes": {}, "fields": {}}
    graph["shared_workspace"] = form.cleaned_data["shared_workspace"]
    graph.pop("max_cycles", None)
    if form.cleaned_data.get("max_cycles"):
        graph["max_cycles"] = form.cleaned_data["max_cycles"]
    for row in ([] if graph["mode"] == "script" else nodes.cleaned_data):
        if not row or row.get("DELETE"):
            continue
        name = row["name"]
        if name in graph["nodes"]:
            raise ValidationError("节点名称不可重复")
        spec = {**original.get("nodes", {}).get(name, {}), **{k: row[k] for k in (
            "kind", "action", "pool", "success", "failure", "timeout", "decision", "judge", "approver",
            "same_machine_as", "wait_children", "evaluate")}}
        spec["settings"] = row.get("settings") or {}
        spec.pop("machine", None)
        if row.get("machine"):
            if row["machine"].project_id != getattr(form.cleaned_data.get("project"), "pk", None):
                raise ValidationError("指定机器必须属于同一个工作区")
            spec["machine"] = row["machine"].name
        spec["labels"] = [s.strip() for s in row["labels"].split(",") if s.strip()]
        spec.pop("agent", None)
        if row.get("agent"):
            if row["kind"] != "agent" or row["agent"].project_id != getattr(form.cleaned_data.get("project"), "pk", None):
                raise ValidationError("Agent 节点必须选择同项目的 Agent")
            spec["agent"] = row["agent"].pk
        spec.pop("agent_group", None)
        if row.get("agent_group"):
            if row.get("agent") or row["kind"] != "agent" or row["agent_group"].project_id != getattr(form.cleaned_data.get("project"), "pk", None):
                raise ValidationError("Agent 与组二选一，并须属于同一个工作区")
            spec["agent_group"] = row["agent_group"].pk
        if row.get("script"):
            spec["settings"]["pipeline"] = {"script": row["script"], "artifacts": spec["settings"].get("pipeline", {}).get("artifacts", [])}
        graph["nodes"][name] = spec
    for row in inputs.cleaned_data:
        if not row or row.get("DELETE"):
            continue
        if row["name"] in graph["fields"]:
            raise ValidationError("参数名不可重复")
        field = {k: row[k] for k in ("label", "type", "required")}
        if row["default"] != "":
            try:
                field["default"] = int(row["default"]) if row["type"] == "integer" else row["default"]
            except ValueError:
                raise ValidationError("整数参数的默认值须为整数")
        graph["fields"][row["name"]] = field
    if graph["mode"] == "script":
        data = form.cleaned_data
        graph["start"] = "流水线"
        graph["nodes"] = {"流水线": {"kind": "job", "pool": data["script_pool"], "action": data["script_action"],
            "timeout": data["script_timeout"], "decision": "human" if data["script_review"] else "auto",
            "success": "done", "failure": "failed", "settings": {"pipeline": {
                "script": data["script"], "artifacts": data["artifact_paths"]}}}}
    return graph


class AutomationForm(ProjectForm):
    interval_minutes = forms.IntegerField(label="间隔（分钟）", min_value=1, max_value=525600, initial=60)
    daily_limit = forms.IntegerField(label="每日最多创建任务数", min_value=1, max_value=1000, initial=24)

    class Meta:
        model = Automation
        fields = ["name", "project", "workflow", "kind", "interval_minutes", "daily_limit", "title", "text", "inputs", "enabled"]
        labels = {"name": "自动化名称", "workflow": "模板版本", "kind": "触发方式", "title": "任务标题",
                  "text": "首条消息", "inputs": "模板参数（JSON）", "enabled": "启用"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["workflow"].queryset = catalog.flows(self.user).filter(published=True, archived=False).exclude(name="上下文记录")
        self.fields["inputs"].required = False

    def clean(self):
        data = super().clean()
        flow = data.get("workflow")
        data["inputs"] = data.get("inputs") or {}
        if not isinstance(data["inputs"], dict):
            self.add_error("inputs", "须为 JSON 对象")
        if flow:
            catalog.snapshot(flow, data.get("project"), self.user.username)
            engine.validate_inputs(flow, data["inputs"])
        return data
