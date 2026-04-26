"""
Payment views for HiveCore.

Provides endpoints for creating orders, handling async notifications,
and polling order status.
"""

import logging
import os
from decimal import Decimal

from django.conf import settings
from drf_spectacular.utils import extend_schema
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core._exceptions import BusinessError
from .models import PaymentOrder
from .serializers import (
    CreateOrderSerializer,
    OrderStatusSerializer,
    PaymentOrderSerializer,
)
from .services import AlipayService, WechatPayService, generate_order_no

logger = logging.getLogger(__name__)


class SupporterSoldOutError(Exception):
    """Raised when 100 supporter slots have been allocated."""


def _allocate_supporter_number() -> int:
    """Return next supporter number (1-100). Caller handles IntegrityError on save."""
    from django.db.models import Max
    from tenants.models import Tenant

    SUPPORTER_LIMIT = 100
    last = (Tenant.objects
            .exclude(supporter_number__isnull=True)
            .exclude(supporter_number='')
            .aggregate(max_no=Max('supporter_number')))
    next_no = int(last['max_no'] or '0') + 1
    if next_no > SUPPORTER_LIMIT:
        raise SupporterSoldOutError("Supporter is sold out (100/100)")
    return next_no


@extend_schema(tags=["支付"], summary="创建支付订单", description="创建充值或订阅支付订单，调用支付宝等支付平台生成支付链接，返回订单详情及支付 URL。")
class CreateOrderView(APIView):
    """Create a payment order and return the QR code URL.

    POST /api/v1/payments/create-order/
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        """Create a new payment order.

        Supports both credit recharge and subscription purchase.

        Args:
            request: HTTP request with amount_cny, payment_method,
                     and optionally order_type, subscription_tier.

        Returns:
            Response with order details including qr_code_url.
        """
        serializer = CreateOrderSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        amount_cny = serializer.validated_data['amount_cny']
        payment_method = serializer.validated_data['payment_method']
        order_type = serializer.validated_data.get('order_type', 'recharge')
        subscription_tier = serializer.validated_data.get('subscription_tier', '')
        subscription_months = serializer.validated_data.get('subscription_months', 1)

        # Get tenant from request (set by TenantMiddleware)
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        # Calculate USD amount
        exchange_rate = getattr(
            settings, 'PAYMENT_CNY_TO_USD_RATE', Decimal('0.14'),
        )
        amount_usd = amount_cny * exchange_rate

        # Build payment subject
        if order_type == 'subscription':
            subject = (
                f'HiveCore {subscription_tier.capitalize()} '
                f'{subscription_months}mo subscription'
            )
        else:
            subject = f'HiveCore recharge {amount_cny} CNY'

        # Generate order number
        order_no = generate_order_no()

        # Create order record
        order = PaymentOrder.objects.create(
            order_no=order_no,
            tenant=tenant,
            user=request.user,
            amount_cny=amount_cny,
            amount_usd=amount_usd,
            exchange_rate=exchange_rate,
            payment_method=payment_method,
            order_type=order_type,
            subscription_tier=subscription_tier,
            subscription_months=subscription_months,
            status=PaymentOrder.Status.PENDING,
        )

        # Build return URL (frontend pricing page with order_no)
        frontend_origin = request.headers.get(
            'Origin', os.environ.get('FRONTEND_PUBLIC_URL', 'https://bit.yisuitec.com'),
        )
        return_url = f'{frontend_origin}/pricing?order_no={order_no}'

        # Call payment platform SDK
        try:
            if payment_method == 'alipay':
                service = AlipayService()
                pay_url = service.page_pay(
                    order_no=order_no,
                    amount_cny=amount_cny,
                    subject=subject,
                    return_url=return_url,
                )
                order.qr_code_url = pay_url
                order.save(update_fields=['qr_code_url', 'updated_at'])
            elif payment_method == 'wechat':
                raise BusinessError(4090005)
        except Exception as e:
            logger.error(f"[Payment] SDK call failed for {order_no}: {e}")
            order.status = PaymentOrder.Status.FAILED
            order.save(update_fields=['status', 'updated_at'])
            raise BusinessError(5090001) from e

        return Response(
            PaymentOrderSerializer(order).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["支付"], summary="支付宝回调通知", description="接收支付宝异步支付通知，验证签名后原子性地更新订单状态并为租户充值积分或激活订阅。")
@method_decorator(csrf_exempt, name='dispatch')
class AlipayNotifyView(APIView):
    """Handle Alipay async notification callback.

    POST /api/v1/payments/alipay/notify/
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        """Process Alipay payment notification.

        Verifies signature, checks idempotency, validates amount,
        and credits the tenant wallet or activates subscription atomically.

        Args:
            request: HTTP request with Alipay callback parameters.

        Returns:
            HttpResponse 'success' or 'failure'.
        """
        params = request.POST.dict() or request.data
        if isinstance(params, bytes):
            from urllib.parse import parse_qs
            params = {k: v[0] for k, v in parse_qs(params.decode()).items()}

        logger.info(f"[Alipay] Notify received: out_trade_no={params.get('out_trade_no')}")

        # Verify signature
        service = AlipayService()
        params_copy = dict(params)
        if not service.verify_notify(params_copy):
            logger.warning("[Alipay] Signature verification failed")
            return HttpResponse('failure', content_type='text/plain')

        out_trade_no = params.get('out_trade_no', '')
        trade_status = params.get('trade_status', '')
        trade_no = params.get('trade_no', '')
        total_amount = params.get('total_amount', '')

        # Only process successful payments
        if trade_status not in ('TRADE_SUCCESS', 'TRADE_FINISHED'):
            logger.info(f"[Alipay] Ignored status: {trade_status}")
            return HttpResponse('success', content_type='text/plain')

        try:
            order = PaymentOrder.objects.get(order_no=out_trade_no)
        except PaymentOrder.DoesNotExist:
            logger.error(f"[Alipay] Order not found: {out_trade_no}")
            return HttpResponse('failure', content_type='text/plain')

        # Idempotency: already paid
        if order.status == PaymentOrder.Status.PAID:
            logger.info(f"[Alipay] Order already paid: {out_trade_no}")
            return HttpResponse('success', content_type='text/plain')

        # Validate amount
        if Decimal(total_amount) != order.amount_cny:
            logger.error(
                f"[Alipay] Amount mismatch for {out_trade_no}: "
                f"expected={order.amount_cny}, got={total_amount}"
            )
            return HttpResponse('failure', content_type='text/plain')

        # Atomic update: mark paid + credit wallet or activate subscription
        try:
            with transaction.atomic():
                # Re-fetch with lock
                order = PaymentOrder.objects.select_for_update().get(
                    order_no=out_trade_no,
                )
                # Double-check idempotency under lock
                if order.status == PaymentOrder.Status.PAID:
                    return HttpResponse('success', content_type='text/plain')

                order.status = PaymentOrder.Status.PAID
                order.trade_no = trade_no
                order.paid_at = timezone.now()
                order.callback_raw = params
                order.save(update_fields=[
                    'status', 'trade_no', 'paid_at',
                    'callback_raw', 'updated_at',
                ])

                if order.order_type == PaymentOrder.OrderType.SUBSCRIPTION:
                    self._handle_subscription(order)
                else:
                    self._handle_recharge(order)

            logger.info(
                f"[Alipay] Payment success: {out_trade_no}, "
                f"type={order.order_type}, amount=¥{order.amount_cny}"
            )

        except Exception as e:
            logger.exception(f"[Alipay] Error processing {out_trade_no}: {e}")
            return HttpResponse('failure', content_type='text/plain')

        return HttpResponse('success', content_type='text/plain')

    @staticmethod
    def _handle_recharge(order):
        """Process a credit recharge order.

        Args:
            order (`PaymentOrder`):
                The paid order to process.
        """
        from tenants.credits import calculate_recharge_credits
        from tenants.wallet import add_balance

        credits = calculate_recharge_credits(int(order.amount_cny))
        wallet_txn = add_balance(
            tenant=order.tenant,
            amount=order.amount_cny,
            credits_amount=credits,
            description=(
                f"Alipay recharge: +{credits} credits "
                f"(¥{order.amount_cny}, order: {order.order_no})"
            ),
            source='payment',
            transaction_type='deposit',
        )
        order.wallet_transaction = wallet_txn
        order.save(update_fields=['wallet_transaction', 'updated_at'])

    @staticmethod
    def _handle_subscription(order):
        """Process a paid subscription order under the dual-bucket model.

        Args:
            order (`PaymentOrder`):
                The paid subscription order to process.

        Raises:
            ValueError:
                If supporter is purchased by an already-supporter tenant.
            SupporterSoldOutError:
                If 100 supporter slots are exhausted.
            IntegrityError:
                Re-raised after exhausting retries on supporter_number conflict.
        """
        from dateutil.relativedelta import relativedelta
        from django.db import IntegrityError, transaction
        from django.utils import timezone
        from tenants.models import Tenant
        from tenants.wallet import grant_subscription_credits, grant_supporter_credits

        with transaction.atomic():
            tenant = Tenant.objects.select_for_update().get(pk=order.tenant_id)
            now = timezone.now()
            tier = order.subscription_tier
            save_fields = ['updated_at']

            if tier == 'pro':
                months = order.subscription_months
                delta = relativedelta(months=months)
                base = max(now, tenant.pro_expires_at or now)
                tenant.pro_expires_at = base + delta
                save_fields.append('pro_expires_at')
                tenant.save(update_fields=save_fields)
                grant_subscription_credits(tenant, 'pro', months)

            elif tier == 'max':
                months = order.subscription_months
                delta = relativedelta(months=months)
                base = max(now, tenant.max_expires_at or now)
                tenant.max_expires_at = base + delta
                save_fields.append('max_expires_at')
                if tenant.pro_expires_at and tenant.pro_expires_at > now:
                    tenant.pro_expires_at = tenant.pro_expires_at + delta
                    save_fields.append('pro_expires_at')
                tenant.save(update_fields=save_fields)
                grant_subscription_credits(tenant, 'max', months)

            elif tier == 'supporter':
                if tenant.supporter_number:
                    raise ValueError(
                        f"Tenant {tenant.id} already supporter "
                        f"(#{tenant.supporter_number})"
                    )
                # Force 1 month, ignore order.subscription_months
                delta = relativedelta(months=1)
                base = max(now, tenant.max_expires_at or now)
                tenant.max_expires_at = base + delta
                save_fields.append('max_expires_at')
                if tenant.pro_expires_at and tenant.pro_expires_at > now:
                    tenant.pro_expires_at = tenant.pro_expires_at + delta
                    save_fields.append('pro_expires_at')

                # Retry with nested savepoints (each IntegrityError rolls back its own
                # savepoint without poisoning the outer transaction — required for Postgres
                # which aborts the entire tx after an unhandled IntegrityError).
                last_err = None
                for attempt in range(3):
                    try:
                        with transaction.atomic():  # nested savepoint
                            next_no = _allocate_supporter_number()
                            tenant.supporter_number = f"{next_no:03d}"
                            save_fields_with_no = save_fields + ['supporter_number']
                            tenant.save(update_fields=save_fields_with_no)
                        break  # success
                    except IntegrityError as e:
                        last_err = e
                        if 'supporter_number' in str(e).lower() and attempt < 2:
                            tenant.refresh_from_db()
                            continue
                        raise
                grant_supporter_credits(tenant)

            else:
                logger.error(
                    f"[Subscription] Unknown tier {tier!r} for order {order.order_no}"
                )
                return

        logger.info(
            f"[Subscription] Activated {tier} for tenant {tenant.id}, "
            f"pro_until={tenant.pro_expires_at}, max_until={tenant.max_expires_at}"
        )


