"""Login / registration / password-reset endpoints (token authentication).

Response shapes mirror the previous server's RPCs ({ok, token, user} etc.)
so the existing frontend works unchanged through the API adapter.
"""
import re
import secrets

from asgiref import sync
from channels.layers import get_channel_layer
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


def teacher_login_name(user):
    prof = getattr(user, "profile", None)
    return user.name


def name_from_email(email):
    local = (email or "").split("@")[0]
    local = re.sub(r"[._-]+", " ", local).strip()
    return local[:80]


# ---------------------------------------------------------------- auth

class SignupView(APIView):
    """First-account bootstrap only. After setup the frontpage registers
    through family-signup / teacher-signup instead (old 'request_only')."""
    permission_classes = [AllowAny]

    def post(self, request):
        if User.objects.exists():
            return Response({"error": "request_only"}, status=400)
        name = (request.data.get("name") or "").strip()[:80]
        email = (request.data.get("email") or "").strip().lower()
        password = request.data.get("password") or ""
        if not name or not email or not password:
            return Response({"error": "missing_fields"}, status=400)
        if User.objects.filter(email=email).exists():
            return Response({"error": "email_taken"}, status=400)
        if len(password) < 6:
            return Response({"error": "weak_password"}, status=400)
        user = User.objects.create_user(
            email=email, password=password, name=name,
            phone=(request.data.get("phone") or "")[:30], role="admin",
            is_active=True, is_staff=True, is_superuser=True)
        token, _ = Token.objects.get_or_create(user=user)
        return Response({"ok": True, "token": token.key, "user": UserSerializer(user).data})


class TeacherSignupView(APIView):
    """Instant teacher self-registration (email + password, active at once).
    Name defaults to the email local part, like the previous server."""
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        password = request.data.get("password") or ""
        name = (request.data.get("name") or "").strip()[:80] or name_from_email(email) or "Teacher"
        if not email or not password:
            return Response({"error": "missing_fields"}, status=400)
        if User.objects.filter(email=email).exists():
            return Response({"error": "email_taken"}, status=400)
        if len(password) < 6:
            return Response({"error": "weak_password"}, status=400)
        user = User.objects.create_user(
            email=email, password=password, name=name,
            phone=(request.data.get("phone") or "")[:30], role="teacher",
            is_active=True)
        notify_admins("teacher", "New teacher registration: %s — assign courses from Admin." % name)
        token, _ = Token.objects.get_or_create(user=user)
        return Response({"ok": True, "token": token.key, "user": UserSerializer(user).data})


class FamilySignupView(APIView):
    """Instant self/parent registration. Creates logins immediately (no approval)."""
    permission_classes = [AllowAny]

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
        adm = Admission.objects.create(
            user=user, parent_name="", phone=user.phone,
            course=course, age=(request.data.get("age") or "")[:10],
            gender=(request.data.get("gender") or "")[:16])
        notify(user, "admission",
               "Your admission is created. Student ID / Room ID: %s (%s). Use it to join class."
               % (adm.code, course))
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
        adm = Admission.objects.create(
            user=user, parent=parent, parent_name=parent.name, phone=parent.phone,
            course=course, age=(kid.get("age") or "")[:10],
            gender=(kid.get("gender") or "")[:16])
        notify(parent, "admission",
               "Admission created for %s. Student ID / Room ID: %s (%s)."
               % (name, adm.code, course))
        return {"id": adm.code, "name": name, "course": course}


class AddChildView(APIView):
    """Logged-in parent adds one child sub-account + admission."""
    permission_classes = [IsAuthenticated]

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
        email = ("%s+%s@child.local" % (request.user.email.split("@")[0],
                                        secrets.token_hex(3))).lower()
        user = User.objects.create_user(
            email=email, password=password, name=name,
            role="student", parent=request.user)
        adm = Admission.objects.create(
            user=user, parent=request.user, parent_name=request.user.name,
            phone=request.user.phone, course=course,
            age=(request.data.get("age") or "")[:10],
            gender=(request.data.get("gender") or "")[:16])
        notify(request.user, "admission",
               "Admission created for %s. Student ID / Room ID: %s (%s). "
               "%s logs in with this Student ID + the password you set."
               % (name, adm.code, course, name))
        notify_admins("admission", "New child admission: %s (%s) under parent %s."
                      % (name, course, request.user.name))
        return Response({"ok": True, "student": {"id": adm.code, "name": name, "course": course}})


class LoginView(APIView):
    permission_classes = [AllowAny]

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
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        if not email:
            return Response({"error": "missing_email"}, status=400)
        u = User.objects.filter(email=email).first() if email else None
        # Demo parity with the previous server: the reset code is returned
        # (and logged) so the user can complete the flow on screen.
        # Wire a real SMS/WhatsApp sender before production.
        if not u:
            return Response({"ok": True})
        code = "".join(secrets.choice("0123456789") for _ in range(6))
        PasswordReset.objects.create(
            user=u, code=code,
            expires_at=timezone.now() + timezone.timedelta(minutes=30))
        print("RESET CODE for %s: %s" % (email, code))
        return Response({"ok": True, "demoCode": code})


class ConfirmResetView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        code = (request.data.get("code") or "").strip()
        pw = request.data.get("newPassword") or request.data.get("password") or ""
        if not email or not code:
            return Response({"error": "missing_fields"}, status=400)
        if len(pw) < 6:
            return Response({"error": "weak_password"}, status=400)
        pr = (PasswordReset.objects
              .filter(user__email=email, code=code, used=False,
                      expires_at__gt=timezone.now())
              .order_by("-created_at").first())
        if not pr:
            return Response({"error": "bad_code"}, status=400)
        pr.user.set_password(pw)
        pr.user.save()
        pr.used = True
        pr.save()
        Token.objects.filter(user=pr.user).delete()
        token = Token.objects.create(user=pr.user)
        return Response({"ok": True, "token": token.key,
                         "user": UserSerializer(pr.user).data})


class SetupNeededView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"ok": True, "needed": not User.objects.exists()})
