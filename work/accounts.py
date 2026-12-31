"""User-facing accounts and workspace membership; Group remains the tenant key."""
import hashlib
import secrets
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.views import LoginView
from django.contrib.auth.models import Group
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .models import Membership, Workspace, WorkspaceInvite
from .permissions import role


class WorkspaceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.workspace = None
        if request.user.is_authenticated:
            groups = Group.objects.all() if request.user.is_superuser else request.user.groups.all()
            request.workspace = groups.filter(pk=request.session.get("workspace")).first()
            if request.workspace is None and not request.user.is_superuser:
                request.workspace = groups.first()
            request.user.active_workspace = request.workspace
        return self.get_response(request)


class WorkspaceLogin(LoginView):
    template_name = "account_form.html"
    extra_context = {"heading": "登录工作空间", "submit": "登录"}

    def get_context_data(self, **kwargs):
        return super().get_context_data(first_install=not get_user_model().objects.exists(), **kwargs)


class SignupForm(UserCreationForm):
    email = forms.EmailField(label="恢复邮箱", required=False, help_text="用于找回密码，请填写可接收邮件的地址。")
    class Meta(UserCreationForm.Meta):
        fields = ("username", "email")


def signup(request):
    # Installation bootstrap or a time-limited invitation; no public account factory.
    token = request.GET.get("invite", "")
    invite = WorkspaceInvite.objects.filter(token_hash=hashlib.sha256(token.encode()).hexdigest(),
        used=False, revoked=False, expires__gt=timezone.now()).first() if token else None
    first = not get_user_model().objects.exists()
    if not first and not invite:
        return render(request, "account_form.html", {"heading": "需要工作区邀请", "notice": "请向工作区所有者索取邀请链接。"}, status=403)
    form = SignupForm(request.POST or None, initial={"username": invite.username if invite else ""})
    if request.method == "POST" and form.is_valid():
        if invite and form.cleaned_data["username"] != invite.username:
            form.add_error("username", "请使用邀请指定的账号名称")
        else:
            with transaction.atomic():
                if invite:
                    invite = WorkspaceInvite.objects.select_for_update().get(pk=invite.pk)
                    if invite.used or invite.revoked or invite.expires <= timezone.now():
                        return HttpResponseForbidden("邀请已使用或已过期")
                elif get_user_model().objects.exists():
                    return HttpResponseForbidden("初始化已完成，请使用邀请")
                user = form.save()
                if invite:
                    user.groups.add(invite.workspace.group)
                    Membership.objects.update_or_create(workspace=invite.workspace, user=user, defaults={"role": invite.role})
                    invite.used = True
                    invite.save(update_fields=["used"])
                else:
                    user.is_staff = user.is_superuser = True
                    user.save(update_fields=["is_staff", "is_superuser"])
            login(request, user)
            return redirect("workspaces")
    return render(request, "account_form.html", {"form": form, "heading": "创建账号", "submit": "注册并进入工作区"})