@extend_schema(tags=["支付"], summary="微信支付回调通知", description="接收微信支付异步通知（当前为占位实现，微信支付功能尚未上线）。")
@method_decorator(csrf_exempt, name='dispatch')
class WechatNotifyView(APIView):
    """Handle WeChat Pay async notification callback (placeholder).

    POST /api/v1/payments/wechat/notify/
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        """Placeholder for WeChat Pay notification.

        Args:
            request: HTTP request.

        Returns:
            HttpResponse indicating not implemented.
        """
        logger.warning("[WechatPay] Notify received but not implemented")
        return HttpResponse(
            '{"code": "FAIL", "message": "Not implemented"}',
            content_type='application/json',
            status=200,
        )


@extend_schema(tags=["支付"], summary="查询订单状态", description="查询指定订单号的当前支付状态，用于前端轮询。订单超期未支付将自动更新为已过期状态。")
class OrderStatusView(APIView):
    """Query payment order status for frontend polling.

    GET /api/v1/payments/order-status/<order_no>/
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, order_no):
        """Get the current status of a payment order.

        Validates that the order belongs to the requesting tenant.

        Args:
            request: HTTP request.
            order_no (`str`):
                The business order number.

        Returns:
            Response with order status.
        """
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            raise BusinessError(4990006)

        try:
            order = PaymentOrder.objects.get(
                order_no=order_no,
                tenant=tenant,
            )
        except PaymentOrder.DoesNotExist:
            raise BusinessError(4090006)

        # Auto-expire if past expiration time
        if order.status == PaymentOrder.Status.PENDING and order.is_expired:
            order.status = PaymentOrder.Status.EXPIRED
            order.save(update_fields=['status', 'updated_at'])

        return Response(OrderStatusSerializer(order).data)
