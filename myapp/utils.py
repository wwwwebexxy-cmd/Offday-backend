from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

def get_offer_for_product(product, variant=None):
    """Return the active dashboard offer applicable to a product/variant.

    Standard offers may target products, categories, or subcategories. Product
    offers can optionally be limited to selected variants. The old
    Product.offer relation remains a fallback for legacy integrations.
    """
    if not product:
        return None

    from .models import Offer

    product_id = getattr(product, "pk", product)
    product_record = product if hasattr(product, "category_id") else None
    if product_record is None:
        from .models import Product
        product_record = Product.objects.filter(pk=product_id).only("category_id", "subcategory_id").first()
    today = timezone.now().date()
    targets = Q(products__pk=product_id)
    if product_record and product_record.category_id:
        targets |= Q(target_category_id=product_record.category_id)
    if product_record and product_record.subcategory_id:
        targets |= Q(target_subcategory_id=product_record.subcategory_id)
    product_offers = Offer.objects.filter(offer_type=Offer.STANDARD).filter(targets).distinct()

    if variant is not None:
        variant_id = getattr(variant, "pk", variant)
        selected_offer = (
            product_offers
            .filter(variants__pk=variant_id)
            .filter(is_active=True, start_date__lte=today, end_date__gte=today)
            .order_by("-created_at", "-pk")
            .first()
        )
        if selected_offer:
            return selected_offer

    all_variants_offer = (
        product_offers
        .filter(variants__isnull=True)
        .filter(is_active=True, start_date__lte=today, end_date__gte=today)
        .order_by("-created_at", "-pk")
        .first()
    )
    if all_variants_offer:
        return all_variants_offer

    # If this product already has new dashboard offers, do not let a stale
    # legacy Product.offer leak onto a variant excluded from those offers.
    if product_offers.exists():
        return None

    legacy_offer = getattr(product, "offer", None)
    return legacy_offer if is_offer_valid(legacy_offer) else None


def coupon_applies_to_product(coupon, product):
    """Return whether a coupon may be used for a particular product.

    Product coupons retain the legacy behavior where an empty product
    relation means all products. New dashboard-created product coupons are
    validated to have at least one product by the coupon serializer.
    """
    if not coupon or not product:
        return False

    if coupon.applicability_type == "CATEGORY":
        return bool(coupon.category_id and coupon.category_id == product.category_id)

    products = coupon.products.all()
    return not products.exists() or products.filter(pk=product.pk).exists()


def get_latest_coupon(coupon):
    """Reload a coupon so pricing never uses a stale ORM instance."""
    if not coupon:
        return None

    coupon_id = getattr(coupon, "pk", coupon)
    if not coupon_id:
        return None

    from .models import Coupon

    return (
        Coupon.objects
        .prefetch_related("products")
        .filter(pk=coupon_id)
        .first()
    )


def get_eligible_coupon(coupon, product):
    """Return the current eligible coupon, or None when it is unusable."""
    latest = get_latest_coupon(coupon)
    if latest and latest.is_valid and coupon_applies_to_product(latest, product):
        return latest
    return None


def is_coupon_valid_for_product(coupon, product):
    return bool(get_eligible_coupon(coupon, product))


def calculate_coupon_discount_amount(price, coupon):
    """Calculate a bounded, currency-rounded coupon discount for a price."""
    price = max(Decimal(str(price)), Decimal("0.00"))
    if not coupon:
        return Decimal("0.00")

    if coupon.discount_type == "FIXED":
        requested = coupon.fixed_amount or Decimal("0.00")
    else:
        requested = price * (coupon.discount_percentage or Decimal("0.00")) / Decimal("100")

    return min(max(requested, Decimal("0.00")), price).quantize(Decimal("0.01"))


def calculate_coupon_price(price, coupon):
    """Return price after a coupon, never below zero."""
    price = max(Decimal(str(price)), Decimal("0.00"))
    discount = calculate_coupon_discount_amount(price, coupon)
    return (price - discount).quantize(Decimal("0.01"))


def calculate_discounted_unit_price(price, offer=None, coupon=None, product=None):
    """Apply the existing offer and then an eligible coupon to one unit."""
    price = Decimal(str(price or 0))
    discounted = calculate_offer_price(price, offer)
    eligible_coupon = get_eligible_coupon(coupon, product) if product else get_latest_coupon(coupon)
    if eligible_coupon:
        discounted = calculate_coupon_price(discounted, eligible_coupon)
    return max(discounted, Decimal("0.00")).quantize(Decimal("0.01"))


def is_offer_valid(offer):

    if not offer:
        return False

    today = timezone.now().date()

    return (
        offer.is_active and
        offer.start_date <= today <= offer.end_date
    )


