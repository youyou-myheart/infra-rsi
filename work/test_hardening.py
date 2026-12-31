import hashlib
import io
import json
import sqlite3
import subprocess
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, SimpleTestCase, override_settings

import release_actions
import runner
import runner_manage
from . import engine
from .models import AuditLog, Machine, Membership, Task, Workflow, Workspace, WorkspaceInvite


class WorkspaceProtectionTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner", email="owner@example.com", password="Original-Pass-728!")
        self.viewer = get_user_model().objects.create_user("viewer")
        self.group = Group.objects.create(name="Protected")
        self.workspace = Workspace.objects.create(group=self.group, owner=self.owner)
        self.owner.groups.add(self.group)
        self.viewer.groups.add(self.group)
        Membership.objects.create(workspace=self.workspace, user=self.viewer, role="viewer")
        self.flow = Workflow.objects.create(name="Flow", creator=self.owner, project=self.group, version=1,
            definition={"start": "run", "nodes": {"run": {"kind": "job", "pool": "dev", "action": "check", "success": "done", "failure": "failed"}}})
        self.task = engine.create_task(self.flow, "Visible", "", "owner", project=self.group)

    def test_viewer_can_read_but_cannot_write_or_schedule(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(f"/tasks/{self.task.pk}/status/").status_code, 200)
        for url, data in [("/", {"workflow": self.flow.pk, "title": "deny"}),
                          (f"/tasks/{self.task.pk}/", {"op": "retry"}),
                          ("/settings/agents/new/", {}), ("/templates/engineering/", {})]:
            self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertEqual(Task.objects.count(), 1)
        self.client.force_login(self.owner)
        self.client.post("/workspaces/", {"op": "role", "group": self.group.pk, "user": self.owner.pk, "role": "viewer"})
        self.assertFalse(Membership.objects.filter(user=self.owner).exists())

    def test_demoted_creator_cannot_claim_queued_work(self):
        task = engine.create_task(self.flow, "Later demoted", "", "owner", project=self.group)
        # A regular member can be demoted; the owner cannot.
        member = get_user_model().objects.create_user("member")
        member.groups.add(self.group)
        task.requested_by = member
        task.save()
        Membership.objects.create(workspace=self.workspace, user=member, role="viewer")
        machine = Machine.objects.create(name="runner", pool="dev", project=self.group, token_hash="x")
        claimed = engine.claim(machine, ["check"])
        self.assertEqual(claimed.task, self.task)
        engine.finish(machine, claimed.pk, 0, "ok")
        self.assertIsNone(engine.claim(machine, ["check"]))

    def test_admin_invites_can_be_revoked_without_exposing_tokens_in_audit(self):
        self.client.force_login(self.owner)
        response = self.client.post("/workspaces/", {"op": "invite", "group": self.group.pk, "username": "new", "role": "viewer"})
        token = response.context["invite_url"].split("invite=")[1]
        invite = WorkspaceInvite.objects.get()
        self.assertEqual(invite.role, "viewer")
        self.client.post("/workspaces/", {"op": "revoke", "group": self.group.pk, "invite": invite.pk})
        self.assertEqual(self.client.get("/accounts/join/?invite=" + token).status_code, 404)
        self.assertNotIn(token, str(list(AuditLog.objects.values())))
        self.assertEqual(self.client.post("/accounts/logout/").status_code, 302)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_password_recovery_sends_one_time_link_and_invalidates_old_password(self):
        response = self.client.post("/accounts/reset/", {"email": "owner@example.com"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        path = next(line for line in mail.outbox[0].body.splitlines() if line.startswith("http")).split("testserver")[1]
        response = self.client.get(path)
        self.assertEqual(response.status_code, 302)
        reset_path = response.url
        response = self.client.post(reset_path, {"new_password1": "Changed-Pass-927!", "new_password2": "Changed-Pass-927!"})
        self.assertEqual(response.status_code, 302)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.check_password("Changed-Pass-927!"))
        self.assertContains(self.client.get(path), "恢复链接已失效")

    def test_progress_records_cycles_timings_metrics_and_tenant_isolation(self):
        machine = Machine.objects.create(name="runner", pool="dev", project=self.group, token_hash="x")
        job = engine.claim(machine, ["check"])
        engine.finish(machine, job.pk, 0, '{"metrics":{"latency_ms":12.5}}')
        self.client.force_login(self.owner)
        data = self.client.get(f"/tasks/{self.task.pk}/status/").json()
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["metrics"][0]["value"], 12.5)
        self.assertEqual(data["attempts"][0]["cycle"], 1)
        self.assertIsNotNone(data["attempts"][0]["seconds"])
        outsider = get_user_model().objects.create_user("outside")
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(f"/tasks/{self.task.pk}/status/").status_code, 404)

    def test_runner_bundle_has_verified_manifest_and_safe_upgrade(self):
        self.client.force_login(self.owner)
        payload = self.client.get("/machines/runner.zip").content
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "runner.zip"
            bundle.write_bytes(payload)
            (root / "machine-token").write_text("preserve")
            runner_manage.upgrade(root, bundle)
            self.assertEqual((root / "machine-token").read_text(), "preserve")
            self.assertTrue((root / "runner_manage.py").exists())
            (root / ".state/result.inflight").write_text('{}')
            with self.assertRaisesMessage(ValueError, "待核对"):
                runner_manage.upgrade(root, bundle)


