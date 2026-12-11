from datetime import timedelta
from decimal import Decimal

from django.core.mail import send_mail
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    DecimalField,
    F,
    IntegerField,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.contrib.auth.tokens import default_token_generator
from django.utils.http import (
    urlsafe_base64_encode,
    urlsafe_base64_decode
)
from django.utils.encoding import force_bytes
from django.utils import timezone
from django.utils.html import escape
from django.middleware.csrf import get_token

from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.pagination import PageNumberPagination
from django.http import HttpResponse, JsonResponse
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

@api_view(["GET"])
def health_check(request):
    return JsonResponse({"status": "ok", "message": "API is healthy"})

from .serializers import *

from .models import *


from rest_framework.permissions import AllowAny, IsAuthenticated
from .permissions import IsSuperAdmin, is_super_admin_user
from .inventory import StockIdentityError, restock_unreturned_order_items

from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)

from google.oauth2 import id_token
from google.auth.transport import requests

import csv

import logging
from google.auth.exceptions import GoogleAuthError
from .utils import (
    AuthRateThrottle,
    SearchRateThrottle,
    calculate_cart_shipping,
    calculate_order_total,
    apply_combo_offers,
    get_offer_for_product,
    get_minimum_spend_offer_summary,
    get_minimum_spend_offer_summaries,
)
from .auth_cookies import auth_cookie_names, clear_auth_cookies, normalize_auth_scope, set_auth_cookies
from .authentication import enforce_csrf
from .welcome_bonus import (
    calculate_welcome_bonus_price,
    get_eligible_welcome_bonus_assignment,
    redeem_welcome_bonus_assignment,
    welcome_bonus_validation_error,
)
from .invoice import render_tax_invoice

logger = logging.getLogger(__name__)


