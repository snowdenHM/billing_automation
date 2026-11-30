# apps/users/serializers.py

import re
from typing import Optional

from django.contrib.auth import get_user_model
from django.db import transaction
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.http import urlsafe_base64_decode

from rest_framework import serializers, status as http_status
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.tokens import RefreshToken

from drf_spectacular.utils import extend_schema_field, OpenApiTypes

from apps.common.recaptcha import ReCaptchaField
from apps.organizations.models import Organization, OrgMembership
from apps.organizations.services import provision_organization

User = get_user_model()

# 2-digit state code + 13 alphanumerics (PAN + entity + checksum).
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z0-9]{13}$")


# -------------------- Organization info nested under User --------------------

class OrganizationInfoSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        # Correction 8: the profile page edits the company name and GST
        # number, and it reads them from here. ``unique_name`` was
        # already being rendered on that page against a payload that
        # never carried it.
        fields = ["id", "name", "unique_name", "slug", "status", "gst_number", "role"]
        # Avoid component-name collisions in OpenAPI
        ref_name = "OrganizationInfo"

    @extend_schema_field(OpenApiTypes.STR)
    def get_role(self, obj) -> Optional[str]:
        """
        Returns the calling user's role within this organization.
        Safe even if 'request' wasn't provided in context.
        """
        request = self.context.get("request")
        user = getattr(request, "user", None) or self.context.get("user")
        if not user or not getattr(user, "is_authenticated", False):
            return None

        # Check if we have prefetched active_memberships
        if hasattr(user, 'active_memberships'):
            for membership in user.active_memberships:
                if membership.organization_id == obj.id:
                    return membership.role
            return None

        # Fallback to database query
        membership = obj.memberships.filter(user=user, is_active=True).only("role").first()
        return membership.role if membership else None


class UserSerializer(serializers.ModelSerializer):
    organizations = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()
    is_support_agent = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id", "email", "first_name", "last_name", "full_name",
            "phone_number", "bio", "profile_image", "email_verified",
            "last_active", "notification_preferences",
            "is_active", "is_staff", "is_superuser", "is_support_agent",
            "organizations", "date_joined"
        ]
        read_only_fields = [
            "id", "is_active", "is_staff", "is_superuser", "is_support_agent",
            "date_joined", "email_verified", "last_active"
        ]

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_is_support_agent(self, obj) -> bool:
        """Staff AND an active SupportAgent row — the same two-part test
        the desk endpoints apply.

        The interface was gating on ``is_staff`` alone, which is not what
        the backend means by an agent. Every staff user without a
        SupportAgent row therefore polled the desk endpoints from every
        page and collected a 403 each time — visible on an ordinary
        client's dashboard. One flag, one definition, both sides.
        """
        agent = getattr(obj, "support_agent", None)
        return bool(obj.is_staff and agent and agent.is_active)

    @extend_schema_field(OpenApiTypes.STR)
    def get_full_name(self, obj) -> str:
        """Return the user's full name."""
        return obj.get_full_name()

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_organizations(self, user) -> list:
        """
        List orgs where this user has an active membership.
        Optimized to use prefetched data when available.
        """
        # Check if we have prefetched active_memberships
        if hasattr(user, 'active_memberships'):
            orgs = [membership.organization for membership in user.active_memberships]
            # Pass through the same context so get_role() can see request/user
            return OrganizationInfoSerializer(orgs, many=True, context=self.context).data

        # Fallback to database query
        qs = (
            Organization.objects
            .filter(memberships__user=user, memberships__is_active=True)
            .only("id", "name", "unique_name", "slug", "status", "gst_number")
            .distinct()
        )
        # Pass through the same context so get_role() can see request/user
        return OrganizationInfoSerializer(qs, many=True, context=self.context).data


# -------------------- Auth & account flows --------------------

