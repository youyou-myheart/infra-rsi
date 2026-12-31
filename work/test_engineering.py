"""Accounts, tenant boundaries and a real HTTP/Runner engineering cycle."""
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client, LiveServerTestCase, TestCase
from django.utils import timezone

import runner
from . import engine, engineering, operations
from .models import Agent, AgentGroup, Machine, Task, Workflow, Workspace, WorkspaceInvite
from .config_views import stamp


PASSWORD = "Testing-access-7821!"


class AccountWorkspaceTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner", password=PASSWORD)
        self.other = get_user_model().objects.create_user("other", password=PASSWORD)
        self.client.force_login(self.owner)

    def create_workspace(self, name="Team"):
        response = self.client.post("/workspaces/", {"op": "create", "name": name})
        self.assertEqual(response.status_code, 302)
        return Group.objects.get(name=name)

    def test_nonstaff_login_workspace_password_and_other_session_expiry(self):
        group = self.create_workspace()
        self.assertEqual(Workspace.objects.get(group=group).owner, self.owner)
        self.assertContains(self.client.get("/"), "Team")
        self.assertContains(self.client.get("/workspaces/"), "owner")
        other_session = Client()
        self.assertTrue(other_session.login(username="owner", password=PASSWORD))
        response = self.client.post("/accounts/password/", {"old_password": PASSWORD,
            "new_password1": "Changed-access-9931!", "new_password2": "Changed-access-9931!"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(other_session.get("/").status_code, 302)
        self.client.post("/accounts/logout/")
        self.assertContains(self.client.get("/accounts/login/"), "登录工作空间")
        self.assertFalse(self.client.login(username="owner", password=PASSWORD))
        self.assertTrue(self.client.login(username="owner", password="Changed-access-9931!"))

    def test_invite_registration_single_use_and_csrf(self):
        group = self.create_workspace()
        response = self.client.post("/workspaces/", {"op": "invite", "group": group.pk, "username": "new-member"})
        self.assertEqual(response.status_code, 200)
        invite_url = response.context["invite_url"]
        token = invite_url.split("invite=")[1]
        invite = WorkspaceInvite.objects.get()
        self.assertNotEqual(invite.token_hash, token)
        anonymous = Client()
        self.assertEqual(anonymous.get("/accounts/signup/").status_code, 403)
        response = anonymous.post("/accounts/signup/?invite=" + token, {
            "username": "wrong-user", "password1": PASSWORD, "password2": PASSWORD})
        self.assertContains(response, "邀请指定的账号")
        response = anonymous.post("/accounts/signup/?invite=" + token, {
            "username": "new-member", "password1": PASSWORD, "password2": PASSWORD})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(group.user_set.filter(username="new-member").exists())
        self.assertEqual(Client().get("/accounts/signup/?invite=" + token).status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post("/workspaces/", {"op": "create", "name": "CSRF"}).status_code, 403)

    def test_existing_user_accepts_invite_and_wrong_user_cannot(self):
        group = self.create_workspace()
        response = self.client.post("/workspaces/", {"op": "invite", "group": group.pk, "username": "other"})
        token = response.context["invite_url"].split("invite=")[1]
        self.assertEqual(self.client.post("/accounts/join/?invite=" + token).status_code, 403)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post("/accounts/join/?invite=" + token).status_code, 302)
        self.assertTrue(group.user_set.filter(pk=self.other.pk).exists())
        self.assertEqual(self.client.post("/workspaces/", {"op": "invite", "group": group.pk, "username": "third"}).status_code, 403)

    def test_workspace_switch_isolation_and_membership_revocation(self):
        first = self.create_workspace("First")
        second = self.create_workspace("Second")
        flow = Workflow.objects.create(name="First flow", version=1, project=first, creator=self.owner,
            definition={"start": "run", "nodes": {"run": {"kind": "job", "pool": "dev", "action": "check", "success": "done", "failure": "failed"}}})
        task = engine.create_task(flow, "First task", "", self.owner.username, project=first)
        self.assertEqual(self.client.get(f"/tasks/{task.pk}/").status_code, 404)
        self.client.post("/workspaces/", {"op": "switch", "group": first.pk})
        self.assertContains(self.client.get(f"/tasks/{task.pk}/"), "First task")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"/tasks/{task.pk}/").status_code, 404)
        self.other.groups.add(first)
        queued = engine.create_task(flow, "member task", "", self.other.username, project=first)
        self.client.force_login(self.owner)
        self.client.post("/workspaces/", {"op": "remove", "group": first.pk, "user": self.other.pk})
        machine = Machine.objects.create(name="first-machine", project=first, pool="dev", token_hash="test")
        claimed = engine.claim(machine, ["check"])
        self.assertEqual(claimed.task, task)
        engine.finish(machine, claimed.pk, 0, "ok")
        self.assertIsNone(engine.claim(machine, ["check"]))
        self.assertEqual(queued.attempt_set.get().status, "queued")

    def test_invalid_and_expired_invites_and_owner_protection(self):
        group = self.create_workspace()
        self.assertContains(self.client.post("/workspaces/", {"op": "invite", "group": group.pk, "username": "bad user"}), "有效的账号")
        self.assertContains(self.client.post("/workspaces/", {"op": "remove", "group": group.pk, "user": self.owner.pk}), "不能移除")
        WorkspaceInvite.objects.create(workspace=Workspace.objects.get(group=group), username="other",
            token_hash=hashlib.sha256(b"expired").hexdigest(), expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get("/accounts/join/?invite=expired").status_code, 404)


class EngineeringConfigurationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("builder")
        self.project = Group.objects.create(name="Build")
        self.user.groups.add(self.project)
        self.client.force_login(self.user)
        self.agent = Agent.objects.create(name="Coder", project=self.project, creator=self.user, pool="dev", action="code")
        self.group = AgentGroup.objects.create(name="Team", creator=self.user, project=self.project)
        self.group.members.add(self.agent)

    def data(self):
        return {"name": "Complete engineering", "project": self.project.pk, "agent_group": self.group.pk,
            "pool": "dev", "action": "pipeline", "goal": "达到测试目标", "max_cycles": 3,
            "deploy": "echo deploy", "cases": "echo cases", "merge": "echo merge", "rollback": "echo rollback"}

    def test_wizard_creates_editable_graph_and_group_snapshot(self):
        self.assertContains(self.client.get("/templates/engineering/"), "把整个工程串起来")
        response = self.client.post("/templates/engineering/", self.data())
        self.assertEqual(response.status_code, 302, response.content.decode())
        flow = Workflow.objects.get(name="Complete engineering")
        self.assertFalse(flow.published)
        self.assertTrue(flow.definition["shared_workspace"])
        self.assertEqual(flow.definition["nodes"]["优化评估"]["failure"], "回滚")
        self.assertEqual(flow.definition["nodes"]["目标判断"]["failure"], "代码修改")
        self.assertContains(self.client.get(response.url), "最多尝试轮数")
        flow.published = True
        flow.save()
        task = engine.create_task(flow, "Run", "Goal", self.user.username, project=self.project)
        self.assertEqual(task.bindings["代码修改"]["group"], self.group.pk)
        self.agent.instructions = "new instructions"
        self.agent.save()
        self.assertEqual(task.bindings["代码修改"]["instructions"], "")
        self.group.members.clear()
        machine = Machine.objects.create(name="dev", pool="dev", project=self.project, token_hash="x")
        self.assertIsNone(engine.claim(machine, ["code"]))

    def test_task_assignment_rejects_foreign_group_and_wrong_machine(self):
        flow = Workflow.objects.create(name="Generic", version=1, creator=self.user, project=self.project,
            definition={"start": "run", "nodes": {"run": {"kind": "agent", "action": "old", "pool": "dev", "success": "done", "failure": "failed"}}})
        response = self.client.post("/", {"workflow": flow.pk, "title": "Assigned", "assignment": f"agent_group:{self.group.pk}"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Task.objects.get(title="Assigned").attempt_set.get().agent, self.agent)
        foreign = Group.objects.create(name="Foreign")
        self.group.project = foreign
        self.group.save()
        response = self.client.post("/", {"workflow": flow.pk, "title": "Denied", "assignment": f"agent_group:{self.group.pk}"})
        self.assertContains(response, "不可用", status_code=400)
        machine = Machine.objects.create(name="wrong-pool", project=self.project, pool="other", token_hash="x")
        response = self.client.post("/", {"workflow": flow.pk, "title": "Denied", "machine": machine.pk})
        self.assertContains(response, "机器池不匹配", status_code=400)
        self.assertFalse(Task.objects.filter(title="Denied").exists())

    def test_preview_resolves_execution_without_enqueuing_and_requires_shared_capabilities(self):
        self.client.post("/templates/engineering/", self.data())
        flow = Workflow.objects.get(name="Complete engineering")
        flow.published = True
        flow.save()
        machine = Machine.objects.create(name="build", pool="dev", project=self.project, token_hash="x",
                                         last_seen=timezone.now(), capabilities={"code": {}})
        data = {"workflow": flow.pk, "title": "Trial", "op": "preview"}
        resp = self.client.post("/", data)
        self.assertContains(resp, "暂无能执行全部自动节点的在线机器")
        self.assertEqual(resp.context["launch_preview"]["rows"][0]["executor"], "Coder")
        machine.capabilities["pipeline"] = {}
        machine.save()
        self.assertEqual(self.client.post("/", data).context["launch_preview"]["common"], ["build"])
        self.assertFalse(Task.objects.exists())
        task = engine.create_task(flow, "Launch", "", self.user.username, project=self.project)
        self.assertIsNone(engine.claim(machine, ["code"]))
        self.assertEqual(engine.claim(machine, ["code", "pipeline"]).task_id, task.pk)

    def test_group_form_and_download_bundle(self):
        self.user.is_superuser = True
        self.user.save()
        session = self.client.session
        session["workspace"] = self.project.pk
        session.save()
        for kind in ("machines", "agents", "agent-groups", "workflows"):
            form = self.client.get(f"/settings/{kind}/new/").context["form"]
            self.assertEqual(form["project"].value(), self.project.pk)
        self.assertContains(self.client.get("/settings/agent-groups/"), "Team")
        response = self.client.post("/settings/agent-groups/new/", {"name": "Reviewers", "project": self.project.pk,
            "members": [self.agent.pk], "enabled": "on"})
        self.assertEqual(response.status_code, 302)
        archive = zipfile.ZipFile(io.BytesIO(self.client.get("/machines/runner.zip").content))
        self.assertIn("rsi-runner/runner.py", archive.namelist())
        self.assertIn("rsi-runner/install.sh", archive.namelist())
        self.assertFalse(any("token" in name for name in archive.namelist()))

    def test_generated_draft_publishes_from_editor_and_can_create_task(self):
        self.client.post("/templates/engineering/", self.data())
        flow = Workflow.objects.get(name="Complete engineering")
        response = self.client.get(f"/settings/workflows/{flow.pk}/")
        data = {"stamp": stamp(flow), "op": "publish"}
        for form in [response.context["form"], response.context["nodes"].management_form,
                     response.context["inputs"].management_form, *response.context["nodes"], *response.context["inputs"]]:
            for field in form:
                value = field.value()
                if value is None and getattr(field.field, "choices", None):
                    value = next(iter(field.field.choices))[0]
                if value is True:
                    data[field.html_name] = "on"
                elif value not in (None, False):
                    data[field.html_name] = value
        response = self.client.post(f"/settings/workflows/{flow.pk}/", data)
        self.assertEqual(response.status_code, 302, response.content.decode())
        flow.refresh_from_db()
        self.assertTrue(flow.published)
        self.assertTrue(flow.definition["shared_workspace"])
        self.assertEqual(flow.definition["max_cycles"], 3)
        self.assertEqual(flow.definition["nodes"]["部署"]["settings"]["pipeline"]["script"], "echo deploy")
        response = self.client.post("/", {"workflow": flow.pk, "title": "Published engineering"})
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(response.url), "尚无匹配机器")

    def test_human_start_counts_cycles_and_profile_mismatch_stays_queued(self):
        flow = Workflow.objects.create(name="Human loop", version=1, creator=self.user, project=self.project,
            definition={"start": "confirm", "max_cycles": 1, "nodes": {
                "confirm": {"kind": "human", "success": "confirm", "failure": "failed"}}})
        task = engine.create_task(flow, "human budget", "", self.user.username, project=self.project)
        engine.enter(task, "confirm")
        self.assertEqual(task.status, "exhausted")
        self.agent.profile = "isolated"
        self.agent.save()
        agent_flow = Workflow.objects.create(name="Profile", version=1, creator=self.user, project=self.project,
            definition={"start": "run", "nodes": {"run": {"kind": "agent", "agent": self.agent.pk, "success": "done", "failure": "failed"}}})
        engine.create_task(agent_flow, "profile", "", self.user.username, project=self.project)
        machine = Machine.objects.create(name="profile-machine", project=self.project, pool="dev", token_hash="x")
        self.assertIsNone(engine.claim(machine, ["code"]))
        machine.capabilities = {"code": {"profiles": ["isolated"]}}
        machine.save()
        self.assertIsNotNone(engine.claim(machine, ["code"]))

    def test_invalid_judgment_waits_for_review_and_cycle_budget_stops(self):
        graph = {"start": "judge", "max_cycles": 1, "nodes": {"judge": {"kind": "agent", "agent": self.agent.pk,
            "decision": "result", "success": "done", "failure": "judge"}}}
        flow = Workflow.objects.create(name="Judgment", creator=self.user, project=self.project, version=1, definition=graph)
        machine = Machine.objects.create(name="judge-machine", project=self.project, pool="dev", token_hash="x")
        task = engine.create_task(flow, "invalid", "", self.user.username, project=self.project)
        job = engine.claim(machine, ["code"])
        engine.finish(machine, job.pk, 0, '{"decision": "maybe"}')
        task.refresh_from_db()
        self.assertEqual(task.status, "review")
        second = engine.create_task(flow, "budget", "", self.user.username, project=self.project)
        job = engine.claim(machine, ["code"])
        engine.finish(machine, job.pk, 0, '{"decision": "failure"}')
        second.refresh_from_db()
        self.assertEqual(second.status, "exhausted")


