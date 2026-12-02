from posthog.api.shelf_labels import *


def header_line(shelf_id: int) -> str:
    return shelf_header(shelf_id) + label_for(shelf_id)