class RecoveryTests(SimpleTestCase):
    def test_inflight_crash_is_reported_without_repeating_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "result.json"
            receipt.with_suffix(".inflight").write_text('{"id": 42}')
            with patch.object(runner, "execute") as execute, patch.object(runner, "post", return_value={"ok": True}) as post:
                self.assertTrue(runner.run_once("http://localhost", "token", {}, receipt))
                execute.assert_not_called()
                self.assertEqual(post.call_args.args[2], "finish")
                self.assertEqual(post.call_args.args[3]["code"], 125)
            self.assertFalse(receipt.exists())
            self.assertFalse(receipt.with_suffix(".inflight").exists())

    def test_backup_and_restore_preserve_rows_and_reject_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, backup, restored = root / "source.db", root / "backup.db", root / "restore.db"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE evidence (value TEXT)")
                db.execute("INSERT INTO evidence VALUES ('verified')")
            call_command("backup_database", str(backup), restore_from=source, stdout=io.StringIO())
            call_command("backup_database", str(restored), restore_from=backup, stdout=io.StringIO())
            with sqlite3.connect(restored) as db:
                self.assertEqual(db.execute("SELECT value FROM evidence").fetchone()[0], "verified")
            self.assertEqual(restored.stat().st_mode & 0o777, 0o600)
            from django.core.management.base import CommandError
            with self.assertRaises(CommandError):
                call_command("backup_database", str(restored), restore_from=backup)

    def test_merge_revert_and_deployment_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            for key, value in (("user.name", "Test"), ("user.email", "test@example.com")):
                release_actions.git(repo, "config", key, value)
            (repo / "value").write_text("base")
            release_actions.git(repo, "add", ".")
            release_actions.git(repo, "commit", "-qm", "base")
            before = release_actions.git(repo, "rev-parse", "HEAD")
            (repo / "value").write_text("candidate")
            release_actions.git(repo, "commit", "-qam", "candidate")
            after = release_actions.git(repo, "rev-parse", "HEAD")
            bare = root / "bare.git"
            subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(bare)], check=True)
            release_actions.git(bare, "update-ref", "refs/heads/main", before)
            release_actions.git(bare, "config", "user.name", "Test")
            release_actions.git(bare, "config", "user.email", "test@example.com")
            job = {"task": 1, "cycle": 1}
            spec = {"driver": "merge", "branch": "main"}
            self.assertEqual(release_actions.integrate(spec, job, bare, before, after), after)
            self.assertEqual(release_actions.integrate(spec, job, bare, before, after), after)
            spec["driver"] = "revert"
            reverted = release_actions.integrate(spec, job, bare, before, after)
            self.assertEqual(release_actions.integrate(spec, job, bare, before, after), reverted)
            self.assertEqual(release_actions.git(bare, "show", "main:value"), "base")
            deploy = {"driver": "deploy", "root": str(root / "deployment")}
            release_actions.deployment(deploy, job, bare, before, after)
            release_actions.deployment(deploy, job, bare, before, after)
            record = json.loads(next((root / "deployment").glob("task-*.json")).read_text())
            self.assertEqual(record["candidate"], after)
            deploy["driver"] = "rollback"
            release_actions.deployment(deploy, job, bare, before, after)
            self.assertEqual(release_actions.deployment(deploy, job, bare, before, after), "已恢复")
            self.assertFalse((root / "deployment/current").exists())