def calculate_offer_price(price, offer):

    price = Decimal(str(price))

    if not is_offer_valid(offer):
        return price

    if getattr(offer, "discount_type", "PERCENTAGE") == "FIXED":
        discount = Decimal(str(getattr(offer, "fixed_amount", None) or 0))
    else:
        discount = (
            price *
            Decimal(str(getattr(offer, "discount_percentage", None) or 0))
            / Decimal("100")
        )

    discount = min(max(discount, Decimal("0.00")), max(price, Decimal("0.00")))

    discounted_price = price - discount

    return discounted_price.quantize(
        Decimal("0.01")
    )


def calculate_discount_amount(price, offer):

    price = Decimal(str(price))

    discounted_price = calculate_offer_price(
        price,
        offer
    )

    discount = price - discounted_price

    return discount.quantize(
        Decimal("0.01")
    )


def get_offer_discount_percentage(price, offer):
    """Return the effective percentage for a product-card discount label."""
    price = Decimal(str(price or 0))
    if not is_offer_valid(offer) or price <= 0:
        return Decimal("0.00")
    return (calculate_discount_amount(price, offer) * Decimal("100") / price).quantize(
        Decimal("0.01")
    )


def calculate_shipping(shipping_fee=0):

    """Return only an explicitly configured shipping fee.

    Shipping must not be inferred from the cart subtotal. A product with no
    configured fee is treated as having no delivery charge.
    """
    shipping_charge = Decimal(str(shipping_fee or 0))
    return max(shipping_charge, Decimal("0.00")).quantize(Decimal("0.01"))


def calculate_cart_shipping(cart_items):

    """Add configured product shipping fees once for each cart line."""
    shipping_charge = Decimal("0.00")

    for item in cart_items:
        product = getattr(getattr(item, "variant", None), "product", None)
        fee = getattr(product, "shipping_fee", 0) or 0
        shipping_charge += max(Decimal(str(fee)), Decimal("0.00"))

    return shipping_charge.quantize(Decimal("0.01"))


def calculate_order_total(subtotal, shipping_fee=0):

    subtotal = Decimal(str(subtotal))

    shipping_charge = calculate_shipping(shipping_fee)

    total = subtotal + shipping_charge

    return {
        "subtotal": subtotal.quantize(
            Decimal("0.01")
        ),
        "shipping": shipping_charge.quantize(
            Decimal("0.01")
        ),
        "total": total.quantize(
            Decimal("0.01")
        ),
    }
    

def calculate_minimum_spend_discount(subtotal, offer):
    """Calculate one cart-wide minimum-spend discount, capped at the subtotal."""
    subtotal = max(Decimal(str(subtotal or 0)), Decimal("0.00"))
    if not offer:
        return Decimal("0.00")

    if offer.discount_type == offer.DISCOUNT_FIXED:
        requested = Decimal(str(offer.fixed_amount or 0))
    else:
        requested = (
            subtotal * Decimal(str(offer.discount_percentage or 0))
            / Decimal("100")
        )

    return min(max(requested, Decimal("0.00")), subtotal).quantize(Decimal("0.01"))


def get_minimum_spend_offer_summaries(subtotal):
    """Return every active spend offer with its own eligibility and saving.

    Thresholds and percentage savings use the merchandise subtotal after
    item/cart promotions and before shipping. Each qualifying offer applies
    once. The combined saving cannot exceed that subtotal.
    """
    from .models import Offer

    subtotal = max(Decimal(str(subtotal or 0)), Decimal("0.00")).quantize(Decimal("0.01"))
    today = timezone.now().date()
    offers = list(
        Offer.objects.filter(
            offer_type=Offer.MINIMUM_SPEND,
            is_active=True,
            start_date__lte=today,
            end_date__gte=today,
        ).order_by("minimum_spend", "-created_at", "-pk")
    )
    remaining_subtotal = subtotal
    summaries = []
    for offer in offers:
        minimum_spend = Decimal(str(offer.minimum_spend or 0)).quantize(Decimal("0.01"))
        qualified = subtotal >= minimum_spend
        available_discount = calculate_minimum_spend_discount(subtotal, offer) if qualified else Decimal("0.00")
        discount_amount = min(available_discount, remaining_subtotal)
        remaining_subtotal -= discount_amount
        summaries.append({
            "id": offer.pk,
            "title": offer.title,
            "minimum_spend": minimum_spend,
            "discount_type": offer.discount_type,
            "discount_value": (
                offer.fixed_amount
                if offer.discount_type == Offer.DISCOUNT_FIXED
                else offer.discount_percentage
            ),
            "qualified": qualified,
            "remaining_amount": max(minimum_spend - subtotal, Decimal("0.00")).quantize(Decimal("0.01")),
            "available_discount_amount": available_discount,
            "discount_amount": discount_amount,
            "applied": discount_amount > 0,
        })
    return summaries


