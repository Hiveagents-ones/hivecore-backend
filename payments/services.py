"""
Payment service integrations for Alipay and WeChat Pay.

AlipayService wraps the alipay-sdk-python v3 for desktop website payment flow.
WechatPayService is a placeholder until merchant registration is complete.
"""

import logging
import time
import uuid
from decimal import Decimal

from django.conf import settings

logger = logging.getLogger(__name__)


class AlipayService:
    """Alipay mobile website payment (手机网站支付) service.

    Uses alipay.trade.wap.pay to generate a mobile payment URL
    (rendered as QR code, invokes Alipay app when scanned),
    and alipay.trade.query to check payment status.
    """

    def __init__(self):
        self._client = None

    @staticmethod
    def _to_pkcs1(private_key: str) -> str:
        """Convert a PKCS#8 private key to PKCS#1 format.

        The alipay-sdk-python uses python-rsa which only accepts PKCS#1,
        but Alipay issues keys in PKCS#8. This converts between formats.

        Args:
            private_key (`str`):
                Raw Base64 private key (no PEM headers).

        Returns:
            `str`:
                PKCS#1 private key as raw Base64 (no PEM headers).
        """
        from Crypto.PublicKey import RSA

        # Add PKCS#8 PEM headers if missing
        pem = private_key.strip()
        if not pem.startswith('-----'):
            pem = (
                '-----BEGIN PRIVATE KEY-----\n'
                + pem
                + '\n-----END PRIVATE KEY-----'
            )

        key = RSA.import_key(pem)
        # Export as PKCS#1 PEM, then strip headers
        pkcs1_pem = key.export_key(format='PEM', pkcs=1).decode()
        lines = pkcs1_pem.strip().split('\n')
        # Remove BEGIN/END lines
        return ''.join(lines[1:-1])

    def _get_client(self):
        """Lazy-initialize the Alipay client.

        Returns:
            Alipay client instance.
        """
        if self._client is not None:
            return self._client

        from alipay.aop.api.AlipayClientConfig import AlipayClientConfig
        from alipay.aop.api.DefaultAlipayClient import DefaultAlipayClient

        config = AlipayClientConfig()
        config.server_url = getattr(
            settings,
            'ALIPAY_SERVER_URL',
            'https://openapi.alipay.com/gateway.do',
        )
        config.app_id = settings.ALIPAY_APP_ID
        config.app_private_key = self._to_pkcs1(settings.ALIPAY_PRIVATE_KEY)
        config.alipay_public_key = settings.ALIPAY_PLATFORM_PUBLIC_KEY
        config.sign_type = 'RSA2'

        self._client = DefaultAlipayClient(
            alipay_client_config=config,
        )
        return self._client

    def wap_pay(
        self,
        order_no: str,
        amount_cny: Decimal,
        subject: str,
        return_url: str = '',
        quit_url: str = '',
    ) -> str:
        """Create a mobile website payment and return the payment URL.

        Uses alipay.trade.wap.pay to generate a mobile payment URL.
        When scanned on phone, this URL will invoke the Alipay app.
        Frontend renders this URL as a QR code for users to scan.

        Args:
            order_no (`str`):
                Business order number (out_trade_no).
            amount_cny (`Decimal`):
                Payment amount in CNY.
            subject (`str`):
                Order subject/description.
            return_url (`str`, optional):
                URL to redirect user to after payment completes.
            quit_url (`str`, optional):
                URL to redirect if user cancels payment.

        Returns:
            `str`:
                The full mobile payment URL.

        Raises:
            RuntimeError: If the URL generation fails.
        """
        from alipay.aop.api.request.AlipayTradeWapPayRequest import (
            AlipayTradeWapPayRequest,
        )
        from alipay.aop.api.domain.AlipayTradeWapPayModel import (
            AlipayTradeWapPayModel,
        )

        model = AlipayTradeWapPayModel()
        model.out_trade_no = order_no
        model.total_amount = str(amount_cny)
        model.subject = subject
        model.product_code = 'QUICK_WAP_WAY'

        if quit_url:
            model.quit_url = quit_url

        request = AlipayTradeWapPayRequest(biz_model=model)

        notify_url = getattr(settings, 'ALIPAY_NOTIFY_URL', '')
        if notify_url:
            request.notify_url = notify_url

        if return_url:
            request.return_url = return_url

        pay_url = self._get_client().page_execute(request, http_method='GET')

        logger.info(f"[Alipay] wap_pay URL generated for {order_no}")

        if pay_url:
            return pay_url

        raise RuntimeError(
            f"Alipay wap_pay failed for order {order_no}"
        )

    def verify_notify(self, params: dict) -> bool:
        """Verify the async notification signature from Alipay.

        Args:
            params (`dict`):
                The POST parameters from Alipay callback.

        Returns:
            `bool`:
                True if signature is valid.
        """
        from alipay.aop.api.util.SignatureUtils import verify_with_rsa

        sign = params.pop('sign', '')
        sign_type = params.pop('sign_type', 'RSA2')

        # Build the string to verify
        sorted_params = sorted(params.items())
        unsigned_str = '&'.join(
            f'{k}={v}' for k, v in sorted_params if v is not None and v != ''
        )

        alipay_public_key = settings.ALIPAY_PLATFORM_PUBLIC_KEY

        try:
            return verify_with_rsa(
                unsigned_str,
                sign,
                alipay_public_key,
            )
        except Exception as e:
            logger.error(f"[Alipay] Signature verification failed: {e}")
            return False

    def query_trade(self, order_no: str) -> dict:
        """Query trade status from Alipay.

        Args:
            order_no (`str`):
                The business order number.

        Returns:
            `dict`:
                Trade status info with keys: trade_status, trade_no, etc.
        """
        from alipay.aop.api.request.AlipayTradeQueryRequest import (
            AlipayTradeQueryRequest,
        )
        from alipay.aop.api.domain.AlipayTradeQueryModel import (
            AlipayTradeQueryModel,
        )

        model = AlipayTradeQueryModel()
        model.out_trade_no = order_no

        request = AlipayTradeQueryRequest(biz_model=model)
        response = self._get_client().execute(request)

        if isinstance(response, dict):
            return response

        # Convert response object to dict
        result = {}
        for attr in ('trade_status', 'trade_no', 'out_trade_no',
                      'total_amount', 'buyer_logon_id'):
            if hasattr(response, attr):
                result[attr] = getattr(response, attr)
        return result


class WechatPayService:
    """WeChat Pay service placeholder.

    WeChat Pay requires merchant registration at pay.weixin.qq.com.
    This class stubs out the interface for future implementation.
    """

    @staticmethod
    def is_enabled() -> bool:
        """Check if WeChat Pay is enabled."""
        return getattr(settings, 'WECHAT_PAY_ENABLED', False)

    def precreate(self, order_no: str, amount_cny: Decimal, subject: str):
        """Create a native payment order (placeholder).

        Raises:
            NotImplementedError: Always, until merchant registration is done.
        """
        raise NotImplementedError(
            "WeChat Pay is not yet available. "
            "Merchant registration at pay.weixin.qq.com is required."
        )

    def verify_notify(self, headers: dict, body: bytes) -> bool:
        """Verify WeChat Pay callback (placeholder).

        Raises:
            NotImplementedError: Always.
        """
        raise NotImplementedError("WeChat Pay notify verification not implemented.")


def generate_order_no() -> str:
    """Generate a unique business order number.

    Format: HC{timestamp}{random_hex} (max 32 chars).

    Returns:
        `str`:
            Unique order number.
    """
    ts = str(int(time.time() * 1000))
    rand = uuid.uuid4().hex[:8]
    return f"HC{ts}{rand}"