class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    confirm_password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    # Signup is unauthenticated, so it needs the same bot gate as the
    # public demo form. Verified against Google before anything else in
    # this serializer runs.
    recaptcha_token = ReCaptchaField()

    # Correction 56: signup-form organisation details (all optional here so
    # older clients keep working). GST No. is validated when given.
    organization_name = serializers.CharField(
        source="signup_organization_name", max_length=255,
        required=False, allow_blank=True, default="",
    )
    organization_gst_number = serializers.CharField(
        source="signup_organization_gst", max_length=15,
        required=False, allow_blank=True, default="",
    )
    designation = serializers.CharField(
        source="signup_designation", max_length=50,
        required=False, allow_blank=True, default="",
    )
    accounting_software = serializers.CharField(
        source="signup_accounting_software", max_length=50,
        required=False, allow_blank=True, default="",
    )

    class Meta:
        model = User
        fields = [
            "email", "password", "confirm_password", "first_name", "last_name", "phone_number",
            "organization_name", "organization_gst_number", "designation", "accounting_software",
            "recaptcha_token",
        ]
        extra_kwargs = {
            'email': {'required': True},
            'first_name': {'required': True},
            'last_name': {'required': True},
        }

    def validate(self, attrs):
        # Validate that passwords match
        if attrs.get('password') != attrs.get('confirm_password'):
            raise serializers.ValidationError({"confirm_password": "Password fields didn't match."})
        return attrs

    def validate_password(self, value):
        validate_password(value)
        return value

    def validate_email(self, value):
        # Check if email already exists
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("This email address is already in use.")
        return value.lower()  # Normalize to lowercase

    def validate_organization_gst_number(self, value):
        value = (value or "").strip().upper()
        if value and not GSTIN_RE.match(value):
            raise serializers.ValidationError(
                "Enter a valid 15-character GST No. (e.g. 22AAAAA0000A1Z5)."
            )
        return value

    def create(self, validated_data):
        # Remove confirm_password from the data
        validated_data.pop('confirm_password', None)
        # The captcha token is proof-of-human, not a User field.
        validated_data.pop('recaptcha_token', None)
        # Let create_user handle hashing & defaults
        password = validated_data.pop("password")
        # Correction 57: self-registered accounts must verify their email.
        validated_data["email_verification_required"] = True

        # User and workspace are created together. Previously only the User
        # row was written: the organisation name, GSTIN and accounting
        # software from the form were parked in ``signup_*`` text columns and
        # nothing was done with them. No Organization, no membership — so the
        # new account signed in to an empty Clients list (that page lists
        # organisations the user has an ACTIVE MEMBERSHIP in) with nowhere to
        # upload a bill.
        #
        # Atomic: an account whose workspace failed to materialise is worse
        # than a signup the user can simply retry.
        with transaction.atomic():
            user = User.objects.create_user(password=password, **validated_data)

            provision_organization(
                user,
                name=validated_data.get("signup_organization_name", ""),
                gst_number=validated_data.get("signup_organization_gst", ""),
                accounting_software=validated_data.get(
                    "signup_accounting_software", "",
                ),
            )

        return user


class EmailNotVerified(APIException):
    """Login refused until the signup email is verified (Correction 57)."""

    status_code = http_status.HTTP_403_FORBIDDEN
    default_code = "email_not_verified"
    default_detail = "Please verify your email address before logging in."


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, style={'input_type': 'password'})

    def validate(self, attrs):
        email = attrs.get("email")
        password = attrs.get("password")

        if not email or not password:
            raise serializers.ValidationError("Please provide both email and password.")

        try:
            user = User.objects.get(email__iexact=email)
        except User.DoesNotExist:
            raise serializers.ValidationError("Invalid email or password")

        if not user.is_active:
            raise serializers.ValidationError("This account is inactive.")

        if not user.check_password(password):
            raise serializers.ValidationError("Invalid email or password")

        # Correction 57 — only for accounts created via public signup.
        if user.email_verification_required and not user.email_verified:
            raise EmailNotVerified(detail={
                "code": "email_not_verified",
                "message": (
                    "Please verify your email address before logging in. "
                    "Check your inbox for the verification link."
                ),
                "email": user.email,
            })

        # Update last active timestamp
        user.update_last_active()

        refresh = RefreshToken.for_user(user)
        return {
            "refresh": str(refresh),
            "access": str(refresh.access_token),
            "user": UserSerializer(user, context=self.context).data,
        }


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uidb64 = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    confirm_password = serializers.CharField(write_only=True, style={'input_type': 'password'})

    def validate(self, attrs):
        uidb64 = attrs.get("uidb64")
        token = attrs.get("token")
        new_password = attrs.get("new_password")
        confirm_password = attrs.get("confirm_password")

        # Validate password matching
        if new_password != confirm_password:
            raise serializers.ValidationError({"confirm_password": "Password fields didn't match."})

        try:
            uid = urlsafe_base64_decode(uidb64).decode()
            user = User.objects.get(pk=uid)
        except Exception:  # noqa: BLE001
            raise serializers.ValidationError("Invalid reset link")

        if not PasswordResetTokenGenerator().check_token(user, token):
            raise serializers.ValidationError("Invalid or expired reset token")

        attrs["user_obj"] = user
        return attrs

    def validate_new_password(self, value):
        validate_password(value)
        return value


class ChangePasswordSerializer(serializers.Serializer):
    """Serializer for password change endpoint."""
    old_password = serializers.CharField(write_only=True, required=True, style={'input_type': 'password'})
    new_password = serializers.CharField(write_only=True, required=True, style={'input_type': 'password'})
    confirm_password = serializers.CharField(write_only=True, required=True, style={'input_type': 'password'})

    def validate_old_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError("Incorrect old password.")
        return value

    def validate_new_password(self, value):
        validate_password(value)
        return value

    def validate(self, attrs):
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError({'confirm_password': "Password fields didn't match."})
        return attrs


class RefreshTokenSerializer(serializers.Serializer):
    """Serializer for refreshing JWT access tokens."""
    refresh = serializers.CharField()

    def validate(self, attrs):
        refresh_token = attrs.get("refresh")

        try:
            # Validate the refresh token
            refresh = RefreshToken(refresh_token)

            # Get the user from the token
            user_id = refresh.payload.get('user_id')
            user = User.objects.get(id=user_id)

            # Check if user is still active
            if not user.is_active:
                raise serializers.ValidationError("User account is inactive.")

            # Update last active timestamp
            user.update_last_active()

            # Generate new access token from the existing refresh token
            # (don't create a new refresh token to avoid race conditions
            # when multiple requests refresh concurrently)
            return {
                "access": str(refresh.access_token),
                "refresh": refresh_token,
                "user": UserSerializer(user, context=self.context).data,
            }

        except Exception as e:
            raise serializers.ValidationError("Invalid or expired refresh token.")
