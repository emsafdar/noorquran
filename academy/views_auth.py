"""Login / registration / password-reset endpoints (token authentication).

Response shapes mirror the previous server's RPCs ({ok, token, user} etc.)
so the existing frontend works unchanged through the API adapter.
"""
import secrets

from asgiref import sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Avg, Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .models import (
    AccountRequest,
    Admission,
    Assignment,
    Attempt,
    Booking,
    Cert,
    Complaint,
    Course,
    Faq,
    Invoice,
    Lesson,
    Material,
    Message,
    NewsItem,
    Notification,
    Package,
    Page,
    PasswordReset,
    Payroll,
    Quiz,
    SiteSettings,
    Slot,
    Step,
    TeacherProfile,
    User,
)
from .emailer import EmailDeliveryError, send_password_reset_email
from .permissions import IsAdmin, IsParentOrStudent, IsTeacherOrAdmin
from .serializers import (
    AccountRequestSerializer,
    AdmissionSerializer,
    AssignmentSerializer,
    AttemptSerializer,
    BookingSerializer,
    CertSerializer,
    ComplaintSerializer,
    CourseSerializer,
    FaqSerializer,
    InvoiceSerializer,
    LessonSerializer,
    MaterialSerializer,
    MessageSerializer,
    NewsSerializer,
    NotificationSerializer,
    PackageSerializer,
    PageSerializer,
    PayrollSerializer,
    QuizSerializer,
    ReviewSerializer,
    SettingsSerializer,
    SlotSerializer,
    StepSerializer,
    TeacherProfileSerializer,
    UserSerializer,
)
from .models import Review


# ---------------------------------------------------------------- helpers

def notify(user, kind, text):
    n = Notification.objects.create(user=user, kind=kind[:24], text=text[:300])
    try:
        layer = get_channel_layer()
        sync.async_to_sync(layer.group_send)(
            "user_%s" % user.id,
            {"type": "notify", "id": n.id, "kind": n.kind, "text": n.text},
        )
    except Exception:
        pass
    return n


def notify_admins(kind, text):
    for u in User.objects.filter(role="admin", is_active=True):
        notify(u, kind, text)


