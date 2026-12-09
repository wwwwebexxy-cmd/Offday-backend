from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import generics, serializers, status
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from .models import AdminAuditLog, Order, OrderItem
from .inventory import StockIdentityError, restock_order_item, restock_unreturned_order_items
from .permissions import IsSuperAdmin
from .package_label import render_package_label
from .invoice import render_tax_invoice
from .serializers import OrderSerializer
from .customer_emails import send_paid_invoice_email


class OrderAdminPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100
    page_size_query_param = "page_size"

    def get_page_size(self, request):
        size = super().get_page_size(request)
        return min(size or self.page_size, self.max_page_size)


class OrderListQuerySerializer(serializers.Serializer):
    search = serializers.CharField(required=False, allow_blank=True, max_length=100)
    status = serializers.ChoiceField(required=False, choices=Order.STATUS_CHOICES)
    payment_status = serializers.ChoiceField(
        required=False, choices=Order.PAYMENT_STATUS_CHOICES
    )
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    ordering = serializers.ChoiceField(
        required=False,
        choices=(
            ("-created_at", "Newest"),
            ("created_at", "Oldest"),
            ("-total_amount", "Highest amount"),
            ("total_amount", "Lowest amount"),
        ),
        default="-created_at",
    )

    def validate(self, attrs):
        if attrs.get("date_from") and attrs.get("date_to"):
            if attrs["date_from"] > attrs["date_to"]:
                raise serializers.ValidationError(
                    {"date_to": "date_to must be on or after date_from."}
                )
        return attrs


class OrderReturnQuantitySerializer(serializers.Serializer):
    order_item_id = serializers.IntegerField(min_value=1)
    returned_quantity = serializers.IntegerField(min_value=0)


class OrderAdminUpdateSerializer(serializers.ModelSerializer):
    returned_items = OrderReturnQuantitySerializer(many=True, required=False, write_only=True)

    class Meta:
        model = Order
        fields = ("status", "payment_status", "address", "returned_items")

    def validate_address(self, address):
        if address and not address.user_id == self.instance.user_id:
            raise serializers.ValidationError(
                "The address must belong to the order's customer."
            )
        return address


class SuperAdminOrderListView(generics.ListAPIView):
    permission_classes = (IsSuperAdmin,)
    pagination_class = OrderAdminPagination
    serializer_class = OrderSerializer

    def get_queryset(self):
        query = OrderListQuerySerializer(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data

        orders = (
            Order.objects.select_related("user", "address")
            .prefetch_related("items__product", "items__color", "items__unit")
            .all()
        )

        search = params.get("search", "").strip()
        if search:
            filters = (
                Q(user__email__icontains=search)
                | Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search)
                | Q(stripe_session_id__icontains=search)
            )
            if search.upper().startswith("ORD-"):
                search = search[4:].lstrip("0") or "0"
            if search.isdigit():
                filters |= Q(pk=int(search))
            orders = orders.filter(filters)

        if params.get("status"):
            orders = orders.filter(status=params["status"])
        if params.get("payment_status"):
            orders = orders.filter(payment_status=params["payment_status"])
        if params.get("date_from"):
            orders = orders.filter(created_at__date__gte=params["date_from"])
        if params.get("date_to"):
            orders = orders.filter(created_at__date__lte=params["date_to"])

        return orders.order_by(params.get("ordering", "-created_at"), "-id")


class SuperAdminOrderDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = (IsSuperAdmin,)
    queryset = Order.objects.select_related("user", "address").prefetch_related(
        "items__product", "items__color", "items__unit"
    )
    lookup_url_kwarg = "id"
    serializer_class = OrderSerializer

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Both PUT and PATCH are accepted for dashboard clients that send only
        # the fields they are changing (for example, status alone).
        partial = True
        order = Order.objects.select_for_update().get(pk=self.get_object().pk)
        input_serializer = OrderAdminUpdateSerializer(order, data=request.data, partial=partial)
        input_serializer.is_valid(raise_exception=True)
        returned_lines = input_serializer.validated_data.pop("returned_items", [])
        requested_status = input_serializer.validated_data.get("status", order.status)
        if order.status == "Cancelled" and requested_status != "Cancelled":
            raise serializers.ValidationError({"status": "A cancelled order cannot be reopened because its stock has already been restored."})
        if order.status == "Cancelled" and returned_lines:
            raise serializers.ValidationError({"returned_items": "A cancelled order cannot record additional returns."})
        order_items = list(
            OrderItem.objects.select_for_update().select_related("product").filter(order_id=order.pk).order_by("id")
        )
        items_by_id = {item.pk: item for item in order_items}
        return_audit_lines = []

        if returned_lines:
            item_ids = [line["order_item_id"] for line in returned_lines]
            if len(item_ids) != len(set(item_ids)):
                raise serializers.ValidationError({"returned_items": "Each order item can appear only once."})

            missing_ids = set(item_ids) - set(items_by_id)
            if missing_ids:
                raise serializers.ValidationError({"returned_items": "A selected item does not belong to this order."})

            for line in returned_lines:
                item = items_by_id[line["order_item_id"]]
                requested_total = line["returned_quantity"]
                already_returned = item.returned_quantity or 0
                if requested_total > item.quantity:
                    raise serializers.ValidationError({"returned_items": f"Returned quantity for {item.product.name} cannot exceed the ordered quantity ({item.quantity})."})
                if requested_total < already_returned:
                    raise serializers.ValidationError({"returned_items": f"Returned quantity for {item.product.name} cannot be reduced below the {already_returned} already recorded."})

                quantity_to_restock = requested_total - already_returned
                if quantity_to_restock <= 0:
                    continue
                if order.status not in {"Delivered", "Partially Returned", "Returned"}:
                    raise serializers.ValidationError({"returned_items": "Only delivered orders can be returned. Mark the order as Delivered first."})

                try:
                    variant_label = restock_order_item(item, quantity_to_restock)
                except StockIdentityError as error:
                    raise serializers.ValidationError({"returned_items": str(error)}) from error

                item.returned_quantity = requested_total
                item.save(update_fields=("returned_quantity",))
                return_audit_lines.append(f"{item.product.name} ({variant_label}) × {quantity_to_restock}")

        total_quantity = sum(item.quantity for item in order_items)
        total_returned = sum(item.returned_quantity or 0 for item in order_items)
        if total_returned and requested_status != "Cancelled":
            input_serializer.validated_data["status"] = (
                "Returned" if total_quantity and total_returned == total_quantity else "Partially Returned"
            )
        elif requested_status in {"Partially Returned", "Returned"}:
            raise serializers.ValidationError({"status": "Select the returned order items and quantities before setting a return status."})

        previous_status = order.status
        previous_payment_status = order.payment_status
        order = input_serializer.save()
        cancellation_audit_lines = []
        if requested_status == "Cancelled" and previous_status != "Cancelled":
            try:
                cancellation_audit_lines = restock_unreturned_order_items(order_items)
            except StockIdentityError as error:
                raise serializers.ValidationError({"status": str(error)}) from error
            order.cancelled_at = timezone.now()
            order.cancelled_by = request.user
            order.save(update_fields=("cancelled_at", "cancelled_by", "updated_at"))
        if previous_payment_status != "Paid" and order.payment_status == "Paid":
            transaction.on_commit(
                lambda order_id=order.id: send_paid_invoice_email(order_id)
            )
        if return_audit_lines:
            AdminAuditLog.objects.create(
                admin_user=request.user,
                action="restock",
                entity_type="order",
                entity_id=str(order.pk),
                description="Returned items restocked: " + "; ".join(return_audit_lines),
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        if cancellation_audit_lines:
            AdminAuditLog.objects.create(
                admin_user=request.user,
                action="restock",
                entity_type="order",
                entity_id=str(order.pk),
                description="Cancelled items restocked: " + "; ".join(cancellation_audit_lines),
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        AdminAuditLog.objects.create(
            admin_user=request.user,
            action="update",
            entity_type="order",
            entity_id=str(order.pk),
            description=f"Order updated from status {previous_status}.",
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        return Response(self.get_serializer(order).data)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        order = Order.objects.select_for_update().get(pk=self.get_object().pk)
        if order.status != "Cancelled":
            order_items = list(
                OrderItem.objects.select_for_update()
                .select_related("product")
                .filter(order_id=order.pk)
                .order_by("id")
            )
            try:
                cancellation_audit_lines = restock_unreturned_order_items(order_items)
            except StockIdentityError as error:
                raise serializers.ValidationError({"status": str(error)}) from error
            order.status = "Cancelled"
            order.cancelled_at = timezone.now()
            order.cancelled_by = request.user
            order.save(update_fields=("status", "cancelled_at", "cancelled_by", "updated_at"))
            if cancellation_audit_lines:
                AdminAuditLog.objects.create(
                    admin_user=request.user,
                    action="restock",
                    entity_type="order",
                    entity_id=str(order.pk),
                    description="Cancelled items restocked: " + "; ".join(cancellation_audit_lines),
                    ip_address=request.META.get("REMOTE_ADDR"),
                )
            AdminAuditLog.objects.create(
                admin_user=request.user,
                action="cancel",
                entity_type="order",
                entity_id=str(order.pk),
                description="Order cancelled from the admin dashboard.",
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        return Response(
            {"message": "Order cancelled.", "order": self.get_serializer(order).data},
            status=status.HTTP_200_OK,
        )


class SuperAdminOrderPackageLabelView(APIView):
    """Download one package strip containing all products in an order."""

    permission_classes = (IsSuperAdmin,)

    def get(self, request, id):
        order = get_object_or_404(
            Order.objects.select_related("user", "address")
            .prefetch_related(
                "items__product",
                "items__color",
                "items__unit__unit_type",
                "items__variant_unit__unit",
                "items__variant_unit__unit_type",
                "items__variant_unit__variant__regions",
            ),
            pk=id,
        )
        response = HttpResponse(render_package_label(order), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="ODC-{order.pk:06d}-package-label.pdf"'
        )
        return response


class SuperAdminOrderInvoiceView(APIView):
    """Download the tax invoice for a paid order."""

    permission_classes = (IsSuperAdmin,)

    def get(self, request, id):
        order = get_object_or_404(
            Order.objects.select_related("user", "address")
            .prefetch_related(
                "items__product__variants",
                "items__product",
                "items__color",
                "items__unit__unit_type",
                "items__variant_unit__unit",
                "items__variant_unit__unit_type",
                "items__variant_unit__variant",
            ),
            pk=id,
        )
        if order.payment_status != "Paid":
            return Response(
                {"message": "The invoice is available after payment is completed."},
                status=status.HTTP_409_CONFLICT,
            )
        response = HttpResponse(render_tax_invoice(order), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="ODC-{order.pk:06d}-tax-invoice.pdf"'
        )
        return response
