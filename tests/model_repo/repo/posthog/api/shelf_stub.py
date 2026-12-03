from unittest.mock import patch


def header_without_labels(shelf_id):
    with patch("posthog.api.shelf_labels.label_for", return_value=""):
        return shelf_id
