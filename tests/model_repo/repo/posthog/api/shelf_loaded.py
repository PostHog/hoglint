import importlib


def label_through_getattr(shelf_id: int) -> str:
    return getattr(importlib.import_module("posthog.api.shelf_labels"), "label_for")(shelf_id)


def label_through_attribute(shelf_id: int) -> str:
    return importlib.import_module("posthog.api.shelf_labels").label_for(shelf_id)


def header(shelf_id: int) -> str:
    return getattr(importlib.import_module("posthog.api.shelf_labels"), "shelf_header")(shelf_id)
