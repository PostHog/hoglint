from products.racks.evals.bridge import reorder_point


def rack_level(item_id: int) -> int:
    return reorder_point(item_id)
