POST_DELETE_HOOKS = []


def register_post_delete_hook(hook):
    POST_DELETE_HOOKS.append(hook)


FILE_SYSTEM_TYPES = {}


def register_file_system_type(type_string, app_label, model_name, *, undo_message=None, queryset_modifier=None):
    FILE_SYSTEM_TYPES[type_string] = (app_label, model_name, undo_message, queryset_modifier)