@api_view(["POST"])
@permission_classes([AllowAny])
def newsletter_signup(request):
    serializer = NewsletterSignupSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(
            {
                "detail": "Enter a valid email address and confirm the signup.",
                "errors": serializer.errors,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = serializer.validated_data["email"]
    subscription, created = NewsletterSubscription.objects.get_or_create(email=email)
    if not created and not subscription.is_active:
        subscription.is_active = True
        subscription.consented_at = timezone.now()
        subscription.save(update_fields=("is_active", "consented_at", "updated_at"))

    return Response(
        {
            "detail": "Your address is saved for OFFDAY updates. Newsletter email delivery is not configured yet.",
            "created": created,
        },
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


def _invoice_filename(order):
    return f"ODC-{order.pk:06d}-tax-invoice.pdf"


class PublicProductPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100


def _catalog_price_expression():
    price_field = DecimalField(max_digits=10, decimal_places=2)
    return Coalesce(
        Min(
            Case(
                When(variants__price_type="single", then=F("variants__price")),
                When(
                    variants__price_type="multiple",
                    then=F("variants__sizes__price"),
                ),
                output_field=price_field,
            )
        ),
        Value(Decimal("0.00")),
        output_field=price_field,
    )


def _order_public_products(products, sort=None):
    if sort in ("price_low", "price_high"):
        products = products.annotate(_catalog_price=_catalog_price_expression())
        return products.order_by(
            "_catalog_price" if sort == "price_low" else "-_catalog_price",
            "-created_at",
        )
    if sort == "new":
        return products.order_by("-created_at")
    return products.order_by("-created_at")


def _paginate_public_products(request, products):
    paginator = PublicProductPagination()
    page = paginator.paginate_queryset(products, request)
    serializer = ProductSerializer(page, many=True, context={"request": request})
    return paginator.get_paginated_response(serializer.data)


class ThrottledTokenRefreshView(TokenRefreshView):
    throttle_classes = [AuthRateThrottle]

    def post(self, request, *args, **kwargs):
        """Rotate the refresh cookie without exposing tokens in JSON."""
        scope = normalize_auth_scope(request.data.get("scope"))
        _, refresh_cookie = auth_cookie_names(scope)
        refresh_token = request.data.get("refresh") or request.COOKIES.get(refresh_cookie)
        if not refresh_token:
            return Response(
                {"detail": "Refresh token is required."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # A refresh cookie is ambient browser credentials, so require CSRF even
        # when the access cookie has expired and DRF cannot authenticate it.
        if request.COOKIES.get(refresh_cookie):
            enforce_csrf(request)

        serializer = self.get_serializer(data={"refresh": refresh_token})
        serializer.is_valid(raise_exception=True)
        refreshed = serializer.validated_data
        response = Response({"detail": "Token refreshed."}, status=status.HTTP_200_OK)
        return set_auth_cookies(
            response,
            access_token=refreshed["access"],
            refresh_token=refreshed.get("refresh", refresh_token),
            scope=scope,
        )


def _safe_session_user(user):
    """Return only browser-safe, server-derived session information."""
    is_super_admin = is_super_admin_user(user)
    return {
        "id": user.id,
        "email": user.email,
        "first_name": user.first_name,
        "role": user.role,
        "permissions": {"is_super_admin": is_super_admin},
        "redirect_to": "/admin-dashboard" if is_super_admin else "/",
    }


def _owned_object_or_error(model, object_id, user, *, label):
    """Return an owned object, otherwise a precise 404/403 API response."""
    obj = model.objects.filter(pk=object_id).first()
    if obj is None:
        return None, Response({"message": f"{label} not found"}, status=status.HTTP_404_NOT_FOUND)
    if obj.user_id != user.id:
        return None, Response({"detail": f"You do not have permission to access this {label.lower()}."}, status=status.HTTP_403_FORBIDDEN)
    return obj, None


@api_view(["GET"])
@permission_classes([AllowAny])
def csrf_token(request):
    """Set Django's non-secret CSRF cookie before credentialed mutations."""
    return Response({"detail": "CSRF cookie set.", "csrfToken": get_token(request)})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def auth_session(request):
    """Return the current authenticated user without returning JWTs."""
    get_token(request)
    return Response({"user": _safe_session_user(request.user)})

@api_view(["POST"])
@throttle_classes([AuthRateThrottle])
def google_login(request):

    token = request.data.get("token")
    login_type = request.data.get("login_type", "customer")

    if login_type not in ("customer", "super_admin"):
        return Response(
            {"detail": "Invalid login type."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not token:
        return Response(
            {"error": "Google token is required."},
            status=status.HTTP_400_BAD_REQUEST
        )

    if not settings.GOOGLE_CLIENT_ID:
        logger.error("Google authentication is unavailable: GOOGLE_CLIENT_ID is not configured.")
        return Response(
            {"error": "Google sign-in is not configured. Please use email and password."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    try:

        info = id_token.verify_oauth2_token(
            token,
            requests.Request(),
            settings.GOOGLE_CLIENT_ID,
            clock_skew_in_seconds=30
        )

        email = str(info.get("email") or "").strip().lower()
        first_name = str(info.get("given_name") or "").strip()

        # google-auth verifies the signature, issuer, audience, and expiry for
        # this ID token. Only accept the provider's boolean verification flag
        # as well; a client-submitted email address is never trusted here.
        if not email or info.get("email_verified") is not True:
            return Response(
                {"error": "A verified Google account email is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Email is the existing account identity in this project. A verified
        # Google email therefore links to an existing account instead of
        # creating a duplicate, while a new Google account gets the same
        # profile record as a password registration.
        with transaction.atomic():
            user, created = User.objects.get_or_create(
                email=email,
                defaults={
                    "first_name": first_name,
                    "is_active": True,
                }
            )

            if created:
                user.set_unusable_password()
                user.save(update_fields=["password"])

            UserProfile.objects.get_or_create(user=user)

        if not user.is_active:
            return Response(
                {"detail": "This account is disabled."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if created and login_type == "customer":
            from .customer_emails import send_registration_email

            send_registration_email(user.id)

        if login_type == "customer" and (user.role != "Customer" or user.is_staff or user.is_superuser):
            return Response(
                {"detail": "Admin accounts must use the Super Admin login page."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if login_type == "super_admin" and not is_super_admin_user(user):
            return Response(
                {"detail": "Only Super Admin accounts can access this login."},
                status=status.HTTP_403_FORBIDDEN,
            )

        refresh = RefreshToken.for_user(user)

        response = Response({"user": _safe_session_user(user)})
        return set_auth_cookies(
            response,
            access_token=str(refresh.access_token),
            refresh_token=str(refresh),
            scope="admin" if login_type == "super_admin" else "customer",
        )

    except (GoogleAuthError, ValueError):
        return Response(
            {
                "error": "The Google credential is invalid or expired. Please try again."
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    except Exception:
        logger.exception("Google authentication provider failure")

        return Response(
            {
                "error": "Something went wrong. Please try again later."
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

@api_view(["POST"])
@throttle_classes([AuthRateThrottle])
def register(request):

    serializer = RegisterSerializer(data=request.data)

    serializer.is_valid(raise_exception=True)

    user = serializer.save()

    # Registration succeeds even if SMTP is temporarily unavailable; the
    # delivery helper logs the failure and leaves the timestamp unset so a
    # later resend can be added without sending duplicates.
    from .customer_emails import send_registration_email

    send_registration_email(user.id)

    return Response(
        {
            "message": "Registration successful."
        },
        status=status.HTTP_201_CREATED
    )


@api_view(["POST"])
@throttle_classes([AuthRateThrottle])
def login(request):

    serializer = LoginSerializer(data=request.data)

    serializer.is_valid(raise_exception=True)

    user = serializer.validated_data["user"]
    login_type = request.data.get("login_type", "customer")

    if login_type not in ("customer", "super_admin"):
        return Response(
            {"detail": "Invalid login type."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if login_type == "customer" and (user.role != "Customer" or user.is_staff or user.is_superuser):
        return Response(
            {"detail": "Admin accounts must use the Super Admin login page."},
            status=status.HTTP_403_FORBIDDEN,
        )
    if login_type == "super_admin" and not is_super_admin_user(user):
        return Response(
            {"detail": "Only Super Admin accounts can access this login."},
            status=status.HTTP_403_FORBIDDEN,
        )

    refresh = RefreshToken.for_user(user)

    response = Response(
        {"user": _safe_session_user(user)},
        status=status.HTTP_200_OK,
    )
    return set_auth_cookies(
        response,
        access_token=str(refresh.access_token),
        refresh_token=str(refresh),
        scope="admin" if login_type == "super_admin" else "customer",
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def logout(request):
    """Revoke a refresh token and expire both cookies in every case."""
    requested_scope = request.data.get("scope")
    scope = normalize_auth_scope(requested_scope) if requested_scope else None
    cookie_scopes = (scope,) if scope else ("customer", "admin")
    refresh_cookie_names = [auth_cookie_names(current_scope)[1] for current_scope in cookie_scopes]
    refresh = request.data.get("refresh") or next(
        (
            request.COOKIES.get(cookie_name)
            for cookie_name in refresh_cookie_names
            if request.COOKIES.get(cookie_name)
        ),
        None,
    )
    if any(request.COOKIES.get(cookie_name) for cookie_name in refresh_cookie_names):
        enforce_csrf(request)
    if refresh:
        try:
            RefreshToken(refresh).blacklist()
        except Exception:
            # Token expiry/replay should not prevent browser logout or reveal
            # token validity to an attacker.
            pass
    response = Response(
        {"message": "Logged out successfully."},
        status=status.HTTP_200_OK,
    )
    return clear_auth_cookies(response, scope=scope)


@api_view(["POST"])
@throttle_classes([AuthRateThrottle])
def forgot_password(request):

    serializer = ForgotPasswordSerializer(
        data=request.data
    )

    if serializer.is_valid():
        user = serializer.validated_data["user"]
        if user and user.is_active:
            uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_link = f"{settings.SITE_URL}/reset-password/{uidb64}/{token}"
            greeting_name = escape(user.first_name or "there")
            escaped_reset_link = escape(reset_link)
            smtp_backend = "django.core.mail.backends.smtp.EmailBackend"
            smtp_configured = bool(
                settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD
            )
            if settings.EMAIL_BACKEND == smtp_backend and not smtp_configured:
                logger.error(
                    "Password reset email was not sent: SMTP credentials are not configured."
                )
            else:
                try:
                    send_mail(
                        subject="Reset your OFFDAY Collections password",
                        message=f"""Hello {user.first_name or 'there'},

Use the link below to reset your OFFDAY Collections password. This link expires according to the server's password-reset policy and can only be used once.

{reset_link}

If you did not request this, you can ignore this email.
""",
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[user.email],
                        html_message=f"""
<p>Hello {greeting_name},</p>
<p>Use the button below to reset your OFFDAY Collections password. This link expires according to the server's password-reset policy and can only be used once.</p>
<p><a href="{escaped_reset_link}">Reset Password</a></p>
<p>If you did not request this, you can ignore this email.</p>
""",
                        fail_silently=False,
                    )
                except Exception:
                    # Keep the response generic and never log the reset link or
                    # token. The error remains visible in server diagnostics.
                    logger.exception(
                        "Password reset email delivery failed for user_id=%s",
                        user.pk,
                    )

    # Keep the response and status identical whether an account exists or not.
    return Response({"message": "If the account exists, a reset email will be sent."}, status=200)
@api_view(["POST"])
@throttle_classes([AuthRateThrottle])
@transaction.atomic
def reset_password( request,uidb64,token):

    serializer = ResetPasswordSerializer( data=request.data )

    if serializer.is_valid():

        try:

            uid = urlsafe_base64_decode( uidb64 ).decode()

            user = User.objects.get( pk=uid )

        except Exception:

            return Response( { "message": "Invalid Link"}, status=400 )

        if not default_token_generator.check_token( user, token ):
            
            return Response({ "message": "Invalid Token" },status=400)

        user.set_password(serializer.validated_data["password"])
        user.save()

        # Password changes invalidate refresh tokens held by other devices.
        for outstanding_token in OutstandingToken.objects.filter(user=user):
            BlacklistedToken.objects.get_or_create(token=outstanding_token)

        return Response({ "message": "Password Reset Successful" } )

    return Response( serializer.errors, status=400 )
    
    
    
    
    
    
    
@api_view(["GET"])
def get_categories(request):  #NAVBAR IL ULLA CATOGARY DROPDOWN IL 

    categories = Category.objects.filter( is_active=True )

    serializer = CategorySerializer( categories, many=True )

    return Response( serializer.data )

@api_view(["GET"])    
def category_products( request, category_id ):  #CATOGRY YILE PRODUCTS PAGE IL

    products = Product.objects.filter( category_id=category_id, is_active=True )
    return _paginate_public_products(request, products.order_by("-created_at"))


@api_view(["GET"])
def get_products(request):

    products = Product.objects.filter(
        is_active=True
    )

    category = request.GET.get("category")
    subcategory = request.GET.get("subcategory")
    brand = request.GET.get("brand") or request.GET.get("brand_id")
    sort = request.GET.get("sort")

    # IDs are parsed as integers before they reach the ORM; ordering is a
    # closed allow-list and never comes from the request directly.
    try:
        category = int(category) if category else None
        subcategory = int(subcategory) if subcategory else None
        if category is not None and category < 1 or subcategory is not None and subcategory < 1:
            raise ValueError
    except (TypeError, ValueError):
        return Response({"error": "Invalid category or subcategory"}, status=400)
    if sort not in (None, "", "price_low", "price_high", "new"):
        return Response({"error": "Invalid sort value"}, status=400)

    if category:
        products = products.filter(
            category_id=category
        )

    if subcategory:
        products = products.filter(
            subcategory_id=subcategory
        )

    if brand:
        brand = str(brand).strip()
        if brand.isdigit():
            if int(brand) < 1:
                return Response({"error": "Invalid brand"}, status=400)
            products = products.filter(brand_id=int(brand), brand__is_active=True)
        else:
            products = products.filter(brand__slug=brand.lower(), brand__is_active=True)

    products = _order_public_products(products, sort).distinct()
    return _paginate_public_products(request, products)
    
    
@api_view(["GET"])
def product_details( request,pk): #PRODUCT DETAIL PAGE IL SIZE UM COLOR SELET CHEYYAM 

    try:

        product = (
            Product.objects
            .select_related("category", "subcategory", "brand", "offer")
            .prefetch_related(
                Prefetch(
                    "variants",
                    queryset=(
                        ProductVariant.objects
                        .select_related("color")
                        .prefetch_related("images", "sizes__unit__unit_type")
                    ),
                )
            )
            .get(id=pk, is_active=True)
        )
        
        # Track unique view only if not a bot
        from .models import ProductView
        from django.db.models import F
        
        user_agent = request.META.get('HTTP_USER_AGENT', '').lower()
        bot_keywords = [
            'bot', 'crawl', 'spider', 'slurp', 'mediapartners', 'whatsapp', 
            'facebook', 'twitter', 'discord', 'telegram', 'chatgpt', 
            'openai', 'claude', 'gemini', 'anthropic'
        ]
        is_bot = any(keyword in user_agent for keyword in bot_keywords)
        
        if not is_bot:
            has_viewed = False
            
            # Check if user is authenticated
            if request.user and request.user.is_authenticated:
                # Check if this user already viewed
                has_viewed = ProductView.objects.filter(product=product, user=request.user).exists()
                if not has_viewed:
                    ProductView.objects.create(product=product, user=request.user)
            else:
                # Get IP address
                x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
                if x_forwarded_for:
                    ip = x_forwarded_for.split(',')[0]
                else:
                    ip = request.META.get('REMOTE_ADDR')
                    
                if ip:
                    has_viewed = ProductView.objects.filter(product=product, ip_address=ip).exists()
                    if not has_viewed:
                        ProductView.objects.create(product=product, ip_address=ip)
            
            if not has_viewed:
                product.current_viewers_count = F('current_viewers_count') + 1
                product.save(update_fields=['current_viewers_count'])
                product.refresh_from_db()

    except Product.DoesNotExist:

        return Response(
            {
                "message":
                "Product not found"
            },
            status=404
        )

    serializer = ProductSerializer(
        product,
        context={
            "request": request,
            "include_related_products": True,
            "include_combo_offers": True,
        },
    )

    return Response(
        serializer.data
    )
    
@api_view(["GET"])
def related_products(
    request,
    pk
):
    """Compatibility route for clients that already consume this endpoint.

    The existing product-detail API now embeds the same data.  This route is
    intentionally kept, but no longer returns arbitrary category neighbours.
    """
    try:
        product = Product.objects.get(id=pk, is_active=True)
    except Product.DoesNotExist:
        return Response({"message": "Product not found"}, status=404)

    from .related_products import get_related_products

    products = get_related_products(product)
    # Retain the legacy route's paginated envelope for existing consumers,
    # while its results now follow the configured related-product rules.
    paginator = PublicProductPagination()
    page = paginator.paginate_queryset(products, request)
    serializer = RelatedProductSerializer(
        page,
        many=True,
        context={"request": request},
    )
    return paginator.get_paginated_response(serializer.data)
    
@api_view(["GET"])
def new_arrivals(request):

    products = Product.objects.filter(
        is_active=True
    ).order_by(
        "-created_at"
    )[:8]

    serializer = ProductSerializer(
        products,
        many=True
    )

    return Response(
        serializer.data
    )


HOMEPAGE_PRODUCT_LIMIT = 16
TRENDING_LOOKBACK_DAYS = 30


def _homepage_product_queryset(products=None):
    """Return the small, eager-loaded catalog queryset used by home cards."""
    if products is None:
        products = Product.objects.filter(is_active=True)

    variant_queryset = (
        ProductVariant.objects
        .select_related("color")
        .prefetch_related("images", "sizes__unit__unit_type")
        .order_by("id")
    )
    highlight_queryset = ProductHighlight.objects.filter(is_active=True).order_by(
        "display_order", "id"
    )
    message_queryset = ProductMessage.objects.filter(is_active=True).order_by(
        "display_order", "id"
    )
    return (
        products
        .filter(is_active=True)
        .filter(
            Q(variants__price_type="single", variants__price__isnull=False)
            | Q(variants__price_type="multiple", variants__sizes__price__isnull=False)
        )
        .select_related("category", "subcategory", "brand", "offer")
        .prefetch_related(
            Prefetch("variants", queryset=variant_queryset),
            Prefetch("marketing_highlights", queryset=highlight_queryset),
            Prefetch("product_messages", queryset=message_queryset),
        )
        .distinct()
    )


def _successful_sales_subquery():
    """Quantity sold from paid orders, excluding cancelled orders."""
    return (
        OrderItem.objects
        .filter(
            product=OuterRef("pk"),
            order__payment_status="Paid",
            order__status__in=("Pending", "Processing", "Shipped", "Delivered"),
        )
        .values("product")
        .annotate(total=Sum("quantity"))
        .values("total")
    )


def _activity_count_subquery(model, filters, group_field):
    return (
        model.objects
        .filter(**filters)
        .values(group_field)
        .annotate(total=Count("id"))
        .values("total")
    )


def _trending_products():
    since = timezone.now() - timedelta(days=TRENDING_LOOKBACK_DAYS)
    recent_views = _activity_count_subquery(
        ProductView,
        {"product": OuterRef("pk"), "created_at__gte": since},
        "product",
    )
    wishlist_activity = _activity_count_subquery(
        Wishlist,
        {"variant__product": OuterRef("pk")},
        "variant__product",
    )
    cart_activity = _activity_count_subquery(
        Cart,
        {"variant__product": OuterRef("pk")},
        "variant__product",
    )
    sales = _successful_sales_subquery()

    return (
        _homepage_product_queryset()
        .annotate(
            _recent_views=Coalesce(
                Subquery(recent_views, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
            _wishlist_activity=Coalesce(
                Subquery(wishlist_activity, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
            _cart_activity=Coalesce(
                Subquery(cart_activity, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
            _sales_quantity=Coalesce(
                Subquery(sales, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
        )
        .annotate(
            _trending_score=(
                F("_recent_views")
                + F("_wishlist_activity") * Value(3)
                + F("_cart_activity") * Value(4)
                + F("_sales_quantity") * Value(6)
            )
        )
        .order_by("-_trending_score", "-updated_at", "-id")[:HOMEPAGE_PRODUCT_LIMIT]
    )


def _top_deal_products():
    today = timezone.localdate()
    return (
        _homepage_product_queryset()
        .filter(
            Q(
                offer__offer_type=Offer.STANDARD,
                offer__is_active=True,
                offer__start_date__lte=today,
                offer__end_date__gte=today,
            )
            | Q(
                offers__offer_type=Offer.STANDARD,
                offers__is_active=True,
                offers__start_date__lte=today,
                offers__end_date__gte=today,
            )
            | Q(
                variants__offers__offer_type=Offer.STANDARD,
                variants__offers__is_active=True,
                variants__offers__start_date__lte=today,
                variants__offers__end_date__gte=today,
            )
        )
        .annotate(_catalog_price=_catalog_price_expression())
        .distinct()
        .order_by("_catalog_price", "-updated_at", "-id")[
            :HOMEPAGE_PRODUCT_LIMIT
        ]
    )


def _best_seller_products():
    return (
        _homepage_product_queryset()
        .annotate(
            _sales_quantity=Coalesce(
                Subquery(_successful_sales_subquery(), output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            )
        )
        .filter(_sales_quantity__gt=0)
        .order_by("-_sales_quantity", "-updated_at", "-id")[:HOMEPAGE_PRODUCT_LIMIT]
    )


def _new_homepage_products():
    return _homepage_product_queryset().order_by("-created_at", "-id")[:HOMEPAGE_PRODUCT_LIMIT]


def _request_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def _recently_viewed_products(request):
    if request.user and request.user.is_authenticated:
        views = ProductView.objects.filter(user=request.user)
    else:
        ip_address = _request_ip(request)
        if not ip_address:
            return Product.objects.none()
        views = ProductView.objects.filter(user__isnull=True, ip_address=ip_address)

    # ProductView is intentionally not unique in the database because the same
    # product can be viewed by an authenticated user and an IP. Deduplicate in
    # the small recent-ID list before querying the product catalog.
    product_ids = []
    for product_id in views.order_by("-created_at", "-id").values_list("product_id", flat=True)[:64]:
        if product_id not in product_ids:
            product_ids.append(product_id)
        if len(product_ids) == HOMEPAGE_PRODUCT_LIMIT:
            break

    if not product_ids:
        return Product.objects.none()

    preserved_order = Case(
        *[When(pk=product_id, then=position) for position, product_id in enumerate(product_ids)],
        output_field=IntegerField(),
    )
    return _homepage_product_queryset(
        Product.objects.filter(pk__in=product_ids)
    ).annotate(_recent_order=preserved_order).order_by("_recent_order")


def _user_signal_product_ids(user):
    ids = []
    sources = (
        ProductView.objects.filter(user=user).order_by("-created_at").values_list("product_id", flat=True)[:32],
        Wishlist.objects.filter(user=user).values_list("variant__product_id", flat=True)[:32],
        Cart.objects.filter(user=user).values_list("variant__product_id", flat=True)[:32],
        OrderItem.objects.filter(
            order__user=user,
            order__payment_status="Paid",
            order__status__in=("Pending", "Processing", "Shipped", "Delivered"),
        ).values_list("product_id", flat=True)[:32],
    )
    for source in sources:
        for product_id in source:
            if product_id and product_id not in ids:
                ids.append(product_id)
            if len(ids) >= 64:
                return ids
    return ids


def _just_for_you_products(request):
    selected = []
    selected_ids = set()
    signal_ids = []
    if request.user and request.user.is_authenticated:
        signal_ids = _user_signal_product_ids(request.user)

    if signal_ids:
        signal_products = Product.objects.filter(pk__in=signal_ids).values(
            "category_id", "subcategory_id", "brand_id"
        )
        category_ids = set()
        subcategory_ids = set()
        brand_ids = set()
        for signal in signal_products:
            if signal["category_id"]:
                category_ids.add(signal["category_id"])
            if signal["subcategory_id"]:
                subcategory_ids.add(signal["subcategory_id"])
            if signal["brand_id"]:
                brand_ids.add(signal["brand_id"])

        related_filter = Q(pk__in=[])
        score_parts = []
        if category_ids:
            related_filter |= Q(category_id__in=category_ids)
            score_parts.append(("_category_match", category_ids, 2))
        if subcategory_ids:
            related_filter |= Q(subcategory_id__in=subcategory_ids)
            score_parts.append(("_subcategory_match", subcategory_ids, 3))
        if brand_ids:
            related_filter |= Q(brand_id__in=brand_ids)
            score_parts.append(("_brand_match", brand_ids, 3))

        if score_parts:
            related = _homepage_product_queryset().filter(related_filter).exclude(pk__in=signal_ids)
            score_annotations = {}
            score_expression = Value(0)
            for name, ids, weight in score_parts:
                score_annotations[name] = Case(
                    When(**{name.removeprefix("_").replace("_match", "_id") + "__in": ids}, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
                score_expression += F(name) * Value(weight)
            related = related.annotate(**score_annotations).annotate(
                _recommendation_score=score_expression
            ).order_by("-_recommendation_score", "-updated_at", "-id")[:HOMEPAGE_PRODUCT_LIMIT]
            for product in related:
                selected.append(product)
                selected_ids.add(product.id)

    # Guests and users without enough useful signals get real catalog
    # fallbacks. The same product is never repeated inside this section.
    for queryset in (_trending_products(), _best_seller_products(), _new_homepage_products()):
        if len(selected) >= HOMEPAGE_PRODUCT_LIMIT:
            break
        for product in queryset:
            if product.id not in selected_ids:
                selected.append(product)
                selected_ids.add(product.id)
            if len(selected) >= HOMEPAGE_PRODUCT_LIMIT:
                break
    return selected[:HOMEPAGE_PRODUCT_LIMIT]


def _homepage_brands():
    product_filter = Q(products__is_active=True)
    return (
        Brand.objects
        .filter(is_active=True)
        .annotate(product_count=Count("products", filter=product_filter, distinct=True))
        .filter(product_count__gt=0)
        .order_by("-product_count", "name")[:HOMEPAGE_PRODUCT_LIMIT]
    )


def _homepage_trust_benefits():
    return HomepageTrustBenefitSerializer(
        TrustBenefit.objects.filter(is_active=True).order_by("display_order", "id"),
        many=True,
    ).data


def _homepage_product_data(products, request):
    return HomepageProductSerializer(
        products,
        many=True,
        context={"request": request},
    ).data


@api_view(["GET"])
def homepage(request):
    categories = (
        Category.objects
        .filter(is_active=True)
        .prefetch_related(
            Prefetch(
                "subcategories",
                queryset=SubCategory.objects.filter(is_active=True).order_by("name"),
            )
        )
    )
    recently_viewed = _recently_viewed_products(request)

    return Response(
        {
            "limits": {"products_per_section": HOMEPAGE_PRODUCT_LIMIT},
            "hero_banners": HeroBannerSerializer(
                HeroBanner.objects.filter(is_active=True).order_by("display_order"),
                many=True,
                context={"request": request},
            ).data,
            "categories": HomeCategorySerializer(
                categories,
                many=True,
                context={"request": request},
            ).data,
            "new_arrivals": _homepage_product_data(_new_homepage_products(), request),
            "trending_now": _homepage_product_data(_trending_products(), request),
            "top_deals": _homepage_product_data(_top_deal_products(), request),
            "best_sellers": _homepage_product_data(_best_seller_products(), request),
            "just_for_you": _homepage_product_data(_just_for_you_products(request), request),
            "shop_by_brand": HomepageBrandSerializer(
                _homepage_brands(),
                many=True,
                context={"request": request},
            ).data,
            "recently_viewed": _homepage_product_data(recently_viewed, request),
            "trust_benefits": _homepage_trust_benefits(),
        }
    )


@api_view(["GET"])
def homepage_brands(request):
    return Response(
        HomepageBrandSerializer(
            _homepage_brands(),
            many=True,
            context={"request": request},
        ).data
    )


@api_view(["GET"])
def recently_viewed(request):
    return Response(
        _homepage_product_data(_recently_viewed_products(request), request)
    )
    
@api_view(["GET"])
def get_subcategories(request):

    subcategories = SubCategory.objects.filter( is_active=True )

    serializer = SubCategorySerializer( subcategories, many=True )

    return Response( serializer.data )

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def add_to_wishlist(request):

    user = request.user

    variant_id = request.data.get("variant")
    variant_unit_id = request.data.get("variant_size")

    if not variant_id:

        return Response(
            {
                "error": "Variant is required"
            },
            status=400
        )

    try:

        variant = ProductVariant.objects.get(
            id=variant_id
        )

    except ProductVariant.DoesNotExist:

        return Response(
            {
                "error": "Variant not found"
            },
            status=404
        )

    variant_unit = None
    try:
        if variant_unit_id:
            variant_unit = ProductVariantUnit.objects.get(id=variant_unit_id, variant=variant)
        else:
            variant_unit = ProductVariantUnit.objects.filter(variant=variant).first()
    except ProductVariantUnit.DoesNotExist:
        return Response({"error": "Variant unit not found"}, status=404)

    wishlist, created = Wishlist.objects.get_or_create(

        user=user,
        variant=variant,
        variant_unit=variant_unit

    )

    if created:

        return Response(
            {
                "message": "Added to wishlist"
            },
            status=201
        )

    return Response(
        {
            "message": "Already in wishlist"
        },
        status=200
    )
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_wishlist(request):

    wishlist = Wishlist.objects.filter(
        user=request.user
    ).select_related(
        "variant",
        "variant__product",
        "variant__color",
        "variant_unit",
        "variant_unit__unit",
        "variant__product__category",
        "variant__product__offer"
    )

    serializer = WishlistSerializer(
        wishlist,
        many=True
    )

    return Response(
        serializer.data
    )
@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def remove_wishlist(request, id):
    wishlist, error = _owned_object_or_error(Wishlist, id, request.user, label="Wishlist item")
    if error:
        return error

    wishlist.delete()

    return Response(
        {
            "message": "Removed from wishlist"
        }
    )
def _refresh_cart_coupon(cart_item):
    """Reload and validate a cart coupon, detaching stale coupons."""
    if not cart_item.coupon_id:
        return None

    coupon_id = cart_item.coupon_id
    coupon = get_eligible_coupon(coupon_id, cart_item.variant.product)
    if coupon:
        cart_item.coupon = coupon
        return coupon

    Cart.objects.filter(pk=cart_item.pk, coupon_id=coupon_id).update(coupon=None)
    SavedCoupon.objects.filter(
        user=cart_item.user,
        product=cart_item.variant.product,
        coupon_id=coupon_id,
    ).delete()
    cart_item.coupon = None
    cart_item.coupon_status = "COUPON_INACTIVE"
    return None


def _refresh_cart_welcome_bonus(cart_item):
    """Reload a cart welcome-bonus entitlement and detach stale discounts."""
    if not cart_item.welcome_bonus_assignment_id:
        return None

    assignment_id = cart_item.welcome_bonus_assignment_id
    assignment = get_eligible_welcome_bonus_assignment(
        assignment_id,
        cart_item.user,
        cart_item.variant.product,
    )
    if assignment:
        cart_item.welcome_bonus_assignment = assignment
        return assignment

    Cart.objects.filter(
        pk=cart_item.pk,
        welcome_bonus_assignment_id=assignment_id,
    ).update(welcome_bonus_assignment=None)
    SavedWelcomeBonus.objects.filter(
        user=cart_item.user,
        product=cart_item.variant.product,
        assignment_id=assignment_id,
    ).delete()
    cart_item.welcome_bonus_assignment = None
    cart_item.coupon_status = "WELCOME_BONUS_INACTIVE"
    return None


def _refresh_cart_promotion(cart_item):
    """Return ``(source, object)`` after current server-side validation."""
    welcome_bonus = _refresh_cart_welcome_bonus(cart_item)
    if welcome_bonus:
        return "WELCOME_BONUS", welcome_bonus
    coupon = _refresh_cart_coupon(cart_item)
    if coupon:
        return "COUPON", coupon
    return None, None


def _apply_cart_promotion_price(price, source, promotion):
    if source == "WELCOME_BONUS":
        return calculate_welcome_bonus_price(price, promotion)
    if source == "COUPON":
        return calculate_coupon_price(price, promotion)
    return Decimal(str(price or 0)).quantize(Decimal("0.01"))


class CartAddError(Exception):
    """A controlled validation error for the existing cart endpoint."""

    def __init__(self, message, status_code=status.HTTP_400_BAD_REQUEST, code=None):
        self.message = message
        self.status_code = status_code
        self.code = code
        super().__init__(message)


def _cart_quantity(value):
    try:
        quantity = int(value if value is not None else 1)
    except (TypeError, ValueError):
        raise CartAddError("Invalid quantity")
    if quantity < 1:
        raise CartAddError("Quantity must be greater than 0")
    return quantity


def _resolve_cart_variant(variant_id, variant_unit_id, quantity, *, require_variant_unit=False):
    """Resolve one SKU with current stock and price-shape validation."""
    if not variant_id:
        raise CartAddError("Variant is required")
    try:
        variant = ProductVariant.objects.select_related("product").get(id=int(variant_id))
    except (TypeError, ValueError, ProductVariant.DoesNotExist):
        raise CartAddError("Variant not found", status.HTTP_404_NOT_FOUND)

    variant_unit = None
    if variant_unit_id:
        try:
            variant_unit = ProductVariantUnit.objects.select_related("variant").get(
                id=int(variant_unit_id)
            )
        except (TypeError, ValueError, ProductVariantUnit.DoesNotExist):
            raise CartAddError("Variant unit not found", status.HTTP_404_NOT_FOUND)
        if variant.price_type != "multiple":
            raise CartAddError("A unit can only be selected for a multiple-price product")
        if variant_unit.variant_id != variant.id:
            raise CartAddError("Invalid unit selected")
    elif variant.price_type == "multiple":
        if require_variant_unit:
            raise CartAddError(
                "Select a variant option before adding this related product.",
                code="RELATED_VARIANT_REQUIRED",
            )
        variant_unit = (
            ProductVariantUnit.objects.select_related("variant")
            .filter(variant=variant)
            .first()
        )

    if variant.price_type == "multiple":
        if not variant_unit:
            raise CartAddError("Out of stock")
        if variant_unit.variant_id != variant.id:
            raise CartAddError("Invalid unit selected")
        if variant_unit.price is None:
            raise CartAddError("This variant is not available")
        available_stock = variant_unit.stock
    else:
        if variant.price is None:
            raise CartAddError("This variant is not available")
        available_stock = variant.stock

    if quantity > available_stock:
        raise CartAddError(f"Only {available_stock} items available in stock")
    return variant, variant_unit, available_stock


def _eligible_cart_coupon(user, product):
    """Reuse the project's coupon behavior for main and related cart lines."""
    saved_coupons = SavedCoupon.objects.filter(
        user=user,
        product=product,
    ).select_related("coupon", "coupon__category")
    coupon = None
    for saved_coupon in saved_coupons:
        current_coupon = get_eligible_coupon(saved_coupon.coupon_id, product)
        if current_coupon:
            coupon = current_coupon
            break
        SavedCoupon.objects.filter(pk=saved_coupon.pk).delete()

    if coupon is None:
        category_coupons = SavedCoupon.objects.filter(
            user=user,
            coupon__applicability_type=Coupon.APPLICABILITY_CATEGORY,
            coupon__category_id=product.category_id,
        ).select_related("coupon", "coupon__category")
        for saved_coupon in category_coupons:
            current_coupon = get_eligible_coupon(saved_coupon.coupon_id, product)
            if current_coupon:
                coupon = current_coupon
                break
            SavedCoupon.objects.filter(pk=saved_coupon.pk).delete()

    if coupon and CouponUsage.objects.filter(
        coupon=coupon,
        user=user,
        product=product,
    ).exists():
        return None
    return coupon


def _eligible_cart_welcome_bonus(user, product):
    """Find the user's claimed, saved bonus for this product/category."""
    saved_bonuses = SavedWelcomeBonus.objects.filter(user=user).select_related(
        "assignment__welcome_bonus"
    ).prefetch_related("assignment__welcome_bonus__products")
    for saved_bonus in saved_bonuses:
        assignment = get_eligible_welcome_bonus_assignment(
            saved_bonus.assignment_id,
            user,
            product,
        )
        if assignment:
            return assignment
        # The saved product is no longer useful if its campaign cannot be used
        # at all. Do not delete the claim or redemption audit record.
        SavedWelcomeBonus.objects.filter(pk=saved_bonus.pk).delete()
    return None


def _add_cart_line(user, variant_id, variant_unit_id, quantity, *, require_variant_unit=False):
    """Add one validated SKU through the original Cart model and coupon flow."""
    variant, variant_unit, available_stock = _resolve_cart_variant(
        variant_id,
        variant_unit_id,
        quantity,
        require_variant_unit=require_variant_unit,
    )
    welcome_bonus = _eligible_cart_welcome_bonus(user, variant.product)
    coupon = None if welcome_bonus else _eligible_cart_coupon(user, variant.product)
    cart_item, created = Cart.objects.get_or_create(
        user=user,
        variant=variant,
        variant_unit=variant_unit,
        defaults={
            "quantity": quantity,
            "coupon": coupon,
            "welcome_bonus_assignment": welcome_bonus,
        },
    )
    if not created:
        new_quantity = cart_item.quantity + quantity
        if new_quantity > available_stock:
            raise CartAddError(f"Only {available_stock} items available in stock")
        source, existing_promotion = _refresh_cart_promotion(cart_item)
        if welcome_bonus is None and coupon is None and existing_promotion:
            if source == "WELCOME_BONUS":
                welcome_bonus = existing_promotion
            else:
                coupon = existing_promotion
        cart_item.quantity = new_quantity
        cart_item.coupon = coupon
        cart_item.welcome_bonus_assignment = welcome_bonus
        cart_item.save(update_fields=("quantity", "coupon", "welcome_bonus_assignment"))
    return cart_item


def _related_selection_items(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise CartAddError("related_products must be a list")
    if len(value) > 4:
        raise CartAddError("Select no more than four related products")
    if not all(isinstance(item, dict) for item in value):
        raise CartAddError("Each related product selection must be an object")
    return value


def _selection_product_id(selection):
    value = selection.get("product", selection.get("product_id"))
    try:
        product_id = int(value)
    except (TypeError, ValueError):
        raise CartAddError("Each related product requires a valid product ID")
    if product_id < 1:
        raise CartAddError("Each related product requires a valid product ID")
    return product_id


def _add_selected_related_products(user, source_product, selections):
    """Authorize and add selected upsells using fresh relationship/stock data."""
    from .related_products import (
        get_related_products,
        is_possible_automatic_related_product,
    )

    allowed_products = {product.id: product for product in get_related_products(source_product)}
    selected_product_ids = []
    unavailable = []
    selections_to_add = []
    requested_ids = [_selection_product_id(selection) for selection in selections]
    requested_products = Product.objects.in_bulk(requested_ids)
    for selection in selections:
        product_id = _selection_product_id(selection)
        if product_id == source_product.id:
            raise CartAddError(
                "One or more selected products are not valid related products.",
                code="RELATED_PRODUCT_NOT_ALLOWED",
            )
        if product_id in selected_product_ids:
            raise CartAddError("Duplicate related product selections are not allowed.")
        selected_product_ids.append(product_id)

        # A product can sell out (or be deactivated) after the chooser is
        # rendered. Treat an actual prior recommendation as unavailable so
        # the main cart line still succeeds; arbitrary injected IDs remain a
        # hard authorization error.
        if product_id not in allowed_products:
            was_manual_target = (
                source_product.related_product_mode == Product.RELATED_PRODUCT_MODE_MANUAL
                and ProductRelatedProduct.objects.filter(
                    product_id=source_product.id,
                    related_product_id=product_id,
                ).exists()
            )
            possible_automatic_target = (
                source_product.related_product_mode == Product.RELATED_PRODUCT_MODE_AUTOMATIC
                and product_id in requested_products
                and is_possible_automatic_related_product(
                    source_product, requested_products[product_id]
                )
            )
            if was_manual_target or possible_automatic_target:
                unavailable.append(
                    {"product": product_id, "message": "This related product is no longer available."}
                )
                continue
            raise CartAddError(
                "One or more selected products are not valid related products.",
                code="RELATED_PRODUCT_NOT_ALLOWED",
            )
        selections_to_add.append((selection, product_id))

    added = []
    for selection, product_id in selections_to_add:
        product = allowed_products[product_id]
        variant_id = selection.get("variant")
        variant_unit_id = selection.get("variant_size")

        # A default is safe only when this product has exactly one simple,
        # purchasable variant. Multiple colors or units must be chosen by the
        # customer; the old cart defaulting behavior is never used here.
        variants = list(product.variants.all())
        if not variant_id:
            if len(variants) == 1 and variants[0].price_type == "single":
                variant_id = variants[0].id
            else:
                raise CartAddError(
                    "Select a variant option before adding this related product.",
                    code="RELATED_VARIANT_REQUIRED",
                )

        try:
            quantity = _cart_quantity(selection.get("quantity", 1))
            variant, variant_unit, _ = _resolve_cart_variant(
                variant_id,
                variant_unit_id,
                quantity,
                require_variant_unit=True,
            )
            if variant.product_id != product_id:
                raise CartAddError("The selected variant does not belong to this related product.")
            if not variant.product.is_active:
                raise CartAddError("This related product is no longer available.")
            _add_cart_line(
                user,
                variant.id,
                variant_unit.id if variant_unit else None,
                quantity,
                require_variant_unit=True,
            )
            added.append(product_id)
        except CartAddError as error:
            # A legitimate recommendation can go out of stock between the
            # prompt and confirmation. It is skipped without preventing the
            # already-valid main product from proceeding.
            if error.code == "RELATED_VARIANT_REQUIRED" or "does not belong" in error.message:
                raise
            unavailable.append({"product": product_id, "message": error.message})

    return added, unavailable


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def add_to_cart(request):
    """Existing Cart API, extended with an optional related-product step.

    First call it with the main ``variant`` as before. The response includes
    up to four chooser cards. Confirm selected cards with ``source_product``
    and ``related_products`` (or supply ``related_products`` in the initial
    call when the client already has the choices). No client price is read.
    """
    selections = _related_selection_items(request.data.get("related_products"))
    main_variant_id = request.data.get("variant")
    source_product_id = request.data.get("source_product", request.data.get("source_product_id"))
    combo_offer_id = request.data.get("combo_offer_id")
    combo_added = False
    combo_offer_title = None
    combo_partner_product_id = None
    main_added = False

    try:
        if combo_offer_id and not main_variant_id:
            raise CartAddError("Select the main product option before adding this combo.")

        if main_variant_id:
            main_quantity = _cart_quantity(request.data.get("quantity", 1))
            main_variant, _, _ = _resolve_cart_variant(
                main_variant_id,
                request.data.get("variant_size"),
                main_quantity,
            )
            source_product = main_variant.product
            combo_partners = []
            if combo_offer_id:
                today = timezone.now().date()
                try:
                    combo_offer = (
                        Offer.objects.filter(
                            pk=int(combo_offer_id),
                            offer_type=Offer.COMBO,
                            products__pk=source_product.pk,
                            is_active=True,
                            start_date__lte=today,
                            end_date__gte=today,
                        )
                        .prefetch_related("products")
                        .first()
                    )
                except (TypeError, ValueError):
                    combo_offer = None
                if not combo_offer:
                    raise CartAddError("This combo offer is no longer available.")

                combo_products = list(combo_offer.products.all())
                combo_partners = [product for product in combo_products if product.pk != source_product.pk]
                if (
                    len(combo_products) < 2
                    or not source_product.is_active
                    or any(not product.is_active for product in combo_partners)
                ):
                    raise CartAddError("This combo offer is no longer available.")

                combo_items = request.data.get("combo_items")
                if combo_items is None and len(combo_partners) == 1:
                    combo_items = [{
                        "variant": request.data.get("combo_variant"),
                        "variant_size": request.data.get("combo_variant_size"),
                    }]
                if not isinstance(combo_items, list) or len(combo_items) != len(combo_partners):
                    raise CartAddError("Choose one option for every product in this combo.")
                selected_partners = []
                for selection in combo_items:
                    if not isinstance(selection, dict):
                        raise CartAddError("Invalid combo product selection.")
                    partner_variant, partner_unit, _ = _resolve_cart_variant(
                        selection.get("variant"), selection.get("variant_size"), main_quantity,
                        require_variant_unit=True,
                    )
                    selected_partners.append((partner_variant, partner_unit))
                if {variant.product_id for variant, _ in selected_partners} != {product.pk for product in combo_partners}:
                    raise CartAddError("Choose one option for each different combo product.")

            _add_cart_line(
                request.user,
                main_variant_id,
                request.data.get("variant_size"),
                main_quantity,
            )
            main_added = True
            if combo_partners:
                for partner_variant, partner_unit in selected_partners:
                    _add_cart_line(
                        request.user, partner_variant.id,
                        partner_unit.id if partner_unit else None,
                        main_quantity, require_variant_unit=True,
                    )
                combo_added = True
                combo_offer_title = combo_offer.title
                combo_partner_product_id = combo_partners[0].pk
        else:
            if not source_product_id:
                raise CartAddError("Variant is required")
            try:
                source_product = Product.objects.get(id=int(source_product_id))
            except (TypeError, ValueError, Product.DoesNotExist):
                raise CartAddError("Source product not found", status.HTTP_404_NOT_FOUND)
            if not selections:
                raise CartAddError("Variant is required")
            if not Cart.objects.filter(
                user=request.user, variant__product_id=source_product.id
            ).exists():
                raise CartAddError("Add the main product to the cart before selecting related products.")

        added_related, unavailable_related = _add_selected_related_products(
            request.user,
            source_product,
            selections,
        ) if selections else ([], [])
    except CartAddError as error:
        if combo_offer_id:
            transaction.set_rollback(True)
        payload = {"message": error.message}
        if error.code:
            payload["error_code"] = error.code
        return Response(payload, status=error.status_code)

    from .related_products import get_related_products

    response = {
        "message": "Combo offer added to cart successfully" if combo_added else "Product added to cart successfully" if main_added else "Selected related products added to cart successfully",
        "related_products_added": added_related,
        "related_products": (
            RelatedProductSerializer(get_related_products(source_product), many=True, context={"request": request}).data
            if main_added and not selections
            else []
        ),
    }
    if combo_added:
        response["combo_offer"] = {
            "title": combo_offer_title,
            "product": combo_partner_product_id,
            "products": [product.pk for product in combo_partners],
        }
    if unavailable_related:
        response["message"] = "Some selected related products are no longer available."
        response["unavailable_related_products"] = unavailable_related
    return Response(response, status=status.HTTP_200_OK)
    
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_cart(request):
    cart = (
        Cart.objects
        .filter(user=request.user)
        .select_related(
            "variant",
            "variant__product",
            "variant__product__offer",
            "variant__color",
            "variant_unit",
            "variant_unit__unit",
        )
        .prefetch_related(
            "variant__images"
        )
    )

    cart_items = list(cart)
    current_promotions = {
        item.id: _refresh_cart_promotion(item)
        for item in cart_items
        if item.coupon_id or item.welcome_bonus_assignment_id
    }

    serializer = CartSerializer(cart_items, many=True)
    unit_prices = {}
    total_items = 0

    for item in cart_items:

        price = (item.variant.price or 0) if item.variant.price_type == "single" else ((item.variant_unit.price or 0) if item.variant_unit else 0)
        discounted_price = calculate_offer_price(
            price,
            get_offer_for_product(item.variant.product, item.variant)
        )
        source, promotion = current_promotions.get(item.id, (None, None))
        if promotion:
            discounted_price = _apply_cart_promotion_price(
                discounted_price,
                source,
                promotion,
            )

        unit_prices[item.pk] = discounted_price

        total_items += item.quantity

    combo_pricing = apply_combo_offers(cart_items, unit_prices)
    serialized_items = [dict(row) for row in serializer.data]
    for item, row in zip(cart_items, serialized_items):
        item_pricing = combo_pricing["items"][item.pk]
        original_price = Decimal(str(row.get("original_price") or 0))
        row.update({
            "discounted_price": item_pricing["discounted_price"],
            "discount_amount": max(
                original_price - item_pricing["discounted_price"],
                Decimal("0.00"),
            ).quantize(Decimal("0.01")),
            "total_price": item_pricing["total_price"],
            "combo_discount": item_pricing["combo_discount"],
            "combo_offer_titles": item_pricing["combo_offer_titles"],
            "combo_offer_details": item_pricing["combo_offer_details"],
            "has_offer": bool(row.get("has_offer") or item_pricing["combo_discount"]),
        })

    minimum_spend_offers = get_minimum_spend_offer_summaries(combo_pricing["subtotal"])
    minimum_spend_offer = get_minimum_spend_offer_summary(combo_pricing["subtotal"], minimum_spend_offers)
    minimum_spend_discount = sum(
        (offer["discount_amount"] for offer in minimum_spend_offers), Decimal("0.00")
    )
    totals = calculate_order_total(
        combo_pricing["subtotal"] - minimum_spend_discount,
        calculate_cart_shipping(cart_items),
    )

    return Response(
        {
            "items": serialized_items,
            "subtotal": combo_pricing["subtotal"],
            "shipping": totals["shipping"],
            "total": totals["total"],
            "total_items": total_items,
            "combo_discount": combo_pricing["combo_discount"],
            "combo_offers_applied": combo_pricing["offers"],
            "minimum_spend_discount": minimum_spend_discount,
            "minimum_spend_offer": minimum_spend_offer,
            "minimum_spend_offers": minimum_spend_offers,
        },
        status=status.HTTP_200_OK
    )
@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def update_combo_cart_quantity(request):
    """Change both SKU quantities in one transaction for a matched combo."""
    try:
        line_ids = request.data.get("line_ids")
        if not isinstance(line_ids, list) or len(line_ids) < 2:
            raise ValueError
        line_ids = [int(value) for value in line_ids]
        offer_id = int(request.data.get("offer_id"))
        delta = int(request.data.get("delta"))
        if len(set(line_ids)) != len(line_ids) or delta == 0:
            raise ValueError
    except (TypeError, ValueError):
        return Response({"message": "Invalid combo quantity request"}, status=status.HTTP_400_BAD_REQUEST)

    lines = list(
        Cart.objects.select_for_update()
        .select_related("variant", "variant_unit")
        .filter(user=request.user, pk__in=line_ids)
        .order_by("pk")
    )
    if len(lines) != len(line_ids):
        return Response({"message": "Combo cart items not found"}, status=status.HTTP_404_NOT_FOUND)

    today = timezone.now().date()
    offer = Offer.objects.filter(
        pk=offer_id,
        offer_type=Offer.COMBO,
        is_active=True,
        start_date__lte=today,
        end_date__gte=today,
    ).first()
    if not offer or set(offer.products.values_list("pk", flat=True)) != {line.variant.product_id for line in lines} or len(lines) != len({line.variant.product_id for line in lines}):
        return Response({"message": "This combo offer is no longer available"}, status=status.HTTP_400_BAD_REQUEST)

    for line in lines:
        next_quantity = line.quantity + delta
        stock = line.variant_unit.stock if line.variant.price_type == "multiple" and line.variant_unit else line.variant.stock
        if next_quantity < 0:
            return Response({"message": "Combo quantity cannot be negative"}, status=status.HTTP_400_BAD_REQUEST)
        if next_quantity > stock:
            return Response({"message": f"Only {stock} items available for {line.variant.product.name}"}, status=status.HTTP_400_BAD_REQUEST)

    for line in lines:
        line.quantity += delta
        if line.quantity == 0:
            line.delete()
        else:
            line.save(update_fields=("quantity",))
    return Response({"message": "Combo quantity updated successfully"})


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_cart_quantity(request, id):
    cart, error = _owned_object_or_error(Cart, id, request.user, label="Cart item")
    if error:
        return error
    cart = Cart.objects.select_related("variant_unit", "variant__product__offer").get(pk=cart.pk)

    try:

        quantity = int(
            request.data.get(
                "quantity"
            )
        )

    except (TypeError, ValueError):

        return Response(
            {
                "message":
                "Invalid quantity"
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    if quantity < 1:

        return Response(
            {
                "message":
                "Quantity must be greater than 0"
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    available_stock = cart.variant_unit.stock if cart.variant.price_type == "multiple" and cart.variant_unit else cart.variant.stock

    if quantity > available_stock:

        return Response(
            {
                "message":
                f"Only {available_stock} items available in stock"
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    cart.quantity = quantity

    cart.save()

    cart_items = list(
        Cart.objects
        .filter(user=request.user)
        .select_related(
            "variant__product__offer",
            "variant_unit"
        )
    )
    unit_prices = {}
    total_items = 0
    for item in cart_items:
        item_source, item_promotion = _refresh_cart_promotion(item)
        item_price = (
            item.variant.price
            if item.variant.price_type == "single"
            else (item.variant_unit.price if item.variant_unit else 0)
        )
        item_discounted_price = calculate_offer_price(
            item_price or 0,
            get_offer_for_product(item.variant.product, item.variant),
        )
        if item_promotion:
            item_discounted_price = _apply_cart_promotion_price(
                item_discounted_price,
                item_source,
                item_promotion,
            )
        unit_prices[item.pk] = item_discounted_price
        total_items += item.quantity

    combo_pricing = apply_combo_offers(cart_items, unit_prices)
    line_total = combo_pricing["items"].get(cart.pk, {}).get(
        "total_price",
        Decimal("0.00"),
    )
    minimum_spend_offers = get_minimum_spend_offer_summaries(combo_pricing["subtotal"])
    minimum_spend_offer = get_minimum_spend_offer_summary(combo_pricing["subtotal"], minimum_spend_offers)
    minimum_spend_discount = sum(
        (offer["discount_amount"] for offer in minimum_spend_offers), Decimal("0.00")
    )
    totals = calculate_order_total(
        combo_pricing["subtotal"] - minimum_spend_discount,
        calculate_cart_shipping(cart_items),
    )

    return Response(
        {
            "message":
            "Quantity updated successfully",

            "quantity":
            cart.quantity,

            "item_total":
            line_total,

            "subtotal":
            combo_pricing["subtotal"],

            "shipping":
            totals["shipping"],

            "coupon_status": getattr(cart, "coupon_status", None),

            "combo_discount": combo_pricing["combo_discount"],

            "combo_offers_applied": combo_pricing["offers"],

            "minimum_spend_discount": minimum_spend_discount,

            "minimum_spend_offer": minimum_spend_offer,
            "minimum_spend_offers": minimum_spend_offers,

            "total":
            totals["total"],

            "total_items":
            total_items
        },
        status=status.HTTP_200_OK
    )

from django.db import transaction
from .order_notifications import send_order_notifications

@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def place_order(request):

    payment_method = str(request.data.get("payment_method") or "").strip().upper()
    allowed_payment_methods = {"WHATSAPP"} if settings.WHATSAPP_ONLY_CHECKOUT else {"COD", "WHATSAPP"}
    if payment_method not in allowed_payment_methods:
        return Response(
            {"message": "WhatsApp is currently the only available checkout method."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    address_id = request.data.get(
        "address"
    )

    try:

        address = Address.objects.get(
            id=address_id,
            user=request.user
        )

    except Address.DoesNotExist:

        return Response(
            {
                "message":
                "Address not found"
            },
            status=status.HTTP_404_NOT_FOUND
        )

    cart_items = list(
        Cart.objects
        .select_for_update()
        .select_related(
            "variant__product__offer",
            "variant__color",
            "variant_unit__unit"
        )
        .filter(
            user=request.user
        )
        .order_by("id")
    )

    if not cart_items:

        return Response(
            {
                "message":
                "Cart is empty"
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    original_subtotal = Decimal("0.00")
    base_unit_prices = {}
    original_unit_prices = {}
    promotions_by_item = {}

    # A claimed code can be attached to more than one eligible category line,
    # but it can only be redeemed by one successful order. Lock it before any
    # pricing is calculated so concurrent checkouts cannot consume it twice.
    assignment_ids = {
        item.welcome_bonus_assignment_id
        for item in cart_items
        if item.welcome_bonus_assignment_id
    }
    locked_assignments = {
        assignment.id: assignment
        for assignment in WelcomeBonusAssignment.objects.select_for_update()
        .select_related("welcome_bonus", "user")
        .prefetch_related("welcome_bonus__products")
        .filter(id__in=assignment_ids)
    }
    for item in cart_items:
        if item.welcome_bonus_assignment_id:
            item.welcome_bonus_assignment = locked_assignments.get(
                item.welcome_bonus_assignment_id
            )

    welcome_bonus_amounts = {}

    for item in cart_items:

        # Lock the exact inventory row before checking and reserving stock.
        # This prevents concurrent orders from overselling the same SKU.
        if item.variant.price_type == "multiple" and item.variant_unit_id:
            item.variant_unit = ProductVariantUnit.objects.select_for_update().get(
                pk=item.variant_unit_id
            )
        else:
            item.variant = ProductVariant.objects.select_for_update().get(
                pk=item.variant_id
            )

        available_stock = item.variant_unit.stock if item.variant.price_type == "multiple" and item.variant_unit else item.variant.stock

        if item.quantity > available_stock:

            return Response(
                {
                    "message":
                    f"Only {available_stock} items available for {item.variant.product.name}"
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        original_price = (item.variant.price or 0) if item.variant.price_type == "single" else ((item.variant_unit.price or 0) if item.variant_unit else 0)

        discounted_price = calculate_offer_price(
            original_price,
            get_offer_for_product(item.variant.product, item.variant)
        )
        promotion_source, current_promotion = _refresh_cart_promotion(item)
        if current_promotion:
            before_promotion = discounted_price
            discounted_price = _apply_cart_promotion_price(
                discounted_price,
                promotion_source,
                current_promotion,
            )
            if promotion_source == "WELCOME_BONUS":
                welcome_bonus_amounts[current_promotion.id] = (
                    welcome_bonus_amounts.get(current_promotion.id, Decimal("0.00"))
                    + (before_promotion - discounted_price) * item.quantity
                )
        base_unit_prices[item.pk] = discounted_price
        original_unit_prices[item.pk] = Decimal(str(original_price or 0)).quantize(Decimal("0.01"))
        promotions_by_item[item.pk] = (promotion_source, current_promotion)
        original_subtotal += original_unit_prices[item.pk] * item.quantity

    combo_pricing = apply_combo_offers(cart_items, base_unit_prices)
    pre_threshold_subtotal = combo_pricing["subtotal"]
    minimum_spend_offers = get_minimum_spend_offer_summaries(pre_threshold_subtotal)
    minimum_spend_offer = get_minimum_spend_offer_summary(pre_threshold_subtotal, minimum_spend_offers)
    minimum_spend_discount = sum(
        (offer["discount_amount"] for offer in minimum_spend_offers), Decimal("0.00")
    )
    discounted_subtotal = pre_threshold_subtotal - minimum_spend_discount
    discount_total = max(
        original_subtotal - pre_threshold_subtotal,
        Decimal("0.00"),
    ).quantize(Decimal("0.01")) + minimum_spend_discount

    totals = calculate_order_total(
        discounted_subtotal,
        calculate_cart_shipping(cart_items),
    )

    order = Order.objects.create(

        user=request.user,

        address=address,

        subtotal=original_subtotal,

        discount_amount=discount_total,

        shipping_charge=totals["shipping"],

        total_amount=totals["total"],

        payment_status="Pending",

        payment_method=payment_method,

        status="Pending"
    )
    
    for item in cart_items:
        original_price = original_unit_prices[item.pk]
        line_pricing = combo_pricing["items"][item.pk]
        discounted_price = line_pricing["discounted_price"]
        promotion_source, current_promotion = promotions_by_item[item.pk]

        if promotion_source == "COUPON" and current_promotion:
            CouponUsage.objects.get_or_create(
                coupon=current_promotion,
                user=request.user,
                product=item.variant.product
            )
            SavedCoupon.objects.filter(user=request.user, coupon=current_promotion, product=item.variant.product).delete()

        discount_amount = max(
            original_price - discounted_price,
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))

        OrderItem.objects.create(

            order=order,

            product=item.variant.product,

            color=item.variant.color,

            unit=item.variant_unit.unit if item.variant_unit else None,

            quantity=item.quantity,

            original_price=original_price,

            discount_amount=discount_amount,

            price=discounted_price,

            total_price=line_pricing["total_price"],
            variant_unit=item.variant_unit

        )

        if item.variant.price_type == "multiple" and item.variant_unit:
            item.variant_unit.stock -= item.quantity
            item.variant_unit.save()
        else:
            item.variant.stock -= item.quantity
            item.variant.save()

    for assignment_id, applied_amount in welcome_bonus_amounts.items():
        assignment = locked_assignments.get(assignment_id)
        if assignment:
            redeem_welcome_bonus_assignment(assignment, order, applied_amount)

    Cart.objects.filter(pk__in=[item.pk for item in cart_items]).delete()

    transaction.on_commit(
        lambda order_id=order.id: send_order_notifications(order_id)
    )

    return Response(

        {

            "message":
            "Order placed successfully",

            "order_id":
            order.id,

            "subtotal":
            order.subtotal,

            "discount":
            order.discount_amount,

            "shipping":
            order.shipping_charge,

            "grand_total":
            order.total_amount,

            "minimum_spend_discount":
            minimum_spend_discount,

            "minimum_spend_offer":
            minimum_spend_offer,

            "minimum_spend_offers":
            minimum_spend_offers,

            "payment_status":
            order.payment_status,

            "payment_method":
            order.payment_method,

            "status":
            order.status

        },

        status=status.HTTP_201_CREATED

    )
@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def remove_cart_item(
    request,
    id
):

    cart, error = _owned_object_or_error(Cart, id, request.user, label="Cart item")
    if error:
        return error

    cart.delete()

    return Response(

        {
            "message":
            "Item removed"
        }

    )
    
 


    
from django.utils import timezone

@api_view(["GET"])
def get_offers(request):

    today = timezone.now().date()

    offers = Offer.objects.filter(

        offer_type=Offer.STANDARD,

        is_active=True,

        start_date__lte=today,

        end_date__gte=today

    )

    serializer = OfferSerializer(
        offers,
        many=True
    )

    return Response(
        serializer.data
    )


@api_view(["GET"])
def get_minimum_spend_offers(request):
    today = timezone.now().date()
    offers = Offer.objects.filter(
        offer_type=Offer.MINIMUM_SPEND,
        is_active=True,
        start_date__lte=today,
        end_date__gte=today,
    ).order_by("minimum_spend", "-created_at", "-pk")
    return Response(OfferSerializer(offers, many=True).data)


@api_view(["GET"])
def combo_offers(request):
    """Return currently active bundles with at least two sellable products."""
    today = timezone.now().date()
    offers = Offer.objects.filter(
        offer_type=Offer.COMBO,
        is_active=True,
        start_date__lte=today,
        end_date__gte=today,
    ).prefetch_related(
        Prefetch(
            "products",
            queryset=Product.objects
            .prefetch_related(
                "variants__images",
                "variants__sizes__unit",
                "variants__sizes__unit_type",
            )
            .order_by("id"),
        )
    ).order_by("-created_at", "-pk")

    result = []
    for offer in offers:
        products = list(offer.products.all())
        if len(products) < 2 or any(not product.is_active for product in products):
            continue
        product_cards = []
        for product in products:
            images = [
                image
                for variant in product.variants.all()
                for image in variant.images.all()
            ]
            image = next((item for item in images if item.is_primary), None)
            image = image or (images[0] if images else None)
            image_url = image.image.url if image else None
            if image_url:
                image_url = request.build_absolute_uri(image_url)
            variant_cards = []
            for variant in product.variants.all().order_by("id"):
                standard_offer = get_offer_for_product(product, variant)
                variant_images = []
                for variant_image in variant.images.all():
                    variant_image_url = request.build_absolute_uri(variant_image.image.url)
                    variant_images.append({
                        "image": variant_image_url,
                        "is_primary": variant_image.is_primary,
                    })
                sizes = [
                    {
                        "id": size.pk,
                        "price": size.price,
                        "discounted_price": calculate_offer_price(size.price or 0, standard_offer),
                        "stock": size.stock,
                        "unit": {
                            "name": size.unit.name if size.unit_id else None,
                            "unit_type": {
                                "name": size.unit_type.name if size.unit_type_id else None,
                            },
                        },
                    }
                    for size in variant.sizes.all().order_by("id")
                ]
                variant_cards.append({
                    "id": variant.pk,
                    "price_type": variant.price_type,
                    "price": variant.price,
                    "discounted_price": calculate_offer_price(variant.price or 0, standard_offer) if variant.price_type == "single" else None,
                    "stock": variant.stock,
                    "color": {"id": variant.color_id, "name": variant.color.name} if variant.color_id else None,
                    "images": variant_images,
                    "sizes": sizes,
                })
            product_cards.append({
                "id": product.pk,
                "name": product.name,
                "image": image_url,
                "variants": variant_cards,
            })
        offer_data = OfferSerializer(offer, context={"request": request}).data
        result.append({**offer_data, "combo_products": product_cards})
    return Response(result)
    
@api_view(["GET"])
def offer_products(request):

    today = timezone.now().date()

    active_offers = Offer.objects.filter(

        offer_type=Offer.STANDARD,

        is_active=True,

        start_date__lte=today,

        end_date__gte=today

    ).order_by("-created_at", "-pk")

    offer = active_offers.first()

    if not offer:

        return Response([])

    all_variant_offers = active_offers.filter(variants__isnull=True).distinct()
    products = Product.objects.filter(
        Q(offers__in=active_offers)
        | Q(variants__offers__in=active_offers)
        | Q(offer__in=active_offers)
        | Q(category__target_offers__in=active_offers)
        | Q(subcategory__target_offers__in=active_offers)
    ).select_related(
        "category",
        "subcategory",
        "brand",
    ).prefetch_related(
        Prefetch(
            "variants",
            queryset=(
                ProductVariant.objects
                .select_related("color")
                .prefetch_related("images", "sizes__unit_type", "sizes__unit")
                .filter(
                    Q(product__offers__in=all_variant_offers)
                    | Q(offers__in=active_offers)
                    | Q(product__offer__in=active_offers)
                    | Q(product__category__target_offers__in=all_variant_offers)
                    | Q(product__subcategory__target_offers__in=all_variant_offers)
                )
                .distinct()
            ),
        ),
    ).distinct().order_by("pk")

    serializer = ProductSerializer(
        products,
        many=True
    )

    return Response({

        "offer": {

            "title":
            offer.title,

            "description":
            offer.description,

            "image":
            offer.image.url
            if offer.image
            else None,

            "discount_type": offer.discount_type,
            "discount_percentage": offer.discount_percentage,
            "fixed_amount": offer.fixed_amount,
            "discount": (
                offer.fixed_amount
                if offer.discount_type == Offer.DISCOUNT_FIXED
                else offer.discount_percentage
            )

        },

        "products":
        serializer.data

    })

@api_view(["GET"])
def offer_status(request):

    today = timezone.now().date()

    has_offer = Offer.objects.filter(

        offer_type=Offer.STANDARD,

        is_active=True,

        start_date__lte=today,

        end_date__gte=today

    ).exists()

    return Response({

        "has_offer": has_offer

    })

@api_view(["GET"])
@throttle_classes([SearchRateThrottle])
def search_products(request):

        search = request.GET.get(
            "search",
            ""
        ).strip()

        category = request.GET.get(
            "category"
        )

        subcategory = request.GET.get(
            "subcategory"
        )

        offer = request.GET.get(
            "offer"
        )

        new_arrival = request.GET.get(
            "new_arrival"
        )

        sort = request.GET.get(
            "sort"
        )

        if len(search) > 100:
            return Response({"error": "Search is too long"}, status=400)
        if sort not in (None, "", "price_low", "price_high", "new"):
            return Response({"error": "Invalid sort value"}, status=400)
        try:
            category = int(category) if category else None
            subcategory = int(subcategory) if subcategory else None
            if category is not None and category < 1 or subcategory is not None and subcategory < 1:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"error": "Invalid category or subcategory"}, status=400)

        products = Product.objects.filter(
            is_active=True
        )

        if search:

            products = products.filter(

                Q(
                    name__icontains=search
                )

                |

                Q(
                    description__icontains=search
                )

                |

                Q(
                    category__name__icontains=search
                )

                |

                Q(
                    subcategory__name__icontains=search
                )

            )

        if category:

            products = products.filter(
                category_id=category
            )

        if subcategory:

            products = products.filter(
                subcategory_id=subcategory
            )

        if offer == "true":

            products = products.filter(
                offer__isnull=False
            )

        if new_arrival == "true":

            latest_ids = Product.objects.filter(
                is_active=True
            ).order_by(
                "-created_at"
            ).values_list(
                "id",
                flat=True
            )[:8]

            products = products.filter(
                id__in=latest_ids
            )

        products = _order_public_products(products, sort).distinct()
        return _paginate_public_products(request, products)
    
from decimal import Decimal

from django.db import transaction

# @api_view(["POST"])
# @permission_classes([IsAuthenticated])
# @transaction.atomic
# def place_order(request):

#     address_id = request.data.get(
#         "address"
#     )

#     try:

#         address = Address.objects.get(
#             id=address_id,
#             user=request.user
#         )

#     except Address.DoesNotExist:

#         return Response(
#             {
#                 "message": "Address not found"
#             },
#             status=status.HTTP_404_NOT_FOUND
#         )

#     cart_items = Cart.objects.select_related(
#         "variant__product__offer",
#         "variant__color",
#         "variant_unit__unit",
#     ).filter(
#         user=request.user
#     )

#     if not cart_items.exists():

#         return Response(
#             {
#                 "message": "Cart is empty"
#             },
#             status=status.HTTP_400_BAD_REQUEST
#         )

#     subtotal = Decimal("0.00")

#     for item in cart_items:

#         if item.quantity > item.variant_unit.stock:

#             return Response(
#                 {
#                     "message": (
#                         f"Only "
#                         f"{item.variant_unit.stock} "
#                         f"items available for "
#                         f"{item.variant.product.name}"
#                     )
#                 },
#                 status=status.HTTP_400_BAD_REQUEST
#             )

#         discounted_price = calculate_offer_price(
#             item.variant_unit.price,
#             item.variant.product.offer
#         )

#         subtotal += (
#             discounted_price *
#             item.quantity
#         )

#     totals = calculate_order_total(
#         subtotal
#     )

#     order = Order.objects.create(

#         user=request.user,

#         address=address,

#         subtotal=totals["subtotal"],

#         discount_amount=totals["discount"],

#         shipping_charge=totals["shipping"],

#         total_amount=totals["total"],

#         payment_status="Pending",

#         status="Pending"

#     )

#     for item in cart_items:

#         prices = get_product_prices(

#             item.variant_unit.price,

#             item.variant.product.offer,

#             item.quantity

#         )

#         OrderItem.objects.create(

#             order=order,

#             product=item.variant.product,

#             color=item.variant.color,

#             unit=item.variant_unit.unit,

#             variant_unit=item.variant_unit,

#             quantity=item.quantity,

#             original_price=prices["original_price"],

#             discount_amount=prices["discount_amount"],

#             price=prices["discounted_price"],

#             total_price=prices["item_total"]

#         )

#         item.variant_unit.stock -= item.quantity

#         item.variant_unit.save()

#     cart_items.delete()

#     return Response(

#         {

#             "message": "Order placed successfully",

#             "order_id": order.id,

#             "subtotal": order.subtotal,

#             "discount": order.discount_amount,

#             "shipping": order.shipping_charge,

#             "total_amount": order.total_amount

#         },

#         status=status.HTTP_201_CREATED

#     )
    
    
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_orders(request):

    orders = Order.objects.filter(
        user=request.user
    ).order_by(
        "-created_at"
    )

    serializer = MyOrderSerializer(
        orders,
        many=True
    )

    return Response(
        serializer.data
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_order_invoice(request, id):
    order, error = _owned_object_or_error(Order, id, request.user, label="Order")
    if error:
        return error
    if order.payment_status != "Paid":
        return Response(
            {"message": "The invoice is available after payment is completed."},
            status=status.HTTP_409_CONFLICT,
        )

    order = (
        Order.objects.select_related("user", "address")
        .prefetch_related(
            "items__product__variants",
            "items__product",
            "items__color",
            "items__unit__unit_type",
            "items__variant_unit__unit",
            "items__variant_unit__unit_type",
            "items__variant_unit__variant",
        )
        .get(pk=order.pk)
    )
    response = HttpResponse(render_tax_invoice(order), content_type="application/pdf")
    response["Content-Disposition"] = (
        f'attachment; filename="{_invoice_filename(order)}"'
    )
    return response


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def cancel_order(request, id):
    order, error = _owned_object_or_error(Order, id, request.user, label="Order")
    if error:
        return error

    order = Order.objects.select_for_update().get(pk=order.pk, user_id=request.user.pk)

    if order.status not in [
        "Pending",
        "Processing"
    ]:

        return Response(
            {
                "message": "This order cannot be cancelled."
            },
            status=400
        )

    if order.payment_status == "Paid":

        return Response(
            {
                "message": "Paid orders cannot be cancelled."
            },
            status=400
        )

    items = list(
        OrderItem.objects.select_for_update()
        .select_related("product")
        .filter(order_id=order.pk)
        .order_by("id")
    )
    try:
        restock_unreturned_order_items(items)
    except StockIdentityError as stock_error:
        raise DRFValidationError({"stock": str(stock_error)}) from stock_error

    order.status = "Cancelled"
    order.cancelled_at = timezone.now()
    order.cancelled_by = request.user
    order.save(update_fields=("status", "cancelled_at", "cancelled_by", "updated_at"))

    return Response(
        {
            "message": "Order cancelled successfully."
        }
    )
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def order_details(request, id):
    order, error = _owned_object_or_error(Order, id, request.user, label="Order")
    if error:
        return error

    serializer = OrderSerializer(
        order
    )

    return Response(
        serializer.data
    )
    
from django.db.models import Q, Sum

@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def admin_dashboard_cards(request):

    total_revenue = (
        Order.objects.filter(
            payment_status="Paid"
        ).exclude(
            status="Cancelled"
        ).aggregate(
            total=Sum("total_amount")
        )["total"] or 0
    )

    data = {

        "total_orders": Order.objects.count(),

        "revenue": total_revenue,

        "pending_orders": Order.objects.filter(
            status="Pending"
        ).count(),

        "processing_orders": Order.objects.filter(
            status="Processing"
        ).count(),

        "shipped_orders": Order.objects.filter(
            status="Shipped"
        ).count(),

        "delivered_orders": Order.objects.filter(
            status="Delivered"
        ).count(),

        "cancelled_orders": Order.objects.filter(
            status="Cancelled"
        ).count(),
        "total_revenue": total_revenue,
        "total_customers": User.objects.filter(is_active=True).count(),
        "total_products": Product.objects.count(),
        "active_coupons": Coupon.objects.filter(is_active=True).count(),

    }

    return Response(data)



@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def admin_orders(request):

    if not request.user.is_staff:

        return Response(
            {
                "error": "Unauthorized"
            },
            status=403
        )

    orders = Order.objects.select_related(
        "user"
    )

    search = request.GET.get(
        "search",
        ""
    ).strip()

    status_filter = request.GET.get(
        "status"
    )

    sort = request.GET.get(
        "sort"
    )

    if search:

        if search.upper().startswith("ORD-"):

            order_id = search[4:].lstrip("0")

            if order_id == "":

                order_id = "0"

            if order_id.isdigit():

                orders = orders.filter(
                    id=int(order_id)
                )

            else:

                orders = orders.none()

        elif search.isdigit():

            orders = orders.filter(
                id=int(search)
            )

        else:

            orders = orders.filter(

                Q(
                    user__first_name__icontains=search
                )

                |

                Q(
                    user__email__icontains=search
                )

            )

    if status_filter:

        orders = orders.filter(
            status=status_filter
        )

    if sort == "newest":

        orders = orders.order_by(
            "-created_at"
        )

    elif sort == "oldest":

        orders = orders.order_by(
            "created_at"
        )

    elif sort == "high_amount":

        orders = orders.order_by(
            "-total_amount"
        )

    elif sort == "low_amount":

        orders = orders.order_by(
            "total_amount"
        )

    else:

        orders = orders.order_by(
            "-created_at"
        )

    serializer = AdminOrderSerializer(
        orders,
        many=True
    )

    return Response(
        serializer.data
    )
    
@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def legacy_admin_order_details(request, id):

    if not request.user.is_staff:

        return Response(
            {
                "error": "Unauthorized"
            },
            status=403
        )

    try:

        order = Order.objects.select_related(
            "user",
            "address"
        ).prefetch_related(
            "items"
        ).get(
            id=id
        )

    except Order.DoesNotExist:

        return Response(
            {
                "error": "Order Not Found"
            },
            status=404
        )

    serializer = OrderSerializer(
        order
    )

    return Response(
        serializer.data
    )


@api_view(["PUT"])
@permission_classes([IsSuperAdmin])
def update_order_status(request, id):

    if not request.user.is_staff:

        return Response(
            {
                "error": "Unauthorized"
            },
            status=403
        )

    status_value = request.data.get(
        "status"
    )

    allowed_status = [

        choice[0]

        for choice in Order.STATUS_CHOICES

    ]

    if status_value not in allowed_status:

        return Response(
            {
                "error": "Invalid Status"
            },
            status=400
        )

    try:
        order = _set_admin_order_status(request, id, status_value)
    except Order.DoesNotExist:
        return Response({"error": "Order Not Found"}, status=404)

    return Response(
        {
            "message": "Order Status Updated Successfully",
            "status": order.status
        }
    )


@transaction.atomic
def _set_admin_order_status(request, order_id, status_value):
    if status_value in {"Partially Returned", "Returned"}:
        raise DRFValidationError({"status": "Use the order editor to record returned items and quantities."})

    order = Order.objects.select_for_update().get(pk=order_id)
    if order.status == "Cancelled" and status_value != "Cancelled":
        raise DRFValidationError({"status": "A cancelled order cannot be reopened because its stock has already been restored."})

    audit_lines = []
    cancelling = status_value == "Cancelled" and order.status != "Cancelled"
    if cancelling:
        items = list(
            OrderItem.objects.select_for_update()
            .select_related("product")
            .filter(order_id=order.pk)
            .order_by("id")
        )
        try:
            audit_lines = restock_unreturned_order_items(items)
        except StockIdentityError as stock_error:
            raise DRFValidationError({"stock": str(stock_error)}) from stock_error
        order.cancelled_at = timezone.now()
        order.cancelled_by = request.user

    order.status = status_value
    update_fields = ["status", "updated_at"]
    if cancelling:
        update_fields.extend(("cancelled_at", "cancelled_by"))
    order.save(update_fields=update_fields)

    if audit_lines:
        AdminAuditLog.objects.create(
            admin_user=request.user,
            action="restock",
            entity_type="order",
            entity_id=str(order.pk),
            description="Cancelled items restocked: " + "; ".join(audit_lines),
            ip_address=request.META.get("REMOTE_ADDR"),
        )
    return order

@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def low_stock_products(request):

    if not request.user.is_staff:

        return Response(
            {
                "error": "Unauthorized"
            },
            status=403
        )

    products = ProductVariantUnit.objects.select_related(
        "variant__product",
        "variant__color",
        "variant__product__category",
        "unit"
    ).filter(
        stock__lte=5
    ).order_by(
        "stock"
    )

    data = []

    for item in products:

        data.append({

            "id": item.id,

            "product_name": item.variant.product.name,

            "category": (
                item.variant.product.category.name
                if item.variant.product.category
                else None
            ),

            "color": (
                item.variant.color.name
                if item.variant.color
                else None
            ),

            "unit": (
                item.unit.name
                if item.unit
                else None
            ),

            "stock": item.stock

        })

    return Response(data)

@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def export_orders_csv(request):

    if not request.user.is_staff:

        return Response(
            {
                "error": "Unauthorized"
            },
            status=403
        )

    response = HttpResponse(
        content_type="text/csv"
    )

    response[
        "Content-Disposition"
    ] = 'attachment; filename="orders.csv"'

    writer = csv.writer(
        response
    )

    writer.writerow([

        "Order ID",

        "Customer",

        "Email",

        "Amount",

        "Payment Method",

        "Payment Status",

        "Order Status",

        "Date"

    ])

    orders = Order.objects.select_related(
        "user"
    ).order_by(
        "-created_at"
    )

    for order in orders:

        writer.writerow([

            order.id,

            order.user.first_name,

            order.user.email,

            order.total_amount,


            order.payment_status,

            order.status,

            order.created_at.strftime(
                "%d-%m-%Y %H:%M"
            )

        ])

    return response

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from .models import UserProfile
from .serializers import ProfileSerializer


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def profile(request):

    user = request.user

    profile, created = UserProfile.objects.get_or_create(user=user)

    if request.method == "GET":

        serializer = ProfileSerializer(user)

        return Response(serializer.data)

    serializer = ProfileSerializer(
        user,
        data=request.data,
        partial=True
    )

    if serializer.is_valid():

        serializer.save()

        return Response(
            {
                "message": "Profile updated successfully",
                "data": serializer.data
            }
        )

    return Response(
        serializer.errors,
        status=status.HTTP_400_BAD_REQUEST
    )


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def address_list(request):

    if request.method == "GET":

        addresses = Address.objects.filter(user=request.user).order_by("-is_default", "-id")
        serializer = AddressSerializer(addresses, many=True)
        return Response(serializer.data)

    serializer = AddressSerializer(
        data=request.data,
        context={"request": request}
    )

    if serializer.is_valid():

        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(["PUT", "DELETE"])
@permission_classes([IsAuthenticated])
def address_detail(request, pk):
    address, error = _owned_object_or_error(Address, pk, request.user, label="Address")
    if error:
        return error

    if request.method == "PUT":

        serializer = AddressSerializer(
            address,
            data=request.data,
            partial=True,
            context={"request": request}
        )

        if serializer.is_valid():

            serializer.save()
            return Response(serializer.data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    address.delete()

    return Response(
        {"message": "Address deleted successfully"},
        status=status.HTTP_200_OK
    )
    
    
    
# New catogary view  
from django.db.models import Prefetch

@api_view(["GET"])
def home_categories(request):

    categories = Category.objects.filter(
        is_active=True
    ).prefetch_related(
        Prefetch(
            "subcategories",
            queryset=SubCategory.objects.filter(is_active=True)
        )
    )

    serializer = HomeCategorySerializer(
        categories,
        many=True
    )

    return Response(serializer.data)



@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def admin_order_details(request, id):

    if not request.user.is_staff:

        return Response(
            {
                "message": "Permission Denied"
            },
            status=403
        )

    try:

        order = Order.objects.select_related(
            "user",
            "address"
        ).prefetch_related(
            "items__product",
            "items__color",
            "items__unit",
            "items__variant_unit",
        ).get(
            id=id
        )

    except Order.DoesNotExist:

        return Response(
            {
                "message": "Order not found"
            },
            status=404
        )

    serializer = OrderSerializer(order)

    return Response(serializer.data)


@api_view(["PUT"])
@permission_classes([IsSuperAdmin])
def legacy_update_order_status(request, id):

    if not request.user.is_staff:

        return Response(
            {
                "message": "Permission Denied"
            },
            status=403
        )

    status_value = request.data.get("status")

    if not status_value:

        return Response(
            {
                "message": "Status is required"
            },
            status=400
        )

    allowed_status = [

        "Pending",
        "Processing",
        "Shipped",
        "Delivered",
        "Cancelled"

    ]

    if status_value not in allowed_status:

        return Response(
            {
                "message": "Invalid Status"
            },
            status=400
        )

    try:
        order = _set_admin_order_status(request, id, status_value)
    except Order.DoesNotExist:
        return Response({"message": "Order not found"}, status=404)

    return Response(
        {
            "message": "Order status updated successfully",
            "status": order.status
        }
    )
    
from django.db.models import Count

@api_view(["GET"])
@permission_classes([IsSuperAdmin])
def wishlist_products(request):

    if not request.user.is_staff:

        return Response(
            {
                "error": "Unauthorized"
            },
            status=403
        )

    variants = ProductVariant.objects.annotate(

        wishlist_count=Count(
            "wishlist",
            distinct=True
        )

    ).filter(

        wishlist_count__gt=0

    ).select_related(

        "product",
        "product__category",
        "color"

    ).order_by(

        "-wishlist_count"

    )

    data = []

    for variant in variants:

        image = None

        product_image = variant.images.filter(
            is_primary=True
        ).first()

        if not product_image:

            product_image = variant.images.first()

        if product_image:

            image = request.build_absolute_uri(
                product_image.image.url
            )

        data.append({

            "variant_id": variant.id,

            "product_id": variant.product.id,

            "product_name": variant.product.name,

            "color": (
                variant.color.name
                if variant.color
                else None
            ),

            "image": image,

            "category": (
                variant.product.category.name
                if variant.product.category
                else None
            ),

            "wishlist_count": variant.wishlist_count

        })

    return Response(data)


@api_view(["GET"])
def get_hero_banners(request):

    banners = HeroBanner.objects.filter(
        is_active=True
    ).order_by(
        "display_order"
    )

    serializer = HeroBannerSerializer(
        banners,
        many=True
    )

    return Response(
        serializer.data
    )

@api_view(["GET"])
def get_promo_banners(request):
    banners = PromoBanner.objects.filter(is_active=True).order_by("id")
    serializer = PromoBannerSerializer(banners, many=True)
    return Response(serializer.data)

@api_view(["GET"])
def get_hero_side_banner(request):
    banners = HeroSideBanner.objects.filter(is_active=True).order_by("id")
    serializer = HeroSideBannerSerializer(banners, many=True)
    return Response(serializer.data)

from rest_framework import viewsets, filters
from rest_framework.decorators import action
from django.utils import timezone

class CouponViewSet(viewsets.ModelViewSet):
    queryset = Coupon.objects.select_related("category").prefetch_related("products").all()
    serializer_class = CouponSerializer
    # Keep the legacy route restricted to the same Super Admin boundary as
    # the dashboard management API.
    permission_classes = [IsSuperAdmin]
    filter_backends = [filters.SearchFilter]
    search_fields = ['code', 'products__name', 'category__name']


class WelcomeBonusViewSet(viewsets.ModelViewSet):
    """Separate Super Admin API for the Welcome Bonuses dashboard section."""

    serializer_class = WelcomeBonusSerializer
    permission_classes = [IsSuperAdmin]
    filter_backends = [filters.SearchFilter]
    search_fields = ("name", "products__name", "category__name", "subcategory__name")
    ordering_fields = (
        "name",
        "applicability_type",
        "discount_type",
        "start_date",
        "end_date",
        "is_active",
        "created_at",
    )

    def get_queryset(self):
        queryset = (
            WelcomeBonus.objects.select_related("category", "subcategory")
            .prefetch_related("products")
            .annotate(
                assigned_user_count=Count("assignments", distinct=True),
                claimed_user_count=Count(
                    "assignments",
                    filter=Q(
                        assignments__status__in=(
                            WelcomeBonusAssignment.STATUS_CLAIMED,
                            WelcomeBonusAssignment.STATUS_REDEEMED,
                        )
                    ),
                    distinct=True,
                ),
                redeemed_user_count=Count(
                    "assignments",
                    filter=Q(assignments__status=WelcomeBonusAssignment.STATUS_REDEEMED),
                    distinct=True,
                ),
            )
            .order_by("-created_at", "-id")
        )
        if self.request.query_params.get("include_archived") not in {"1", "true"}:
            queryset = queryset.filter(archived_at__isnull=True)
        is_active = self.request.query_params.get("is_active")
        if is_active in {"true", "false", "1", "0"}:
            queryset = queryset.filter(is_active=is_active in {"true", "1"})
        return queryset

    def perform_destroy(self, instance):
        # Keep all historical code/order records intact. Archived bonuses are
        # immediately ineligible because every validation re-reads this row.
        instance.is_active = False
        instance.archived_at = timezone.now()
        instance.save(update_fields=("is_active", "archived_at", "updated_at"))

    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        welcome_bonus = self.get_object()
        if welcome_bonus.archived_at is not None:
            return Response(
                {"message": "Archived welcome bonuses cannot be reactivated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        welcome_bonus.is_active = not welcome_bonus.is_active
        welcome_bonus.save(update_fields=("is_active", "updated_at"))
        return Response(self.get_serializer(welcome_bonus).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def welcome_bonus_notifications(request):
    now = timezone.now()
    notifications = (
        WelcomeBonusNotification.objects.filter(
            assignment__user=request.user,
            assignment__welcome_bonus__is_active=True,
            assignment__welcome_bonus__archived_at__isnull=True,
            assignment__welcome_bonus__start_date__lte=now,
            assignment__welcome_bonus__end_date__gte=now,
        )
        .select_related("assignment__welcome_bonus", "assignment__user")
        .prefetch_related("assignment__welcome_bonus__products")
    )
    unread_count = notifications.filter(read_at__isnull=True).count()
    return Response(
        {
            "unread_count": unread_count,
            "notifications": WelcomeBonusNotificationSerializer(
                notifications, many=True
            ).data,
        }
    )


def _get_user_welcome_bonus_notification(request, notification_id):
    try:
        return (
            WelcomeBonusNotification.objects.select_for_update()
            .select_related("assignment__welcome_bonus", "assignment__user")
            .prefetch_related("assignment__welcome_bonus__products")
            .get(pk=notification_id, assignment__user=request.user)
        )
    except WelcomeBonusNotification.DoesNotExist:
        return None


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def claim_welcome_bonus(request, notification_id):
    notification = _get_user_welcome_bonus_notification(request, notification_id)
    if not notification:
        return Response({"message": "Welcome bonus notification not found."}, status=404)

    assignment = notification.assignment
    validation_error = welcome_bonus_validation_error(
        assignment,
        request.user,
        require_claimed=False,
    )
    if validation_error:
        return Response(
            {"message": validation_error[1], "error_code": validation_error[0]},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if assignment.status == WelcomeBonusAssignment.STATUS_REDEEMED:
        return Response(
            {
                "message": "This welcome bonus has already been redeemed.",
                "error_code": "WELCOME_BONUS_ALREADY_REDEEMED",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if assignment.status == WelcomeBonusAssignment.STATUS_AVAILABLE:
        assignment.status = WelcomeBonusAssignment.STATUS_CLAIMED
        assignment.claimed_at = timezone.now()
        assignment.save(update_fields=("status", "claimed_at", "updated_at"))
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=("read_at",))

    # Intentionally no ``code`` in the response. The clipboard-only endpoint
    # exposes it just-in-time after this claimed state has been persisted.
    return Response(
        {
            "message": "Welcome bonus claimed successfully.",
            "notification": WelcomeBonusNotificationSerializer(notification).data,
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def mark_welcome_bonus_notification_read(request, notification_id):
    notification = _get_user_welcome_bonus_notification(request, notification_id)
    if not notification:
        return Response({"message": "Welcome bonus notification not found."}, status=404)
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=("read_at",))
    return Response({"message": "Notification marked as read."})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def copy_welcome_bonus_code(request, notification_id):
    """Return the code only for a claimed owner, with no-store protection.

    A browser must receive a value to write it to the clipboard. This is the
    narrowest endpoint that does so; list/claim/cart/order responses never
    serialize the code.
    """
    notification = _get_user_welcome_bonus_notification(request, notification_id)
    if not notification:
        return Response({"message": "Welcome bonus notification not found."}, status=404)
    assignment = notification.assignment
    validation_error = welcome_bonus_validation_error(assignment, request.user)
    if validation_error:
        return Response(
            {"message": validation_error[1], "error_code": validation_error[0]},
            status=status.HTTP_400_BAD_REQUEST,
        )
    response = Response({"code": assignment.code})
    response["Cache-Control"] = "no-store, private"
    response["Pragma"] = "no-cache"
    return response

@api_view(['POST'])
@permission_classes([IsAuthenticated])
@transaction.atomic
def validate_coupon(request):
    code = str(request.data.get('code') or '').strip()
    product_id = request.data.get('product_id')

    if not code or not product_id:
        return Response({'message': 'Coupon code and product_id are required'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        product_id = int(product_id)
    except (TypeError, ValueError):
        return Response({'message': 'Invalid product_id'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        product = Product.objects.get(id=product_id, is_active=True)
    except Product.DoesNotExist:
        return Response({'message': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

    # Resolve by the persisted redemption-code relationship, not by a string
    # prefix. A normal Coupon is only considered when no private assignment
    # owns the submitted code.
    welcome_bonus_assignment = (
        WelcomeBonusAssignment.objects.select_for_update()
        .select_related("welcome_bonus", "user")
        .prefetch_related("welcome_bonus__products")
        .filter(code=code)
        .first()
    )
    if welcome_bonus_assignment:
        validation_error = welcome_bonus_validation_error(
            welcome_bonus_assignment,
            request.user,
            product,
        )
        if validation_error:
            error_code, message = validation_error
            return Response(
                {
                    "message": message,
                    "error_code": error_code,
                },
                status=(
                    status.HTTP_403_FORBIDDEN
                    if error_code == "WELCOME_BONUS_NOT_ASSIGNED_TO_USER"
                    else status.HTTP_400_BAD_REQUEST
                ),
            )

        # A claim is not a redemption. Applying a code merely records the
        # intended product and attaches it to eligible cart rows; it is only
        # consumed after a successful order is created.
        WelcomeBonusApplication.objects.get_or_create(
            assignment=welcome_bonus_assignment,
            product=product,
        )
        SavedWelcomeBonus.objects.update_or_create(
            user=request.user,
            product=product,
            defaults={"assignment": welcome_bonus_assignment},
        )
        SavedCoupon.objects.filter(user=request.user, product=product).delete()

        Cart.objects.filter(
            user=request.user,
            variant__product=product,
        ).update(
            coupon=None,
            welcome_bonus_assignment=welcome_bonus_assignment,
        )

        welcome_bonus = welcome_bonus_assignment.welcome_bonus
        if welcome_bonus.applicability_type == WelcomeBonus.APPLICABILITY_CATEGORY:
            # Apply to other eligible cart lines without replacing a different
            # explicit promotion. Future category items are covered by the
            # saved assignment lookup in ``_eligible_cart_welcome_bonus``.
            Cart.objects.filter(
                user=request.user,
                variant__product__category_id=product.category_id,
            ).filter(
                Q(coupon__isnull=True)
                | Q(welcome_bonus_assignment=welcome_bonus_assignment)
            ).update(
                coupon=None,
                welcome_bonus_assignment=welcome_bonus_assignment,
            )

        return Response(
            {
                "message": "Welcome bonus applied successfully",
                "promotion_type": "WELCOME_BONUS",
                "welcome_bonus_id": welcome_bonus.id,
                "discount_percentage": welcome_bonus.discount_percentage,
                "fixed_amount": welcome_bonus.fixed_amount,
                "discount_type": welcome_bonus.discount_type,
                "applicability_type": welcome_bonus.applicability_type,
            },
            status=status.HTTP_200_OK,
        )

    try:
        # Lock and reload the authoritative row so an admin status change
        # cannot race this application attempt.
        coupon = Coupon.objects.select_for_update().get(code=code)
    except Coupon.DoesNotExist:
        return Response({'message': 'Invalid coupon code'}, status=status.HTTP_404_NOT_FOUND)
        
    now = timezone.now()
    if not coupon.is_active or not (coupon.start_date <= now <= coupon.end_date):
        detail = 'This coupon is no longer active.'
        return Response(
            {
                'error_code': 'COUPON_INACTIVE',
                'detail': detail,
                'coupon_code': coupon.code,
                # Keep the existing frontend message contract as well.
                'message': 'Coupon is expired or inactive',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not coupon_applies_to_product(coupon, product):
        return Response({'message': 'Coupon is not applicable for this product'}, status=status.HTTP_400_BAD_REQUEST)

    already_applied = (
        CouponUsage.objects.filter(
            coupon=coupon,
            user=request.user,
            product=product,
        ).exists()
        or CouponApplication.objects.filter(
            coupon=coupon,
            user=request.user,
            product=product,
        ).exists()
        or SavedCoupon.objects.filter(
            coupon=coupon,
            user=request.user,
            product=product,
        ).exists()
        or Cart.objects.filter(
            user=request.user,
            variant__product=product,
            coupon=coupon,
        ).exists()
    )
    if already_applied:
        return Response(
            {
                'message': 'You have already applied this coupon to this product.',
                'error_code': 'COUPON_ALREADY_APPLIED',
                'coupon_id': coupon.id,
                'product_id': product.id,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # The unique constraint is the backend guard for concurrent requests.
    # Convert a race into the same warning instead of leaking an IntegrityError.
    try:
        with transaction.atomic():
            CouponApplication.objects.create(
                coupon=coupon,
                user=request.user,
                product=product,
            )
    except IntegrityError:
        return Response(
            {
                'message': 'You have already applied this coupon to this product.',
                'error_code': 'COUPON_ALREADY_APPLIED',
                'coupon_id': coupon.id,
                'product_id': product.id,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
        
    SavedCoupon.objects.update_or_create(
        user=request.user,
        product=product,
        defaults={'coupon': coupon}
    )
    
    Cart.objects.filter(
        user=request.user,
        variant__product=product
    ).update(coupon=coupon, welcome_bonus_assignment=None)
    SavedWelcomeBonus.objects.filter(user=request.user, product=product).delete()

    if coupon.applicability_type == Coupon.APPLICABILITY_CATEGORY:
        # Apply the category coupon to other currently-carted eligible lines
        # while leaving an explicitly selected different coupon untouched.
        Cart.objects.filter(
            user=request.user,
            variant__product__category_id=product.category_id,
            coupon__isnull=True,
            welcome_bonus_assignment__isnull=True,
        ).update(coupon=coupon)
        SavedWelcomeBonus.objects.filter(
            user=request.user,
            assignment__welcome_bonus__applicability_type=WelcomeBonus.APPLICABILITY_CATEGORY,
            assignment__welcome_bonus__category_id=product.category_id,
        ).delete()
        
    return Response({
        'message': 'Coupon applied successfully',
        'discount_percentage': coupon.discount_percentage,
        'fixed_amount': coupon.fixed_amount,
        'discount_type': coupon.discount_type,
        'applicability_type': coupon.applicability_type,
        'coupon_id': coupon.id
    }, status=status.HTTP_200_OK)
