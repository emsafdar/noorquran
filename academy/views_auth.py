"""Login / registration / password-reset endpoints (token authentication).

Response shapes mirror the previous server's RPCs ({ok, token, user} etc.)
so the existing frontend works unchanged through the API adapter.
"""
import secrets

from asgiref import sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import Avg, Q
from datetime import datetime, timedelta, timezone as dt_timezone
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
    ClassRequest,
    ClassSlot,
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
    PackageSlot,
    Page,
    PasswordReset,
    Payroll,
    Quiz,
    SiteSettings,
    Slot,
    Step,
    TeacherProfile,
    TeacherProfileChange,
    User,
)
from .emailer import EmailDeliveryError, send_password_reset_email
from . import package_policy as policy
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
    TeacherProfileChangeSerializer,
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


TEACHER_PROFILE_FIELDS = (
    "name", "phone", "spec", "exp", "edu", "lang", "tag", "gender", "subjects"
)
TEACHER_PROFILE_LIMITS = {
    "name": 80, "phone": 30, "spec": 120, "exp": 40, "edu": 120,
    "lang": 80, "tag": 80, "gender": 16, "subjects": 200,
}


def current_teacher_profile_values(user):
    """Approved values currently shown in the teacher's public record."""
    prof = TeacherProfile.objects.filter(user=user).first()
    values = {"name": user.name or "", "phone": user.phone or ""}
    for field in TEACHER_PROFILE_FIELDS[2:]:
        values[field] = getattr(prof, field, "") if prof else ""
    return values


def proposed_teacher_profile_values(user, data):
    data = data if isinstance(data, dict) else {}
    current = current_teacher_profile_values(user)
    proposed = {}
    for field in TEACHER_PROFILE_FIELDS:
        if field in data:
            proposed[field] = str(data.get(field) or "").strip()[:TEACHER_PROFILE_LIMITS[field]]
        else:
            proposed[field] = current[field]
    if not proposed["name"]:
        proposed["name"] = current["name"]
    return proposed


def request_teacher_profile_change(user, data):
    """Stage teacher profile edits. Never mutates the approved public record."""
    values = proposed_teacher_profile_values(user, data)
    if not values["name"]:
        return None, "missing_fields"
    if not values["phone"] or len(values["phone"]) < 5:
        return None, "bad_phone"

    TeacherProfile.objects.get_or_create(
        user=user, defaults={"name": values["name"], "active": False})
    now = timezone.now()
    TeacherProfileChange.objects.filter(user=user, status="open").update(
        status="superseded", decided_at=now,
        note="Superseded by a newer profile update request.")
    change = TeacherProfileChange.objects.create(user=user, **values)
    notify(user, "profile", "Your profile changes are waiting for admin approval.")
    notify_admins("profile", "Teacher %s requested profile changes." % values["name"])
    return change, None


def apply_teacher_profile_change(change, approve=True, note=""):
    """Admin decision: apply every staged field atomically or reject the request."""
    user = change.user
    prof, _ = TeacherProfile.objects.get_or_create(
        user=user, defaults={"name": user.name, "active": False})
    now = timezone.now()
    if approve:
        user.name = change.name
        user.phone = change.phone
        user.save(update_fields=["name", "phone"])
        for field in TEACHER_PROFILE_FIELDS[2:]:
            setattr(prof, field, getattr(change, field))
        prof.save()
        change.status = "approved"
        change.note = str(note or "")[:300]
        notify(user, "approval", "Your profile changes were approved and are now live.")
    else:
        change.status = "rejected"
        change.note = str(note or "Profile change request rejected.")[:300]
        notify(user, "profile", "Your profile changes were not approved. Contact the admin for details.")
    change.decided_at = now
    change.save(update_fields=[
        "status", "note", "decided_at", "name", "phone", "spec", "exp",
        "edu", "lang", "tag", "gender", "subjects",
    ])
    return change, prof


