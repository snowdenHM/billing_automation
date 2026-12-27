"""
Shared permission classes used across the project.
"""
import logging

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission, SAFE_METHODS, IsAuthenticated

from apps.organizations.models import OrgMembership

logger = logging.getLogger(__name__)


def assert_org_access(user, organization, *, admin_only: bool = False) -> None:
    """Raise PermissionDenied unless *user* may access *organization*.

    Centralizes the previously-duplicated `is_staff OR membership.exists()`
    pattern that lived in every organizations view.

    - Superusers and staff always pass.
    - Otherwise the user must have an active OrgMembership.
    - When ``admin_only`` is set, the membership must have the ADMIN role.
    """
    if not user or not user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    if user.is_superuser or user.is_staff:
        return
    qs = organization.memberships.filter(user=user, is_active=True)
    if admin_only:
        qs = qs.filter(role=OrgMembership.ADMIN)
    if not qs.exists():
        raise PermissionDenied(
            "You don't have permission to access this organization."
            if not admin_only
            else "You must be an organization admin to perform this action."
        )


class IsSuperAdmin(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_superuser)


class IsSelfOrAdmin(BasePermission):
    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        return getattr(obj, "id", None) == getattr(request.user, "id", None)

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)


class IsOrgAdmin(BasePermission):
    """
    Permission class to check that the user is an admin of the SPECIFIC
    organization referenced in the URL (``org_id`` view kwarg).

    Previously this checked "is admin of any organization" — an admin of
    Org A could pass this permission even on Org B's endpoints, defeating
    per-org isolation. The IDOR guard in
    ``get_organization_from_request`` closes the read hole, but for
    write endpoints (upload, verify, sync, etc.) this permission is the
    first line of defence and must be scoped to the URL org.

    Fallback: if no ``org_id`` kwarg is present (endpoints not scoped by
    URL), keep the old "any-org admin" behaviour so shared
    account-wide endpoints don't accidentally break.
    """
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or user.is_staff:
            return True

        org_id = None
        if hasattr(view, "kwargs") and isinstance(view.kwargs, dict):
            org_id = view.kwargs.get("org_id")

        base_qs = OrgMembership.objects.filter(
            user=user,
            role=OrgMembership.ADMIN,
            is_active=True,
        )
        if org_id:
            return base_qs.filter(organization_id=org_id).exists()
        # No org_id in the URL — retain the wider "admin of any org"
        # semantic. Views that need per-org enforcement without an
        # ``org_id`` kwarg should call ``assert_org_access(admin_only=True)``
        # directly.
        return base_qs.exists()

    def has_object_permission(self, request, view, obj):
        # ``obj`` may be a bill or nested resource carrying ``.organization``.
        # When it does, verify the admin role against THAT org — this is
        # the strictest form and closes the IDOR loop on detail views too.
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or user.is_staff:
            return True
        org = getattr(obj, "organization", None) or getattr(obj, "organization_id", None)
        if org:
            org_id = getattr(org, "id", org)
            return OrgMembership.objects.filter(
                user=user,
                role=OrgMembership.ADMIN,
                is_active=True,
                organization_id=org_id,
            ).exists()
        return self.has_permission(request, view)


class IsOrgAdminMember(BasePermission):
    """An active ADMIN of the organization in the URL, and nobody else.

    Unlike ``IsOrgAdmin`` this does not let staff or superusers past: it
    guards the client's own private records, not the running of the app.
    """

    message = "Only an account admin can see or change these details."

    def has_permission(self, request, view):
        from apps.common.roles import membership_role

        role = membership_role(request.user, view.kwargs.get("org_id"))
        return role == OrgMembership.ADMIN


