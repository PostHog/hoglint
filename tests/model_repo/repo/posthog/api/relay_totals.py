from posthog.clickhouse.migrations.helpers import count_wrapper
from posthog.migrations._widget_totals import reorder_point


def totals(item_id: int) -> int:
    return count_wrapper(item_id) + reorder_point(item_id)
