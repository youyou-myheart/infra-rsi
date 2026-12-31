from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Workspace(models.Model):
    group = models.OneToOneField("auth.Group", on_delete=models.CASCADE)
    owner = models.ForeignKey("auth.User", on_delete=models.PROTECT)


class WorkspaceInvite(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    token_hash = models.CharField(max_length=64, unique=True)
    username = models.CharField(max_length=150)
    expires = models.DateTimeField()
    used = models.BooleanField(default=False)
    revoked = models.BooleanField(default=False)
    role = models.CharField(max_length=16, default="member", choices=[("admin", "管理员"), ("member", "成员"), ("viewer", "只读")])


class Membership(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    user = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    role = models.CharField(max_length=16, default="member", choices=WorkspaceInvite._meta.get_field("role").choices)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["workspace", "user"], name="unique_workspace_member")]


class AuditLog(models.Model):
    project = models.ForeignKey("auth.Group", null=True, on_delete=models.PROTECT)
    actor = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=120)
    target = models.CharField(max_length=240)
    created = models.DateTimeField(auto_now_add=True)


class AgentGroup(models.Model):
    project = models.ForeignKey("auth.Group", null=True, blank=True, on_delete=models.PROTECT)
    creator = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=300, blank=True)
    members = models.ManyToManyField("Agent", blank=True)
    enabled = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Workflow(models.Model):
    project = models.ForeignKey("auth.Group", null=True, blank=True, on_delete=models.PROTECT)
    creator = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.PROTECT)
    description = models.TextField(blank=True)
    initial_text = models.TextField(blank=True)
    published = models.BooleanField(default=True)
    archived = models.BooleanField(default=False)
    name = models.CharField(max_length=120)
    version = models.PositiveIntegerField()
    definition = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["name", "version"], name="unique_workflow_version")]

    def __str__(self):
        return f"{self.name} v{self.version}"

    def save(self, *args, **kwargs):
        previous = type(self).objects.filter(pk=self.pk).first() if self.pk else None
        if previous and previous.published and any(getattr(previous, field) != getattr(self, field) for field in (
                "name", "version", "definition", "description", "initial_text", "project_id", "creator_id", "published")):
            raise ValidationError("已发布的模板不可修改，请复制新版本")
        super().save(*args, **kwargs)


class Task(models.Model):
    requested_by = models.ForeignKey("auth.User", null=True, on_delete=models.PROTECT)
    bindings = models.JSONField(default=dict)
    @property
    def state_label(self):
        return {"queued": "排队中", "running": "执行中", "judging": "Agent 评判中", "waiting": "等待确认",
                "review": "待复核", "failed": "失败", "done": "完成", "exhausted": "预算耗尽",
                "awaiting_access": "等待账号授权", "document": "上下文"}.get(self.status, self.status)
    decision_for = models.OneToOneField("Attempt", null=True, on_delete=models.PROTECT, related_name="decision_task")
    project = models.ForeignKey("auth.Group", null=True, on_delete=models.PROTECT)
    inputs = models.JSONField(default=dict)
    owner = models.CharField(max_length=160, blank=True)
    topic = models.CharField(max_length=120, blank=True)
    source = models.CharField(max_length=160, blank=True)
    title = models.CharField(max_length=240)
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT)
    parent = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    node = models.CharField(max_length=120)
    status = models.CharField(max_length=20)
    revision = models.PositiveIntegerField(default=1)
    steps = models.PositiveIntegerField(default=0)
    cycles = models.PositiveIntegerField(default=0)


class Revision(models.Model):
    edit = models.JSONField(default=dict)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="revisions")
    number = models.PositiveIntegerField()
    text = models.TextField()
    author = models.CharField(max_length=160)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["task", "number"], name="unique_task_revision")]


class Comment(models.Model):
    application = models.JSONField(default=dict)
    base = models.ForeignKey(Revision, on_delete=models.PROTECT)
    child = models.OneToOneField(Task, on_delete=models.PROTECT)
    start = models.PositiveIntegerField()
    end = models.PositiveIntegerField()
    question = models.TextField()
    status = models.CharField(max_length=16, default="open")


class Machine(models.Model):
    creator = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.PROTECT)
    project = models.ForeignKey("auth.Group", null=True, on_delete=models.PROTECT)
    draining = models.BooleanField(default=False)
    capabilities = models.JSONField(default=dict)
    slots = models.PositiveIntegerField(default=1)
    labels = models.JSONField(default=list)
    name = models.CharField(max_length=120, unique=True)
    pool = models.CharField(max_length=120)
    token_hash = models.CharField(max_length=128)
    enabled = models.BooleanField(default=True)
    last_seen = models.DateTimeField(null=True)


