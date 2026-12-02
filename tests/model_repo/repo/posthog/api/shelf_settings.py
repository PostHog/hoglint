from django.conf import settings
from django.utils.module_loading import import_string


def label(shelf_id: int) -> str:
    return import_string(settings.SHELF_LABELER)(shelf_id)


def header(shelf_id: int) -> str:
    return import_string(settings.SHELF_HEADER)(shelf_id)


def renderers(shelf_id: int) -> str:
    return import_string(settings.SHELF_RENDERERS)(shelf_id)
