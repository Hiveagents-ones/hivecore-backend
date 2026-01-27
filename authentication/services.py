"""
Email verification service for authentication.

Provides email verification code generation, storage, and sending via AWS SES.
"""
import random
import string
import logging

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

        Uses AWS SES in production environment, logs code in development.

        Args:
            email (`str`):
                The recipient email address.
            code (`str`):
                The verification code.

        Returns:
            `bool`:
                True if email was sent successfully.
        """
        # Check if we should use AWS SES
        use_ses = getattr(settings, 'USE_AWS', False)

        if use_ses:
            return cls._send_via_ses(email, code)
        else:
            # Development mode: just log the code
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