def get_minimum_spend_offer_summary(subtotal, summaries=None):
    """Keep the single featured offer for older cart clients."""
    summaries = get_minimum_spend_offer_summaries(subtotal) if summaries is None else summaries
    if not summaries:
        return None
    qualified = [offer for offer in summaries if offer["qualified"]]
    if qualified:
        return max(qualified, key=lambda offer: (
            offer["available_discount_amount"], offer["minimum_spend"], offer["id"],
        ))
    return summaries[0]


def apply_combo_offers(cart_items, unit_prices):
    """Apply active bundles containing at least two distinct products.

    ``unit_prices`` contains each line's price after standard offers and any
    eligible cart promotion. A combo may set a pair price or discount that
    pair by a percentage; it is applied only when it saves money.
    """
    from .models import Offer

    cart_items = list(cart_items)
    product_ids = {item.variant.product_id for item in cart_items}
    line_totals = {
        item.pk: (
            Decimal(str(unit_prices.get(item.pk, 0))) * item.quantity
        ).quantize(Decimal("0.01"))
        for item in cart_items
    }
    line_savings = {item.pk: Decimal("0.00") for item in cart_items}
    line_offer_titles = {item.pk: [] for item in cart_items}
    line_offer_details = {item.pk: [] for item in cart_items}
    quantities_left = {item.pk: item.quantity for item in cart_items}
    rows_by_product = {}
    total_quantity_by_product = {}
    for item in cart_items:
        rows_by_product.setdefault(item.variant.product_id, []).append(item)
        total_quantity_by_product[item.variant.product_id] = (
            total_quantity_by_product.get(item.variant.product_id, 0) + item.quantity
        )
    for product_rows in rows_by_product.values():
        product_rows.sort(
            key=lambda item: (-Decimal(str(unit_prices.get(item.pk, 0))), item.pk)
        )

    def combo_saving(offer, pair_price):
        if offer.discount_type == Offer.DISCOUNT_PERCENTAGE:
            percentage = Decimal(str(offer.discount_percentage or 0))
            return (pair_price * percentage / Decimal("100")).quantize(Decimal("0.01"))
        return max(
            pair_price - Decimal(str(offer.combo_price or 0)),
            Decimal("0.00"),
        )

    today = timezone.now().date()
    offers = list(
        Offer.objects.filter(
            offer_type=Offer.COMBO,
            products__pk__in=product_ids,
            is_active=True,
            start_date__lte=today,
            end_date__gte=today,
        )
        .prefetch_related("products")
        .distinct()
    )
    candidates = []
    for offer in offers:
        bundle_products = list(offer.products.all())
        bundle_ids = sorted(product.pk for product in bundle_products)
        if (
            len(bundle_ids) < 2
            or any(not product.is_active for product in bundle_products)
            or not all(product_id in rows_by_product for product_id in bundle_ids)
        ):
            continue
        bundle_price = sum(
            max(Decimal(str(unit_prices.get(item.pk, 0))) for item in rows_by_product[product_id])
            for product_id in bundle_ids
        )
        possible_savings = combo_saving(offer, bundle_price) * min(
            total_quantity_by_product[product_id] for product_id in bundle_ids
        )
        candidates.append((offer, bundle_ids, possible_savings))

    # Prefer the combo that saves the most for this cart. If multiple active
    # offers save the same amount, use the most recently created one.
    candidates.sort(key=lambda row: (-row[2], -row[0].pk))
    used_bundles = set()
    applied_offers = []
    for offer, bundle_ids, _possible_savings in candidates:
        bundle_key = tuple(bundle_ids)
        if bundle_key in used_bundles:
            continue
        used_bundles.add(bundle_key)
        row_indexes = {product_id: 0 for product_id in bundle_ids}
        offer_savings = Decimal("0.00")

        while True:
            selected_rows = []
            for product_id in bundle_ids:
                rows = rows_by_product[product_id]
                while row_indexes[product_id] < len(rows) and not quantities_left[rows[row_indexes[product_id]].pk]:
                    row_indexes[product_id] += 1
                if row_indexes[product_id] == len(rows):
                    break
                selected_rows.append(rows[row_indexes[product_id]])
            if len(selected_rows) != len(bundle_ids):
                break
            prices = [Decimal(str(unit_prices.get(item.pk, 0))).quantize(Decimal("0.01")) for item in selected_rows]
            bundle_price = sum(prices, Decimal("0.00"))
            saving_per_bundle = combo_saving(offer, bundle_price)
            if saving_per_bundle <= 0 or bundle_price <= 0:
                break
            matched_quantity = min(quantities_left[item.pk] for item in selected_rows)
            savings_per_unit = []
            remaining_saving = saving_per_bundle
            for price in prices[:-1]:
                share = min(remaining_saving, (saving_per_bundle * price / bundle_price).quantize(Decimal("0.01")))
                savings_per_unit.append(share)
                remaining_saving -= share
            savings_per_unit.append(remaining_saving)
            detail_lines = []
            for item, price, unit_saving in zip(selected_rows, prices, savings_per_unit):
                line_saving = unit_saving * matched_quantity
                line_savings[item.pk] += line_saving
                line_totals[item.pk] -= line_saving
                quantities_left[item.pk] -= matched_quantity
                detail_lines.append({
                    "id": item.pk,
                    "total_price": (price * matched_quantity - line_saving).quantize(Decimal("0.01")),
                })
            offer_savings += saving_per_bundle * matched_quantity
            offer_detail = {
                "id": offer.pk,
                "title": offer.title,
                "discount_type": offer.discount_type,
                "combo_price": offer.combo_price,
                "discount_percentage": offer.discount_percentage,
                "pair_total": (bundle_price - saving_per_bundle).quantize(Decimal("0.01")),
                "quantity": matched_quantity,
                "line_ids": [item.pk for item in selected_rows],
                "line_totals": detail_lines,
            }
            for item in selected_rows:
                if offer.title not in line_offer_titles[item.pk]:
                    line_offer_titles[item.pk].append(offer.title)
                line_offer_details[item.pk].append(offer_detail)

        if offer_savings:
            applied_offers.append({"id": offer.pk, "title": offer.title, "saved": offer_savings})

    items = {}
    for item in cart_items:
        quantity = max(item.quantity, 1)
        effective_price = (line_totals[item.pk] / quantity).quantize(Decimal("0.01"))
        items[item.pk] = {
            "total_price": line_totals[item.pk].quantize(Decimal("0.01")),
            "discounted_price": effective_price,
            "combo_discount": line_savings[item.pk].quantize(Decimal("0.01")),
            "combo_offer_titles": line_offer_titles[item.pk],
            "combo_offer_details": line_offer_details[item.pk],
        }

    return {
        "items": items,
        "subtotal": sum(line_totals.values(), Decimal("0.00")).quantize(Decimal("0.01")),
        "combo_discount": sum(line_savings.values(), Decimal("0.00")).quantize(Decimal("0.01")),
        "offers": applied_offers,
    }


