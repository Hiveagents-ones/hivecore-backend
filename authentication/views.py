"""
OAuth authentication views.

Provides views for OAuth authorization and callback handling.
"""
import secrets
import logging
from urllib.parse import urlencode

import requests
from django.conf import settings
from drf_spectacular.utils import extend_schema, extend_schema_view
from django.contrib.auth.models import User
from django.db import transaction
from django.core.cache import cache
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework_simplejwt.tokens import RefreshToken

from .models import SocialAccount
from tenants.models import Tenant, TenantUser
from api.models import Project

logger = logging.getLogger(__name__)

# State expiration time (5 minutes)
STATE_EXPIRATION = 300


class OAuthBaseView(APIView):
    """Base class for OAuth views.

    Provides common functionality for OAuth authorization and callback handling.
    """

    permission_classes = [AllowAny]

    def generate_state(self) -> str:
        """Generate a secure state parameter for CSRF protection.

        Returns:
            `str`:
                A secure random state token.
        """
        state = secrets.token_urlsafe(32)
        cache.set(f"oauth_state:{state}", "valid", STATE_EXPIRATION)
        return state

    def validate_state(self, state: str) -> bool:
        """Validate the state parameter.

        Args:
            state (`str`):
                The state parameter from the callback.

        Returns:
            `bool`:
                True if the state is valid, False otherwise.
        """
        if not state:
            return False
        key = f"oauth_state:{state}"
        if cache.get(key):
            cache.delete(key)
            return True
        return False

    def get_or_create_user(
        self,
        provider: str,
        provider_uid: str,
        user_info: dict
    ) -> tuple:
        """Get existing user or create new user from social account.

        Args:
            provider (`str`):
                The OAuth provider name.
            provider_uid (`str`):
                The unique user ID from the provider.
            user_info (`dict`):
                User information from the provider.

        Returns:
            `tuple`:
                (user, social_account, is_new_user)
        """
        # Check if social account exists
        try:
            social_account = SocialAccount.objects.select_related('user').get(
                provider=provider,
                provider_uid=provider_uid
            )
            return social_account.user, social_account, False
        except SocialAccount.DoesNotExist:
            pass

        # Check for WeChat union_id matching
        union_id = user_info.get('unionid')
        if union_id and provider == SocialAccount.Provider.WECHAT:
            try:
                social_account = SocialAccount.objects.select_related('user').get(
                    provider=provider,
                    union_id=union_id
                )
                # Update provider_uid if different
                if social_account.provider_uid != provider_uid:
                    social_account.provider_uid = provider_uid
                    social_account.save(update_fields=['provider_uid', 'updated_at'])
                return social_account.user, social_account, False
            except SocialAccount.DoesNotExist:
                pass

        # Create new user and social account
        with transaction.atomic():
            # Generate unique username
            base_username = self._get_username_from_info(user_info, provider)
            username = base_username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1

            # Create user
            user = User.objects.create_user(
                username=username,
                email=user_info.get('email') or '',
                first_name=(user_info.get('name') or user_info.get('nickname') or '')[:30],
            )

            # Create social account
            social_account = SocialAccount.objects.create(
                user=user,
                provider=provider,
                provider_uid=provider_uid,
                union_id=union_id,
                extra_data=user_info,
            )

            # Create default tenant for new user
            tenant = Tenant.objects.create(
                name=f"{username}'s Workspace",
                slug=username.lower().replace(' ', '-').replace('_', '-')[:50],
            )
            TenantUser.objects.create(
                tenant=tenant,
                user=user,
                role=TenantUser.Role.OWNER,
            )

            # Initialize wallet for new tenant
            from tenants.wallet import initialize_wallet_for_tenant
            initialize_wallet_for_tenant(tenant)

            # Create default project for new user
            Project.objects.create(
                tenant=tenant,
                name="My First Project",
                description="Welcome to your first project!",
                status=Project.Status.DRAFT,
            )

            logger.info(
                f"Created new user via OAuth: provider={provider}, "
                f"user_id={user.id}, username={username}"
            )

            return user, social_account, True

    def _get_username_from_info(self, user_info: dict, provider: str) -> str:
        """Extract username from user info.

        Args:
            user_info (`dict`):
                User information from the provider.
            provider (`str`):
                The OAuth provider name.

        Returns:
            `str`:
                A suitable username.
        """
        # Try different fields based on provider
        if provider == SocialAccount.Provider.GITHUB:
            return user_info.get('login', 'github_user')
        elif provider == SocialAccount.Provider.WECHAT:
            nickname = user_info.get('nickname', 'wechat_user')
            # WeChat nicknames may contain special characters
            return ''.join(c for c in nickname if c.isalnum() or c == '_')[:30] or 'wechat_user'
        elif provider == SocialAccount.Provider.QQ:
            nickname = user_info.get('nickname', 'qq_user')
            return ''.join(c for c in nickname if c.isalnum() or c == '_')[:30] or 'qq_user'
        return 'user'

    def get_tokens(self, user: User) -> dict:
        """Generate JWT tokens for user.

        Args:
            user (`User`):
                The Django user.

        Returns:
            `dict`:
                Dictionary containing access and refresh tokens.
        """
        refresh = RefreshToken.for_user(user)
        return {
            'access': str(refresh.access_token),
            'refresh': str(refresh),
        }


