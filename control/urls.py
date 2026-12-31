from django.contrib import admin
from django.urls import path
from django.contrib.auth import views as auth_views

from work import accounts, config_views, engineering, local_views, runner_install, views, progress

urlpatterns = [
    path("health/", progress.health),
    path("operations/", progress.operations, name="operations"),
    path("tasks/<int:pk>/status/", progress.status, name="task_status"),
    path("accounts/reset/", auth_views.PasswordResetView.as_view(template_name="account_form.html", email_template_name="reset_email.txt", subject_template_name="reset_subject.txt", extra_context={"heading": "找回密码", "submit": "发送恢复邮件"}), name="password_reset"),
    path("accounts/reset/sent/", auth_views.PasswordResetDoneView.as_view(template_name="account_form.html", extra_context={"heading": "检查恢复邮箱", "notice": "如果该邮箱已关联有效账号，我们会发送一小时内有效的恢复链接。"}), name="password_reset_done"),
    path("accounts/reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(template_name="account_form.html", extra_context={"heading": "设置新密码", "submit": "保存密码"}), name="password_reset_confirm"),
    path("accounts/reset/complete/", auth_views.PasswordResetCompleteView.as_view(template_name="account_form.html", extra_context={"heading": "密码已重置", "notice": "请使用新密码登录。"}), name="password_reset_complete"),
    path("accounts/login/", auth_views.LoginView.as_view(template_name="account_form.html", extra_context={"heading": "登录工作空间", "submit": "登录"}), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("accounts/signup/", accounts.signup, name="signup"),
    path("accounts/join/", accounts.join, name="join"),
    path("accounts/password/", auth_views.PasswordChangeView.as_view(template_name="account_form.html", success_url="/accounts/password/done/", extra_context={"heading": "修改密码", "submit": "保存新密码"}), name="password_change"),
    path("accounts/password/done/", auth_views.PasswordChangeDoneView.as_view(template_name="account_form.html", extra_context={"heading": "密码已修改", "notice": "当前会话保持登录，其他会话将要求重新登录。"}), name="password_change_done"),
    path("workspaces/", accounts.workspaces, name="workspaces"),
    path("templates/engineering/", engineering.create, name="engineering"),
    path("machines/runner.zip", runner_install.bundle, name="runner_bundle"),
    path("admin/", admin.site.urls),
    path("", views.board, name="board"),
    path("inbox/", config_views.inbox, name="inbox"),
    path("agents/connect/", local_views.onboarding, name="local_agents"),
    path("agents/connect/status/", local_views.status, name="local_agents_status"),
    path("settings/<str:kind>/", config_views.listing, name="config_list"),
    path("settings/<str:kind>/new/", config_views.edit, name="config_new"),
    path("settings/<str:kind>/<int:pk>/", config_views.edit, name="config_edit"),
    path("hooks/<int:pk>/", config_views.webhook),
    path("tasks/<int:pk>/", views.detail, name="task"),
    path("runner/<str:operation>/", views.runner_api),
    path("artifacts/<int:pk>/", views.artifact, name="artifact"),
    path("attempts/<int:pk>/events/", views.events),
]
