"""Workspace roles are checked both at HTTP writes and at execution time."""
from django.http import HttpResponseForbidden

from .models import AuditLog, Membership, Workspace


def role(user, project):
    if user.is_superuser:
        return "admin"
    if project is None:
        return "member"
    if not user.groups.filter(pk=project.pk).exists():
        return "none"
    workspace = Workspace.objects.filter(group=project).first()
    if workspace and workspace.owner_id == user.pk:
        return "admin"
    member = Membership.objects.filter(workspace=workspace, user=user).first() if workspace else None
    return member.role if member else "member"


def can_write(user, project):
    return user.is_active and role(user, project) in ("member", "admin")


class AccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            return self.get_response(request)
        request.workspace_role = role(request.user, request.workspace)
        actor = request.user
        write = request.method not in ("GET", "HEAD", "OPTIONS")
        exempt = request.path.startswith(("/accounts/", "/workspaces/", "/runner/", "/hooks/"))
        if write and not exempt:
            if not can_write(request.user, request.workspace):
                return HttpResponseForbidden("当前工作区为只读角色，无法执行此操作")
            project_id = request.POST.get("project")
            if project_id:
                from django.contrib.auth.models import Group
                project = Group.objects.filter(pk=project_id).first() if project_id.isdigit() else None
                if project and role(request.user, project) == "viewer":
                    return HttpResponseForbidden("无权修改目标工作区")
        response = self.get_response(request)
        if write and response.status_code < 400 and not request.path.startswith(("/runner/", "/hooks/")):
            # Never log request bodies, invitation links, passwords or tokens.
            AuditLog.objects.create(actor=actor, project=getattr(request, "audit_project", request.workspace),
                                    action=request.POST.get("op", "submit")[:120], target=request.path[:240])
        return response
