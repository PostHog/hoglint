"""Where PostHog keeps a product's code: `products/<name>/backend/...`. One home for the path and
module helpers of the PostHog producers."""

from __future__ import annotations

PRODUCTS = "products"


def product_of_path(path: str) -> str | None:
    """The product of a repo path under `products/<name>/`, else None."""
    parts = path.split("/")
    return parts[1] if parts[0] == PRODUCTS and len(parts) > 2 else None


def location_module(product: str, location: str) -> str:
    """`backend/hogql_queries/` of a product as a module."""
    return ".".join([PRODUCTS, product, *location.rstrip("/").split("/")])
