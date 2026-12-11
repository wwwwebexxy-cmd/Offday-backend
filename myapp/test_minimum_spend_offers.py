from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase

from .models import Offer
from .utils import get_minimum_spend_offer_summaries, get_minimum_spend_offer_summary


class MinimumSpendOfferSummaryTests(SimpleTestCase):
    def offer(self, pk, threshold, amount=None, percentage=None):
        return Offer(
            pk=pk,
            offer_type=Offer.MINIMUM_SPEND,
            title=f"Spend offer {pk}",
            minimum_spend=Decimal(str(threshold)),
            discount_type=Offer.DISCOUNT_FIXED if amount is not None else Offer.DISCOUNT_PERCENTAGE,
            fixed_amount=Decimal(str(amount)) if amount is not None else None,
            discount_percentage=Decimal(str(percentage)) if percentage is not None else None,
        )

    def summaries(self, subtotal, offers):
        with patch.object(Offer.objects, "filter") as filter_offers:
            filter_offers.return_value.order_by.return_value = offers
            return get_minimum_spend_offer_summaries(Decimal(str(subtotal)))

    def test_each_qualified_offer_has_its_own_discount(self):
        summaries = self.summaries(600, [
            self.offer(1, 500, amount=30),
            self.offer(2, 600, amount=60),
            self.offer(3, 800, amount=80),
        ])

        self.assertEqual([row["discount_amount"] for row in summaries], [
            Decimal("30.00"), Decimal("60.00"), Decimal("0.00"),
        ])
        self.assertEqual(sum(row["discount_amount"] for row in summaries), Decimal("90.00"))
        self.assertEqual(summaries[2]["remaining_amount"], Decimal("200.00"))
        self.assertEqual(get_minimum_spend_offer_summary(600, summaries)["id"], 2)

    def test_combined_discounts_cannot_exceed_subtotal(self):
        summaries = self.summaries(100, [
            self.offer(1, 50, percentage=90),
            self.offer(2, 60, percentage=90),
        ])

        self.assertEqual([row["discount_amount"] for row in summaries], [
            Decimal("90.00"), Decimal("10.00"),
        ])
        self.assertEqual(sum(row["discount_amount"] for row in summaries), Decimal("100.00"))
