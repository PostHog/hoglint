import posthog.api.shelf_labels as labels_module
from posthog.api import shelf_labels


def label_through_alias(shelf_id: int) -> str:
    return labels_module.label_for(shelf_id)


def label_through_getattr(shelf_id: int) -> str:
    return getattr(shelf_labels, "label_for")(shelf_id)


def header(shelf_id: int) -> str:
    return shelf_labels.shelf_header(shelf_id)
