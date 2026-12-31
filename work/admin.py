from django import forms
from django.contrib import admin

from .engine import validate_flow
from .models import Baseline, Experiment, Machine, Workflow


class WorkflowForm(forms.ModelForm):
    class Meta:
        model = Workflow
        fields = "__all__"

    def clean_definition(self):
        definition = self.cleaned_data["definition"]
        validate_flow(definition)
        return definition


@admin.register(Workflow)
class WorkflowAdmin(admin.ModelAdmin):
    form = WorkflowForm
    list_display = ["name", "version"]
    save_as = True

    def has_change_permission(self, request, obj=None):
        return obj is None and super().has_change_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Machine)
class MachineAdmin(admin.ModelAdmin):
    list_display = ["name", "pool", "slots", "draining", "enabled", "last_seen"]
    exclude = ["token_hash"]
    readonly_fields = ["name", "last_seen", "capabilities"]

    def has_add_permission(self, request):
        return False


@admin.register(Baseline, Experiment)
class EvidenceAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
