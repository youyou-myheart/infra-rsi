"""HTTP acceptance checks for document selection, revision rebasing and apply retries."""
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from . import engine
from .models import Comment, Machine, Task, Workflow


class CommentApplyAPITests(TestCase):
    def setUp(self):
        call_command("bootstrap")
        self.client.force_login(get_user_model().objects.create_user("editor", is_staff=True))
        self.machine = Machine.objects.create(name="comment-tests", pool="dev")
        self.flow = Workflow.objects.get(name="机器验证")

    def document(self, text):
        return engine.create_task(self.flow, "选区验证", text, "editor")

    def request(self, task, **data):
        return self.client.post(f"/tasks/{task.pk}/", data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def current(self, task):
        task.refresh_from_db()
        return engine.current(task).text

    def comment(self, task, start, end):
        task.refresh_from_db()
        source = engine.current(task).text
        result = self.request(task, op="ask", base=task.revision, start=start, end=end,
                              quote=source[start:end], question="核对这段")
        self.assertEqual(result.status_code, 200)
        comment = Comment.objects.latest("pk")
        job = engine.claim(self.machine, ["review"])
        engine.finish(self.machine, job.pk, 0, '{"answer":"checked","replacement":"修订"}')
        return comment

    def apply(self, task, comment, text, base=None):
        task.refresh_from_db()
        return self.request(task, op="accept", comment=comment.pk,
                            child=comment.child_id, base=base or task.revision, replacement=text)

    def edit(self, task, text):
        task.refresh_from_db()
        result = self.request(task, op="edit", base=task.revision, text=text)
        self.assertEqual(result.status_code, 200)

    def test_duplicate_paragraph_exact_occurrence_after_prefix_edit(self):
        task = self.document("序言\n相同段落\n中间\n相同段落\n结尾")
        start = self.current(task).rindex("相同段落")
        comment = self.comment(task, start, start + 4)
        self.edit(task, "新序言扩展\n相同段落\n中间\n相同段落\n结尾")
        self.assertEqual(self.apply(task, comment, "指定的新段落").status_code, 200)
        self.assertEqual(self.current(task), "新序言扩展\n相同段落\n中间\n指定的新段落\n结尾")

    def test_successive_disjoint_comments_shift_ranges(self):
        task = self.document("AA\n重复\nBB\n重复\nCC")
        first = self.comment(task, 3, 5)
        second = self.comment(task, 9, 11)
        self.assertEqual(self.apply(task, first, "更长的第一段").status_code, 200)
        self.assertEqual(self.apply(task, second, "第二段").status_code, 200)
        self.assertEqual(self.current(task), "AA\n更长的第一段\nBB\n第二段\nCC")
        second.refresh_from_db()
        self.assertEqual(second.application["start"], len("AA\n更长的第一段\nBB\n"))
        self.assertEqual(task.revisions.latest("number").edit["comment"], second.pk)

    def test_overlap_rejected_even_if_quote_still_exists_elsewhere(self):
        task = self.document("目标文字\n目标文字")
        short = self.comment(task, 0, 2)
        broad = self.comment(task, 0, 4)
        self.apply(task, short, "更新")
        before = self.current(task)
        result = self.apply(task, broad, "不应替换")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.current(task), before)

    def test_deleted_then_recreated_does_not_revive_anchor(self):
        task = self.document("首段\n目标\n尾段")
        comment = self.comment(task, 3, 5)
        self.edit(task, "首段\n尾段")
        self.edit(task, "首段\n目标\n尾段")
        self.assertEqual(self.apply(task, comment, "不应应用").status_code, 409)
        self.assertEqual(self.current(task), "首段\n目标\n尾段")

    def test_repeated_boundary_edit_is_ambiguous(self):
        task = self.document("重复\n重复\n")
        comment = self.comment(task, 3, 5)
        self.edit(task, "重复\n重复\n重复\n")
        self.assertEqual(self.apply(task, comment, "不应猜测").status_code, 409)

    def test_unicode_multiline_and_windows_line_endings(self):
        task = self.document("🙂前\n第一行\n第二行\n尾巴")
        comment = self.comment(task, 3, 10)
        self.edit(task, "新增\n🙂前\n第一行\n第二行\n尾巴")
        self.assertEqual(self.apply(task, comment, "新行\r\n续行").status_code, 200)
        self.assertEqual(self.current(task), "新增\n🙂前\n新行\n续行\n尾巴")

    def test_delete_range_and_apply_neighbor(self):
        task = self.document("甲乙丙丁")
        first = self.comment(task, 0, 2)
        second = self.comment(task, 2, 4)
        self.apply(task, first, "")
        self.assertEqual(self.apply(task, second, "结尾").status_code, 200)
        self.assertEqual(self.current(task), "结尾")

    def test_old_preview_version_fails_but_current_can_apply(self):
        task = self.document("正文\n后记")
        comment = self.comment(task, 0, 2)
        self.edit(task, "正文\n新的后记")
        self.assertEqual(self.apply(task, comment, "修订", base=1).status_code, 409)
        self.assertEqual(self.apply(task, comment, "修订", base=2).status_code, 200)
        self.assertEqual(self.current(task), "修订\n新的后记")

    def test_duplicate_apply_is_idempotent_and_atomic(self):
        task = self.document("测试段落")
        comment = self.comment(task, 0, 4)
        self.assertEqual(self.apply(task, comment, "已修改", base=1).status_code, 200)
        self.assertEqual(self.apply(task, comment, "已修改", base=1).status_code, 200)
        self.assertEqual(task.revisions.count(), 2)
        self.assertEqual(self.apply(task, comment, "覆盖", base=1).status_code, 409)
        self.assertEqual(self.current(task), "已修改")

    def test_followup_rejects_previous_child_result(self):
        task = self.document("文档")
        comment = self.comment(task, 0, 2)
        old_child = comment.child_id
        result = self.request(task, op="followup", comment=comment.pk, question="再次确认")
        self.assertEqual(result.status_code, 200)
        comment.refresh_from_db()
        job = engine.claim(self.machine, ["review"])
        engine.finish(self.machine, job.pk, 0, "新建议")
        stale = self.request(task, op="accept", base=1, comment=comment.pk,
                             child=old_child, replacement="旧建议")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.current(task), "文档")

    def test_quote_validation_and_cross_document_rejection(self):
        task = self.document("文档")
        result = self.request(task, op="ask", base=1, start=0, end=2, quote="错误", question="test")
        self.assertEqual(result.status_code, 409)
        self.assertFalse(Comment.objects.exists())
        comment = self.comment(task, 0, 2)
        other = self.document("另一篇")
        self.assertEqual(self.apply(other, comment, "越界").status_code, 404)
        self.assertEqual(self.current(other), "另一篇")

    def test_application_preview_blocks_conflicted_target(self):
        task = self.document("首段\n原段落\n尾段")
        comment = self.comment(task, 3, 6)
        response = self.client.get(f"/tasks/{task.pk}/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertIn("target-context", response.json()["html"])
        self.edit(task, "首段\n已经改过\n尾段")
        response = self.client.get(f"/tasks/{task.pk}/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertIn("重新选择", response.json()["html"])
        self.assertNotIn("确认替换选中文字", response.json()["html"])
        before = task.revisions.count()
        self.assertEqual(self.apply(task, comment, "新改动").status_code, 409)
        self.assertEqual(task.revisions.count(), before)

    def test_inline_edit_and_hidden_history(self):
        task = self.document("AI 原始回复")
        page = self.client.get(f"/tasks/{task.pk}/")
        self.assertContains(page, 'contenteditable="plaintext-only"')
        self.assertContains(page, 'class="document-menu"')
        self.assertNotContains(page, "直接编辑正文")
        self.assertNotContains(page, "编辑这段文字")
        self.assertNotContains(page, 'id="edit-document"')
        self.edit(task, "用户修订的回复")
        history = self.client.get(f"/tasks/{task.pk}/?history=1",
                                  HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        revisions = history.json()["revisions"]
        self.assertEqual([r["number"] for r in revisions], [2, 1])
        self.assertEqual(revisions[0]["author"], "editor")
        self.assertEqual(revisions[0]["text"], "用户修订的回复")
        self.assertEqual(revisions[1]["text"], "AI 原始回复")
