from django.apps import AppConfig

from posthog.api.file_system.deletion import register_file_system_type, register_post_delete_hook
from posthog.models.resource_transfer.registered_models import register_model


class WidgetTransfer:
    pass


LEGACY_TYPES = [("widget-archive", "legacy", "Widget")]


class LegacyConfig(AppConfig):
    name = "products.legacy.backend"
    label = "legacy"

    def ready(self):
        from products.legacy.backend.hooks import on_widget_deleted
        from products.legacy.backend.models import Widget

        register_model("widget", Widget)
        register_model("widget-transfer", WidgetTransfer)
        register_post_delete_hook(on_widget_deleted)
        register_file_system_type("widget", "legacy", "Widget", undo_message="Widget restored")
        register_file_system_type("flag", app_label="posthog", model_name="FeatureFlag")
        for kind, app_label, model_name in LEGACY_TYPES:
            register_file_system_type(kind, app_label, model_name)