def resolve_package(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    qs = Package.objects.filter(Q(slug=raw) | Q(name__iexact=raw))
    if raw.isdigit():
        qs = qs | Package.objects.filter(pk=int(raw))
    return qs.first()


def teacher_login_name(user):
    prof = getattr(user, "profile", None)
    return user.name


# ---------------------------------------------------------------- auth

class TeacherApplyView(APIView):
    """Apply to teach. No login is created until an admin approves the request."""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "teacher_apply"

    def post(self, request):
        name = (request.data.get("name") or "").strip()[:80]
        email = (request.data.get("email") or "").strip().lower()
        phone = (request.data.get("phone") or "").strip()[:30]
        if not name or not email or not phone:
            return Response({"error": "missing_fields"}, status=400)
        if "@" not in email:
            return Response({"error": "bad_email"}, status=400)
        if len(phone) < 5:
            return Response({"error": "bad_phone"}, status=400)
        if AccountRequest.objects.filter(
            email__iexact=email, role="teacher", status="open"
        ).exists() or User.objects.filter(email__iexact=email).exists():
            return Response({"error": "already_applied"}, status=400)
        if AccountRequest.objects.count() >= 2000:
            return Response({"error": "full"}, status=400)
        r = AccountRequest.objects.create(
            name=name, email=email, phone=phone, role="teacher",
            course=(request.data.get("course") or "").strip()[:120],
            note=(request.data.get("note") or "").strip()[:500],
        )
        notify_admins(
            "request",
            "New teacher application from %s (%s). Approve it from Admin → Requests "
            "and set a password there." % (name, email),
        )
        return Response({"ok": True, "id": "RQ-%d" % r.id, "status": "pending"}, status=201)


class FamilySignupView(APIView):
    """Instant self/parent registration. Creates logins immediately (no approval)."""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "signup"

    def post(self, request):
        kind = request.data.get("kind", "self")
        password = request.data.get("password") or ""
        if len(password) < 6:
            return Response({"error": "weak_password"}, status=400)
        if kind == "family":
            pname = (request.data.get("name") or "").strip()
            pemail = (request.data.get("email") or "").strip().lower()
            if not pname or not pemail:
                return Response({"error": "missing_fields"}, status=400)
            if User.objects.filter(email=pemail).exists():
                return Response({"error": "email_taken"}, status=400)
            parent = User.objects.create_user(
                email=pemail, password=password, name=pname,
                phone=(request.data.get("phone") or "")[:30], role="parent")
            made = []
            for kid in request.data.get("kids", [])[:6]:
                made.append(self._make_child(parent, kid, password))
            token, _ = Token.objects.get_or_create(user=parent)
            return Response({"ok": True, "token": token.key, "user": UserSerializer(parent).data,
                             "students": made})
        # self: one student account
        name = (request.data.get("name") or "").strip()
        email = (request.data.get("email") or "").strip().lower()
        if not name or not email:
            return Response({"error": "missing_fields"}, status=400)
        if User.objects.filter(email=email).exists():
            return Response({"error": "email_taken"}, status=400)
        user = User.objects.create_user(
            email=email, password=password, name=name,
            phone=(request.data.get("phone") or "")[:30], role="student")
        course = (request.data.get("course") or "")[:60] or "Noorani Qaida"
        pkg = resolve_package(request.data.get("package") or request.data.get("packageId"))
        adm = Admission.objects.create(
            user=user, parent_name="", phone=user.phone,
            course=course, package=pkg, age=(request.data.get("age") or "")[:10],
            gender=(request.data.get("gender") or "")[:16])
        notify(user, "admission",
               "Admission created. Student ID: %s (%s). Next: send 2–3 preferred times in "
               "Availability. Teachers show interest, you confirm a slot, admin assigns a teacher, "
               "then it appears in Classes. Join opens 30 min before class." % (adm.code, course))
        notify_admins("admission", "New self registration: %s (%s)." % (name, course))
        token, _ = Token.objects.get_or_create(user=user)
        return Response({"ok": True, "token": token.key, "user": UserSerializer(user).data,
                         "students": [{"id": adm.code, "name": name, "course": course}]})

    def _make_child(self, parent, kid, password):
        name = (kid.get("name") or "").strip()
        if not name:
            return {"error": "child name required"}
        email = ("%s+%s@child.local" % (parent.email.split("@")[0],
                 secrets.token_hex(3))).lower()
        user = User.objects.create_user(
            email=email, password=kid.get("password") or password,
            name=name, role="student", parent=parent)
        course = (kid.get("course") or "")[:60] or "Noorani Qaida"
        pkg = resolve_package(kid.get("package") or kid.get("packageId"))
        adm = Admission.objects.create(
            user=user, parent=parent, parent_name=parent.name, phone=parent.phone,
            course=course, package=pkg, age=(kid.get("age") or "")[:10],
            gender=(kid.get("gender") or "")[:16])
        notify(parent, "admission",
               "Admission created for %s. Student ID: %s (%s). Send 2–3 preferred times in "
               "Availability; teachers show interest, you confirm a slot, then admin assigns "
               "the teacher. The class appears in Classes." % (name, adm.code, course))
        return {"id": adm.code, "name": name, "course": course}


class AddChildView(APIView):
    """Logged-in parent adds one child sub-account + admission."""
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "child_add"

    def post(self, request):
        if request.user.role != "parent":
            return Response({"error": "forbidden"}, status=403)
        name = (request.data.get("name") or "").strip()[:80]
        password = request.data.get("password") or ""
        if not name:
            return Response({"error": "missing_child"}, status=400)
        if len(password) < 4:
            return Response({"error": "weak_child_password"}, status=400)
        course = (request.data.get("course") or "")[:60] or "Noorani Qaida"
        pkg = resolve_package(request.data.get("package") or request.data.get("packageId"))
        email = ("%s+%s@child.local" % (request.user.email.split("@")[0],
                                        secrets.token_hex(3))).lower()
        user = User.objects.create_user(
            email=email, password=password, name=name,
            role="student", parent=request.user)
        adm = Admission.objects.create(
            user=user, parent=request.user, parent_name=request.user.name,
            phone=request.user.phone, course=course, package=pkg,
            age=(request.data.get("age") or "")[:10],
            gender=(request.data.get("gender") or "")[:16])
        notify(request.user, "admission",
               "Admission created for %s. Student ID: %s (%s). %s logs in with Student ID + "
               "this password. Send 2–3 preferred times in Availability; after teacher interest "
               "and your confirmation, admin assigns the teacher."
               % (name, adm.code, course, name))
        notify_admins("admission", "New child admission: %s (%s) under parent %s."
                      % (name, course, request.user.name))
        return Response({"ok": True, "student": {"id": adm.code, "name": name, "course": course}})


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        raw = (request.data.get("email") or "").strip()
        pw = request.data.get("password") or ""
        if not raw or not pw:
            return Response({"error": "missing_fields"}, status=400)
        user = None
        if raw.upper().startswith("NQ-"):
            adm = Admission.objects.filter(code__iexact=raw).select_related("user").first()
            if adm and adm.user.check_password(pw):
                user = adm.user
        else:
            u = User.objects.filter(email__iexact=raw).first()
            if u and u.check_password(pw):
                user = u
        if not user:
            return Response({"error": "bad_login"}, status=400)
        if not user.is_active:
            return Response(
                {"error": "pending_approval" if user.role == "teacher" else "disabled"},
                status=403)
        token, _ = Token.objects.get_or_create(user=user)
        return Response({"ok": True, "token": token.key, "user": UserSerializer(user).data})


class LogoutView(APIView):
    def post(self, request):
        Token.objects.filter(user=request.user).delete()
        return Response({"ok": True})


class MeView(APIView):
    def get(self, request):
        return Response({"ok": True, "user": UserSerializer(request.user).data})


class ChangePasswordView(APIView):
    def post(self, request):
        old = request.data.get("oldPassword") or ""
        new = request.data.get("newPassword") or ""
        if not request.user.check_password(old):
            return Response({"error": "bad_login"}, status=400)
        if len(new) < 6:
            return Response({"error": "weak_password"}, status=400)
        request.user.set_password(new)
        request.user.save()
        Token.objects.filter(user=request.user).delete()
        token = Token.objects.create(user=request.user)
        return Response({"ok": True, "token": token.key})


class UpdateProfileView(APIView):
    def post(self, request):
        u = request.user
        name = (request.data.get("name") or "").strip()[:80]
        if not name:
            return Response({"error": "missing_fields"}, status=400)
        u.name = name
        if "phone" in request.data:
            u.phone = (request.data["phone"] or "")[:30]
        u.save()
        # Teacher public records read the login name (display_name), so the
        # rename is already reflected on Home / teacher lists.
        return Response({"ok": True, "user": UserSerializer(u).data})


class RequestResetView(APIView):
    """Send a one-time code by email. Responses never reveal account existence."""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "reset_request"

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        if not email:
            return Response({"error": "missing_email"}, status=400)
        # Check configuration before looking up the account so this error is
        # identical for every caller and cannot be used to enumerate users.
        if not settings.BREVO_API_KEY or not settings.BREVO_SENDER_EMAIL:
            return Response({"error": "email_unavailable"}, status=503)

        u = User.objects.filter(email__iexact=email, is_active=True).first()
        if not u:
            return Response({"ok": True})

        now = timezone.now()
        if PasswordReset.objects.filter(
            user=u, created_at__gte=now - timezone.timedelta(seconds=60)
        ).exists():
            return Response({"ok": True})  # simple per-account cooldown

        # Only the newest code is usable; requesting a new one invalidates old codes.
        PasswordReset.objects.filter(user=u, used=False).update(used=True)
        code = "".join(secrets.choice("0123456789") for _ in range(6))
        pr = PasswordReset.objects.create(
            user=u,
            code=make_password(code),
            expires_at=now + timezone.timedelta(minutes=settings.RESET_CODE_MINUTES),
        )
        try:
            send_password_reset_email(u.email, code, u.name)
        except EmailDeliveryError:
            pr.used = True
            pr.save(update_fields=["used"])
            notify_admins(
                "email",
                "Password-reset email failed to send. Check BREVO_API_KEY / "
                "BREVO_SENDER_EMAIL in the Vercel environment.",
            )
        # Same response whether or not the account existed or delivery worked.
        return Response({"ok": True})


class ConfirmResetView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "reset_confirm"
    MAX_ATTEMPTS = 5

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        code = (request.data.get("code") or "").strip()
        pw = request.data.get("newPassword") or request.data.get("password") or ""
        if not email or not code:
            return Response({"error": "missing_fields"}, status=400)
        if len(pw) < 6:
            return Response({"error": "weak_password"}, status=400)

        u = User.objects.filter(email__iexact=email).first()
        row = None
        if u and len(code) == 6 and code.isdigit():
            row = (PasswordReset.objects
                   .filter(user=u, used=False, expires_at__gt=timezone.now())
                   .order_by("-created_at").first())
        if row and row.attempts < self.MAX_ATTEMPTS and check_password(code, row.code):
            u.set_password(pw)
            u.save()
            PasswordReset.objects.filter(user=u, used=False).update(used=True)
            Token.objects.filter(user=u).delete()
            token = Token.objects.create(user=u)
            return Response({"ok": True, "token": token.key,
                             "user": UserSerializer(u).data})
        if row:
            row.attempts += 1
            row.save(update_fields=["attempts"])
            if row.attempts >= self.MAX_ATTEMPTS:
                row.used = True
                row.save(update_fields=["used"])
        # One generic error for unknown email, wrong code, expiry, and lockout.
        return Response({"error": "bad_code"}, status=400)


class SetupNeededView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"ok": True, "needed": not User.objects.exists()})