def resolve_course(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    return Course.objects.filter(Q(slug=raw) | Q(name__iexact=raw)).first()


def resolve_package(value, course=None):
    raw = str(value or "").strip()
    if not raw:
        return None
    qs = Package.objects.filter(Q(slug=raw) | Q(name__iexact=raw))
    if raw.isdigit():
        qs = qs | Package.objects.filter(pk=int(raw))
    if course is not None:
        course_obj = course if hasattr(course, "pk") else None
        course_name = (course.name if hasattr(course, "name") else str(course or "")).strip()
        course_slug = (course.slug if hasattr(course, "slug") else course_name).strip()
        cq = Q(course__isnull=True)
        if course_obj and getattr(course_obj, "pk", None):
            cq = cq | Q(course=course_obj)
        if course_name:
            cq = cq | Q(course__name__iexact=course_name)
        if course_slug:
            cq = cq | Q(course__slug=course_slug)
        qs = qs.filter(cq)
    pkg = qs.first()
    if pkg:
        return pkg
    qs = Package.objects.filter(Q(slug=raw) | Q(name__iexact=raw))
    if raw.isdigit():
        qs = qs | Package.objects.filter(pk=int(raw))
    return qs.first()


def package_snapshot(pkg):
    if not pkg:
        return {}
    course = pkg.course
    slots = []
    for s in pkg.slots.filter(active=True).select_related("teacher").order_by("order", "id"):
        slots.append({
            "id": "PS-%d" % s.id, "label": s.label or "", "weekday": s.weekday,
            "startTime": s.start_time or "", "durationMin": s.duration_min or pkg.duration_min or 30,
            "teacherUid": ("u-%d" % s.teacher_id) if s.teacher_id else "",
            "teacherName": s.teacher_name or (s.teacher.name if s.teacher_id else ""),
        })
    return {
        "id": pkg.slug, "name": pkg.name, "price": pkg.price,
        "courseId": course.slug if course else "", "courseName": course.name if course else "",
        "days": pkg.days or "", "classLen": pkg.class_len or "",
        "durationMin": pkg.duration_min or 30, "subjects": pkg.subjects or "",
        "reports": pkg.reports or "", "support": pkg.support or "", "slots": slots,
    }


def normalize_custom_slots(raw, default_duration=30):
    if not isinstance(raw, list):
        return []
    out = []
    for i, item in enumerate(raw[:7]):
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("slot") or "").strip()[:120]
        start_time = str(item.get("startTime") or item.get("time") or "").strip()[:16]
        weekday = item.get("weekday")
        try:
            weekday = int(weekday) if weekday is not None and str(weekday) != "" else None
        except (TypeError, ValueError):
            weekday = None
        if weekday is not None and not (0 <= weekday <= 6):
            weekday = None
        try:
            dur = max(15, min(180, int(item.get("durationMin") or item.get("durMin") or default_duration)))
        except (TypeError, ValueError):
            try:
                fallback_duration = int(default_duration or 30)
            except (TypeError, ValueError):
                fallback_duration = 30
            dur = max(15, min(180, fallback_duration))
        if not (label or start_time or weekday is not None):
            continue
        out.append({"id": "CS-%d" % (i + 1), "label": label, "weekday": weekday,
                    "startTime": start_time, "durationMin": dur})
    return out


def valid_custom_slot_selection(raw, default_duration=30):
    """Accept recurring weekday/time choices or valid one-off timestamps."""
    if len(normalize_custom_slots(raw, default_duration)) >= 3:
        return True
    now_ms = ms_now()
    valid = set()
    for item in (raw if isinstance(raw, list) else [])[:7]:
        value = item.get("startTs") if isinstance(item, dict) else item
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        if now_ms + 1800000 <= value <= now_ms + 400 * 86400000:
            valid.add(value)
    return len(valid) >= 3


def ms_now():
    return int(timezone.now().timestamp() * 1000)


