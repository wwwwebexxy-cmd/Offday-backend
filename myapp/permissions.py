from rest_framework.permissions import BasePermission


def is_super_admin_user(user):
    """Recognize active Super Admin role accounts and Django superusers."""
    return bool(
        user
        and user.is_active
        and (user.role == "Super Admin" or user.is_superuser)
    )


class IsSuperAdmin(BasePermission):
    """Allow dashboard administration to active Super Admin accounts."""

    message = "Super Admin access required"

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and is_super_admin_user(request.user)
        )
