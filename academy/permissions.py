"""Role-based permissions mirroring the old server's requireRole() checks."""
from rest_framework.permissions import BasePermission


def role_of(user):
    return getattr(user, "role", None) if user and user.is_authenticated else None


class IsAdmin(BasePermission):
    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and (role_of(request.user) == "admin" or request.user.is_staff)
        )


class IsTeacherOrAdmin(BasePermission):
    def has_permission(self, request, view):
        return role_of(request.user) in ("teacher", "admin") or (
            request.user and request.user.is_staff
        )


class IsParentOrStudent(BasePermission):
    def has_permission(self, request, view):
        return role_of(request.user) in ("parent", "student")
