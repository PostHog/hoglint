from products.reports.backend.migrations._helpers import reorder_point


def restock_level(item_id: int) -> int:
    return reorder_point(item_id)