class OrganizationAPIKeyOrBearerToken(BasePermission):
    """
    Allow access via Organization API key OR Bearer token authentication.
    This is an OR condition between authentication methods.

    When an API key is used, ``request.organization`` is set to the
    associated Organization instance.
    """

    def has_permission(self, request, view):
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")

        # --- API Key path ---
        if auth_header.startswith("Api-Key "):
            api_key_value = auth_header.replace("Api-Key ", "", 1)
            from rest_framework_api_key.models import APIKey
            from apps.organizations.models import OrganizationAPIKey

            try:
                api_key_obj = APIKey.objects.get_from_key(api_key_value)
                # get_from_key() only filters on `revoked`; expiry is
                # checked separately or an expired key never stops working.
                if api_key_obj and not api_key_obj.has_expired:
                    org_api_key = OrganizationAPIKey.objects.get(api_key=api_key_obj)

                    # The key proves which organisation the caller is,
                    # not which organisation they asked for. Those are
                    # the same thing only if we check.
                    #
                    # This used to stamp ``request.organization`` and
                    # return True without comparing it to the ``org_id``
                    # in the URL. Views that resolve the org through
                    # ``get_organization_from_request`` were saved by the
                    # check inside it, but the ones that call
                    # ``get_object_or_404(Organization, id=org_id)``
                    # directly — the whole Tally config surface — took
                    # the URL at its word. One client's API key could
                    # read, overwrite and wipe another client's Tally
                    # configuration.
                    url_org_id = None
                    if hasattr(view, "kwargs") and isinstance(view.kwargs, dict):
                        url_org_id = view.kwargs.get("org_id")
                    if url_org_id and str(org_api_key.organization_id) != str(url_org_id):
                        logger.warning(
                            "Organization API key for %s was used against org %s — refused.",
                            org_api_key.organization_id, url_org_id,
                        )
                        return False

                    request.organization = org_api_key.organization
                    return True
                if api_key_obj:
                    logger.warning(
                        "Rejected expired organization API key (prefix %s).",
                        api_key_obj.prefix,
                    )
            except (APIKey.DoesNotExist, OrganizationAPIKey.DoesNotExist):
                pass
            except Exception as exc:
                logger.error("API Key validation error: %s", exc)

        # --- Bearer token path ---
        if IsAuthenticated().has_permission(request, view):
            return IsOrgAdmin().has_permission(request, view)

        return False


class HasOrgPermission(BasePermission):
    """Allow the action named by the view, if the caller's role permits it.

    Used as ``permission_classes([IsAuthenticated, HasOrgPermission])`` with
    ``required_permission`` set on the view — a decorator sets that for
    function views. Falls back to IsOrgAdmin's behaviour when a view names
    no action, so an endpoint that has not been classified yet keeps the
    rules it has today rather than silently opening up.
    """

    def has_permission(self, request, view):
        from apps.common.roles import can

        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or user.is_staff:
            return True

        action = getattr(view, "required_permission", None)
        if not action:
            return IsOrgAdmin().has_permission(request, view)

        org_id = None
        if hasattr(view, "kwargs") and isinstance(view.kwargs, dict):
            org_id = view.kwargs.get("org_id")
        if not org_id:
            # No organisation in the URL to judge against. Keep the old
            # "admin of any org" rule rather than guessing.
            return IsOrgAdmin().has_permission(request, view)

        return can(user, org_id, action)

    def has_object_permission(self, request, view, obj):
        from apps.common.roles import can

        user = request.user
        if user.is_superuser or user.is_staff:
            return True
        action = getattr(view, "required_permission", None)
        org = getattr(obj, "organization_id", None) or getattr(obj, "organization", None)
        org_id = getattr(org, "id", org)
        if not action or not org_id:
            return IsOrgAdmin().has_object_permission(request, view, obj)
        return can(user, org_id, action)


def requires(action):
    """Name the permission an api_view needs.

        @api_view(["POST"])
        @permission_classes([IsAuthenticated, HasOrgPermission])
        @requires(roles.UPLOAD_BILLS)
        def upload_view(request, org_id): ...

    Order matters, and the example above has it right: ``@requires`` goes
    *above* ``@api_view``. ``api_view`` builds a view class and copies
    only the attributes it knows about, so an attribute set on the bare
    function below it never reaches the class the permission reads --
    every such endpoint silently falls back to admin-only, which is a
    live product locking out the people it just gave rights to. Putting
    ``@requires`` on top means it sees ``as_view()``'s result, which
    carries ``.cls``.

    Applied in the wrong place it raises rather than going quiet.
    """
    def decorator(view_func):
        cls = getattr(view_func, "cls", None)
        if cls is not None:
            cls.required_permission = action
        elif getattr(view_func, "__name__", "") != "handler" and not _is_class_view(view_func):
            raise TypeError(
                f"@requires({action!r}) must be placed above @api_view on "
                f"{getattr(view_func, '__name__', view_func)!r}; below it the "
                "permission is never seen and the endpoint stays admin-only."
            )
        view_func.required_permission = action
        return view_func
    return decorator


def _is_class_view(view_func):
    """True for a DRF APIView/ViewSet subclass used as a decorator target."""
    return isinstance(view_func, type)
