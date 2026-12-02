from unittest.mock import patch

from products.inventory.backend.logic.restock_alerts import send_restock_alert
from products.legacy.backend.logic.widgets import widget_total

RESTOCK_ALERT = "products.inventory.backend.logic.restock_alerts.send_restock_alert"
WIDGET_TOTAL = "products.legacy.backend.logic.widgets.widget_total"

# Checked paths a guard test walks, by the dotted path of each.
GUARDED = {
    "products.legacy.backend.logic.widgets.widget_count": "count",
}

patched_total = patch(WIDGET_TOTAL, return_value=0)


def test_alert_patched_by_literal():
    with patch("products.inventory.backend.logic.restock_alerts.send_restock_alert"):
        assert send_restock_alert


def test_alert_patched_by_constant():
    with patch(RESTOCK_ALERT), patch(WIDGET_TOTAL, return_value=0):
        assert widget_total
