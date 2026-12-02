from products.inventory.backend.logic.reorder_points import reorder_point
from products.racks.backend.logic import rack_count


def run(item_id: int) -> int:
    return reorder_point(item_id) + rack_count(item_id)
