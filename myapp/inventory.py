from .models import ProductVariant, ProductVariantUnit


class StockIdentityError(Exception):
    """Raised when an order line cannot be mapped to one stock record."""


def restock_order_item(item, quantity):
    """Add returned or cancelled units to the exact sellable SKU stock row."""
    quantity = int(quantity or 0)
    if quantity <= 0:
        return None

    if item.variant_unit_id:
        try:
            variant_unit = (
                ProductVariantUnit.objects.select_for_update()
                .select_related("variant", "unit")
                .get(pk=item.variant_unit_id)
            )
        except ProductVariantUnit.DoesNotExist as error:
            raise StockIdentityError(
                f"Could not identify the stock item for {item.product.name}."
            ) from error
        if variant_unit.variant.product_id != item.product_id:
            raise StockIdentityError(
                f"Could not identify the stock item for {item.product.name}."
            )
        variant_unit.stock += quantity
        variant_unit.save(update_fields=("stock",))
        return str(variant_unit)

    if item.unit_id:
        variant_units = list(
            ProductVariantUnit.objects.select_for_update()
            .select_related("variant", "unit")
            .filter(
                variant__product_id=item.product_id,
                variant__color_id=item.color_id,
                unit_id=item.unit_id,
            )
        )
        if len(variant_units) != 1:
            raise StockIdentityError(
                f"Could not identify a unique stock item for {item.product.name}."
            )
        variant_unit = variant_units[0]
        variant_unit.stock += quantity
        variant_unit.save(update_fields=("stock",))
        return str(variant_unit)

    variants = list(
        ProductVariant.objects.select_for_update().filter(
            product_id=item.product_id,
            color_id=item.color_id,
            price_type="single",
        )
    )
    if len(variants) != 1:
        raise StockIdentityError(
            f"Could not identify a unique stock item for {item.product.name}."
        )
    variant = variants[0]
    variant.stock += quantity
    variant.save(update_fields=("stock",))
    return str(variant)


def restock_unreturned_order_items(order_items):
    """Restock the unreturned quantity for every line and return audit labels."""
    audit_lines = []
    for item in order_items:
        quantity = max(int(item.quantity) - int(item.returned_quantity or 0), 0)
        if not quantity:
            continue
        label = restock_order_item(item, quantity)
        audit_lines.append(f"{item.product.name} ({label}) × {quantity}")
    return audit_lines