class Attempt(models.Model):
    created = models.DateTimeField(default=timezone.now)
    started = models.DateTimeField(null=True)
    finished = models.DateTimeField(null=True)
    cycle = models.PositiveIntegerField(default=0)
    agent = models.ForeignKey("Agent", null=True, on_delete=models.PROTECT)
    config = models.JSONField(default=dict)
    session = models.CharField(max_length=180, blank=True)
    resume = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    cancel = models.BooleanField(default=False)
    target = models.CharField(max_length=120, blank=True)
    task = models.ForeignKey(Task, on_delete=models.CASCADE)
    node = models.CharField(max_length=120)
    sequence = models.PositiveIntegerField()
    context = models.ForeignKey(Revision, on_delete=models.PROTECT)
    pool = models.CharField(max_length=120)
    action = models.CharField(max_length=120)
    machine = models.ForeignKey(Machine, null=True, on_delete=models.PROTECT)
    status = models.CharField(max_length=16, default="queued")
    deadline = models.DateTimeField(null=True)
    output = models.TextField(blank=True)
    exit_code = models.IntegerField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["task", "sequence"], name="unique_task_attempt")]


class Event(models.Model):
    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE)
    sequence = models.PositiveIntegerField()
    channel = models.CharField(max_length=16)
    text = models.TextField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["attempt", "sequence"], name="unique_run_event")]


class Baseline(models.Model):
    scope = models.CharField(unique=True, max_length=120)
    version = models.CharField(max_length=160)
    generation = models.PositiveIntegerField(default=0)


class Experiment(models.Model):
    task = models.OneToOneField(Task, on_delete=models.PROTECT)
    scope = models.ForeignKey(Baseline, on_delete=models.PROTECT)
    generation = models.PositiveIntegerField()
    baseline = models.CharField(max_length=160)
    candidate = models.CharField(max_length=160)
    policy = models.JSONField()
    evidence = models.JSONField(default=dict)
    verdict = models.CharField(default="pending", max_length=16)
    promoted = models.BooleanField(default=False)


class Artifact(models.Model):
    attempt = models.ForeignKey(Attempt, on_delete=models.PROTECT)
    name = models.CharField(max_length=180)
    digest = models.CharField(max_length=64)
    content = models.BinaryField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["attempt", "name"], name="unique_run_artifact")]


class Skill(models.Model):
    project = models.ForeignKey("auth.Group", null=True, blank=True, on_delete=models.PROTECT)
    creator = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    version = models.PositiveIntegerField(default=1)
    description = models.CharField(max_length=300, blank=True)
    content = models.TextField()
    archived = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["creator", "name", "version"], name="unique_skill_version")]

    def __str__(self):
        return f"{self.name} v{self.version}"

    def save(self, *args, **kwargs):
        previous = type(self).objects.filter(pk=self.pk).first() if self.pk else None
        if previous and any(getattr(previous, field) != getattr(self, field) for field in (
                "name", "version", "description", "content", "project_id", "creator_id")):
            raise ValidationError("Skill 版本不可修改，请发布新版本")
        super().save(*args, **kwargs)


class Agent(models.Model):
    project = models.ForeignKey("auth.Group", null=True, blank=True, on_delete=models.PROTECT)
    creator = models.ForeignKey("auth.User", on_delete=models.PROTECT, related_name="owned_agents")
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=300, blank=True)
    instructions = models.TextField(blank=True)
    action = models.CharField(max_length=120)
    pool = models.CharField(max_length=120, default="dev")
    model = models.CharField(max_length=120, blank=True)
    profile = models.CharField(max_length=120, blank=True)
    concurrency = models.PositiveIntegerField(default=1)
    enabled = models.BooleanField(default=True)
    shared = models.BooleanField(default=True)
    allowed_users = models.ManyToManyField("auth.User", blank=True, related_name="invited_agents")
    skills = models.ManyToManyField(Skill, blank=True)
    version = models.PositiveIntegerField(default=1)

    def __str__(self):
        return self.name


class Automation(models.Model):
    project = models.ForeignKey("auth.Group", null=True, blank=True, on_delete=models.PROTECT)
    creator = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT)
    title = models.CharField(max_length=240)
    text = models.TextField(blank=True)
    inputs = models.JSONField(default=dict)
    kind = models.CharField(max_length=16, choices=[("interval", "定时"), ("webhook", "Webhook")])
    interval_minutes = models.PositiveIntegerField(default=60)
    daily_limit = models.PositiveIntegerField(default=24)
    enabled = models.BooleanField(default=False)
    token_hash = models.CharField(max_length=128, blank=True)
    next_due = models.DateTimeField(null=True)
    last_error = models.TextField(blank=True)


class Trigger(models.Model):
    automation = models.ForeignKey(Automation, on_delete=models.CASCADE)
    key = models.CharField(max_length=180)
    task = models.ForeignKey(Task, on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["automation", "key"], name="unique_trigger_key")]


class LocalConnection(models.Model):
    owner = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    provider = models.CharField(max_length=16)
    machine = models.OneToOneField(Machine, on_delete=models.PROTECT)
    agent = models.OneToOneField(Agent, on_delete=models.PROTECT)
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT)
    probe = models.ForeignKey(Task, null=True, blank=True, on_delete=models.SET_NULL)
    legacy_state = models.BooleanField(default=False)
    login_status = models.CharField(max_length=40, default="待检查")
    checked_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "provider"], name="unique_local_connection")]