def create_package_invoice(adm, pkg, by_name="System", note_extra=""):
    if not adm or not pkg:
        return None
    title = ("%s - %s" % (pkg.name, adm.course or "Course"))[:120]
    note = "Package: %s. %s %s. %s" % (pkg.name, pkg.days or "", pkg.class_len or "", pkg.reports or "")
    if note_extra:
        note = (note + " " + str(note_extra)).strip()
    inv = Invoice.objects.create(
        student=adm.user, student_code=adm.code, student_uid=adm.user_id,
        title=title, amount=max(0, int(pkg.price or 0)),
        due_ts=ms_now() + policy.PAYMENT_GRACE_DAYS * 86400000, status="unpaid",
        note=note[:300], package=pkg, by=(by_name or "System")[:80])
    try:
        s = SiteSettings.load()
        pct = max(0, min(90, int(s.family_discount_pct or 0)))
        min_kids = max(2, min(20, int(s.family_discount_min_kids or 3)))
        if adm.parent and pct > 0:
            kids = User.objects.filter(parent=adm.parent, role="student").count()
            if kids >= min_kids:
                inv.discount_pct = pct
                inv.family_kids = kids
                inv.amount = max(0, inv.amount - ((inv.amount * pct) // 100))
                inv.note = ("%s (Family discount %d%% for %d kids)" % (inv.note, pct, kids))[:300]
        inv.save()
    except Exception:
        pass
    return inv


def notify_teacher_waiting_fee(adm, teacher, inv):
    if not teacher or not adm:
        return
    name = adm.user.name if adm.user_id else adm.code
    notify(teacher, "fee_wait",
           "New student %s (%s, %s) selected a package. Fee voucher %s ($%s) is waiting for payment."
           % (name, adm.code, adm.course or "course", inv.ref if inv else "invoice", inv.amount if inv else 0))


def notify_package_selection(adm, pkg, mode, inv=None, teachers=None):
    parent = adm.parent or (adm.user if adm.user.role == "parent" else None)
    target = adm.user
    snap = package_snapshot(pkg) if pkg else (adm.package_snapshot or {})
    pname = snap.get("name") or (pkg.name if pkg else "Custom package")
    if mode == "fixed":
        msg = "Package selected for %s: %s. Fee voucher %s ($%s) generated. Please pay to start classes." % (
            adm.user.name, pname, inv.ref if inv else "", inv.amount if inv else 0)
        notify(target, "fee_voucher", msg)
        if parent and parent.id != target.id:
            notify(parent, "fee_voucher", msg)
        for t in (teachers or []):
            notify_teacher_waiting_fee(adm, t, inv)
    else:
        msg = "Custom package request submitted for %s. Admin will arrange teacher availability; fee voucher will be generated after assignment." % adm.user.name
        notify(target, "package_request", msg)
        if parent and parent.id != target.id:
            notify(parent, "package_request", msg)
        notify_admins("package_request", "Custom package request for %s (%s, %s) needs teacher arrangement." % (adm.user.name, adm.code, adm.course or "course"))


def setup_admission_package(adm, course_name, package_id=None, custom=False, custom_slots=None, duration_min=None):
    course = resolve_course(course_name) or Course.objects.filter(name__iexact=str(course_name or "").strip()).first()
    adm.course = course.name if course else str(course_name or adm.course or "")[:60]
    if custom:
        norm_slots = normalize_custom_slots(custom_slots or [], duration_min or 30)
        ts_slots = []
        seen_ts = set()
        now_ms = int(timezone.now().timestamp() * 1000)
        for item in (custom_slots or [])[:7]:
            value = item.get("startTs") if isinstance(item, dict) else item
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value < now_ms + 1800000 or value > now_ms + 400 * 86400000 or value in seen_ts:
                continue
            seen_ts.add(value)
            ts_slots.append(value)
        if len(norm_slots) < 3 and len(ts_slots) < 3:
            return None, "custom_slots_required"
        try:
            dur = max(15, min(180, int(duration_min or 30)))
        except (TypeError, ValueError):
            dur = 30
        snap_slots = norm_slots if norm_slots else [{"label": "Preferred slot %d" % (i + 1), "startTs": ts, "durationMin": dur} for i, ts in enumerate(ts_slots)]
        snap = {
            "id": "custom", "name": "Custom package", "price": 0,
            "courseId": course.slug if course else "", "courseName": adm.course,
            "durationMin": dur, "slots": snap_slots, "custom": True,
        }
        adm.package = None
        adm.package_mode = "custom"
        adm.package_snapshot = snap
        adm.custom_slots = snap_slots
        adm.save()
        req = ClassRequest.objects.create(
            student=adm.user, admission=adm, course=adm.course, package=None,
            duration_min=snap["durationMin"], package_mode="custom",
            package_snapshot=snap, timetable=snap_slots, status="open",
            note="Custom package requested at signup.")
        for rank, s in enumerate(norm_slots, 1):
            first_ts = None
            for _slot, _rank, candidate, _offset in policy._slot_times([s], 30):
                first_ts = candidate
                break
            if first_ts is None:
                first_ts = int(timezone.now().timestamp() * 1000) + rank * 86400000
            ClassSlot.objects.create(request=req, start_ts=first_ts,
                                     weekday=s.get("weekday"), start_time=s.get("startTime") or "",
                                     duration_min=s.get("durationMin") or dur, rank=rank)
        if not norm_slots:
            for rank, ts in enumerate(ts_slots, 1):
                ClassSlot.objects.create(request=req, start_ts=ts, duration_min=dur, rank=rank)
        notify_package_selection(adm, None, "custom")
        if ts_slots:
            from .views import active_teachers_for_course
            notify_admins("availability", "New custom availability request: %s (%s) • %s • %d min • %d slots. Voucher after assignment." % (adm.user.name, adm.code, adm.course, dur, len(ts_slots)))
            for teacher in active_teachers_for_course(adm.course):
                notify(teacher, "availability", "New student availability: %s (%s) • %s • %d min. Open Availability and mark slots you can teach." % (adm.user.name, adm.code, adm.course, dur))
        return {"admission": adm, "request": req, "invoice": None}, None

    pkg = resolve_package(package_id, course or adm.course)
    if not pkg:
        return None, "bad_package"
    slots = list(pkg.slots.filter(active=True).select_related("teacher").order_by("order", "id"))
    adm.package = pkg
    adm.package_mode = "fixed"
    adm.package_snapshot = package_snapshot(pkg)
    adm.custom_slots = []
    adm.save()
    teachers = []
    seen = set()
    for s in slots:
        if s.teacher_id and s.teacher_id not in seen:
            seen.add(s.teacher_id)
            teachers.append(s.teacher)
    # Fixed package: fee voucher + exact 30-day timetable are created immediately.
    inv, _ = policy.ensure_invoice(
        adm, pkg=pkg, marker=("nq-package:%s" % pkg.pk), by_name="System",
        teachers=teachers, notify_users=False)
    req = ClassRequest.objects.create(
        student=adm.user, admission=adm, course=adm.course, package=pkg,
        duration_min=pkg.duration_min or 30, package_mode="fixed",
        package_snapshot=adm.package_snapshot,
        timetable=adm.package_snapshot.get("slots", []), status="ready" if slots else "open",
        note="Fixed package selected at signup. Fee voucher generated.")
    for i, s in enumerate(slots[:7]):
        ts = int((timezone.now() + timedelta(days=1)).timestamp() * 1000) + i * 86400000
        try:
            wd = int(s.weekday)
            hh, mm = [int(x) for x in str(s.start_time or "00:00").split(":")[:2]]
            now = timezone.now()
            days_ahead = (wd - now.weekday()) % 7
            dt = (now + timedelta(days=days_ahead)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=7)
            ts = int(dt.timestamp() * 1000)
        except Exception:
            pass
        cslot = ClassSlot.objects.create(request=req, start_ts=ts, weekday=int(s.weekday),
                                         start_time=s.start_time or "",
                                         duration_min=s.duration_min or pkg.duration_min or 30,
                                         rank=i + 1)
        if s.teacher_id:
            from .models import TeacherInterest
            TeacherInterest.objects.get_or_create(slot=cslot, teacher=s.teacher, defaults={"status": "accepted"})
    first_slot_obj = req.slots.order_by("rank", "id").first()
    if first_slot_obj:
        req.selected_slot = first_slot_obj
        req.student_notified = True
    req.save()
    policy.apply_lock(adm, req, pkg, teachers, notify_users=True)
    lessons = policy.generate_schedule(
        adm, req, adm.package_snapshot.get("slots", []),
        teacher=(teachers[0] if teachers else None), by_name="System", notify_users=False)
    first_lesson = lessons[0] if lessons else None
    if first_lesson and first_lesson.teacher_id:
        req.status = "scheduled"
        req.assigned_teacher = first_lesson.teacher
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "assigned_teacher", "lesson", "decided_at"])
        policy.purge_scheduling_slots(req)
    notify_package_selection(adm, pkg, "fixed", inv=inv, teachers=teachers)
    return {"admission": adm, "request": req, "invoice": inv, "teachers": teachers, "lesson": first_lesson}, None


