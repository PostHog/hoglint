from products.inventory.backend.logic.reorder_points import reorder_point


def count_wrapper(item_id: int) -> int:
    return reorder_point(item_id)
