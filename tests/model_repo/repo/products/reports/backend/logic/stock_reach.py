import products.inventory.backend.facade.api


def reorder_past_facade(item_id: int) -> int:
    return products.inventory.backend.logic.reorder_points.reorder_point(item_id)


def reorder_through_facade(item_id: int) -> int:
    return products.inventory.backend.facade.api.reorder_point(item_id)