def setup_bare_admission(adm, course_name):
    """Create an admission without a package; selection happens in Availability."""
    course = resolve_course(course_name) or Course.objects.filter(
        name__iexact=str(course_name or "").strip()).first()
    adm.course = course.name if course else str(course_name or adm.course or "")[:60]
    adm.package = None
    adm.package_mode = ""
    adm.package_snapshot = {}
    adm.custom_slots = []
    adm.save()
    return {"admission": adm, "request": None, "invoice": None}, None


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

    def _pkg_args(self, data):
        return {
            "package_id": data.get("package") or data.get("packageId"),
            "custom": bool(data.get("customPackage") or data.get("packageMode") == "custom"),
            "custom_slots": data.get("customSlots") or data.get("slots") or [],
            "duration_min": data.get("durationMin") or data.get("durMin"),
        }

    def post(self, request):
        kind = request.data.get("kind", "self")
        password = request.data.get("password") or ""
        if len(password) < 6:
            return Response({"error": "weak_password"}, status=400)
        if kind == "family":
            pname = (request.data.get("name") or "").strip()[:80]
            pemail = (request.data.get("email") or "").strip().lower()
            if not pname or not pemail:
                return Response({"error": "missing_fields"}, status=400)
            try:
                validate_email(pemail)
            except ValidationError:
                return Response({"error": "bad_email"}, status=400)
            if User.objects.filter(email__iexact=pemail).exists():
                return Response({"error": "email_taken"}, status=400)
            raw_kids = request.data.get("kids", [])
            if not isinstance(raw_kids, list) or not raw_kids:
                return Response({"error": "missing_child"}, status=400)
            if len(raw_kids) > 6:
                return Response({"error": "too_many_children"}, status=400)
            kids = raw_kids
            if any(not isinstance(kid, dict) or not str(kid.get("name") or "").strip()
                   for kid in kids):
                return Response({"error": "child_name_required"}, status=400)
            child_emails = set()
            for kid in kids:
                child_email = str(kid.get("email") or "").strip().lower()
                if not child_email:
                    return Response({"error": "child_email_required"}, status=400)
                try:
                    validate_email(child_email)
                except ValidationError:
                    return Response({"error": "bad_email"}, status=400)
                if child_email == pemail or child_email in child_emails or User.objects.filter(email__iexact=child_email).exists():
                    return Response({"error": "email_taken"}, status=400)
                child_emails.add(child_email)
                if len(str(kid.get("password") or "")) < 6:
                    return Response({"error": "weak_child_password"}, status=400)
            for kid in kids:
                course = (kid.get("course") or "")[:60] or "Noorani Qaida"
                args = self._pkg_args(kid)
                if args["custom"] and not valid_custom_slot_selection(args["custom_slots"], args["duration_min"] or 30):
                    return Response({"error": "custom_slots_required"}, status=400)
                if args["package_id"] and not args["custom"] and not resolve_package(args["package_id"], course):
                    return Response({"error": "bad_package"}, status=400)
            # Keep the parent and all child records as one signup operation.
            # A failed child setup must never leave a half-created family.
            try:
                with transaction.atomic():
                    parent = User.objects.create_user(
                        email=pemail, password=password, name=pname,
                        phone=(request.data.get("phone") or "")[:30], role="parent")
                    made = []
                    for kid in kids:
                        child = self._make_child(parent, kid, password)
                        if child.get("error"):
                            raise ValueError(child["error"])
                        made.append(child)
                    token, _ = Token.objects.get_or_create(user=parent)
                    payload = {"ok": True, "token": token.key, "user": UserSerializer(parent).data,
                               "students": made}
            except ValueError as exc:
                return Response({"error": str(exc)}, status=400)
            return Response(payload)
        name = (request.data.get("name") or "").strip()[:80]
        email = (request.data.get("email") or "").strip().lower()
        if not name or not email:
            return Response({"error": "missing_fields"}, status=400)
        try:
            validate_email(email)
        except ValidationError:
            return Response({"error": "bad_email"}, status=400)
        if User.objects.filter(email__iexact=email).exists():
            return Response({"error": "email_taken"}, status=400)
        course = (request.data.get("course") or "")[:60] or "Noorani Qaida"
        args = self._pkg_args(request.data)
        if args["custom"] and not valid_custom_slot_selection(
                args["custom_slots"], args["duration_min"] or 30):
            return Response({"error": "custom_slots_required"}, status=400)
        if args["package_id"] and not args["custom"] and not resolve_package(args["package_id"], course):
            return Response({"error": "bad_package"}, status=400)
        user = User.objects.create_user(
            email=email, password=password, name=name,
            phone=(request.data.get("phone") or "")[:30], role="student")
        adm = Admission.objects.create(
            user=user, phone=user.phone, email=email, course=course,
            age=(request.data.get("age") or "")[:10],
            gender=(request.data.get("gender") or "")[:16])
        if args["custom"] or args["package_id"]:
            pkg_result, err = setup_admission_package(adm, course, **args)
        else:
            pkg_result, err = setup_bare_admission(adm, course)
            notify_admins("admission", "New student registration: %s (%s, %s). Package not selected yet."
                          % (name, adm.code, adm.course or "course"))
        if err:
            user.delete()
            return Response({"error": err}, status=400)
        inv = pkg_result.get("invoice") if pkg_result else None
        token, _ = Token.objects.get_or_create(user=user)
        out = {"id": adm.code, "name": name, "course": adm.course,
               "packageMode": adm.package_mode, "package": adm.package.slug if adm.package_id else "",
               "packageName": (adm.package_snapshot or {}).get("name", ""),
               "invoiceRef": inv.ref if inv else "", "invoiceAmount": inv.amount if inv else 0}
        return Response({"ok": True, "token": token.key, "user": UserSerializer(user).data,
                         "students": [out]})

    def _make_child(self, parent, kid, password):
        name = (kid.get("name") or "").strip()[:80]
        if not name:
            return {"error": "child name required"}
        email = str(kid.get("email") or "").strip().lower()
        if not email:
            return {"error": "child_email_required", "name": name}
        try:
            validate_email(email)
        except ValidationError:
            return {"error": "bad_email", "name": name}
        if User.objects.filter(email__iexact=email).exists():
            return {"error": "email_taken", "name": name}
        child_password = str(kid.get("password") or "")
        if len(child_password) < 6:
            return {"error": "weak_child_password", "name": name}
        user = User.objects.create_user(
            email=email, password=child_password,
            name=name, role="student", parent=parent)
        course = (kid.get("course") or "")[:60] or "Noorani Qaida"
        adm = Admission.objects.create(
            user=user, parent=parent, parent_name=parent.name, phone=parent.phone,
            course=course, age=(kid.get("age") or "")[:10],
            gender=(kid.get("gender") or "")[:16])
        args = self._pkg_args(kid)
        if args["custom"] or args["package_id"]:
            pkg_result, err = setup_admission_package(adm, course, **args)
        else:
            pkg_result, err = setup_bare_admission(adm, course)
        if err:
            user.delete()
            return {"error": err, "name": name}
        inv = pkg_result.get("invoice") if pkg_result else None
        notify_admins("admission", "New admission: %s (%s) under %s."
                      % (name, adm.course, parent.name))
        return {"id": adm.code, "name": name, "course": adm.course,
                "packageMode": adm.package_mode, "package": adm.package.slug if adm.package_id else "",
                "packageName": (adm.package_snapshot or {}).get("name", ""),
                "invoiceRef": inv.ref if inv else "", "invoiceAmount": inv.amount if inv else 0}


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
        email = (request.data.get("email") or "").strip().lower()
        if not name:
            return Response({"error": "missing_child"}, status=400)
        if not email:
            return Response({"error": "child_email_required"}, status=400)
        try:
            validate_email(email)
        except ValidationError:
            return Response({"error": "bad_email"}, status=400)
        if User.objects.filter(email__iexact=email).exists():
            return Response({"error": "email_taken"}, status=400)
        if len(password) < 6:
            return Response({"error": "weak_child_password"}, status=400)
        course = (request.data.get("course") or "")[:60] or "Noorani Qaida"
        custom = bool(request.data.get("customPackage") or request.data.get("packageMode") == "custom")
        package_id = request.data.get("package") or request.data.get("packageId")
        custom_slots = request.data.get("customSlots") or request.data.get("slots") or []
        duration_min = request.data.get("durationMin") or request.data.get("durMin")
        if custom and not valid_custom_slot_selection(custom_slots, duration_min or 30):
            return Response({"error": "custom_slots_required"}, status=400)
        if package_id and not custom and not resolve_package(package_id, course):
            return Response({"error": "bad_package"}, status=400)
        user = User.objects.create_user(
            email=email, password=password, name=name,
            role="student", parent=request.user)
        adm = Admission.objects.create(
            user=user, parent=request.user, parent_name=request.user.name,
            phone=request.user.phone, course=course,
            age=(request.data.get("age") or "")[:10],
            gender=(request.data.get("gender") or "")[:16])
        if custom or package_id:
            pkg_result, err = setup_admission_package(adm, course, package_id=package_id,
                                                      custom=custom, custom_slots=custom_slots,
                                                      duration_min=duration_min)
        else:
            pkg_result, err = setup_bare_admission(adm, course)
        if err:
            user.delete()
            return Response({"error": err}, status=400)
        inv = pkg_result.get("invoice") if pkg_result else None
        notify_admins("admission", "New child admission: %s (%s) under parent %s."
                      % (name, course, request.user.name))
        return Response({"ok": True, "student": {
            "id": adm.code, "name": name, "course": adm.course,
            "packageMode": adm.package_mode, "package": adm.package.slug if adm.package_id else "",
            "packageName": (adm.package_snapshot or {}).get("name", ""),
            "invoiceRef": inv.ref if inv else "", "invoiceAmount": inv.amount if inv else 0}})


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
        try:
            policy.apply_unpaid_enforcement()
        except Exception:
            pass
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
        if u.role == "teacher":
            # Teacher identity and contact details are public-facing, so they
            # follow the same admin-approval path as the teaching profile.
            change, err = request_teacher_profile_change(u, request.data)
            if err:
                return Response({"error": err}, status=400)
            return Response({
                "ok": True,
                "pending": True,
                "user": UserSerializer(u).data,
                "profileChange": TeacherProfileChangeSerializer(change).data,
            })
        name = (request.data.get("name") or "").strip()[:80]
        if not name:
            return Response({"error": "missing_fields"}, status=400)
        u.name = name
        if "phone" in request.data:
            u.phone = (request.data["phone"] or "")[:30]
        u.save()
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
