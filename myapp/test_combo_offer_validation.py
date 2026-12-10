from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework import serializers

from .models import Offer
from .serializers import OfferSerializer


class ComboOfferValidationTests(SimpleTestCase):
    def setUp(self):
        self.first = SimpleNamespace(pk=1, id=1, is_active=True)
        self.second = SimpleNamespace(pk=2, id=2, is_active=True)
        self.third = SimpleNamespace(pk=3, id=3, is_active=True)

    def combo(self, **overrides):
        values = {
            "offer_type": Offer.COMBO,
            "products": [self.first, self.second],
            "image": "offers/banner.jpg",
            "discount_type": Offer.DISCOUNT_FIXED,
            "combo_price": Decimal("100.00"),
            "start_date": date(2026, 12, 10),
            "end_date": date(2026, 12, 20),
            "is_active": True,
        }
        values.update(overrides)
        return values

    def test_combo_requires_two_distinct_products(self):
        for products in ([self.first], [self.first, self.first]):
            with self.subTest(products=products):
                with self.assertRaises(serializers.ValidationError) as error:
                    OfferSerializer().validate(self.combo(products=products))
                self.assertIn("at least two different products", str(error.exception))

    def test_product_in_overlapping_active_combo_is_rejected(self):
        with patch.object(Offer.objects, "filter") as filter_offers:
            filter_offers.return_value.exists.return_value = True
            with self.assertRaises(serializers.ValidationError) as error:
                OfferSerializer().validate(self.combo(products=[self.first, self.second, self.third]))
            self.assertIn("already in another active combo", str(error.exception))
            filter_offers.assert_called_once_with(
                offer_type=Offer.COMBO,
                is_active=True,
                start_date__lte=date(2026, 12, 20),
                end_date__gte=date(2026, 12, 10),
                products__in=[self.first, self.second, self.third],
            )

    def test_editing_an_offer_excludes_it_from_conflicts(self):
        instance = SimpleNamespace(
            pk=42,
            products=SimpleNamespace(all=lambda: []),
            variants=SimpleNamespace(all=lambda: []),
        )
        with patch.object(Offer.objects, "filter") as filter_offers:
            filter_offers.return_value.exclude.return_value.exists.return_value = False
            OfferSerializer(instance=instance).validate(self.combo())
            filter_offers.return_value.exclude.assert_called_once_with(pk=42)

    def test_inactive_combo_does_not_reserve_products(self):
        with patch.object(Offer.objects, "filter") as filter_offers:
            OfferSerializer().validate(self.combo(is_active=False))
            filter_offers.assert_not_called()