def get_product_prices(product):

    entries = []
    for variant in product.variants.all():
        if variant.price_type == "single":
            if variant.price is not None:
                price = Decimal(str(variant.price))
                entries.append((price, get_offer_for_product(product, variant)))
            continue

        entries.extend(
            (
                Decimal(str(unit.price)),
                get_offer_for_product(product, variant),
            )
            for unit in variant.sizes.all()
            if unit.price is not None
        )

    prices = [price for price, _offer in entries]

    if not prices:

        zero = Decimal("0.00")

        return {
            "starting_price": zero,
            "original_price": zero,
            "discounted_price": zero,
            "discount_amount": zero,
            "has_offer": False,
            "discount_percentage": 0,
            "offer_discount_type": None,
            "offer_discount_value": None,
        }

    starting_price = min(prices)
    discounted_entries = [
        (price, calculate_offer_price(price, offer), offer)
        for price, offer in entries
    ]
    original_price, discounted_price, best_offer = min(
        discounted_entries,
        key=lambda entry: (entry[1], entry[0]),
    )
    discount_amount = max(original_price - discounted_price, Decimal("0.00"))
    has_offer = any(is_offer_valid(offer) for _price, offer in entries)
    discount_percentage = (
        get_offer_discount_percentage(original_price, best_offer)
        if is_offer_valid(best_offer)
        else Decimal("0.00")
    )

    return {
        "starting_price": starting_price.quantize(
            Decimal("0.01")
        ),
        "original_price": original_price.quantize(
            Decimal("0.01")
        ),
        "discounted_price": discounted_price.quantize(
            Decimal("0.01")
        ),
        "discount_amount": discount_amount.quantize(
            Decimal("0.01")
        ),
        "has_offer": has_offer,
        "discount_percentage": discount_percentage,
        "offer_discount_type": best_offer.discount_type if is_offer_valid(best_offer) else None,
        "offer_discount_value": (
            best_offer.fixed_amount
            if is_offer_valid(best_offer) and best_offer.discount_type == "FIXED"
            else best_offer.discount_percentage
            if is_offer_valid(best_offer)
            else None
        ),
    }
from rest_framework.throttling import SimpleRateThrottle


class AuthRateThrottle(SimpleRateThrottle):
    scope = "auth"

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class PaymentRateThrottle(SimpleRateThrottle):
    scope = "payment"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        ident = str(user.pk) if user and user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class SearchRateThrottle(SimpleRateThrottle):
    scope = "search"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        ident = str(user.pk) if user and user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}