@login_required
def workspaces(request):
    groups = Group.objects.all() if request.user.is_superuser else request.user.groups.all()
    error, invite_url = "", ""
    if request.method == "POST":
        op = request.POST.get("op")
        if op == "create":
            name = request.POST.get("name", "").strip()
            if not name or len(name) > 120:
                error = "工作区名称须为 1 至 120 字"
            else:
                try:
                    with transaction.atomic():
                        group = Group.objects.create(name=name)
                        Workspace.objects.create(group=group, owner=request.user)
                        request.user.groups.add(group)
                    request.audit_project = group
                    request.session["workspace"] = group.pk
                    messages.success(request, "工作区已创建。邀请成员或开始配置 Agent。")
                    return redirect("workspaces")
                except IntegrityError:
                    error = "该工作区名称已存在"
        else:
            group = get_object_or_404(groups, pk=request.POST.get("group"))
            request.audit_project = group
            if op == "switch":
                request.session["workspace"] = group.pk
                return redirect("board")
            workspace = Workspace.objects.filter(group=group).first()
            if role(request.user, group) != "admin":
                return HttpResponseForbidden("只有工作区管理员可以管理成员")
            if workspace is None:
                workspace = Workspace.objects.create(group=group, owner=request.user)
            if op == "invite":
                username = request.POST.get("username", "").strip()
                selected_role = request.POST.get("role", "member")
                if selected_role not in ("admin", "member", "viewer"):
                    return HttpResponseForbidden("角色无效")
                field = get_user_model()._meta.get_field("username")
                try:
                    field.clean(username, None)
                except forms.ValidationError:
                    error = "请输入有效的账号名称"
                if not error:
                    token = secrets.token_urlsafe(32)
                    WorkspaceInvite.objects.create(workspace=workspace, username=username,
                        role=selected_role, token_hash=hashlib.sha256(token.encode()).hexdigest(), expires=timezone.now() + timedelta(days=2))
                    invite_url = request.build_absolute_uri("/accounts/join/?invite=" + token)
            elif op == "remove":
                user = get_object_or_404(group.user_set, pk=request.POST.get("user"))
                if user.pk == workspace.owner_id:
                    error = "不能移除工作区所有者"
                else:
                    group.user_set.remove(user)
                    Membership.objects.filter(workspace=workspace, user=user).delete()
                    messages.success(request, "成员已移除；其待执行任务不再领取。")
                    return redirect("workspaces")
            elif op == "role":
                user = get_object_or_404(group.user_set, pk=request.POST.get("user"))
                selected_role = request.POST.get("role")
                if user.pk == workspace.owner_id or selected_role not in ("admin", "member", "viewer"):
                    return HttpResponseForbidden("不能修改所有者或使用无效角色")
                Membership.objects.update_or_create(workspace=workspace, user=user, defaults={"role": selected_role})
                messages.success(request, "成员角色已更新。")
                return redirect("workspaces")
            elif op == "revoke":
                invite = get_object_or_404(WorkspaceInvite, pk=request.POST.get("invite"), workspace=workspace)
                invite.revoked = True
                invite.save(update_fields=["revoked"])
                messages.success(request, "邀请已撤销。")
                return redirect("workspaces")
    rows = []
    for group in groups:
        workspace = Workspace.objects.filter(group=group).first()
        members = list(group.user_set.all())
        for member in members:
            member.workspace_role = role(member, group)
        rows.append({"group": group, "managed": role(request.user, group) == "admin", "members": members,
                     "invites": WorkspaceInvite.objects.filter(workspace=workspace, used=False, revoked=False, expires__gt=timezone.now()),
                     "owner": workspace.owner_id if workspace else None})
    response = render(request, "workspaces.html", {"rows": rows, "error": error, "invite_url": invite_url})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "same-origin"
    return response


def join(request):
    token = request.GET.get("invite", "")
    invite = get_object_or_404(WorkspaceInvite, token_hash=hashlib.sha256(token.encode()).hexdigest(),
                              used=False, revoked=False, expires__gt=timezone.now())
    if not request.user.is_authenticated:
        response = render(request, "join.html", {"invite": invite, "token": token})
    elif request.user.username != invite.username:
        response = render(request, "join.html", {"invite": invite, "error": "请先退出，使用邀请指定的账号登录。"}, status=403)
    elif request.method == "POST":
        with transaction.atomic():
            invite = WorkspaceInvite.objects.select_for_update().get(pk=invite.pk)
            if invite.used or invite.revoked or invite.expires <= timezone.now():
                return HttpResponseForbidden("邀请已使用或已过期")
            request.user.groups.add(invite.workspace.group)
            Membership.objects.update_or_create(workspace=invite.workspace, user=request.user, defaults={"role": invite.role})
            request.audit_project = invite.workspace.group
            invite.used = True
            invite.save(update_fields=["used"])
            request.session["workspace"] = invite.workspace.group_id
        return redirect("workspaces")
    else:
        response = render(request, "join.html", {"invite": invite})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "same-origin"
    return response
