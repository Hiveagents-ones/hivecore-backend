"""
Verification services for authentication.

Provides verification code generation, storage, and sending via:
- AWS SES for email
- Tencent Cloud SMS for phone
"""
import random
import string
import logging
import json

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

# Verification code expiration time (5 minutes)
CODE_EXPIRATION = 300

# Rate limit for sending codes (60 seconds)
RATE_LIMIT_SECONDS = 60


class EmailVerificationService:
    """Service for email verification code management.

    Handles generation, storage, validation and sending of email verification codes.
    Uses AWS SES for production and logs codes for development.
    """

    @staticmethod
    def _get_code_key(email: str) -> str:
        """Get cache key for verification code.

        Args:
            email (`str`):
                The email address.

        Returns:
            `str`:
                Cache key for the verification code.
        """
        return f"email_verification_code:{email.lower()}"

    @staticmethod
    def _get_rate_limit_key(email: str) -> str:
        """Get cache key for rate limiting.

        Args:
            email (`str`):
                The email address.

        Returns:
            `str`:
                Cache key for rate limiting.
        """
        return f"email_verification_rate_limit:{email.lower()}"

    @classmethod
    def generate_code(cls) -> str:
        """Generate a 6-digit verification code.

        Returns:
            `str`:
                A 6-digit verification code.
        """
        return ''.join(random.choices(string.digits, k=6))

    @classmethod
    def can_send_code(cls, email: str) -> tuple[bool, int]:
        """Check if a verification code can be sent to the email.

        Args:
            email (`str`):
                The email address.

        Returns:
            `tuple[bool, int]`:
                (can_send, remaining_seconds) - whether code can be sent and
                remaining cooldown seconds if not.
        """
        rate_limit_key = cls._get_rate_limit_key(email)

        # Check if rate limit key exists (value doesn't matter)
        if cache.get(rate_limit_key) is not None:
            # Key exists, still in cooldown period
            # Return approximate remaining time (we can't get exact TTL with standard Django cache)
            return False, RATE_LIMIT_SECONDS

        return True, 0

    @classmethod
    def store_code(cls, email: str, code: str) -> None:
        """Store verification code in cache.

        Args:
            email (`str`):
                The email address.
            code (`str`):
                The verification code.
        """
        code_key = cls._get_code_key(email)
        rate_limit_key = cls._get_rate_limit_key(email)

        # Store the code with expiration
        cache.set(code_key, code, CODE_EXPIRATION)

        # Set rate limit
        cache.set(rate_limit_key, "1", RATE_LIMIT_SECONDS)

        logger.info(f"Stored verification code for email: {email[:3]}***")

    @classmethod
    def verify_code(cls, email: str, code: str) -> bool:
        """Verify the provided code against the stored code.

        Args:
            email (`str`):
                The email address.
            code (`str`):
                The verification code to verify.

        Returns:
            `bool`:
                True if the code is valid, False otherwise.
        """
        code_key = cls._get_code_key(email)
        stored_code = cache.get(code_key)

        if stored_code and stored_code == code:
            # Delete the code after successful verification (one-time use)
            cache.delete(code_key)
            logger.info(f"Verification code validated for email: {email[:3]}***")
            return True

        logger.warning(f"Invalid verification code for email: {email[:3]}***")
        return False

    @classmethod
    def send_verification_email(cls, email: str, code: str) -> bool:
        """Send verification code via email.

        Uses AWS SES or Aliyun DirectMail in production, logs code in dev.

        Args:
            email (`str`):
                The recipient email address.
            code (`str`):
                The verification code.

        Returns:
            `bool`:
                True if email was sent successfully.
        """
        cloud_provider = getattr(settings, 'CLOUD_PROVIDER', 'local')

        if cloud_provider == 'aws':
            return cls._send_via_ses(email, code)
        elif cloud_provider == 'aliyun':
            return cls._send_via_directmail(email, code)
        else:
            logger.info(f"[DEV] Email verification code for {email}: {code}")
            return True

    @classmethod
    def _send_via_ses(cls, email: str, code: str) -> bool:
        """Send email via AWS SES.

        Args:
            email (`str`):
                The recipient email address.
            code (`str`):
                The verification code.

        Returns:
            `bool`:
                True if email was sent successfully.
        """
        try:
            import boto3
            from botocore.exceptions import ClientError

            region = getattr(settings, 'AWS_SES_REGION', 'ap-northeast-1')
            sender = getattr(settings, 'SES_SENDER_EMAIL', 'noreply@yisuitec.com')

            client = boto3.client('ses', region_name=region)

            subject = 'HiveCore - Email Verification Code'
            body_text = f"""
Your verification code is: {code}

This code will expire in 5 minutes.

If you did not request this code, please ignore this email.

- HiveCore Team
"""
            body_html = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .code {{ font-size: 32px; font-weight: bold; color: #007bff; letter-spacing: 4px; padding: 20px; background: #f8f9fa; text-align: center; border-radius: 8px; margin: 20px 0; }}
        .footer {{ color: #666; font-size: 12px; margin-top: 30px; padding-top: 20px; border-top: 1px solid #eee; }}
    </style>
</head>
<body>
    <div class="container">
        <h2>Email Verification</h2>
        <p>Your verification code is:</p>
        <div class="code">{code}</div>
        <p>This code will expire in <strong>5 minutes</strong>.</p>
        <p>If you did not request this code, please ignore this email.</p>
        <div class="footer">
            <p>- HiveCore Team</p>
        </div>
    </div>
</body>
</html>
"""

            response = client.send_email(
                Source=sender,
                Destination={
                    'ToAddresses': [email],
                },
                Message={
                    'Subject': {
                        'Data': subject,
                        'Charset': 'UTF-8',
                    },
                    'Body': {
                        'Text': {
                            'Data': body_text,
                            'Charset': 'UTF-8',
                        },
                        'Html': {
                            'Data': body_html,
                            'Charset': 'UTF-8',
                        },
                    },
                },
            )

            logger.info(
                f"Sent verification email to {email[:3]}***, "
                f"MessageId: {response['MessageId']}"
            )
            return True

        except ClientError as e:
            logger.error(
                f"Failed to send verification email to {email[:3]}***: "
                f"{e.response['Error']['Message']}"
            )
            return False
        except Exception as e:
            logger.exception(f"Unexpected error sending email to {email[:3]}***: {e}")
            return False

    @classmethod
    def _send_via_directmail(cls, email: str, code: str) -> bool:
        """Send email via Aliyun DirectMail.

        Args:
            email (`str`):
                The recipient email address.
            code (`str`):
                The verification code.

        Returns:
            `bool`:
                True if email was sent successfully.
        """
        try:
            from alibabacloud_dm20151123.client import Client
            from alibabacloud_tea_openapi.models import Config
            from alibabacloud_dm20151123.models import SingleSendMailRequest

            access_key_id = getattr(settings, 'DIRECTMAIL_ACCESS_KEY_ID', '')
            access_key_secret = getattr(settings, 'DIRECTMAIL_ACCESS_KEY_SECRET', '')
            region = getattr(settings, 'DIRECTMAIL_REGION', 'cn-hangzhou')
            sender = getattr(settings, 'DIRECTMAIL_SENDER_EMAIL', 'noreply@yisuitec.com')

            config = Config(
                access_key_id=access_key_id,
                access_key_secret=access_key_secret,
                region_id=region,
                endpoint=f"dm.{region}.aliyuncs.com",
            )
            client = Client(config)

            subject = 'HiveCore - Email Verification Code'
            body_html = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .code {{ font-size: 32px; font-weight: bold; color: #007bff; letter-spacing: 4px; padding: 20px; background: #f8f9fa; text-align: center; border-radius: 8px; margin: 20px 0; }}
        .footer {{ color: #666; font-size: 12px; margin-top: 30px; padding-top: 20px; border-top: 1px solid #eee; }}
    </style>
</head>
<body>
    <div class="container">
        <h2>Email Verification</h2>
        <p>Your verification code is:</p>
        <div class="code">{code}</div>
        <p>This code will expire in <strong>5 minutes</strong>.</p>
        <p>If you did not request this code, please ignore this email.</p>
        <div class="footer">
            <p>- HiveCore Team</p>
        </div>
    </div>
</body>
</html>
"""

            request = SingleSendMailRequest(
                account_name=sender,
                address_type=1,
                reply_to_address=False,
                to_address=email,
                subject=subject,
                html_body=body_html,
            )

            response = client.single_send_mail(request)
            logger.info(
                "Sent verification email via DirectMail to %s***, "
                "RequestId: %s",
                email[:3],
                response.body.request_id if response.body else "unknown",
            )
            return True

        except Exception as e:
            logger.exception(
                "Failed to send email via DirectMail to %s***: %s",
                email[:3], e,
            )
            return False


class SmsVerificationService:
    """Service for SMS verification code management.

    Handles generation, storage, validation and sending of SMS verification codes.
    Uses Tencent Cloud SMS for production and logs codes for development.
    """

    @staticmethod
    def _get_code_key(phone: str) -> str:
        """Get cache key for verification code.

        Args:
            phone (`str`):
                The phone number.

        Returns:
            `str`:
                Cache key for the verification code.
        """
        return f"sms_verification_code:{phone}"

    @staticmethod
    def _get_rate_limit_key(phone: str) -> str:
        """Get cache key for rate limiting.

        Args:
            phone (`str`):
                The phone number.

        Returns:
            `str`:
                Cache key for rate limiting.
        """
        return f"sms_verification_rate_limit:{phone}"

    @classmethod
    def generate_code(cls) -> str:
        """Generate a 6-digit verification code.

        Returns:
            `str`:
                A 6-digit verification code.
        """
        return ''.join(random.choices(string.digits, k=6))

    @classmethod
    def can_send_code(cls, phone: str) -> tuple[bool, int]:
        """Check if a verification code can be sent to the phone.

        Args:
            phone (`str`):
                The phone number.

        Returns:
            `tuple[bool, int]`:
                (can_send, remaining_seconds) - whether code can be sent and
                remaining cooldown seconds if not.
        """
        rate_limit_key = cls._get_rate_limit_key(phone)

        if cache.get(rate_limit_key) is not None:
            return False, RATE_LIMIT_SECONDS

        return True, 0

    @classmethod
    def store_code(cls, phone: str, code: str) -> None:
        """Store verification code in cache.

        Args:
            phone (`str`):
                The phone number.
            code (`str`):
                The verification code.
        """
        code_key = cls._get_code_key(phone)
        rate_limit_key = cls._get_rate_limit_key(phone)

        cache.set(code_key, code, CODE_EXPIRATION)
        cache.set(rate_limit_key, "1", RATE_LIMIT_SECONDS)

        logger.info(f"Stored verification code for phone: {phone[:3]}***{phone[-4:]}")

    @classmethod
    def verify_code(cls, phone: str, code: str) -> bool:
        """Verify the provided code against the stored code.

        Args:
            phone (`str`):
                The phone number.
            code (`str`):
                The verification code to verify.

        Returns:
            `bool`:
                True if the code is valid, False otherwise.
        """
        code_key = cls._get_code_key(phone)
        stored_code = cache.get(code_key)

        if stored_code and stored_code == code:
            cache.delete(code_key)
            logger.info(f"Verification code validated for phone: {phone[:3]}***{phone[-4:]}")
            return True

        logger.warning(f"Invalid verification code for phone: {phone[:3]}***{phone[-4:]}")
        return False

    @classmethod
    def send_verification_sms(cls, phone: str, code: str) -> bool:
        """Send verification code via SMS.

        Uses Tencent Cloud SMS in production environment, logs code in development.

        Args:
            phone (`str`):
                The recipient phone number.
            code (`str`):
                The verification code.

        Returns:
            `bool`:
                True if SMS was sent successfully.
        """
        use_tencent_sms = bool(
            getattr(settings, 'TENCENT_SMS_SECRET_ID', '') and
            getattr(settings, 'TENCENT_SMS_SECRET_KEY', '') and
            getattr(settings, 'TENCENT_SMS_SDK_APP_ID', '')
        )

        if use_tencent_sms:
            return cls._send_via_tencent(phone, code)
        else:
            logger.info(f"[DEV] SMS verification code for {phone[:3]}***{phone[-4:]}: {code}")
            return True

    @classmethod
    def _send_via_tencent(cls, phone: str, code: str) -> bool:
        """Send SMS via Tencent Cloud SMS.

        Args:
            phone (`str`):
                The recipient phone number (Chinese format, e.g., 13812345678).
            code (`str`):
                The verification code.

        Returns:
            `bool`:
                True if SMS was sent successfully.
        """
        try:
            from tencentcloud.common import credential
            from tencentcloud.common.profile.client_profile import ClientProfile
            from tencentcloud.common.profile.http_profile import HttpProfile
            from tencentcloud.sms.v20210111 import sms_client, models
            from tencentcloud.common.exception.tencent_cloud_sdk_exception import (
                TencentCloudSDKException,
            )

            secret_id = settings.TENCENT_SMS_SECRET_ID
            secret_key = settings.TENCENT_SMS_SECRET_KEY
            sdk_app_id = settings.TENCENT_SMS_SDK_APP_ID
            sign_name = settings.TENCENT_SMS_SIGN_NAME
            template_id = settings.TENCENT_SMS_TEMPLATE_ID
            region = getattr(settings, 'TENCENT_SMS_REGION', 'ap-guangzhou')

            cred = credential.Credential(secret_id, secret_key)

            http_profile = HttpProfile()
            http_profile.endpoint = "sms.tencentcloudapi.com"

            client_profile = ClientProfile()
            client_profile.httpProfile = http_profile

            client = sms_client.SmsClient(cred, region, client_profile)

            req = models.SendSmsRequest()
            params = {
                "PhoneNumberSet": [f"+86{phone}"],
                "SmsSdkAppId": sdk_app_id,
                "SignName": sign_name,
                "TemplateId": template_id,
                "TemplateParamSet": [code, "5"],  # 验证码, 有效期(分钟)
            }
            req.from_json_string(json.dumps(params))

            resp = client.SendSms(req)
            result = json.loads(resp.to_json_string())

            send_status_set = result.get("SendStatusSet", [])
            if send_status_set:
                status = send_status_set[0]
                if status.get("Code") == "Ok":
                    logger.info(
                        f"Sent verification SMS to {phone[:3]}***{phone[-4:]}, "
                        f"SerialNo: {status.get('SerialNo')}"
                    )
                    return True
                else:
                    logger.error(
                        f"Failed to send SMS to {phone[:3]}***{phone[-4:]}: "
                        f"Code={status.get('Code')}, Message={status.get('Message')}"
                    )
                    return False

            logger.error(f"Empty SendStatusSet in response for {phone[:3]}***{phone[-4:]}")
            return False

        except TencentCloudSDKException as e:
            logger.error(
                f"Tencent Cloud SMS error for {phone[:3]}***{phone[-4:]}: "
                f"Code={e.code}, Message={e.message}"
            )
            return False
        except Exception as e:
            logger.exception(f"Unexpected error sending SMS to {phone[:3]}***{phone[-4:]}: {e}")
            return False