class EngineeringRunnerTests(LiveServerTestCase):
    def test_real_runner_rolls_back_merges_iterates_and_reaches_goal(self):
        user = get_user_model().objects.create_user("runner-owner")
        project = Group.objects.create(name="Runner engineering")
        user.groups.add(project)
        agent = Agent.objects.create(name="Fixture agent", creator=user, project=project, action="code", pool="dev")
        data = {"agent": agent, "agent_group": None, "pool": "dev", "action": "pipeline", "max_cycles": 4,
                "goal": "third round passes", "deploy": "set -eu\ncp candidate.txt deployed.txt\necho deployed",
                "cases": "set -eu\ntest -s deployed.txt\necho cases-passed",
                "merge": "set -eu\ngit add candidate.txt\ngit -c user.name=Fixture -c user.email=fixture@example.com commit -m accepted\necho merged",
                "rollback": "set -eu\ngit restore -- candidate.txt\nrm -f deployed.txt\necho rolled-back"}
        graph = engineering.definition(data)
        flow = Workflow.objects.create(name="Live engineering", version=1, creator=user, project=project, definition=graph)
        machine = Machine.objects.create(name="fixture-machine", creator=user, project=project, pool="dev",
            token_hash=hashlib.sha256(b"fixture-token").hexdigest())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            (repo / "candidate.txt").write_text("baseline")
            subprocess.run(["git", "-C", str(repo), "add", "candidate.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                            "commit", "-m", "baseline"], check=True, capture_output=True)
            fixture = root / "fixture.py"
            fixture.write_text('''import json, pathlib, sys
job = json.load(sys.stdin)
round_file = pathlib.Path("round")
n = int(round_file.read_text()) if round_file.exists() else 0
node = job["node"]
if node == "代码修改":
    n += 1
    round_file.write_text(str(n))
    pathlib.Path("candidate.txt").write_text("candidate-" + str(n))
    print("modified round " + str(n))
else:
    decision = "failure" if (node == "优化评估" and n == 1) or (node == "目标判断" and n < 3) else "success"
    print(json.dumps({"decision": decision, "reason": "deterministic test fixture", "round": n}))
''')
            state = root / "state"
            state.mkdir()
            actions = {"code": {"driver": "command", "argv": [sys.executable, str(fixture)], "repo": str(repo)},
                       "pipeline": {"driver": "pipeline"}}
            task = engine.create_task(flow, "Three-round engineering", "fixture", user.username, project=project)
            for _ in range(30):
                if not runner.run_once(self.live_server_url, "fixture-token", actions, state / "receipt.json"):
                    break
            task.refresh_from_db()
            self.assertEqual(task.status, "done")
            rows = list(task.attempt_set.order_by("sequence"))
            self.assertEqual([r.node for r in rows].count("代码修改"), 3)
            self.assertEqual([r.node for r in rows].count("回滚"), 1)
            self.assertEqual([r.node for r in rows].count("代码合入"), 2)
            self.assertEqual({r.machine_id for r in rows}, {machine.pk})
            worktree = state / "workspaces" / f"task-{task.pk}"
            self.assertEqual((worktree / "candidate.txt").read_text(), "candidate-3")
            log = subprocess.check_output(["git", "-C", str(worktree), "log", "--format=%s"], text=True)
            self.assertEqual(log.splitlines(), ["accepted", "accepted", "baseline"])
            self.assertEqual({operations.payload(r)["workspace"] for r in rows}, {f"task-{task.pk}"})
