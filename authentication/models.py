"""
Social authentication models.

Provides models for storing OAuth social account bindings.
"""
import uuid
from django.db import models
from django.contrib.auth.models import User


class SocialAccount(models.Model):
    """Social account binding for OAuth login.

    Stores the association between a Django User and their social accounts
    from various OAuth providers (WeChat, QQ, GitHub, etc.).

    Attributes:
        id (`UUID`):
            Primary key using UUID for security.
        user (`User`):
            The Django user this social account belongs to.
        provider (`str`):
            The OAuth provider name (wechat, qq, github, firebase).
        provider_uid (`str`):
            Unique identifier from the OAuth provider.
        union_id (`str`, optional):
            WeChat union ID for cross-application user identification.
        extra_data (`dict`):
            Additional user information from the provider.
        access_token (`str`, optional):
            OAuth access token for API calls.
        refresh_token (`str`, optional):
            OAuth refresh token.
        token_expires_at (`datetime`, optional):
            Token expiration timestamp.
        created_at (`datetime`):
            When the social account was created.
        updated_at (`datetime`):
            When the social account was last updated.
    """

    class Provider(models.TextChoices):
        """Supported OAuth providers."""
        WECHAT = 'wechat', '微信'
        QQ = 'qq', 'QQ'
        GITHUB = 'github', 'GitHub'
        FIREBASE = 'firebase', 'Firebase'  # Reserved for future

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='social_accounts',
        verbose_name='User'
    )
    provider = models.CharField(
        max_length=20,
        choices=Provider.choices,
        verbose_name='OAuth Provider'
    )
    provider_uid = models.CharField(
        max_length=255,
        verbose_name='Provider User ID'
    )
    union_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        verbose_name='Union ID (WeChat)'
    )
    extra_data = models.JSONField(
        default=dict,
        blank=True,
        verbose_name='Extra Data'
    )
    access_token = models.TextField(
        blank=True,
        null=True,
        verbose_name='Access Token'
    )
    refresh_token = models.TextField(
        blank=True,
        null=True,
        verbose_name='Refresh Token'
    )
    token_expires_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name='Token Expires At'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Social Account'
        verbose_name_plural = 'Social Accounts'
        unique_together = [['provider', 'provider_uid']]
        indexes = [
            models.Index(fields=['provider', 'provider_uid']),
            models.Index(fields=['user', 'provider']),
            models.Index(fields=['union_id']),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.get_provider_display()}"


class InvitationCode(models.Model):
    """Invitation code for user registration.

    Tracks invitation codes and their usage limits.
    Supports daily reset mode where used_count resets each day.

    Attributes:
        id (`UUID`):
            Primary key using UUID.
        code (`str`):
            The invitation code string.
        max_uses (`int`):
            Maximum number of times this code can be used (per day if
            daily_reset is True, total otherwise).
        used_count (`int`):
            Number of times this code has been used (resets daily if
            daily_reset is True).
        is_active (`bool`):
            Whether the code is currently active.
        daily_reset (`bool`):
            Whether used_count resets at the start of each day.
        last_reset_date (`date`, optional):
            The date when used_count was last reset.
        created_at (`datetime`):
            When the code was created.
        expires_at (`datetime`, optional):
            When the code expires (null = never expires).
    """

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False
    )
    code = models.CharField(
        max_length=50,
        unique=True,
        verbose_name='Invitation Code'
    )
    max_uses = models.PositiveIntegerField(
        default=100,
        verbose_name='Maximum Uses'
    )
    used_count = models.PositiveIntegerField(
        default=0,
        verbose_name='Used Count'
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name='Is Active'
    )
    daily_reset = models.BooleanField(
        default=False,
        verbose_name='Daily Reset',
        help_text='If True, used_count resets at the start of each day.'
    )
    last_reset_date = models.DateField(
        blank=True,
        null=True,
        verbose_name='Last Reset Date',
        help_text='The date when used_count was last reset.'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name='Expires At'
    )

    class Meta:
        verbose_name = 'Invitation Code'
        verbose_name_plural = 'Invitation Codes'
        indexes = [
            models.Index(fields=['code']),
            models.Index(fields=['is_active']),
        ]

    def __str__(self):
        return f"{self.code} ({self.used_count}/{self.max_uses})"

    def _check_daily_reset(self) -> None:
        """Reset used_count if daily_reset is enabled and date has changed."""
        if not self.daily_reset:
            return
        from django.utils import timezone
        today = timezone.now().date()
        if self.last_reset_date != today:
            self.used_count = 0
            self.last_reset_date = today
            self.save(update_fields=['used_count', 'last_reset_date'])

    @property
    def is_valid(self) -> bool:
        """Check if the code is still valid for use.

        Returns:
            `bool`:
                True if the code can be used, False otherwise.
        """
        from django.utils import timezone

        if not self.is_active:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        self._check_daily_reset()
        if self.used_count >= self.max_uses:
            return False
        return True

    def use(self) -> bool:
        """Increment the used count if valid.

        Returns:
            `bool`:
                True if successfully used, False if invalid.
        """
        if not self.is_valid:
            return False
        self.used_count += 1
        self.save(update_fields=['used_count'])
        return True