@extend_schema(tags=["认证"], summary="GitHub 授权跳转", description="获取 GitHub OAuth 授权跳转 URL，返回 auth_url 和 state 参数。")
class GitHubAuthorizeView(OAuthBaseView):
    """Get GitHub OAuth authorization URL."""

    def get(self, request):
        """Get GitHub authorization URL.

        Returns:
            Response with auth_url and state.
        """
        if not settings.GITHUB_CLIENT_ID:
            return Response(
                {'error': 'GitHub OAuth not configured'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        state = self.generate_state()
        params = {
            'client_id': settings.GITHUB_CLIENT_ID,
            'redirect_uri': settings.GITHUB_REDIRECT_URI,
            'scope': 'user:email read:user',
            'state': state,
        }
        auth_url = f"https://github.com/login/oauth/authorize?{urlencode(params)}"

        return Response({
            'auth_url': auth_url,
            'state': state,
        })


@extend_schema(tags=["认证"], summary="GitHub 回调", description="处理 GitHub OAuth 授权回调，用 code 换取 access_token，返回 JWT 令牌和用户信息。")
class GitHubCallbackView(OAuthBaseView):
    """Handle GitHub OAuth callback."""

    def get(self, request):
        """Handle GitHub OAuth callback.

        Exchanges authorization code for access token and creates/retrieves user.

        Returns:
            Response with JWT tokens and user info.
        """
        code = request.query_params.get('code')
        state = request.query_params.get('state')

        if not code:
            return Response(
                {'error': 'Authorization code not provided'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not self.validate_state(state):
            return Response(
                {'error': 'Invalid or expired state parameter'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # Exchange code for access token
            token_response = requests.post(
                'https://github.com/login/oauth/access_token',
                data={
                    'client_id': settings.GITHUB_CLIENT_ID,
                    'client_secret': settings.GITHUB_CLIENT_SECRET,
                    'code': code,
                    'redirect_uri': settings.GITHUB_REDIRECT_URI,
                },
                headers={'Accept': 'application/json'},
                timeout=10,
            )
            token_data = token_response.json()

            if 'error' in token_data:
                logger.warning(f"GitHub token exchange failed: {token_data}")
                return Response(
                    {'error': token_data.get('error_description', 'Token exchange failed')},
                    status=status.HTTP_400_BAD_REQUEST
                )

            access_token = token_data['access_token']

            # Get user info
            user_response = requests.get(
                'https://api.github.com/user',
                headers={
                    'Authorization': f'Bearer {access_token}',
                    'Accept': 'application/json',
                },
                timeout=10,
            )
            user_info = user_response.json()

            # Get or create user
            user, social_account, is_new = self.get_or_create_user(
                provider=SocialAccount.Provider.GITHUB,
                provider_uid=str(user_info['id']),
                user_info=user_info,
            )

            # Update access token
            social_account.access_token = access_token
            social_account.save(update_fields=['access_token', 'updated_at'])

            # Generate JWT tokens
            tokens = self.get_tokens(user)

            return Response({
                'tokens': tokens,
                'user': {
                    'id': user.id,
                    'username': user.username,
                    'email': user.email,
                },
                'is_new_user': is_new,
            })

        except requests.RequestException as e:
            logger.error(f"GitHub OAuth request failed: {e}")
            return Response(
                {'error': 'Failed to communicate with GitHub'},
                status=status.HTTP_502_BAD_GATEWAY
            )
        except Exception as e:
            logger.exception(f"GitHub OAuth unexpected error: {e}")
            return Response(
                {'error': f'Internal server error: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


@extend_schema(tags=["认证"], summary="微信授权跳转", description="获取微信网页授权跳转 URL，返回 auth_url 和 state 参数。")
class WeChatAuthorizeView(OAuthBaseView):
    """Get WeChat OAuth authorization URL."""

    def get(self, request):
        """Get WeChat authorization URL.

        Returns:
            Response with auth_url and state.
        """
        if not settings.WECHAT_APP_ID:
            return Response(
                {'error': 'WeChat OAuth not configured'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        state = self.generate_state()
        params = {
            'appid': settings.WECHAT_APP_ID,
            'redirect_uri': settings.WECHAT_REDIRECT_URI,
            'response_type': 'code',
            'scope': 'snsapi_login',
            'state': state,
        }
        auth_url = f"https://open.weixin.qq.com/connect/qrconnect?{urlencode(params)}#wechat_redirect"

        return Response({
            'auth_url': auth_url,
            'state': state,
        })


@extend_schema(tags=["认证"], summary="微信回调", description="处理微信 OAuth 授权回调，用 code 换取 access_token，返回 JWT 令牌和用户信息。")
class WeChatCallbackView(OAuthBaseView):
    """Handle WeChat OAuth callback."""

    def get(self, request):
        """Handle WeChat OAuth callback.

        Exchanges authorization code for access token and creates/retrieves user.

        Returns:
            Response with JWT tokens and user info.
        """
        code = request.query_params.get('code')
        state = request.query_params.get('state')

        if not code:
            return Response(
                {'error': 'Authorization code not provided'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not self.validate_state(state):
            return Response(
                {'error': 'Invalid or expired state parameter'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # Exchange code for access token
            token_response = requests.get(
                'https://api.weixin.qq.com/sns/oauth2/access_token',
                params={
                    'appid': settings.WECHAT_APP_ID,
                    'secret': settings.WECHAT_APP_SECRET,
                    'code': code,
                    'grant_type': 'authorization_code',
                },
                timeout=10,
            )
            token_data = token_response.json()

            if 'errcode' in token_data:
                logger.warning(f"WeChat token exchange failed: {token_data}")
                return Response(
                    {'error': token_data.get('errmsg', 'Token exchange failed')},
                    status=status.HTTP_400_BAD_REQUEST
                )

            access_token = token_data['access_token']
            openid = token_data['openid']
            unionid = token_data.get('unionid')

            # Get user info
            user_response = requests.get(
                'https://api.weixin.qq.com/sns/userinfo',
                params={
                    'access_token': access_token,
                    'openid': openid,
                },
                timeout=10,
            )
            user_info = user_response.json()
            user_info['unionid'] = unionid

            # Use unionid if available, otherwise openid
            provider_uid = unionid or openid

            # Get or create user
            user, social_account, is_new = self.get_or_create_user(
                provider=SocialAccount.Provider.WECHAT,
                provider_uid=provider_uid,
                user_info=user_info,
            )

            # Update tokens
            social_account.access_token = access_token
            social_account.refresh_token = token_data.get('refresh_token')
            social_account.save(update_fields=['access_token', 'refresh_token', 'updated_at'])

            tokens = self.get_tokens(user)

            return Response({
                'tokens': tokens,
                'user': {
                    'id': user.id,
                    'username': user.username,
                },
                'is_new_user': is_new,
            })

        except requests.RequestException as e:
            logger.error(f"WeChat OAuth request failed: {e}")
            return Response(
                {'error': 'Failed to communicate with WeChat'},
                status=status.HTTP_502_BAD_GATEWAY
            )


@extend_schema(tags=["认证"], summary="QQ 授权跳转", description="获取 QQ OAuth 授权跳转 URL，返回 auth_url 和 state 参数。")
class QQAuthorizeView(OAuthBaseView):
    """Get QQ OAuth authorization URL."""

    def get(self, request):
        """Get QQ authorization URL.

        Returns:
            Response with auth_url and state.
        """
        if not settings.QQ_APP_ID:
            return Response(
                {'error': 'QQ OAuth not configured'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        state = self.generate_state()
        params = {
            'client_id': settings.QQ_APP_ID,
            'redirect_uri': settings.QQ_REDIRECT_URI,
            'response_type': 'code',
            'scope': 'get_user_info',
            'state': state,
        }
        auth_url = f"https://graph.qq.com/oauth2.0/authorize?{urlencode(params)}"

        return Response({
            'auth_url': auth_url,
            'state': state,
        })


@extend_schema(tags=["认证"], summary="QQ 回调", description="处理 QQ OAuth 授权回调，用 code 换取 access_token，返回 JWT 令牌和用户信息。")
class QQCallbackView(OAuthBaseView):
    """Handle QQ OAuth callback."""

    def get(self, request):
        """Handle QQ OAuth callback.

        Exchanges authorization code for access token and creates/retrieves user.

        Returns:
            Response with JWT tokens and user info.
        """
        code = request.query_params.get('code')
        state = request.query_params.get('state')

        if not code:
            return Response(
                {'error': 'Authorization code not provided'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not self.validate_state(state):
            return Response(
                {'error': 'Invalid or expired state parameter'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            # Exchange code for access token
            token_response = requests.get(
                'https://graph.qq.com/oauth2.0/token',
                params={
                    'client_id': settings.QQ_APP_ID,
                    'client_secret': settings.QQ_APP_SECRET,
                    'code': code,
                    'redirect_uri': settings.QQ_REDIRECT_URI,
                    'grant_type': 'authorization_code',
                    'fmt': 'json',
                },
                timeout=10,
            )
            token_data = token_response.json()

            if 'error' in token_data:
                logger.warning(f"QQ token exchange failed: {token_data}")
                return Response(
                    {'error': token_data.get('error_description', 'Token exchange failed')},
                    status=status.HTTP_400_BAD_REQUEST
                )

            access_token = token_data['access_token']

            # Get OpenID
            openid_response = requests.get(
                'https://graph.qq.com/oauth2.0/me',
                params={
                    'access_token': access_token,
                    'fmt': 'json',
                },
                timeout=10,
            )
            openid_data = openid_response.json()
            openid = openid_data['openid']

            # Get user info
            user_response = requests.get(
                'https://graph.qq.com/user/get_user_info',
                params={
                    'access_token': access_token,
                    'oauth_consumer_key': settings.QQ_APP_ID,
                    'openid': openid,
                },
                timeout=10,
            )
            user_info = user_response.json()
            user_info['openid'] = openid

            # Get or create user
            user, social_account, is_new = self.get_or_create_user(
                provider=SocialAccount.Provider.QQ,
                provider_uid=openid,
                user_info=user_info,
            )

            # Update access token
            social_account.access_token = access_token
            social_account.save(update_fields=['access_token', 'updated_at'])

            tokens = self.get_tokens(user)

            return Response({
                'tokens': tokens,
                'user': {
                    'id': user.id,
                    'username': user.username,
                },
                'is_new_user': is_new,
            })

        except requests.RequestException as e:
            logger.error(f"QQ OAuth request failed: {e}")
            return Response(
                {'error': 'Failed to communicate with QQ'},
                status=status.HTTP_502_BAD_GATEWAY
            )


@extend_schema_view(
    get=extend_schema(tags=["认证"], summary="获取当前用户信息", description="返回当前登录用户的个人信息，包括昵称、头像、邮箱、手机号等。"),
    patch=extend_schema(tags=["认证"], summary="更新当前用户信息", description="更新当前登录用户的昵称或头像 URL（头像需先通过上传接口获取 URL）。"),
)
class UserProfileView(APIView):
    """Get and update current user profile.

    GET /api/v1/auth/oauth/me/
    PATCH /api/v1/auth/oauth/me/
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Get current user profile.

        Returns:
            User profile information including avatar URL.
        """
        user = request.user

        # Check for custom uploaded avatar first (stored in last_name field)
        avatar_url = None
        if user.last_name and user.last_name.startswith('http'):
            avatar_url = user.last_name

        # If no custom avatar, try to get from social account
        if not avatar_url:
            social_accounts = SocialAccount.objects.filter(user=user)
            for account in social_accounts:
                extra_data = account.extra_data or {}
                # Try different avatar fields based on provider
                if account.provider == SocialAccount.Provider.GITHUB:
                    avatar_url = extra_data.get('avatar_url')
                elif account.provider == SocialAccount.Provider.WECHAT:
                    avatar_url = extra_data.get('headimgurl')
                elif account.provider == SocialAccount.Provider.QQ:
                    avatar_url = extra_data.get('figureurl_qq_2') or extra_data.get('figureurl_qq_1')
                if avatar_url:
                    break

        # Get phone from social account or username pattern
        phone = None
        if user.username.startswith('phone_'):
            phone = user.username.replace('phone_', '')

        return Response({
            'id': user.id,
            'username': user.username,
            'email': user.email or None,
            'phone': phone,
            'nickname': user.first_name or user.username,
            'avatar': avatar_url,
            'dateJoined': user.date_joined.isoformat(),
        })

    def patch(self, request):
        """Update current user profile.

        Args:
            nickname: New nickname (stored in first_name)
            avatar: New avatar URL (after S3 upload)

        Returns:
            Updated user profile.
        """
        user = request.user
        updated = False

        # Update nickname
        nickname = request.data.get('nickname')
        if nickname is not None:
            user.first_name = nickname[:30]  # Django first_name max length is 30
            updated = True

        # Update avatar URL (stored in a custom way - we'll use last_name field temporarily)
        # In production, you'd want a proper UserProfile model
        avatar = request.data.get('avatar')
        if avatar is not None:
            user.last_name = avatar[:150]  # Store avatar URL in last_name (max 150)
            updated = True

        if updated:
            user.save()
            logger.info(f"Updated user profile: user_id={user.id}")

        # Return updated profile
        return self.get(request)


@extend_schema(tags=["认证"], summary="上传头像", description="为当前用户生成头像上传的预签名 URL，前端通过该 URL 直接 PUT 上传至 S3，完成后将返回的 avatarUrl 更新到用户信息。")
class AvatarUploadView(APIView):
    """Generate presigned URL for avatar upload.

    POST /api/v1/auth/oauth/avatar/
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        """Generate presigned URL for uploading avatar to S3.

        Args:
            filename: Original filename
            contentType: MIME type (e.g., image/jpeg, image/png)

        Returns:
            uploadUrl: Presigned URL for PUT request
            avatarUrl: Final avatar URL after upload
            key: S3 key for the file
        """
        from api.services.s3_upload import (
            generate_avatar_key,
            generate_presigned_upload_url,
            get_file_url,
            _is_s3_enabled,
        )

        filename = request.data.get('filename', 'avatar.jpg')
        content_type = request.data.get('contentType', 'image/jpeg')

        # Validate content type
        allowed_types = ['image/jpeg', 'image/png', 'image/gif', 'image/webp']
        if content_type not in allowed_types:
            return Response(
                {'error': f'不支持的图片格式，允许: {", ".join(allowed_types)}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not _is_s3_enabled():
            return Response(
                {'error': 'S3存储未启用'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        # Generate S3 key and presigned URL
        s3_key = generate_avatar_key(request.user.id, filename)
        upload_url = generate_presigned_upload_url(s3_key, content_type)

        if not upload_url:
            return Response(
                {'error': '生成上传URL失败'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # Get the final URL for the avatar
        avatar_url = get_file_url(s3_key)

        return Response({
            'uploadUrl': upload_url,
            'avatarUrl': avatar_url,
            'key': s3_key,
        })


@extend_schema(tags=["认证"], summary="已绑定账号列表", description="返回当前用户已绑定的所有第三方社交账号（GitHub、微信、QQ 等）列表。")
class SocialAccountListView(APIView):
    """List user's bound social accounts."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Get list of social accounts bound to current user.

        Returns:
            List of social account info.
        """
        accounts = SocialAccount.objects.filter(user=request.user)
        data = [
            {
                'provider': account.provider,
                'provider_name': account.get_provider_display(),
                'created_at': account.created_at.isoformat(),
            }
            for account in accounts
        ]
        return Response(data)


@extend_schema(tags=["认证"], summary="解绑第三方账号", description="解除当前用户与指定第三方平台账号（provider）的绑定关系。若该账号是唯一登录方式，解绑将被拒绝。")
class SocialAccountUnbindView(APIView):
    """Unbind social account from user."""

    permission_classes = [IsAuthenticated]

    def delete(self, request, provider):
        """Unbind a social account.

        Args:
            provider: The OAuth provider to unbind.

        Returns:
            Success message or error.
        """
        # Check if this is the only login method
        social_count = SocialAccount.objects.filter(user=request.user).count()
        has_password = request.user.has_usable_password()

        if social_count <= 1 and not has_password:
            return Response(
                {'error': 'Cannot unbind the only login method'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            account = SocialAccount.objects.get(
                user=request.user,
                provider=provider,
            )
            account.delete()
            logger.info(
                f"Unbound social account: provider={provider}, "
                f"user_id={request.user.id}"
            )
            return Response({'message': 'Account unbound successfully'})
        except SocialAccount.DoesNotExist:
            return Response(
                {'error': 'Social account not found'},
                status=status.HTTP_404_NOT_FOUND
            )


@extend_schema(tags=["认证"], summary="手机号登录", description="使用手机号和短信验证码登录或注册。新用户需提供有效邀请码，登录成功后返回 JWT 令牌和用户信息。")
class PhoneLoginView(APIView):
    """Phone number + verification code login.

    POST /api/v1/auth/phone/login/
    """

    permission_classes = [AllowAny]

    def post(self, request):
        """Login with phone number and verification code.

        Args:
            phone: Phone number (required)
            verificationCode: Verification code (required)
            invitationCode: Invitation code (optional)

        Returns:
            JWT tokens and user info on success.
        """
        from .services import SmsVerificationService

        phone = request.data.get('phone', '').strip()
        # 支持前端发送的 verificationCode 参数
        verification_code = request.data.get('verificationCode', '').strip()
        # 兼容旧的 code 参数名
        if not verification_code:
            verification_code = request.data.get('code', '').strip()
        # 邀请码（可选）
        invitation_code = request.data.get('invitationCode', '').strip()

        # Validate input
        if not phone or not verification_code:
            return Response(
                {'error': '请填写手机号和验证码'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate phone format (Chinese mobile)
        import re
        if not re.match(r'^1[3-9]\d{9}$', phone):
            return Response(
                {'error': '请输入正确的手机号码'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Verify code
        if not SmsVerificationService.verify_code(phone, verification_code):
            return Response(
                {'error': '验证码错误或已过期'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Check if user already exists
        username = f'phone_{phone}'
        user_exists = User.objects.filter(username=username).exists()

        # Validate invitation code only for new users
        invitation_code_obj = None
        if not user_exists:
            from .models import InvitationCode
            try:
                invitation_code_obj = InvitationCode.objects.get(code=invitation_code)
                if not invitation_code_obj.is_valid:
                    return Response(
                        {'error': '邀请码已失效或已达到使用上限'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            except InvitationCode.DoesNotExist:
                return Response(
                    {'error': '邀请码无效，请输入正确的邀请码'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Get or create user by phone
        user, is_new = User.objects.get_or_create(
            username=username,
            defaults={
                'first_name': phone[-4:],  # 用手机号后4位作为昵称
            }
        )

        # Increment invitation code usage for new users
        if is_new and invitation_code_obj:
            invitation_code_obj.use()

        # Create tenant and project for new user
        if is_new:
            with transaction.atomic():
                # 生成唯一的 slug
                base_slug = f'phone-{phone}'
                slug = base_slug
                counter = 1
                while Tenant.objects.filter(slug=slug).exists():
                    slug = f'{base_slug}-{counter}'
                    counter += 1

                tenant = Tenant.objects.create(
                    name=f'{phone}的工作空间',
                    slug=slug,
                )
                TenantUser.objects.create(
                    tenant=tenant,
                    user=user,
                    role=TenantUser.Role.OWNER,
                )

                # Initialize wallet for new tenant
                from tenants.wallet import initialize_wallet_for_tenant
                initialize_wallet_for_tenant(tenant)

                Project.objects.create(
                    tenant=tenant,
                    name='默认项目',
                    description='自动创建的默认项目',
                )
            logger.info(f"Created new user via phone login: {phone[:3]}***{phone[-4:]}")

        # Generate JWT tokens
        refresh = RefreshToken.for_user(user)
        tokens = {
            'access': str(refresh.access_token),
            'refresh': str(refresh),
        }

        return Response({
            'tokens': tokens,
            'user': {
                'id': user.id,
                'username': user.username,
                'phone': phone,
            },
            'is_new_user': is_new,
        })


@extend_schema(tags=["认证"], summary="发送短信验证码", description="向指定手机号发送短信验证码，支持频率限制（同一号码冷却期内禁止重发）。")
class SendVerificationCodeView(APIView):
    """Send verification code to phone.

    POST /api/v1/auth/phone/send-code/
    """

    permission_classes = [AllowAny]

    def post(self, request):
        """Send verification code to phone number.

        Args:
            phone: Phone number (required)

        Returns:
            Success message.
        """
        from .services import SmsVerificationService

        phone = request.data.get('phone', '').strip()

        # Validate phone format
        import re
        if not phone or not re.match(r'^1[3-9]\d{9}$', phone):
            return Response(
                {'error': '请输入正确的手机号码'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check rate limit
        can_send, remaining = SmsVerificationService.can_send_code(phone)
        if not can_send:
            return Response(
                {'error': f'请等待 {remaining} 秒后再发送'},
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )

        # Generate and store code
        code = SmsVerificationService.generate_code()
        SmsVerificationService.store_code(phone, code)

        # Send SMS (best effort - code is already stored)
        SmsVerificationService.send_verification_sms(phone, code)

        return Response({'message': '验证码已发送到您的手机'})


@extend_schema(tags=["认证"], summary="发送邮箱验证码", description="向指定邮箱发送验证码，支持频率限制（同一邮箱冷却期内禁止重发）。")
class SendEmailCodeView(APIView):
    """Send verification code to email.

    POST /api/v1/auth/oauth/email/send-code/
    """

    permission_classes = [AllowAny]

    def post(self, request):
        """Send verification code to email address.

        Args:
            email: Email address (required)

        Returns:
            Success message or error.
        """
        from .services import EmailVerificationService

        email = request.data.get('email', '').strip().lower()

        # Validate email format
        import re
        email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
        if not email or not re.match(email_pattern, email):
            return Response(
                {'error': '请输入正确的邮箱地址'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check rate limit
        can_send, remaining = EmailVerificationService.can_send_code(email)
        if not can_send:
            return Response(
                {'error': f'请等待 {remaining} 秒后再发送'},
                status=status.HTTP_429_TOO_MANY_REQUESTS
            )

        # Generate and store code
        code = EmailVerificationService.generate_code()
        EmailVerificationService.store_code(email, code)

        # Send email (best effort - code is already stored)
        EmailVerificationService.send_verification_email(email, code)

        return Response({'message': '验证码已发送到您的邮箱'})


@extend_schema(tags=["认证"], summary="邮箱登录", description="使用邮箱和验证码登录或注册。新用户需提供有效邀请码，登录成功后返回 JWT 令牌和用户信息。")
class EmailLoginView(APIView):
    """Email + verification code login.

    POST /api/v1/auth/oauth/email/login/
    """

    permission_classes = [AllowAny]

    def post(self, request):
        """Login with email and verification code.

        Args:
            email: Email address (required)
            verificationCode: Verification code (required)
            invitationCode: Invitation code (optional)

        Returns:
            JWT tokens and user info on success.
        """
        from .services import EmailVerificationService

        email = request.data.get('email', '').strip().lower()
        verification_code = request.data.get('verificationCode', '').strip()
        # Backwards compatibility
        if not verification_code:
            verification_code = request.data.get('code', '').strip()
        invitation_code = request.data.get('invitationCode', '').strip()

        # Validate input
        if not email or not verification_code:
            return Response(
                {'error': '请填写邮箱和验证码'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate email format
        import re
        email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
        if not re.match(email_pattern, email):
            return Response(
                {'error': '请输入正确的邮箱地址'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Verify code
        if not EmailVerificationService.verify_code(email, verification_code):
            return Response(
                {'error': '验证码错误或已过期'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        # Check if user with this email already exists
        invitation_code_obj = None
        try:
            user = User.objects.get(email=email)
            is_new = False
        except User.DoesNotExist:
            # Validate invitation code only for new users
            from .models import InvitationCode
            try:
                invitation_code_obj = InvitationCode.objects.get(code=invitation_code)
                if not invitation_code_obj.is_valid:
                    return Response(
                        {'error': '邀请码已失效或已达到使用上限'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            except InvitationCode.DoesNotExist:
                return Response(
                    {'error': '邀请码无效，请输入正确的邀请码'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Generate username from email prefix
            base_username = email.split('@')[0][:30]
            username = base_username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f'{base_username[:25]}_{counter}'
                counter += 1

            # Create new user
            user = User.objects.create_user(
                username=username,
                email=email,
                first_name=base_username[:30],
            )
            is_new = True

        # Increment invitation code usage and create tenant for new user
        if is_new:
            if invitation_code_obj:
                invitation_code_obj.use()
            with transaction.atomic():
                # Generate unique slug
                base_slug = f'email-{email.replace("@", "-at-").replace(".", "-")}'[:50]
                slug = base_slug
                counter = 1
                while Tenant.objects.filter(slug=slug).exists():
                    slug = f'{base_slug[:45]}-{counter}'
                    counter += 1

                tenant = Tenant.objects.create(
                    name=f'{email}的工作空间',
                    slug=slug,
                )
                TenantUser.objects.create(
                    tenant=tenant,
                    user=user,
                    role=TenantUser.Role.OWNER,
                )

                # Initialize wallet for new tenant
                from tenants.wallet import initialize_wallet_for_tenant
                initialize_wallet_for_tenant(tenant)

                Project.objects.create(
                    tenant=tenant,
                    name='默认项目',
                    description='自动创建的默认项目',
                )
            logger.info(f"Created new user via email login: {email[:3]}***")

        # Generate JWT tokens
        refresh = RefreshToken.for_user(user)
        tokens = {
            'access': str(refresh.access_token),
            'refresh': str(refresh),
        }

        return Response({
            'tokens': tokens,
            'user': {
                'id': user.id,
                'username': user.username,
                'email': email,
            },
            'is_new_user': is_new,
        })


# ============================================================
# v115-4a: Internal service token refresh endpoint
# ============================================================

class InternalTokenRefreshView(APIView):
    """v115-4a: Refresh an internal_service token that is expired but still
    within ``REFRESH_GRACE`` window (default 24h).

    Purpose: long-running rounds (e.g. v112 ran 24h+) whose token expires at
    the 2h MAX_AGE can re-authenticate within the 24h grace window to receive
    a fresh 2h token.

    The request must carry the expired (but grace-valid) Bearer token.
    ``InternalServiceTokenAuthentication`` detects the ``/tokens/refresh``
    path and sets ``request._token_expired = True`` instead of raising 401.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        """Issue a new internal service token."""
        auth = getattr(request, "_internal_service_auth", None)
        if not auth:
            return Response(
                {"error": "Not an internal service request"},
                status=403,
            )

        # Lazy import to avoid circular dependency
        from orchestration.tasks import _generate_internal_token

        tenant = auth.get("tenant")
        tenant_id = str(tenant.id) if tenant else str(auth.get("tenant_id", ""))
        execution_round_id = auth.get("execution_round_id", "")

        new_token = _generate_internal_token(
            execution_round_id=execution_round_id,
            tenant_id=tenant_id,
        )
        return Response({
            "token": new_token,
            "max_age": 7200,
        })
