"""API endpoints mirroring the previous server's RPCs (same rules, same shapes)."""
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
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
    Payroll,
    Quiz,
    Review,
    SiteSettings,
    StartupSetup,
    DashboardGuideProgress,
    Slot,
    Step,
    TeacherInterest,
    TeacherProfile,
    TeacherProfileChange,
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
    ClassRequestSerializer,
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
    PackageSlotSerializer,
    PageSerializer,
    PayrollSerializer,
    QuizPublicSerializer,
    QuizSerializer,
    ReviewSerializer,
    SettingsSerializer,
    SlotSerializer,
    StepSerializer,
    TeacherProfileChangeSerializer,
    TeacherProfileSerializer,
    UserSerializer,
)
from . import package_policy as policy
from .lifecycle import advance_lesson_lifecycle
from .views_auth import (
    apply_teacher_profile_change,
    current_teacher_profile_values,
    notify,
    notify_admins,
    request_teacher_profile_change,
)


# ---------------------------------------------------------------- helpers

def num(old_id):
    """'L-12' -> 12, 'u-5' -> 5. Slugs/codes pass through untouched."""
    try:
        s = str(old_id or "")
        if "-" in s:
            head, tail = s.rsplit("-", 1)
            if head and tail.isdigit() and len(head) <= 4:
                return int(tail)
    except Exception:
        pass
    return old_id


def assign_profile_courses(prof, wanted):
    """Publish only active courses, and publish the teacher only if any remain."""
    valid = []
    for cid in (wanted or [])[:20]:
        c = Course.objects.filter(slug=str(cid)).first()
        if c is None:
            try:
                c = Course.objects.filter(pk=int(str(cid))).first()
            except (TypeError, ValueError):
                c = None
        if c and c.active:
            valid.append(c)
    prof.courses.set(valid)
    prof.active = bool(valid)
    prof.save()
    return valid


def ms_now():
    return int(timezone.now().timestamp() * 1000)


def ms_dt(dt):
    if not dt:
        return 0
    try:
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def from_ms(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    if not v:
        return None
    return datetime.fromtimestamp(v / 1000, tz=dt_timezone.utc)


def uid_of(user):
    return "u-%d" % user.id


def reg_owner(code):
    try:
        return Admission.objects.select_related("user", "parent").get(code=code)
    except Admission.DoesNotExist:
        return None


def owns_reg(user, code):
    if not code:
        return False
    adm = reg_owner(code)
    if not adm:
        return False
    if adm.user_id == user.id:
        return True
    if adm.parent_id == user.id or (adm.user_id and adm.user.parent_id == user.id):
        return True
    if user.email and (adm.email == user.email or adm.user.email == user.email):
        return True
    return False


def teacher_name_aliases(user):
    """Current and legacy display names for a teacher account."""
    names = {str(getattr(user, "name", "") or "").strip()}
    try:
        profile = user.profile
        if profile.name:
            names.add(str(profile.name).strip())
        display = profile.display_name()
        if display:
            names.add(str(display).strip())
    except Exception:
        pass
    return {name for name in names if name}


def teacher_student_codes(user):
    """Student codes a teacher may see: assigned admissions plus lesson history."""
    if not user or getattr(user, "role", None) != "teacher":
        return set()
    names = teacher_name_aliases(user)
    codes = set(Admission.objects.filter(teacher__in=names).values_list("code", flat=True))
    lesson_scope = Q(teacher=user)
    for name in names:
        if name:
            lesson_scope |= Q(teacher_name__iexact=name)
    taught_lessons = Lesson.objects.filter(lesson_scope)
    codes.update(
        taught_lessons.exclude(student_code="")
        .values_list("student_code", flat=True)
    )
    # Newer lessons may point to the admission FK without duplicating its code
    # into the legacy student_code column.
    codes.update(
        taught_lessons.exclude(admission__isnull=True)
        .values_list("admission__code", flat=True)
    )
    # Group-class students may exist only in the JSON roster, with no
    # student_code/admission FK on the lesson itself.
    for lesson in taught_lessons.only("roster"):
        for entry in (lesson.roster or []):
            if isinstance(entry, dict) and entry.get("studentId"):
                codes.add(str(entry["studentId"]))
    return codes


def teacher_parent_contact_ids(user):
    """Parent accounts a teacher may message through their own student links."""
    if not user or getattr(user, "role", None) != "teacher":
        return set()
    codes = teacher_student_codes(user)
    ids = set()
    admissions = Admission.objects.filter(code__in=codes).select_related("user", "parent")
    for adm in admissions:
        if adm.user_id and adm.user.role == "parent":
            ids.add(adm.user_id)
        if adm.parent_id:
            ids.add(adm.parent_id)
        if adm.user_id and adm.user.parent_id:
            ids.add(adm.user.parent_id)
    return ids


def message_recipient_ids(user):
    """Server-side counterpart of the inbox contact list."""
    if user.role == "admin" or user.is_staff:
        return set(User.objects.filter(is_active=True).exclude(pk=user.pk)
                   .values_list("id", flat=True))
    if user.role in ("parent", "student"):
        return set(User.objects.filter(is_active=True, role__in=("teacher", "admin"))
                   .values_list("id", flat=True))
    if user.role == "teacher":
        ids = teacher_parent_contact_ids(user)
        ids.update(User.objects.filter(is_active=True, role="admin")
                   .values_list("id", flat=True))
        return ids
    return set()


def my_admission(user, course=None):
    qs = Admission.objects.filter(Q(user=user) | Q(parent=user)).order_by("-created_at")
    wanted = str(course or "").strip().casefold()
    if wanted:
        # A student may have one admission per course. Pick the course the
        # caller is actually changing instead of blindly taking the newest.
        for adm in qs:
            snap = adm.package_snapshot if isinstance(adm.package_snapshot, dict) else {}
            names = [
                adm.course,
                adm.package.course.name if adm.package_id and adm.package.course_id else "",
                snap.get("courseName") or "",
            ]
            if any(str(n or "").strip().casefold() == wanted for n in names):
                return adm
        return None
    return qs.first()


def norm_text(value):
    return str(value or "").strip().casefold()


def teacher_profile_courses(prof):
    return {norm_text(c.name) for c in prof.courses.all()} | {
        norm_text(c.slug) for c in prof.courses.all()
    }


def teacher_assigned_courses(user):
    """Course names/slugs a teacher is authorized to teach and assess."""
    if not user or getattr(user, "role", None) != "teacher":
        return set()
    codes = teacher_student_codes(user)
    names = {
        norm_text(value) for value in
        Admission.objects.filter(code__in=codes).values_list("course", flat=True)
        if norm_text(value)
    }
    try:
        prof = user.profile
        if prof.active:
            names.update(teacher_profile_courses(prof))
    except Exception:
        pass
    return names


def quiz_courses_for(user):
    """Raw course names this user may see quizzes for; None means all."""
    if user.role == "admin" or user.is_staff:
        return None
    if user.role == "teacher":
        codes = teacher_student_codes(user)
        names = set(Admission.objects.filter(code__in=codes).values_list("course", flat=True))
        names.update(Quiz.objects.filter(by=user.name).exclude(course="")
                     .values_list("course", flat=True))
        try:
            prof = user.profile
            names.update(c.name for c in prof.courses.all())
        except Exception:
            pass
        return {n for n in names if n}
    scope = Q(user=user) | Q(parent=user) | Q(user__parent=user)
    if user.email:
        scope |= Q(email=user.email)
    qs = Admission.objects.filter(scope).exclude(course="")
    return set(qs.values_list("course", flat=True))


def resolve_teacher(name):
    """Published teacher with a real login, matched by display/user name."""
    name = str(name or "").strip()
    if not name:
        return None
    return User.objects.filter(
        Q(profile__active=True),
        Q(name__iexact=name) | Q(profile__name__iexact=name),
        role="teacher", is_active=True,
    ).first()


def link_admission_teacher(adm, teacher):
    """Keep the student roster/permission lookup in sync with the lesson."""
    if adm and teacher:
        adm.teacher = teacher.name
        adm.save(update_fields=["teacher"])


def teacher_has_overlap(teacher, start, dur_min, exclude_lesson_id=None):
    """Return true when this teacher already has a lesson overlapping the interval."""
    if not teacher or not start:
        return False
    end = start + timedelta(minutes=dur_min or 30)
    possible = Lesson.objects.filter(
        teacher=teacher, starts_at__lt=end,
        starts_at__gt=start - timedelta(minutes=180),
        status__in=("scheduled", "live", "requested")
    )
    if exclude_lesson_id:
        possible = possible.exclude(pk=exclude_lesson_id)
    return any(row.starts_at and
               row.starts_at + timedelta(minutes=row.duration_min or 30) > start
               for row in possible)


def reserve_teacher(course_name, start_ms, dur_min):
    """Least-loaded published teacher for this course (None if nobody free)."""
    start = from_ms(start_ms)
    if not start:
        return None
    end = start + timedelta(minutes=dur_min or 30)
    wanted = norm_text(course_name)
    best, best_load = None, None
    qs = TeacherProfile.objects.filter(active=True, user__role="teacher",
                                       user__is_active=True).prefetch_related("courses")
    for prof in qs:
        if not prof.user:
            continue
        if wanted and wanted not in teacher_profile_courses(prof):
            continue
        if teacher_has_overlap(prof.user, start, dur_min):
            continue
        load = Lesson.objects.filter(
            teacher=prof.user, starts_at__lt=end,
            starts_at__gt=start - timedelta(minutes=180),
            status__in=("scheduled", "live", "requested")).count()
        if best is None or load < best_load:
            best, best_load = prof, load
    return best


def resolve_package(value, course=None):
    """Accept a package slug, id or display name, optionally scoped to a course."""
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
        found = qs.filter(cq).first()
        if found:
            return found
    return qs.first()


def clamp_minutes(value, default=30):
    try:
        return max(15, min(180, int(value)))
    except (TypeError, ValueError):
        return default


def custom_package_price(duration_min):
    """Custom availability pricing: 30 min = $50, 60 min = $80."""
    try:
        return 80 if int(duration_min or 30) >= 60 else 50
    except (TypeError, ValueError):
        return 50


def package_snapshot(pkg):
    if not pkg:
        return {}
    course = pkg.course
    slots = []
    for s in pkg.slots.filter(active=True).select_related("teacher").order_by("order", "id"):
        slots.append({
            "id": "PS-%d" % s.id,
            "label": s.label or "",
            "weekday": s.weekday,
            "startTime": s.start_time or "",
            "durationMin": s.duration_min or pkg.duration_min or 30,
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


WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def normalize_custom_slots(raw, default_duration=30):
    """Group custom availability into at most three recurring times.

    Days and times are independent: choosing Mon+Tue and 16:00/17:00 means two
    time options, each repeating on both days. Older clients sent one row per
    day/time combination; those rows are merged by time here too.
    """
    if not isinstance(raw, list):
        return []
    groups = []
    index = {}
    for item in raw[:21]:
        if not isinstance(item, dict):
            continue
        start_time = str(item.get("startTime") or item.get("time") or "").strip()[:16]
        try:
            hh, mm = [int(x) for x in start_time.split(":", 1)]
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                continue
            start_time = "%02d:%02d" % (hh, mm)
        except Exception:
            continue
        dur = clamp_minutes(item.get("durationMin") or item.get("durMin") or default_duration,
                            default_duration)
        values = item.get("weekdays")
        if not isinstance(values, (list, tuple)):
            values = [item.get("weekday")]
        group_key = (start_time, dur)
        group = index.get(group_key)
        if group is None:
            if len(groups) >= 3:
                continue
            group = {"startTime": start_time, "durationMin": dur, "weekdays": []}
            index[group_key] = group
            groups.append(group)
        for value in values:
            try:
                weekday = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= weekday <= 6 and weekday not in group["weekdays"]:
                group["weekdays"].append(weekday)
    out = []
    for group in groups:
        weekdays = sorted(group["weekdays"])
        if not weekdays:
            continue
        day_label = ", ".join(WEEKDAY_NAMES[value] for value in weekdays)
        out.append({
            "id": "CS-%d" % (len(out) + 1),
            "label": "%s %s" % (day_label, group["startTime"]),
            "weekdays": weekdays,
            "weekday": weekdays[0],
            "weekdayLabel": day_label,
            "startTime": group["startTime"],
            "durationMin": group["durationMin"],
        })
    return out


def next_weekday_ts(weekday, start_time, duration_min=30):
    try:
        hh, mm = [int(x) for x in str(start_time or "00:00").split(":", 1)]
    except Exception:
        hh, mm = 0, 0
    n = timezone.now()
    days_ahead = (int(weekday) - n.weekday()) % 7
    dt = (n + timedelta(days=days_ahead)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    if dt <= n + timedelta(minutes=5):
        dt += timedelta(days=7)
    return int(dt.timestamp() * 1000)


def fixed_package_slots(pkg):
    slots = []
    for s in PackageSlot.objects.filter(package=pkg, active=True).select_related("teacher").order_by("order", "id"):
        slots.append({
            "id": "PS-%d" % s.id, "label": s.label or "", "weekday": s.weekday,
            "startTime": s.start_time or "", "durationMin": s.duration_min or pkg.duration_min or 30,
            "teacherUid": ("u-%d" % s.teacher_id) if s.teacher_id else "",
            "teacherName": s.teacher_name or (s.teacher.name if s.teacher_id else ""),
            "teacherId": s.teacher_id, "teacher": s.teacher,
        })
    return slots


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


def student_has_unpaid_invoice(student_uid=None, student_code=""):
    qs = Invoice.objects.filter(status__in=("unpaid", "pending_cash"))
    if student_uid:
        return qs.filter(Q(student_id=student_uid) | Q(student_uid=student_uid)).exists()
    if student_code:
        return qs.filter(student_code=student_code).exists()
    return False


def duration_from_request(d, adm=None, default=30):
    """Explicit override wins; otherwise inherit the selected package length."""
    raw = d.get("durMin") or d.get("durationMin")
    if raw not in (None, ""):
        return clamp_minutes(raw, default)
    pkg = resolve_package(d.get("packageId") or d.get("package"), getattr(adm, "course", None))
    if not pkg and adm:
        pkg = getattr(adm, "package", None)
    if pkg:
        return clamp_minutes(pkg.duration_min, default)
    snap = getattr(adm, "package_snapshot", None) if adm else None
    if isinstance(snap, dict) and snap.get("durationMin"):
        return clamp_minutes(snap.get("durationMin"), default)
    return clamp_minutes(default, default)


def active_teachers_for_course(course_name):
    """Published teachers with a real login, filtered by assigned course."""
    wanted = norm_text(course_name)
    out = []
    qs = TeacherProfile.objects.filter(
        active=True, user__role="teacher", user__is_active=True
    ).select_related("user").prefetch_related("courses")
    for prof in qs:
        if prof.user and (not wanted or wanted in teacher_profile_courses(prof)):
            out.append(prof.user)
    return out


def teacher_matches_course(teacher, course_name):
    prof = TeacherProfile.objects.filter(user=teacher, active=True).first()
    if not prof:
        return False
    wanted = norm_text(course_name)
    return not wanted or wanted in teacher_profile_courses(prof)


def teacher_load(teacher, start, dur_min):
    end = start + timedelta(minutes=dur_min or 30)
    return Lesson.objects.filter(
        teacher=teacher, starts_at__lt=end,
        starts_at__gt=start - timedelta(minutes=180),
        status__in=("scheduled", "live", "requested")).count()


def notify_family(cr, kind, text):
    """Notify the student account and the parent once per family."""
    seen = set()
    for user in (cr.admission.user, cr.admission.parent):
        if user and user.id not in seen:
            notify(user, kind, text)
            seen.add(user.id)


def family_requests(user, qs):
    q = Q(student=user) | Q(admission__user=user) | Q(admission__parent=user)
    if getattr(user, "email", ""):
        q = q | Q(admission__email__iexact=user.email)
    return qs.filter(q).distinct()


class ReviewThrottle(UserRateThrottle):
    scope = "review"


# ---------------------------------------------------------------- public site content

class ContentView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        from django.db.models import Avg
        from .serializers import nested_settings
        s = SiteSettings.load()
        regs = Admission.objects.count()
        staff = TeacherProfile.objects.filter(active=True).exclude(courses=None).count()
        agg = Review.objects.filter(active=True).aggregate(a=Avg("stars"))
        rating = round(agg["a"] or 0, 1)
        k = nested_settings(s)
        k["kpis"] = {
            "students": s.kpi_students or str(regs),
            "teachers": s.kpi_teachers or str(staff),
            "rating": s.kpi_rating or (str(rating) if rating else ""),
            "countries": s.kpi_countries or "",
        }
        return Response({
            "ok": True,
            "settings": k,
            "faqs": FaqSerializer(Faq.objects.filter(active=True), many=True).data,
            "slots": SlotSerializer(Slot.objects.filter(active=True), many=True).data,
            "steps": StepSerializer(Step.objects.filter(active=True), many=True).data,
            "news": NewsSerializer(NewsItem.objects.filter(active=True), many=True).data,
            "pages": PageSerializer(Page.objects.all(), many=True).data,
            "kpis": k["kpis"],
        })


class SettingsView(APIView):
    permission_classes = [IsAdmin]

    def put(self, request):
        from .serializers import nested_settings, apply_nested_settings
        s = SiteSettings.load()
        data = request.data if isinstance(request.data, dict) else {}
        apply_nested_settings(s, data)
        s.save()
        return Response({"ok": True, "settings": nested_settings(s)})


# ---------------------------------------------------------------- catalog (courses, packages, reviews, faqs...)

class PublicReadMixin:
    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [AllowAny()]
        return [IsAdmin()]


class CourseViewSet(PublicReadMixin, viewsets.ModelViewSet):
    queryset = Course.objects.all()
    serializer_class = CourseSerializer
    lookup_field = "slug"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not (u.is_authenticated and (u.role == "admin" or u.is_staff)):
            qs = qs.filter(active=True)
        return qs

    def perform_create(self, serializer):
        data = dict(serializer.validated_data)
        slug = str(self.request.data.get("id") or data.get("slug") or "").strip()[:40]
        serializer.save(slug=slug or None)

    def perform_update(self, serializer):
        slug = str(self.request.data.get("id") or "").strip()[:40]
        if slug and slug != serializer.instance.slug:
            serializer.save(slug=slug)
        else:
            serializer.save()


class PackageViewSet(PublicReadMixin, viewsets.ModelViewSet):
    queryset = Package.objects.prefetch_related("slots", "slots__teacher", "course").all().order_by("id")
    serializer_class = PackageSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not (u.is_authenticated and (u.role == "admin" or u.is_staff)):
            qs = qs.filter(active=True)
        course = self.request.query_params.get("course") or self.request.query_params.get("courseId")
        if course:
            c = str(course).strip()
            qs = qs.filter(Q(course__slug=c) | Q(course__name__iexact=c) | Q(course__isnull=True))
        return qs

    def _resolve_course(self, data):
        raw = data.get("course") or data.get("courseId") or data.get("course_id") or ""
        if isinstance(raw, dict):
            raw = raw.get("slug") or raw.get("id") or raw.get("name") or ""
        raw = str(raw).strip()
        if not raw:
            return None
        return Course.objects.filter(Q(slug=raw) | Q(name__iexact=raw)).first()

    def _save_slots(self, pkg, slots):
        if not isinstance(slots, list):
            return
        pkg.slots.all().delete()
        for i, raw in enumerate(slots[:40]):
            if not isinstance(raw, dict):
                continue
            label = str(raw.get("label") or "").strip()[:120]
            start_time = str(raw.get("startTime") or raw.get("time") or "").strip()[:16]
            try:
                weekday = int(raw.get("weekday") or 0)
            except (TypeError, ValueError):
                weekday = 0
            weekday = max(0, min(6, weekday))
            try:
                dur = int(raw.get("durationMin") or raw.get("durMin") or 0)
            except (TypeError, ValueError):
                dur = 0
            dur = max(0, min(180, dur))
            teacher = resolve_teacher(raw.get("teacherName") or raw.get("teacher") or raw.get("teacherUid"))
            if not teacher and raw.get("teacherUid"):
                teacher = resolve_teacher(raw.get("teacherUid"))
            PackageSlot.objects.create(
                package=pkg, teacher=teacher,
                teacher_name=teacher.name if teacher else str(raw.get("teacherName") or "")[:80],
                label=label, weekday=weekday, start_time=start_time,
                duration_min=dur, active=bool(raw.get("active", True)),
                order=int(raw.get("order") or i))

    def perform_create(self, serializer):
        slug = str(self.request.data.get("id") or "").strip()[:40]
        course = self._resolve_course(self.request.data)
        pkg = serializer.save(slug=slug or None, course=course)
        self._save_slots(pkg, self.request.data.get("slots"))

    def perform_update(self, serializer):
        slug = str(self.request.data.get("id") or "").strip()[:40]
        course = self._resolve_course(self.request.data)
        kwargs = {}
        if slug and slug != serializer.instance.slug:
            kwargs["slug"] = slug
        if course is not None or "course" in self.request.data or "courseId" in self.request.data:
            kwargs["course"] = course
        pkg = serializer.save(**kwargs)
        if "slots" in self.request.data:
            self._save_slots(pkg, self.request.data.get("slots"))


class ReviewViewSet(PublicReadMixin, viewsets.ModelViewSet):
    queryset = Review.objects.all().order_by("-created_at")
    serializer_class = ReviewSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [AllowAny()]
        if self.action == "submit":
            return [IsParentOrStudent()]
        return [IsAdmin()]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action in ("list", "retrieve"):
            u = self.request.user
            if not (getattr(u, "is_staff", False) or getattr(u, "role", None) == "admin"):
                qs = qs.filter(active=True)
        return qs

    @action(detail=False, methods=["post"],
            permission_classes=[IsParentOrStudent], throttle_classes=[ReviewThrottle])
    def submit(self, request):
        """Parent/student review form (modal). Saved hidden until admin publishes."""
        name = (request.data.get("name") or "")[:80].strip()
        text = (request.data.get("text") or "")[:600].strip()
        try:
            stars = int(request.data.get("stars", 5))
        except (TypeError, ValueError):
            stars = 5
        stars = stars if 1 <= stars <= 5 else 5
        if len(name) < 2 or len(text) < 10:
            return Response({"error": "missing_fields"}, status=400)
        if Review.objects.count() >= 10000:
            return Response({"error": "full"}, status=400)
        r = Review.objects.create(name=name, text=text, stars=stars, active=False)
        notify_admins("review",
                      "New family review from %s — publish it from Admin → Reviews." % name)
        return Response({"ok": True, "review": ReviewSerializer(r).data}, status=201)


class SimpleViewSet(PublicReadMixin, viewsets.ModelViewSet):
    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not (u.is_authenticated and (u.role == "admin" or u.is_staff)):
            qs = qs.filter(active=True)
        return qs


class FaqViewSet(SimpleViewSet):
    queryset = Faq.objects.all()
    serializer_class = FaqSerializer


class SlotViewSet(SimpleViewSet):
    queryset = Slot.objects.all()
    serializer_class = SlotSerializer


class StepViewSet(SimpleViewSet):
    queryset = Step.objects.all()
    serializer_class = StepSerializer


class NewsViewSet(SimpleViewSet):
    queryset = NewsItem.objects.all()
    serializer_class = NewsSerializer


class PageViewSet(PublicReadMixin, viewsets.ModelViewSet):
    queryset = Page.objects.all()
    serializer_class = PageSerializer
    lookup_field = "slug"
    lookup_url_kwarg = "pk"

    def perform_update(self, serializer):
        data = dict(self.request.data)
        data["custom"] = True
        ser = self.get_serializer(self.get_object(), data=data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()


# ---------------------------------------------------------------- users & teachers

class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all().order_by("-created_at")
    serializer_class = UserSerializer
    permission_classes = [IsAdmin]

    def get_queryset(self):
        qs = super().get_queryset()
        role = self.request.query_params.get("role")
        if role:
            qs = qs.filter(role=role)
        return qs

    def list(self, request, *args, **kwargs):
        users = list(self.get_queryset().order_by("-created_at")[:500])
        return Response({"ok": True, "total": User.objects.count(),
                         "users": UserSerializer(users, many=True).data})

    @action(detail=False, methods=["get"])
    def dashboard(self, request):
        """Untruncated admin KPIs; list endpoints intentionally return bounded pages."""
        now = timezone.now()
        unpaid = Invoice.objects.filter(status__in=("unpaid", "pending_cash"))
        pending_payroll = Payroll.objects.filter(status="pending")
        upcoming = Lesson.objects.filter(
            status="scheduled", starts_at__gte=now,
            starts_at__lt=now + timedelta(days=30))
        return Response({
            "ok": True,
            "students": User.objects.filter(role="student", is_active=True).count(),
            "parents": User.objects.filter(role="parent", is_active=True).count(),
            "activeTeachers": User.objects.filter(role="teacher", is_active=True).count(),
            "pendingTeachers": User.objects.filter(role="teacher", is_active=False).count(),
            "profilesNeedCourses": TeacherProfile.objects.filter(
                active=True, user__is_active=True
            ).annotate(course_count=Count("courses", distinct=True)).filter(
                course_count=0).count(),
            "openRequests": AccountRequest.objects.filter(status="open").count(),
            "openTrials": Booking.objects.filter(status="open").count(),
            "requestedLessons": Lesson.objects.filter(status="requested").count(),
            "upcomingLessons30d": upcoming.count(),
            "unpaidInvoices": unpaid.count(),
            "unpaidInvoiceAmount": unpaid.aggregate(total=Sum("amount"))["total"] or 0,
            "pendingPayroll": pending_payroll.count(),
            "pendingPayrollAmount": pending_payroll.aggregate(total=Sum("amount"))["total"] or 0,
            "openComplaints": Complaint.objects.exclude(status="resolved").count(),
            "homeworkToGrade": Assignment.objects.filter(status="submitted").count(),
            "certificatesIssued": Cert.objects.count(),
            "paidInvoiceAmount": Invoice.objects.filter(status="paid").aggregate(
                total=Sum("amount"))["total"] or 0,
            "paidPayrollAmount": Payroll.objects.filter(status="paid").aggregate(
                total=Sum("amount"))["total"] or 0,
        })

    @action(detail=False, methods=["post"])
    def create_user(self, request):
        """Admin registers any login directly (old adminCreateUser)."""
        d = request.data
        name = (d.get("name") or "").strip()[:80]
        email = (d.get("email") or "").strip().lower()
        phone = (d.get("phone") or "")[:30]
        role = d.get("role") if d.get("role") in ("parent", "teacher", "student", "admin") else None
        pw = d.get("password") or ""
        if not name or not email:
            return Response({"error": "missing_fields"}, status=400)
        if not role:
            return Response({"error": "bad_role"}, status=400)
        if len(pw) < 6:
            return Response({"error": "weak_password"}, status=400)
        if User.objects.filter(email=email).exists():
            return Response({"error": "email_taken"}, status=400)
        u = User.objects.create_user(email=email, password=pw, name=name, phone=phone,
                                     role=role, is_active=True,
                                     is_staff=(role == "admin"),
                                     is_superuser=(role == "admin"))
        if role == "teacher":
            TeacherProfile.objects.filter(user__isnull=True, name=u.name).update(user=u)
            TeacherProfile.objects.get_or_create(user=u)
        notify(u, "approval", "Your Noor-E-Quran login is ready (%s). Login with %s."
               % (role, email))
        return Response({"ok": True, "user": {"id": "u-%d" % u.id, "name": u.name,
                                              "email": u.email, "role": u.role}})

    @action(detail=True, methods=["post"])
    def set_role(self, request, pk=None):
        u = self.get_object()
        role = request.data.get("role")
        if role not in ("parent", "teacher", "student", "admin"):
            return Response({"error": "bad_role"}, status=400)
        if u.id == request.user.id and role != "admin":
            return Response({"error": "cant_demote_self"}, status=400)
        u.role = role
        u.is_staff = (role == "admin")
        u.is_superuser = (role == "admin")
        u.save()
        if role == "teacher":
            TeacherProfile.objects.filter(user__isnull=True, name=u.name).update(user=u)
            TeacherProfile.objects.get_or_create(user=u)
        return Response({"ok": True, "user": UserSerializer(u).data})

    @action(detail=True, methods=["post"])
    def set_active(self, request, pk=None):
        u = self.get_object()
        active = request.data.get("active", True)
        active = False if active is False else True
        if u.role == "admin" and not active:
            admins = User.objects.filter(role="admin", is_active=True).count()
            if admins <= 1:
                return Response({"error": "last_admin"}, status=400)
        u.is_active = active
        u.save()
        if u.role == "teacher":
            TeacherProfile.objects.get_or_create(user=u)
        return Response({"ok": True, "user": UserSerializer(u).data})

    @action(detail=True, methods=["post"])
    def approve_teacher(self, request, pk=None):
        u = self.get_object()
        u.is_active = True
        if u.role != "teacher":
            u.role = "teacher"
        u.save()
        TeacherProfile.objects.filter(user__isnull=True, name=u.name).update(user=u)
        TeacherProfile.objects.get_or_create(user=u)
        notify(u, "approval", "Your teacher account is approved. Welcome to Noor-E-Quran!")
        return Response({"ok": True})

    @action(detail=True, methods=["post"])
    def reset_password(self, request, pk=None):
        u = self.get_object()
        pw = request.data.get("newPassword") or request.data.get("password") or ""
        if len(pw) < 6:
            return Response({"error": "weak_password"}, status=400)
        u.set_password(pw)
        u.save()
        return Response({"ok": True})

    @action(detail=True, methods=["post"])
    def set_courses(self, request, pk=None):
        """Legacy route. Accepts u-<id>, t-<id> or a bare profile/user id."""
        raw = str(pk or "")
        prof = None
        if raw.lower().startswith("t-"):
            prof = TeacherProfile.objects.filter(pk=num(raw)).first()
        else:
            user_id = num(raw)
            if isinstance(user_id, int):
                prof = TeacherProfile.objects.filter(user_id=user_id).first()
                if not prof:
                    prof = TeacherProfile.objects.filter(pk=user_id).first()
        if not prof:
            return Response({"error": "not_found"}, status=404)
        valid = assign_profile_courses(prof, request.data.get("courses", []))
        return Response({"id": "t-%d" % prof.id, "name": prof.display_name(),
                         "courses": [c.slug for c in valid]})

    @action(detail=False, methods=["get"])
    def export(self, request):
        out, truncated = [], False
        users = list(User.objects.all().order_by("created_at"))
        by_name = {u.id: u.name for u in users}
        for u in users:
            if len(out) >= 2000:
                truncated = True
                break
            prof = getattr(u, "profile", None)
            try:
                has_prof = prof is not None and prof.id is not None
            except TeacherProfile.DoesNotExist:
                has_prof, prof = False, None
            entry = {"name": u.name, "email": u.email, "phone": u.phone or "",
                     "role": u.role, "active": bool(u.is_active),
                     "parentUid": uid_of(u.parent) if u.parent_id else "",
                     "parentName": by_name.get(u.parent_id, "") if u.parent_id else "",
                     "profile": None}
            if has_prof:
                entry["profile"] = {
                    "spec": prof.spec or "", "exp": prof.exp or "",
                    "edu": prof.edu or "", "lang": prof.lang or "",
                    "tag": prof.tag or "", "gender": prof.gender or "",
                    "subjects": prof.subjects or "",
                    "courses": [c.slug for c in prof.courses.all()][:50],
                }
            out.append(entry)
        return Response({"ok": True, "total": len(users), "truncated": truncated,
                         "users": out})

    @action(detail=False, methods=["post"])
    def import_users(self, request):
        pw = request.data.get("password") or ""
        if len(pw) < 6:
            return Response({"error": "weak_password"}, status=400)
        made, skipped, errs = 0, 0, []
        for entry in (request.data.get("users") or [])[:100]:
            name = str(entry.get("name") or "").strip()[:80]
            email = str(entry.get("email") or "").strip().lower()
            no_mail = not email
            phone = str(entry.get("phone") or "")[:30]
            role = entry.get("role")
            if role not in ("parent", "teacher", "student", "admin"):
                role = "parent"
            if not name or (not no_mail and "@" not in email):
                errs.append({"email": str(entry.get("email") or "")[:80], "error": "bad_record"})
                continue
            if no_mail and role != "student":
                errs.append({"email": "", "error": "bad_record"})
                continue
            if not no_mail and User.objects.filter(email=email).exists():
                skipped += 1
                continue
            if User.objects.count() >= 5000:
                errs.append({"email": email, "error": "full"})
                continue
            email = email or ("%s+%s@import.local"
                              % (name.split()[0].lower(), secrets.token_hex(3)))
            u = User.objects.create_user(
                email=email, password=pw, name=name, phone=phone, role=role,
                is_active=(entry.get("active") is not False),
                is_staff=(role == "admin"))
            if role == "student" and (
                    str(entry.get("parentUid") or "") or str(entry.get("parentName") or "")):
                pkey, pname = str(entry.get("parentUid") or ""), str(entry.get("parentName") or "")
                parent = None
                if pkey.startswith("u-"):
                    try:
                        parent = User.objects.filter(pk=num(pkey)).first()
                    except (TypeError, ValueError):
                        parent = None
                if parent is None and pname:
                    parent = User.objects.filter(role="parent", name=pname).first()
                if parent:
                    u.parent = parent
                    u.save()
            if role == "teacher":
                prof, _ = TeacherProfile.objects.get_or_create(user=u)
                pr = entry.get("profile") or {}
                if isinstance(pr, dict):
                    for f in ("spec", "exp", "edu", "lang", "tag", "gender", "subjects"):
                        if pr.get(f):
                            setattr(prof, f, str(pr[f])[:200])
                    courses = pr.get("courses") or []
                    if isinstance(courses, list):
                        slugs = [str(c)[:60] for c in courses[:50]]
                        prof.courses.set(Course.objects.filter(slug__in=slugs))
                    prof.save()
                notify(u, "approval", "Your Noor-E-Quran login is restored (%s). Login with %s."
                       % (role, email if "@import.local" not in email else "your Student ID"))
            else:
                notify(u, "approval", "Your Noor-E-Quran login is restored (%s)." % role)
            made += 1
        return Response({"ok": True, "created": made, "skipped": skipped,
                         "errors": errs[:20]})


class TeacherProfileViewSet(viewsets.ModelViewSet):
    queryset = TeacherProfile.objects.all()
    serializer_class = TeacherProfileSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not (u.is_authenticated and (u.role == "admin" or u.is_staff)):
            qs = qs.filter(active=True, courses__isnull=False).distinct()
        return qs

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [AllowAny()]
        if self.action == "mine":
            return [IsAuthenticated()]
        return [IsAdmin()]

    def create(self, request, *args, **kwargs):
        d = request.data
        prof = TeacherProfile.objects.create(
            name=str(d.get("name") or "")[:80], spec=str(d.get("spec") or "")[:120],
            exp=str(d.get("exp") or "")[:40], edu=str(d.get("edu") or "")[:120],
            lang=str(d.get("lang") or "")[:80], tag=str(d.get("tag") or "")[:80],
            gender=str(d.get("gender") or "")[:16], subjects=str(d.get("subjects") or "")[:200],
            active=bool(d.get("active", True)))
        return Response(TeacherProfileSerializer(prof).data, status=201)

    def update(self, request, *args, **kwargs):
        prof = self.get_object()
        d = request.data
        for f in ("spec", "exp", "edu", "lang", "tag", "gender", "subjects"):
            if f in d:
                setattr(prof, f, str(d[f])[:200])
        if "name" in d and not prof.user:
            prof.name = str(d["name"])[:80]
        if "active" in d:
            prof.active = bool(d["active"])
        prof.save()
        return Response(TeacherProfileSerializer(prof).data)

    @action(detail=True, methods=["post"])
    def set_courses(self, request, pk=None):
        """Admin-only course assignment using the teacher profile id."""
        prof = self.get_object()
        valid = assign_profile_courses(prof, request.data.get("courses", []))
        return Response({"id": "t-%d" % prof.id, "name": prof.display_name(),
                         "courses": [c.slug for c in valid]})

    @action(detail=False, methods=["get"])
    def profile_changes(self, request):
        """Admin review queue for teacher-profile edits (pending changes only)."""
        base = TeacherProfileChange.objects.filter(
            status="open").select_related("user").order_by("-created_at")
        total = base.count()
        return Response({
            "ok": True,
            "total": total,
            "changes": TeacherProfileChangeSerializer(base[:100], many=True).data,
        })

    @action(detail=True, methods=["post"])
    def decide_change(self, request, pk=None):
        """Approve or reject the open profile change for this teacher profile."""
        profile_id = num(pk)
        prof = TeacherProfile.objects.filter(pk=profile_id).first() if profile_id else None
        if not prof or not prof.user:
            return Response({"error": "not_found"}, status=404)
        change = TeacherProfileChange.objects.filter(
            user=prof.user, status="open").order_by("-created_at").first()
        if not change:
            return Response({"error": "not_found"}, status=404)
        approve = request.data.get("approve", True)
        approve = approve is True or str(approve).lower() in ("1", "true", "yes")
        change, prof = apply_teacher_profile_change(
            change, approve=approve, note=str(request.data.get("note") or ""))
        return Response({
            "ok": True,
            "change": TeacherProfileChangeSerializer(change).data,
            "teacher": TeacherProfileSerializer(prof).data,
        })

    @action(detail=False, methods=["get", "put"])
    def mine(self, request):
        u = request.user
        if not (u.role in ("teacher", "admin") or u.is_staff):
            return Response({"error": "forbidden"}, status=403)
        prof = TeacherProfile.objects.filter(user=u).first()
        if not prof:
            same = TeacherProfile.objects.filter(user__isnull=True, name=u.name).first()
            if same:
                same.user = u
                same.save(update_fields=["user"])
                prof = same
        pending = None
        if request.method == "PUT":
            if u.role == "teacher":
                change, err = request_teacher_profile_change(u, request.data)
                if err:
                    return Response({"error": err}, status=400)
                prof = TeacherProfile.objects.filter(user=u).first()
                pending = TeacherProfileChangeSerializer(change).data
            else:
                if not prof:
                    prof = TeacherProfile.objects.create(user=u, name=u.name)
                    notify_admins(
                        "teacher",
                        "New teacher profile: %s — assign courses to publish on Home." % u.name)
                d = request.data
                for f in ("spec", "exp", "edu", "lang", "tag", "gender", "subjects"):
                    if f in d:
                        setattr(prof, f, str(d[f])[:200])
                prof.save()
        if pending is None:
            change = TeacherProfileChange.objects.filter(
                user=u, status="open").order_by("-created_at").first()
            pending = TeacherProfileChangeSerializer(change).data if change else None
        approved = current_teacher_profile_values(u)
        return Response({
            "ok": True,
            "teacher": TeacherProfileSerializer(prof).data if prof else None,
            "fullName": approved["name"],
            "phone": approved["phone"],
            "pending": bool(pending),
            "pendingProfile": pending,
        })


# ---------------------------------------------------------------- admissions & progress

class AdmissionViewSet(viewsets.ModelViewSet):
    queryset = Admission.objects.all().order_by("-created_at")
    serializer_class = AdmissionSerializer
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("mine", "progress_value"):
            return [IsAuthenticated()]
        if self.action == "update_progress":
            return [IsTeacherOrAdmin()]
        if self.action in ("list", "retrieve"):
            return [IsTeacherOrAdmin()]
        return [IsAdmin()]

    def create(self, request, *args, **kwargs):
        return Response({"error": "use_save_endpoint"}, status=405)

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not (u.role == "admin" or u.is_staff):
            if u.role == "teacher":
                qs = qs.filter(code__in=teacher_student_codes(u))
            elif u.role == "parent":
                qs = qs.filter(Q(user=u) | Q(parent=u) | Q(user__parent=u))
            else:
                qs = qs.filter(user=u)
        code = self.request.query_params.get("code")
        if code:
            qs = qs.filter(code=code)
        return qs

    def list(self, request, *args, **kwargs):
        try:
            policy.apply_unpaid_enforcement()
        except Exception:
            pass
        qs = self.get_queryset()
        total = qs.count()
        limit = request.query_params.get("limit")
        offset = request.query_params.get("offset")
        if limit not in (None, "") or offset not in (None, ""):
            try:
                page_size = max(1, min(200, int(limit or 80)))
                page_offset = max(0, min(1000000, int(offset or 0)))
                qs = qs[page_offset:page_offset + page_size]
            except (TypeError, ValueError):
                return Response({"error": "bad_pagination"}, status=400)
        return Response({"ok": True, "regs": AdmissionSerializer(qs, many=True).data, "total": total})

    @action(detail=False, methods=["get"])
    def mine(self, request):
        # Admission records contain student identities and contact details;
        # a phone number alone is not an authorization factor.
        u = request.user
        qs = Admission.objects.filter(
            Q(user=u) | Q(parent=u) | Q(user__parent=u) | Q(email=u.email)
        ).order_by("-created_at")[:20]
        return Response({"ok": True, "regs": AdmissionSerializer(qs, many=True).data})

    @action(detail=False, methods=["post"], permission_classes=[IsAdmin])
    def save(self, request):
        d = request.data
        name = str(d.get("studentName") or "")[:80]
        course = str(d.get("course") or "")[:60]
        if not name or not course:
            return Response({"error": "missing_fields"}, status=400)
        code = str(d.get("id") or "")
        adm = Admission.objects.filter(code=code).select_related("user").first() if code else None
        if code and not adm:
            return Response({"error": "not_found"}, status=404)
        teacher_value = d.get("teacher") if "teacher" in d else (adm.teacher if adm else "")
        teacher = resolve_teacher(teacher_value)
        if str(teacher_value or "").strip() and not teacher:
            return Response({"error": "bad_teacher"}, status=400)
        if teacher and not teacher_matches_course(teacher, course):
            return Response({"error": "teacher_course_mismatch"}, status=400)
        wanted_pkg = d.get("packageId") or d.get("package")
        pkg = resolve_package(wanted_pkg)
        if wanted_pkg not in (None, "") and not pkg:
            return Response({"error": "bad_package"}, status=400)
        if adm:
            u = adm.user
            u.name = name
            email_value = str(d.get("email") or "").strip().lower()[:80]
            if email_value:
                if adm.parent_id:
                    parent = adm.parent
                    if email_value != (parent.email or "").strip().lower():
                        if User.objects.filter(email__iexact=email_value).exclude(pk=parent.pk).exists():
                            return Response({"error": "email_taken"}, status=400)
                        parent.email = email_value
                        parent.save(update_fields=["email"])
                        Admission.objects.filter(parent=parent).update(email=email_value)
                elif email_value != (u.email or "").strip().lower():
                    if User.objects.filter(email__iexact=email_value).exclude(pk=u.pk).exists():
                        return Response({"error": "email_taken"}, status=400)
                    u.email = email_value
            u.save()
            for f in ("parent_name", "phone", "email", "age", "gender", "course", "slot"):
                key = {"parent_name": "parentName"}.get(f, f)
                if key in d:
                    if f == "email":
                        adm.email = email_value
                    else:
                        setattr(adm, f, str(d[key])[:200])
            if "teacher" in d:
                adm.teacher = teacher.name if teacher else ""
            if "package" in d or "packageId" in d:
                adm.package = pkg
            adm.save()
            return Response({"ok": True, "id": adm.code})

        email = str(d.get("email") or "").strip().lower()[:80] or None
        password = str(d.get("password") or "")
        parent_name = str(d.get("parentName") or "")[:80]
        phone = str(d.get("phone") or "")[:30]
        parent = None
        existing_user = User.objects.filter(email__iexact=email).first() if email else None

        if existing_user:
            if existing_user.role == "parent":
                parent = existing_user
                existing_admission = Admission.objects.filter(
                    parent=parent, user__name__iexact=name, course__iexact=course
                ).first()
                if existing_admission:
                    return Response({"ok": True, "id": existing_admission.code,
                                     "existing": True})
                child_email = "%s+%s@child.local" % (
                    parent.email.split("@")[0], secrets.token_hex(3))
                user = User.objects.create_user(
                    email=child_email, password=secrets.token_urlsafe(18),
                    name=name, phone=phone or parent.phone, role="student", parent=parent)
                parent_name = parent.name
                phone = phone or parent.phone
                email = parent.email
            elif existing_user.role == "student":
                user = existing_user
                existing_admission = Admission.objects.filter(
                    user=user, course__iexact=course).first()
                if existing_admission:
                    return Response({"ok": True, "id": existing_admission.code,
                                     "existing": True})
                parent = user.parent
                if parent:
                    parent_name = parent.name
                    phone = phone or parent.phone
                    email = parent.email
            else:
                return Response({"error": "bad_account_role"}, status=400)
        elif email:
            if not password:
                return Response({"error": "password_required"}, status=400)
            if len(password) < 6:
                return Response({"error": "weak_password"}, status=400)
            if parent_name:
                parent = User.objects.create_user(
                    email=email, password=password, name=parent_name,
                    phone=phone, role="parent")
                child_email = "%s+%s@child.local" % (
                    parent.email.split("@")[0], secrets.token_hex(3))
                user = User.objects.create_user(
                    email=child_email, password=secrets.token_urlsafe(18),
                    name=name, phone=phone, role="student", parent=parent)
                email = parent.email
            else:
                user = User.objects.create_user(
                    email=email, password=password, name=name,
                    phone=phone, role="student")
        else:
            return Response({"error": "email_required"}, status=400)

        adm = Admission.objects.create(
            user=user, parent=parent, parent_name=parent_name or (parent.name if parent else ""),
            phone=phone or user.phone, email=email or user.email,
            age=str(d.get("age") or "")[:10], gender=str(d.get("gender") or "")[:16],
            course=course, package=pkg, teacher=teacher.name if teacher else "",
            slot=str(d.get("slot") or "")[:60], paid=False)
        notify_admins("admission", "New student added: %s (%s)" % (name, course))
        return Response({"ok": True, "id": adm.code})

    @action(detail=False, methods=["delete"], permission_classes=[IsAdmin])
    def remove(self, request):
        code = (request.query_params.get("code") or request.data.get("id") or "")[:40]
        adm = reg_owner(code) if code else None
        if not adm:
            return Response({"error": "not_found"}, status=404)
        adm.delete()
        return Response({"ok": True})

    @action(detail=False, methods=["get"])
    def progress_value(self, request):
        code = request.query_params.get("code") or request.query_params.get("studentId") or ""
        adm = reg_owner(code)
        if not adm:
            return Response({"ok": True, "progress": None})
        u = request.user
        staff = u.role == "admin" or u.is_staff
        teacher = u.role == "teacher" and adm.code in teacher_student_codes(u)
        if not (staff or teacher or owns_reg(u, adm.code)):
            return Response({"error": "forbidden"}, status=403)
        return Response({"ok": True, "progress": {
            "sabaq": adm.sabaq, "sabqi": adm.sabqi, "manzil": adm.manzil,
            "attendance": adm.attendance, "note": adm.notes,
            "quizTitle": adm.quiz_title, "quizScore": adm.quiz_score,
            "quizTotal": adm.quiz_total, "quizAt": adm.quiz_at}})

    @action(detail=False, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    @transaction.atomic
    def update_progress(self, request):
        code = str(request.data.get("studentId") or "")[:40]
        adm = Admission.objects.select_for_update().select_related(
            "user", "parent").filter(code=code).first()
        if not adm:
            return Response({"error": "missing_student"}, status=400)
        me = request.user
        if me.role == "teacher" and code not in teacher_student_codes(me):
            return Response({"error": "forbidden"}, status=403)
        update_fields = []
        for f in ("sabaq", "sabqi", "manzil"):
            if f in request.data:
                setattr(adm, f, str(request.data[f])[:200])
                update_fields.append(f)
        if "attendance" in request.data:
            if me.role == "teacher":
                return Response({"error": "attendance_is_automatic"}, status=403)
            try:
                adm.attendance = max(0, min(1000, int(request.data["attendance"])))
            except (TypeError, ValueError):
                return Response({"error": "bad_attendance"}, status=400)
            update_fields.append("attendance")
        if "note" in request.data:
            adm.notes = str(request.data["note"])[:500]
            update_fields.append("notes")
        if update_fields:
            adm.save(update_fields=update_fields)
            text = "Progress updated for %s: Sabaq %s" % (
                adm.user.name if adm.user_id else code, adm.sabaq or "—")
            notified = set()
            if adm.user_id:
                notify(adm.user, "progress", text)
                notified.add(adm.user_id)
            if adm.parent_id and adm.parent_id not in notified:
                notify(adm.parent, "progress", text)
        return Response({"ok": True})


# ---------------------------------------------------------------- bookings & account requests

class BookingViewSet(viewsets.ModelViewSet):
    queryset = Booking.objects.all().order_by("-created_at")
    serializer_class = BookingSerializer
    lookup_field = "ref"
    lookup_url_kwarg = "pk"

    def get_permissions(self):
        if self.action == "create":
            return [AllowAny()]
        return [IsAdmin()]

    def list(self, request, *args, **kwargs):
        qs = self.filter_queryset(self.get_queryset())
        return Response({"ok": True, "total": qs.count(),
                         "bookings": BookingSerializer(qs[:80], many=True).data})

    def perform_create(self, serializer):
        b = serializer.save()
        notify_admins("trial", "New trial class request from %s %s." % (b.name, b.phone))

    def create(self, request, *args, **kwargs):
        d = request.data if isinstance(request.data, dict) else {}
        name = str(d.get("name") or "")[:80]
        phone = str(d.get("phone") or "")[:30]
        course = str(d.get("course") or "")[:60]
        if not name or not phone or not course:
            return Response({"error": "missing_fields"}, status=400)
        if Booking.objects.count() >= 20000:
            return Response({"error": "full"}, status=400)
        b = Booking.objects.create(
            name=name, phone=phone, course=course,
            slot=str(d.get("slot") or "")[:60])
        notify_admins("trial", "New trial class request from %s%s %s."
                      % (name, (" (" + b.course + ")") if b.course else "", phone))
        return Response({"ok": True, "id": b.ref}, status=201)

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        b = self.get_object()
        if b.status != "open":
            return Response({"error": "already_decided"}, status=400)
        if not request.data.get("approve", True):
            b.status = "rejected"
            b.decided_at = timezone.now()
            b.save()
            return Response({"ok": True, "booking": BookingSerializer(b).data})
        student_code = str(request.data.get("studentId") or "")[:40]
        adm = reg_owner(student_code)
        if not adm:
            return Response({"error": "student_required" if not student_code else "bad_student"},
                            status=400)
        if b.course and adm.course and norm_text(b.course) != norm_text(adm.course):
            return Response({"error": "student_course_mismatch"}, status=400)
        blocked = policy.guard_timetable_change(adm, None, request.user)
        if blocked:
            return Response({"error": blocked}, status=403)
        try:
            start_ms = int(request.data.get("startTs") or 0)
        except (TypeError, ValueError):
            start_ms = 0
        now = ms_now()
        if not start_ms or start_ms < now - 3600000 or start_ms > now + 400 * 86400000:
            return Response({"error": "bad_time"}, status=400)
        try:
            dur = max(15, min(180, int(request.data.get("durMin") or 30)))
        except (TypeError, ValueError):
            dur = 30
        override = str(request.data.get("teacher") or "").strip()[:80]
        teacher, teacher_name = None, ""
        course_name = b.course or adm.course or "Noorani Qaida"
        if override:
            teacher = resolve_teacher(override)
            if not teacher:
                return Response({"error": "bad_teacher"}, status=400)
            if not teacher_matches_course(teacher, course_name):
                return Response({"error": "teacher_course_mismatch"}, status=400)
            teacher_name = teacher.name
        else:
            prof = reserve_teacher(course_name, start_ms, dur)
            if prof:
                teacher, teacher_name = prof.user, prof.user.name
        lesson = Lesson.objects.create(
            lesson_type="individual", course=b.course or adm.course or "Noorani Qaida",
            teacher=teacher, teacher_name=teacher_name,
            student_code=adm.code, student_uid=adm.user_id, admission=adm,
            roster=[{"studentId": adm.code, "studentUid": uid_of(adm.user),
                     "name": adm.user.name}],
            room="class-L%s" % Booking.objects.count(),
            starts_at=from_ms(start_ms), duration_min=dur,
            status="scheduled" if teacher_name else "requested",
            auto=bool(not override and teacher_name),
            note=("Trial: %s %s (%s)" % (b.name, b.phone, b.ref))[:200],
            trial_booking=b.ref)
        b.status = "approved"
        b.decided_at = timezone.now()
        b.lesson = lesson
        b.lesson_start = lesson.starts_at
        b.lesson_teacher = teacher_name
        b.save()
        if teacher:
            link_admission_teacher(adm, teacher)
            notify(teacher, "lesson", "Trial class arranged: %s for %s at %s."
                   % (lesson.course, b.name, lesson.starts_at))
            family_text = "Trial class arranged: %s with %s at %s." % (
                lesson.course, teacher.name, lesson.starts_at)
        else:
            notify_admins("lesson", "Trial approved for %s but no teacher was free — assign one from Classes." % b.name)
            family_text = "Your trial class is scheduled for %s. Staff will assign a teacher." % lesson.starts_at
        notify(adm.user, "lesson", family_text)
        if adm.parent_id and adm.parent_id != adm.user_id:
            notify(adm.parent, "lesson", family_text)
        return Response({"ok": True, "booking": BookingSerializer(b).data})


class AccountRequestViewSet(viewsets.ModelViewSet):
    queryset = AccountRequest.objects.all().order_by("-created_at")
    serializer_class = AccountRequestSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve", "decide", "update", "partial_update", "destroy"):
            return [IsAdmin()]
        return [AllowAny()]

    def list(self, request, *args, **kwargs):
        qs = self.filter_queryset(self.get_queryset())
        return Response({"ok": True, "total": qs.count(),
                         "requests": AccountRequestSerializer(qs[:200], many=True).data})

    def perform_create(self, serializer):
        r = serializer.save()
        notify_admins("request", "New account request: %s (%s)." % (r.name, r.email))

    def create(self, request, *args, **kwargs):
        d = request.data if isinstance(request.data, dict) else {}
        name = str(d.get("name") or "")[:80]
        phone = str(d.get("phone") or "")[:30]
        email = str(d.get("email") or "").strip().lower()
        if not name or not phone:
            return Response({"error": "missing_fields"}, status=400)
        if len(phone) < 5:
            return Response({"error": "bad_phone"}, status=400)
        if email and "@" not in email:
            return Response({"error": "bad_email"}, status=400)
        if AccountRequest.objects.count() >= 2000:
            return Response({"error": "full"}, status=400)
        r = AccountRequest.objects.create(
            name=name, phone=phone, email=email,
            course=str(d.get("course") or "")[:120],
            note=str(d.get("note") or "")[:500])
        notify_admins("request", "New account request from %s%s."
                      % (name, (" (" + r.course + ")") if r.course else ""))
        return Response({"ok": True, "id": "RQ-%d" % r.id}, status=201)

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        r = self.get_object()
        if not request.data.get("approve", True):
            r.status = "rejected"
            r.decided_at = timezone.now()
            r.save()
            return Response({"ok": True, "request": AccountRequestSerializer(r).data})
        role = request.data.get("role")
        if role not in ("parent", "teacher", "student", "admin"):
            role = r.role if r.role in ("parent", "teacher", "student", "admin") else "parent"
        email = (request.data.get("email") or r.email or "").strip().lower()
        if not email or "@" not in email:
            return Response({"error": "bad_email"}, status=400)
        if User.objects.filter(email__iexact=email).exists():
            return Response({"error": "email_taken"}, status=400)
        # The admin sets the initial password. It is returned once in this
        # response (never stored in plaintext) so it can be shared securely.
        pw = (request.data.get("password") or "")[:200]
        if len(pw) < 6:
            return Response({"error": "weak_password"}, status=400)
        user = User.objects.create_user(email=email, password=pw, name=r.name,
                                        phone=r.phone, role=role, is_active=True,
                                        is_staff=(role == "admin"))
        if role == "teacher":
            TeacherProfile.objects.filter(user__isnull=True, name=user.name).update(user=user)
            TeacherProfile.objects.get_or_create(user=user)
            notify(user, "approval", "Your teacher account is approved. Welcome to Noor-E-Quran!")
        else:
            adm = Admission.objects.create(
                user=user, parent_name=r.name if role == "parent" else "",
                phone=r.phone, course=r.course or "Noorani Qaida")
            r.student_code = adm.code
            notify(user, "admission",
                   "Admission created. Student ID: %s (%s). Admin will assign a teacher and "
                   "schedule your first class; you can also request one from Classes."
                   % (adm.code, adm.course))
            notify(user, "approval", "Your Noor-E-Quran account is approved (%s). Login with %s."
                   % (role, email))
        r.status = "approved"
        r.decided_at = timezone.now()
        r.login_email = email
        r.save()
        return Response({"ok": True, "request": AccountRequestSerializer(r).data,
                         "temporary_password": pw})


# ---------------------------------------------------------------- lessons & classroom

class ClassRequestViewSet(viewsets.ModelViewSet):
    """Two-stage scheduling: student availability → teacher interest → private assignment."""

    queryset = ClassRequest.objects.select_related(
        "student", "admission", "admission__user", "admission__parent",
        "package", "assigned_teacher", "selected_slot", "lesson",
    ).prefetch_related("slots__interests__teacher").order_by("-created_at")
    serializer_class = ClassRequestSerializer
    http_method_names = ["get", "post", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("assign", "destroy"):
            return [IsAdmin()]
        if self.action == "interest":
            return [IsTeacherOrAdmin()]
        return [IsAuthenticated()]

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not u or not u.is_authenticated:
            return qs.none()
        if u.role == "admin" or u.is_staff:
            return qs
        if u.role == "teacher":
            prof = TeacherProfile.objects.filter(user=u, active=True).first()
            if not prof:
                return qs.none()
            names = teacher_profile_courses(prof)
            course_q = Q()
            for name in names:
                course_q = course_q | Q(course__iexact=name)
            return (qs.filter(status__in=("open", "ready")).filter(course_q).distinct()
                    if names else qs.none())
        if u.role in ("parent", "student"):
            return family_requests(u, qs)
        return qs.none()

    def _expire_stale(self):
        ClassRequest.objects.filter(
            status__in=("open", "ready", "awaiting_student_slot", "awaiting_student_approval"),
            expires_at__lt=timezone.now(),
        ).update(status="expired")

    def list(self, request, *args, **kwargs):
        self._expire_stale()
        try:
            policy.apply_unpaid_enforcement()
        except Exception:
            pass
        return Response({
            "ok": True,
            "requests": ClassRequestSerializer(self.get_queryset(), many=True,
                                               context={"request": request}).data,
        })

    @action(detail=False, methods=["get"])
    def mine(self, request):
        return self.list(request)

    @action(detail=False, methods=["get"])
    def open(self, request):
        return self.list(request)

    def create(self, request, *args, **kwargs):
        d = request.data
        me = request.user
        self._expire_stale()
        if me.role not in ("parent", "student", "admin"):
            return Response({"error": "forbidden"}, status=403)
        requested_course = str(d.get("course") or "")[:60]
        if me.role == "student":
            # A student only ever schedules their own course. Ignore any
            # client-supplied student id and select the enrolled admission by
            # the course shown in the availability form.
            adm = my_admission(me, requested_course)
            if not adm:
                return Response({"error": "no_student"}, status=400)
            code = adm.code
        else:
            code = str(d.get("studentId") or "")[:40]
            if code:
                adm = reg_owner(code)
                if not adm:
                    return Response({"error": "bad_student"}, status=400)
                if me.role != "admin" and not owns_reg(me, code):
                    return Response({"error": "forbidden"}, status=403)
            else:
                adm = my_admission(me, requested_course)
                if not adm:
                    return Response({"error": "no_student"}, status=400)
                code = adm.code
        blocked = policy.guard_timetable_change(adm, None, request.user)
        if blocked:
            return Response({"error": blocked,
                             "message": "Timetable is locked for this course. You may continue with the same slots or choose new ones after the lock ends."}, status=403)

        wanted_pkg = d.get("packageId") or d.get("package")
        custom = (bool(d.get("customPackage")) or
                  str(d.get("packageMode") or "").lower() == "custom" or
                  str(wanted_pkg or "").strip().lower() == "custom")
        pkg = None if custom else (resolve_package(wanted_pkg, requested_course or adm.course) or adm.package)
        if wanted_pkg and not custom and not pkg:
            return Response({"error": "bad_package"}, status=400)
        course = requested_course or adm.course or (pkg.course.name if pkg and pkg.course_id else "") or "Quran Class"
        existing_open = ClassRequest.objects.filter(
                admission=adm, course=course,
                status__in=("open", "ready", "awaiting_student_slot", "awaiting_student_approval")
            ).order_by("-created_at").first()
        if existing_open:
            return Response({"ok": True, "request": ClassRequestSerializer(existing_open, context={"request": request}).data, "existing": True})
        dur = clamp_minutes((pkg.duration_min if pkg else None) or d.get("durMin") or d.get("durationMin"), 30)
        pref = str(d.get("preference") or "any").lower()[:10]
        if pref not in ("any", "male", "female", "named"):
            pref = "any"
        named = str(d.get("preferredTeacher") or "")[:80]
        if pref == "named" and not named:
            return Response({"error": "bad_teacher"}, status=400)

        raw_slots = d.get("slots") or []
        if not isinstance(raw_slots, list):
            raw_slots = [raw_slots]

        # Custom package request: student selects days of week + time (recurring weekly), no date.
        # Teachers mark interest per slot; admin assigns interested teacher; voucher generated after assignment.
        if custom:
            custom_slots = normalize_custom_slots(raw_slots, dur)
            if len(custom_slots) < 1:
                return Response({"error": "custom_weekly_slot_required"}, status=400)
            custom_price = custom_package_price(dur)
            snap = {
                "id": "custom",
                "name": "Custom package",
                "price": custom_price,
                "currency": "USD",
                "courseId": "",
                "courseName": course,
                "durationMin": dur,
                "slots": custom_slots,
                "custom": True,
                "recurring": True,
            }
            adm.package = None
            adm.package_mode = "custom"
            adm.package_snapshot = snap
            adm.custom_slots = custom_slots
            adm.course = course
            adm.save(update_fields=["package", "package_mode", "package_snapshot", "custom_slots", "course"])
            cr = ClassRequest.objects.create(
                student=adm.user, admission=adm, course=course, package=None,
                duration_min=dur, preference=pref, preferred_teacher=named,
                note=str(d.get("note") or "")[:300], package_mode="custom",
                package_snapshot=snap, timetable=custom_slots, status="open",
                expires_at=timezone.now() + timedelta(days=14))
            for rank, s in enumerate(custom_slots, 1):
                ts = next_weekday_ts(s["weekday"], s["startTime"], s.get("durationMin") or dur)
                ClassSlot.objects.create(request=cr, start_ts=ts, weekday=s["weekday"],
                                         weekdays=s.get("weekdays") or [s["weekday"]],
                                         start_time=s["startTime"],
                                         duration_min=s.get("durationMin") or dur, rank=rank)
            cr.schedule_horizon_days = policy.DEFAULT_LOCK_DAYS
            cr.save(update_fields=["schedule_horizon_days"])
            notify_admins("availability", "New custom availability request: %s (%s) • %s • %d min • %d preferred time(s) on %s. $%d custom package. Voucher after assignment." % (adm.user.name, adm.code, course, dur, len(custom_slots), custom_slots[0]["weekdayLabel"], custom_price))
            reached = 0
            for teacher in active_teachers_for_course(course):
                notify(teacher, "availability", "Student availability request: %s (%s) • %s • %d min • %d preferred time(s) on %s. Open Availability and select one time you can teach." % (adm.user.name, adm.code, course, dur, len(custom_slots), custom_slots[0]["weekdayLabel"]))
                reached += 1
            if not reached:
                notify_admins("availability", "No published teacher for %s — assign one before confirming." % course)
            notify_family(cr, "package_request", "Custom schedule submitted ($%d). Teachers will mark availability; admin will assign and fee voucher will be generated." % custom_price)
            return Response({"ok": True, "request": ClassRequestSerializer(cr, context={"request": request}).data}, status=201)

        # Fixed package: use configured timetable slots when present.
        # If package has no timetable slots and caller provided timestamp slots, fall back to legacy availability flow below.
        slots_src = list(pkg.slots.filter(active=True).select_related("teacher").order_by("order","id")) if pkg else []
        has_ts_slots = any(isinstance(s, dict) and s.get("startTs") for s in raw_slots) or any(isinstance(s,(int,float,str)) and str(s).isdigit() for s in raw_slots)
        if pkg and (slots_src or not has_ts_slots):
            adm.package = pkg
            adm.package_mode = "fixed"
            adm.package_snapshot = package_snapshot(pkg)
            adm.custom_slots = []
            adm.course = course
            adm.save(update_fields=["package","package_mode","package_snapshot","custom_slots","course"])
            teachers=[]; seen_teachers=set()
            for slt in slots_src:
                if slt.teacher_id and slt.teacher_id not in seen_teachers:
                    seen_teachers.add(slt.teacher_id); teachers.append(slt.teacher)
            inv, _ = policy.ensure_invoice(
                adm, pkg=pkg, marker=("nq-package:%s" % pkg.pk), by_name=me.name,
                teachers=teachers, notify_users=False)
            cr = ClassRequest.objects.create(
                student=adm.user, admission=adm, course=course, package=pkg,
                duration_min=pkg.duration_min or dur, preference=pref, preferred_teacher=named,
                note=str(d.get("note") or "Fixed package selected.")[:300], package_mode="fixed",
                package_snapshot=adm.package_snapshot, timetable=adm.package_snapshot.get("slots",[]),
                status="ready" if slots_src else "open")
            for i,slt in enumerate(slots_src[:7]):
                ts = int((timezone.now()+timedelta(days=1)).timestamp()*1000)+i*86400000
                try:
                    wd=int(slt.weekday); hh,mm=[int(x) for x in str(slt.start_time or "00:00").split(":")[:2]]
                    n=timezone.now(); days_ahead=(wd-n.weekday())%7
                    dt=(n+timedelta(days=days_ahead)).replace(hour=hh,minute=mm,second=0,microsecond=0)
                    if dt<=n: dt+=timedelta(days=7)
                    ts=int(dt.timestamp()*1000)
                except Exception: pass
                cslot = ClassSlot.objects.create(request=cr, start_ts=ts, weekday=int(slt.weekday) if slt.weekday is not None else None, start_time=str(slt.start_time or ""), duration_min=slt.duration_min or pkg.duration_min or dur, rank=i+1)
                if slt.teacher_id:
                    TeacherInterest.objects.get_or_create(slot=cslot, teacher=slt.teacher, defaults={"status":"accepted"})
            first_slot_obj = cr.slots.order_by("rank","id").first()
            if first_slot_obj:
                cr.selected_slot=first_slot_obj; cr.student_notified=True
            cr.save()
            policy.apply_lock(adm, cr, pkg, teachers, notify_users=True)
            lessons = policy.generate_schedule(
                adm, cr, adm.package_snapshot.get("slots", []),
                teacher=(teachers[0] if teachers else None), by_name=me.name, notify_users=False)
            first_lesson = lessons[0] if lessons else None
            if first_lesson and first_lesson.teacher_id:
                cr.status="scheduled"; cr.assigned_teacher=first_lesson.teacher; cr.lesson=first_lesson; cr.decided_at=timezone.now()
                cr.save(update_fields=["status","assigned_teacher","lesson","decided_at"])
                policy.purge_scheduling_slots(cr)
            slot_teachers = {s.teacher for s in slots_src if s.teacher_id}
            for t in slot_teachers:
                notify(t, "fee_wait", "Student %s selected fixed package %s. Fee voucher %s ($%s) waiting for payment." % (adm.user.name, pkg.name, inv.ref, inv.amount))
            if not slot_teachers:
                notify_admins("package_selected", "Student %s (%s) selected fixed package %s (%s). No timetable teacher assigned; admin arrangement needed. Fee voucher %s ($%s)." % (adm.user.name, adm.code, pkg.name, course, inv.ref, inv.amount))
                for teacher in active_teachers_for_course(course):
                    notify(teacher, "availability", "New fixed package request: %s (%s) • %s • %s. Admin may assign/confirm class; fee voucher is waiting for payment." % (adm.user.name, adm.code, course, pkg.name))
            else:
                notify_admins("package_selected", "Student %s (%s) selected fixed package %s (%s). Fee voucher %s ($%s) waiting for payment." % (adm.user.name, adm.code, pkg.name, course, inv.ref, inv.amount))
            notify_family(cr, "fee_voucher", "Fixed package %s selected. Fee voucher %s ($%s) generated. Pay fee to start class." % (pkg.name, inv.ref, inv.amount))
            data = ClassRequestSerializer(cr, context={"request": request}).data
            return Response({"ok": True, "request": data, "invoice": InvoiceSerializer(inv).data}, status=201)

        now = ms_now()
        slots, seen = [], set()
        for item in raw_slots[:4]:
            value = item.get("startTs") if isinstance(item, dict) else item
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value < now + 1800000 or value > now + 400 * 86400000:
                return Response({"error": "bad_time"}, status=400)
            if value in seen:
                continue
            seen.add(value)
            slots.append(value)
        if not 2 <= len(slots) <= 3:
            return Response({"error": "need_two_or_three_slots"}, status=400)
        for value in slots:
            start = from_ms(value)
            end = start + timedelta(minutes=dur)
            clash = Lesson.objects.filter(
                Q(student_code=code) | Q(student_uid=adm.user_id),
                starts_at__lt=end, starts_at__gt=start - timedelta(minutes=30),
                status__in=("scheduled", "live", "requested")).exists()
            if clash:
                return Response({"error": "slot_conflict"}, status=400)
        earliest = min(from_ms(v) for v in slots)
        expires = min(earliest, timezone.now() + timedelta(days=3))
        cr = ClassRequest.objects.create(
            student=adm.user, admission=adm, course=course, package=pkg,
            duration_min=dur, preference=pref, preferred_teacher=named,
            note=str(d.get("note") or "")[:300], expires_at=expires)
        for rank, value in enumerate(slots, 1):
            ClassSlot.objects.create(request=cr, start_ts=value,
                                     duration_min=dur, rank=rank)
        if pkg and adm.package_id != pkg.id:
            adm.package = pkg
            adm.save(update_fields=["package"])

        notify_admins(
            "availability",
            "New availability request: %s (%s) • %s • %d min • %d slots."
            % (adm.user.name, adm.code, course, dur, len(slots)))
        reached = 0
        slot_count = len(slots)
        for teacher in active_teachers_for_course(course):
            notify(teacher, "availability",
                   "Student availability request: %s (%s) • %s • %d min • %d timeslot(s). "
                   "Open Availability and select timeslot(s) you can teach."
                   % (adm.user.name, adm.code, course, dur, slot_count))
            reached += 1
        if not reached:
            notify_admins("availability",
                          "No published teacher for %s — assign one before confirming."
                          % course)
        data = ClassRequestSerializer(cr, context={"request": request}).data
        return Response({"ok": True, "request": data}, status=201)

    @action(detail=True, methods=["post"])
    def interest(self, request, pk=None):
        cr = self.get_object()
        me = request.user
        blocked = policy.guard_timetable_change(cr.admission, cr, me)
        if blocked:
            return Response({"error": blocked}, status=403)
        if not TeacherProfile.objects.filter(user=me, active=True).exists():
            return Response({"error": "not_published"}, status=403)
        if cr.status != "open":
            return Response({"error": "not_open"}, status=400)
        if not teacher_matches_course(me, cr.course):
            return Response({"error": "course_mismatch"}, status=403)

        raw = request.data.get("slotIds")
        if raw is None:
            raw = request.data.get("slots")
        if not isinstance(raw, list):
            raw = [raw]
        wanted = set()
        for value in raw:
            parsed = num(value)
            if isinstance(parsed, int):
                wanted.add(parsed)
        slots = [s for s in cr.slots.all() if s.id in wanted]
        if not slots:
            return Response({"error": "bad_slot"}, status=400)
        note = str(request.data.get("note") or "")[:200]
        for slot in slots:
            TeacherInterest.objects.update_or_create(
                slot=slot, teacher=me,
                defaults={"status": "interested", "note": note})
        if not cr.student_notified:
            notify_family(
                cr, "availability",
                "Teachers are available for your requested times. Confirm one slot "
                "in your portal (Availability); we assign the teacher privately.")
            cr.student_notified = True
            cr.save(update_fields=["student_notified"])
        selected_labels = ", ".join(["timeslot%d" % s.rank for s in slots])
        notify_admins(
            "availability",
            "%s selected %s for %s (%s). Admin can assign from Availability."
            % (me.name, selected_labels, cr.admission.user.name, cr.admission.code))
        return Response({
            "ok": True,
            "request": ClassRequestSerializer(cr, context={"request": request}).data,
        })

    @action(detail=True, methods=["post"])
    def confirm_slot(self, request, pk=None):
        cr = self.get_object()
        me = request.user
        blocked = policy.guard_timetable_change(cr.admission, cr, me)
        if blocked:
            return Response({"error": blocked}, status=403)
        admin = me.role == "admin" or me.is_staff
        if not (admin or cr.student_id == me.id or
                owns_reg(me, cr.admission.code)):
            return Response({"error": "forbidden"}, status=403)
        if cr.status not in ("open", "ready", "awaiting_student_slot"):
            return Response({"error": "not_open"}, status=400)
        parsed = num(request.data.get("slotId") or request.data.get("slot"))
        slot = cr.slots.filter(pk=parsed).first() if isinstance(parsed, int) else None
        if not slot:
            return Response({"error": "bad_slot"}, status=400)
        if cr.status == "awaiting_student_slot":
            # Student picks one of the admin-assigned teacher's interested slots
            if not cr.assigned_teacher_id:
                return Response({"error": "no_teacher"}, status=400)
            if not TeacherInterest.objects.filter(slot=slot, teacher_id=cr.assigned_teacher_id, status="interested").exists():
                return Response({"error": "teacher_not_available"}, status=400)
            cr.selected_slot = slot
            cr.status = "ready"
            cr.save(update_fields=["selected_slot", "status"])
            # finalize by assigning the pre-selected teacher to selected slot
            return self.assign(request, pk=pk)
        if not slot.interests.exists():
            return Response({"error": "no_teacher_interest"}, status=400)
        cr.selected_slot = slot
        cr.status = "ready"
        cr.save(update_fields=["selected_slot", "status"])
        notify_admins(
            "availability",
            "%s confirmed %s for %s — assign a teacher from Availability."
            % (cr.admission.user.name, slot.start_ts, cr.course))
        for interest in slot.interests.select_related("teacher"):
            notify(interest.teacher, "availability",
                   "A family confirmed your slot for %s. Admin will confirm the assignment."
                   % cr.course)
        notify_family(
            cr, "availability",
            "Time confirmed (%d min). Admin is assigning your teacher; you will be "
            "notified when the class is scheduled." % slot.duration_min)
        return Response({
            "ok": True,
            "request": ClassRequestSerializer(cr, context={"request": request}).data,
        })

    @action(detail=True, methods=["post"])
    def confirm_teacher(self, request, pk=None):
        cr = self.get_object()
        me = request.user
        blocked = policy.guard_timetable_change(cr.admission, cr, me)
        if blocked:
            return Response({"error": blocked}, status=403)
        admin = me.role == "admin" or me.is_staff
        if not (admin or cr.student_id == me.id or owns_reg(me, cr.admission.code)):
            return Response({"error": "forbidden"}, status=403)
        if cr.status != "awaiting_student_approval":
            return Response({"error": "bad_status"}, status=400)
        approve = str(request.data.get("approve", "true")).lower() not in ("false","0","no")
        if not approve:
            rejected = list(cr.rejected_teachers or [])
            if cr.assigned_teacher_id and cr.assigned_teacher_id not in rejected:
                rejected.append(cr.assigned_teacher_id)
            cr.rejected_teachers = rejected
            cr.status = "open"
            cr.assigned_teacher = None
            cr.selected_slot = None
            cr.save(update_fields=["status","assigned_teacher","selected_slot","rejected_teachers"])
            notify_admins("availability", "%s rejected proposed teacher for %s (%s). Please assign another teacher." % (cr.admission.user.name, cr.course, cr.admission.code))
            return Response({"ok": True, "request": ClassRequestSerializer(cr, context={"request": request}).data})
        # The proposed teacher may have been unpublished or had courses changed
        # while the family was reviewing the proposal.
        if not cr.assigned_teacher_id or not teacher_matches_course(cr.assigned_teacher, cr.course):
            return Response({"error": "teacher_course_mismatch"}, status=400)
        # approved - move to ready and finalize assignment with selected teacher/slot
        cr.status = "ready"
        cr.save(update_fields=["status"])
        if not cr.selected_slot_id:
            adm = cr.admission
            inv = None
            if cr.package_mode == "custom":
                snap = cr.package_snapshot if isinstance(cr.package_snapshot, dict) else {}
                custom_price = custom_package_price(snap.get("durationMin") or cr.duration_min)
                if int(snap.get("price") or 0) != custom_price:
                    snap = dict(snap); snap["price"] = custom_price
                    cr.package_snapshot = snap
                    cr.save(update_fields=["package_snapshot"])
                inv, _ = policy.ensure_invoice(
                    adm, snapshot=snap, marker=("nq-custom:CR-%d" % cr.id), amount=custom_price,
                    title=("Custom availability - %s" % (adm.course or "Course"))[:120],
                    by_name=request.user.name,
                    teachers=([cr.assigned_teacher] if cr.assigned_teacher_id else []),
                    notify_users=True)
            elif cr.package_mode == "fixed" and cr.package_id:
                inv, _ = policy.ensure_invoice(
                    adm, pkg=cr.package, marker=("nq-package:%s" % cr.package_id),
                    by_name=request.user.name,
                    teachers=([cr.assigned_teacher] if cr.assigned_teacher_id else []),
                    notify_users=True)
            if cr.assigned_teacher_id:
                policy.apply_lock(adm, cr, cr.package, [cr.assigned_teacher], notify_users=True)
                # Only the one approved time repeats on every selected day;
                # the other offered times are options, not separate classes.
                chosen = ([cr.selected_slot] if cr.selected_slot_id else
                          list(cr.slots.order_by("rank", "id")[:1]))
                approved_slots = [{
                    "weekday": s.weekday,
                    "weekdays": list(s.weekdays or ([s.weekday] if s.weekday is not None else [])),
                    "startTime": s.start_time,
                    "durationMin": s.duration_min, "startTs": s.start_ts,
                    "teacherUid": ("u-%d" % cr.assigned_teacher_id),
                } for s in chosen if s]
                cr.timetable = approved_slots
                policy.generate_schedule(
                    adm, cr, approved_slots, teacher=cr.assigned_teacher,
                    by_name=request.user.name, notify_users=True)
                cr.status = "scheduled"
                cr.decided_at = timezone.now()
                cr.save(update_fields=["status", "lesson", "decided_at", "timetable"])
                policy.purge_scheduling_slots(cr)
            if inv and cr.assigned_teacher_id:
                notify(cr.assigned_teacher, "fee_wait", "Student %s (%s) approved you. Fee voucher %s ($%s) is waiting for payment." % (adm.user.name, adm.code, inv.ref, inv.amount))
            notify_admins("availability", "%s approved proposed teacher for %s (%s). Timetable published; voucher generated/pending." % (cr.admission.user.name, cr.course, cr.admission.code))
            return Response({"ok": True, "request": ClassRequestSerializer(cr, context={"request": request}).data})
        return self.assign(request, pk=pk)

    def _pick_teacher(self, cr, slot):
        candidates = []
        for interest in slot.interests.filter(status="interested").select_related("teacher"):
            teacher = interest.teacher
            if teacher.is_active and teacher_matches_course(teacher, cr.course):
                candidates.append(teacher)
        if not candidates:
            candidates = active_teachers_for_course(cr.course)
        if cr.preference in ("male", "female"):
            candidates = [t for t in candidates
                          if norm_text(getattr(getattr(t, "profile", None), "gender", ""))
                          == cr.preference]
        if cr.preference == "named":
            named = resolve_teacher(cr.preferred_teacher)
            if named in candidates:
                return named
        if not candidates:
            return None
        start = from_ms(slot.start_ts)
        return min(candidates, key=lambda t: teacher_load(t, start, slot.duration_min))

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        cr = self.get_object()
        blocked = policy.guard_timetable_change(cr.admission, cr, request.user)
        if blocked:
            return Response({"error": blocked}, status=403)
        if cr.status in ("scheduled", "cancelled", "expired"):
            return Response({"error": "bad_status"}, status=400)

        raw_teacher = str(request.data.get("teacher") or
                          request.data.get("teacherName") or "").strip()[:80]
        force_raw = request.data.get("force", False)
        force = (force_raw is True or
                 str(force_raw).strip().lower() in ("1", "true", "yes", "on"))
        teacher = None
        auto = False
        if raw_teacher:
            parsed = num(raw_teacher)
            if str(raw_teacher).lower().startswith("u-") and isinstance(parsed, int):
                teacher = User.objects.filter(
                    pk=parsed, role="teacher", is_active=True,
                    profile__active=True).first()
            else:
                teacher = resolve_teacher(raw_teacher)
            if not teacher:
                return Response({"error": "bad_teacher"}, status=400)
            if not teacher_matches_course(teacher, cr.course):
                return Response({"error": "teacher_course_mismatch"}, status=400)

        slot = cr.selected_slot
        if not slot:
            parsed = num(request.data.get("slotId") or request.data.get("slot"))
            slot = cr.slots.filter(pk=parsed).first() if isinstance(parsed, int) else None
        # Custom package requests may not have concrete timestamp slots; admin can supply startTs.
        if not slot:
            try:
                start_ms = int(request.data.get("startTs") or 0)
            except (TypeError, ValueError):
                start_ms = 0
            if start_ms:
                now_ms = ms_now()
                if start_ms < now_ms + 1800000 or start_ms > now_ms + 400 * 86400000:
                    return Response({"error": "bad_time"}, status=400)
                dur0 = clamp_minutes(request.data.get("durMin") or cr.duration_min, 30)
                slot = ClassSlot.objects.create(request=cr, start_ts=start_ms, duration_min=dur0, rank=(cr.slots.count() + 1))
                cr.selected_slot = slot
                cr.save(update_fields=["selected_slot"])
            if not slot:
                wd = request.data.get("weekday")
                st = str(request.data.get("startTime") or request.data.get("time") or "").strip()
                try:
                    wd = int(wd) if wd is not None and str(wd) != "" else None
                except Exception:
                    wd = None
                if wd is not None and st:
                    dur0 = clamp_minutes(request.data.get("durMin") or cr.duration_min, 30)
                    ts = next_weekday_ts(wd, st, dur0)
                    slot = ClassSlot.objects.create(request=cr, start_ts=ts, weekday=wd, start_time=st, duration_min=dur0, rank=(cr.slots.count() + 1))
                    cr.selected_slot = slot
                    cr.save(update_fields=["selected_slot"])

        # New availability flow: if admin picked a teacher, route by that teacher's interested slots.
        if teacher and not slot:
            interested_slots = list(ClassSlot.objects.filter(request=cr, interests__teacher=teacher, interests__status="interested").order_by("rank", "id").distinct())
            if len(interested_slots) > 1:
                cr.assigned_teacher = teacher
                cr.status = "awaiting_student_slot"
                cr.selected_slot = None
                cr.save(update_fields=["assigned_teacher", "status", "selected_slot"])
                notify_family(cr, "availability", "A teacher was selected for %s. Please choose one of the teacher's available timeslots to generate your fee voucher." % cr.course)
                notify(teacher, "availability", "Admin selected you for %s (%s). Waiting for student to confirm one of your available slots." % (cr.admission.user.name, cr.course))
                return Response({"ok": True, "request": ClassRequestSerializer(cr, context={"request": request}).data})
            if len(interested_slots) == 1:
                slot = interested_slots[0]
                cr.selected_slot = slot
                cr.save(update_fields=["selected_slot"])
            else:
                # Registered/no-slot-chosen teacher: student must approve/reject teacher.
                cr.assigned_teacher = teacher
                cr.status = "awaiting_student_approval"
                cr.selected_slot = None
                cr.save(update_fields=["assigned_teacher", "status", "selected_slot"])
                notify_family(cr, "availability", "A teacher was proposed for %s. Please approve or reject the teacher in your portal." % cr.course)
                notify(teacher, "availability", "Admin proposed you for %s (%s). Waiting for student approval." % (cr.admission.user.name, cr.course))
                return Response({"ok": True, "request": ClassRequestSerializer(cr, context={"request": request}).data})

        if not slot:
            return Response({"error": "need_slot"}, status=400)

        if not teacher:
            if cr.assigned_teacher_id and cr.status in ("awaiting_student_slot", "awaiting_student_approval", "ready"):
                teacher = cr.assigned_teacher
            else:
                teacher = self._pick_teacher(cr, slot)
                auto = True
                if not teacher:
                    return Response({"error": "no_teacher"}, status=400)
        if not teacher_matches_course(teacher, cr.course):
            return Response({"error": "teacher_course_mismatch"}, status=400)

        start = from_ms(slot.start_ts)
        dur = clamp_minutes(slot.duration_min or cr.duration_min, 30)
        if not force and teacher_load(teacher, start, dur):
            return Response({"error": "teacher_busy"}, status=400)

        adm = cr.admission
        if adm:
            if cr.package_id and adm.package_id != cr.package_id:
                adm.package = cr.package
            adm.teacher = teacher.name
            adm.save()
        policy.apply_lock(adm, cr, cr.package, [teacher], notify_users=True)
        if cr.package_mode == "custom":
            # Days and times are independent: one chosen time repeats on all
            # selected days. The other offered times are only alternatives.
            chosen = [slot] if slot else list(cr.slots.order_by("rank", "id")[:1])
            schedule_slots = []
            for s in chosen:
                if not s:
                    continue
                schedule_slots.append({
                    "weekday": s.weekday,
                    "weekdays": list(s.weekdays or ([s.weekday] if s.weekday is not None else [])),
                    "startTime": s.start_time,
                    "durationMin": s.duration_min, "startTs": s.start_ts,
                    "teacherUid": uid_of(teacher),
                })
            cr.timetable = schedule_slots
            cr.save(update_fields=["timetable"])
        else:
            snap = adm.package_snapshot if adm and isinstance(adm.package_snapshot, dict) else {}
            schedule_slots = snap.get("slots") or cr.timetable or []
        lessons = policy.generate_schedule(
            adm, cr, schedule_slots, teacher=teacher,
            by_name=request.user.name, notify_users=False)
        lesson = None
        if lessons:
            lesson = min(lessons, key=lambda l: abs(((l.starts_at or start) - start).total_seconds()))
        else:
            lesson = Lesson.objects.create(
                lesson_type="individual", course=cr.course, teacher=teacher,
                teacher_name=teacher.name, student_code=adm.code,
                student_uid=adm.user_id, roster=[{
                    "studentId": adm.code, "studentUid": uid_of(adm.user),
                    "name": adm.user.name}],
                room="class-temp", seats=2, starts_at=start, duration_min=dur,
                status="scheduled", auto=auto, note=cr.note,
                admission=adm, series_key=("CR-%d" % cr.id), series_index=0,
                source=("fixed_package" if cr.package_id else "custom_availability"))
            lesson.room = "class-%d" % lesson.id
            lesson.save()
        cr.status = "scheduled"
        cr.assigned_teacher = teacher
        cr.lesson = lesson
        cr.decided_at = timezone.now()
        cr.save(update_fields=["status", "assigned_teacher", "lesson", "decided_at"])
        policy.purge_scheduling_slots(cr)
        inv = None
        if adm:
            if cr.package_mode == "custom":
                snap = cr.package_snapshot if isinstance(cr.package_snapshot, dict) else {}
                custom_price = custom_package_price(snap.get("durationMin") or cr.duration_min)
                if int(snap.get("price") or 0) != custom_price:
                    snap = dict(snap); snap["price"] = custom_price
                    cr.package_snapshot = snap
                    cr.save(update_fields=["package_snapshot"])
                inv, _ = policy.ensure_invoice(
                    adm, snapshot=snap, marker=("nq-custom:CR-%d" % cr.id), amount=custom_price,
                    title=("Custom availability - %s" % (adm.course or "Course"))[:120],
                    by_name=request.user.name, teachers=[teacher], notify_users=True)
            elif cr.package_mode == "fixed" and cr.package_id:
                inv, _ = policy.ensure_invoice(
                    adm, pkg=cr.package, marker=("nq-package:%s" % cr.package_id),
                    by_name=request.user.name, teachers=[teacher], notify_users=True)
        notify(teacher, "lesson", "Class assigned to you: %s on %s (%d min)."
               % (cr.course, start, dur))
        msg = "Class scheduled: %s with %s at %s (%d min)." % (cr.course, teacher.name, start, dur)
        unpaid = Invoice.objects.filter(student=adm.user, student_code=adm.code, status__in=("unpaid","pending_cash")).exists() if adm else False
        if unpaid:
            msg += " Fee payment required before joining class."
        else:
            msg += " Open Classes for the Join button."
        notify_family(cr, "lesson", msg)
        return Response({
            "ok": True,
            "lesson": LessonSerializer(lesson, context={"request": request}).data,
            "request": ClassRequestSerializer(cr, context={"request": request}).data,
        }, status=201)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        cr = self.get_object()
        me = request.user
        admin = me.role == "admin" or me.is_staff
        # Staff can cancel/reschedule a locked request; families cannot use
        # cancel to edit around the timetable lock.
        blocked = policy.guard_timetable_change(cr.admission, cr, me)
        if blocked:
            return Response({"error": blocked}, status=403)
        if not (admin or cr.student_id == me.id or owns_reg(me, cr.admission.code)):
            return Response({"error": "forbidden"}, status=403)
        if cr.status in ("scheduled", "cancelled", "expired"):
            return Response({"error": "bad_status"}, status=400)
        teacher = cr.assigned_teacher
        cr.status = "cancelled"
        cr.selected_slot = None
        cr.save(update_fields=["status", "selected_slot"])
        cr.slots.all().delete()
        policy.release_lock(cr.admission, cr)
        label = "%s (%s, %s)" % (cr.admission.user.name, cr.admission.code, cr.course)
        notify_family(cr, "availability",
                      "Availability request for %s was cancelled. Your previous times are no longer active." % label)
        if teacher:
            notify(teacher, "availability", "Availability request for %s was cancelled." % label)
        notify_admins("availability", "%s cancelled an availability request for %s."
                      % (me.name, label))
        return Response({"ok": True})


class LessonLifecycleCronView(APIView):
    """Vercel Cron endpoint: advance scheduled classes every minute."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        expected = os.environ.get("CRON_SECRET", "").strip()
        supplied = request.headers.get("Authorization", "")
        if not expected or not hmac.compare_digest(supplied, "Bearer " + expected):
            return Response({"error": "unauthorized"}, status=401)
        result = advance_lesson_lifecycle()
        return Response({"ok": True, **result})


def lesson_editable(lesson):
    """No edits/deletes once a class has opened (or finished)."""
    if lesson.status not in ("scheduled", "requested"):
        return False
    if not lesson.starts_at:
        return True
    return timezone.now() < lesson.starts_at - timedelta(minutes=10)


class LessonViewSet(viewsets.ModelViewSet):
    queryset = Lesson.objects.all().order_by("-starts_at")
    serializer_class = LessonSerializer

    def get_permissions(self):
        if self.action in ("create", "update", "partial_update", "destroy", "end"):
            return [IsTeacherOrAdmin()]
        return [IsAuthenticated()]

    def create(self, request, *args, **kwargs):
        # Raw serializer creation bypasses student, teacher and timetable checks.
        # All new lessons must go through the validated scheduling action.
        return Response({"error": "use_schedule_endpoint"}, status=405)

    def get_object(self):
        lesson = super().get_object()
        if self.action in ("update", "partial_update", "destroy"):
            me = self.request.user
            owns = (me.role == "admin" or me.is_staff or
                    (me.role == "teacher" and (
                        lesson.teacher_id == me.id or
                        norm_text(lesson.teacher_name) in {
                            norm_text(n) for n in teacher_name_aliases(me)})))
            if not owns:
                raise PermissionDenied("Only the assigned teacher or an admin can change a class.")
            if not lesson_editable(lesson):
                raise serializers.ValidationError("lesson_open")
        if self.action == "retrieve":
            me = self.request.user
            staff = me.role == "admin" or me.is_staff
            if not staff:
                adm_codes = set(Admission.objects.filter(
                    Q(user=me) | Q(parent=me) | Q(user__parent=me) | Q(email=me.email)
                ).values_list("code", flat=True))
                mine = (me.role == "teacher" and (lesson.teacher_id == me.id or norm_text(lesson.teacher_name) in {norm_text(n) for n in teacher_name_aliases(me)})) \
                    or lesson.student_uid == me.id \
                    or (me.role == "parent" and lesson.student_uid and
                        User.objects.filter(pk=lesson.student_uid, parent=me).exists()) \
                    or (lesson.admission_id and (
                        lesson.admission.user_id == me.id or lesson.admission.parent_id == me.id
                        or lesson.admission.code in adm_codes)) \
                    or (lesson.student_code and lesson.student_code in adm_codes) \
                    or any((s.get("studentUid") == ("u-%d" % me.id) or s.get("studentId") in adm_codes)
                           for s in (lesson.roster or []))
                if not mine:
                    raise PermissionDenied("forbidden")
        return lesson
    def get_queryset(self):
        qs = super().get_queryset()
        if self.action != "list":
            return qs
        u = self.request.user
        try:
            frm = int(self.request.query_params.get("from", 0))
        except ValueError:
            frm = 0
        try:
            to = int(self.request.query_params.get("to", 0))
        except ValueError:
            to = 0
        if frm:
            qs = qs.filter(starts_at__gte=from_ms(frm))
        if to:
            qs = qs.filter(starts_at__lte=from_ms(to))
        if u.role == "admin" or u.is_staff:
            return qs[:200]
        adm_codes = set(Admission.objects.filter(
            Q(user=u) | Q(parent=u) | Q(user__parent=u) | Q(email=u.email)).values_list("code", flat=True))
        out = []
        teacher_names = {norm_text(n) for n in teacher_name_aliases(u)} if u.role == "teacher" else set()
        for lesson in qs[:400]:
            if u.role == "teacher" and (lesson.teacher_id == u.id or norm_text(lesson.teacher_name) in teacher_names):
                out.append(lesson)
            elif lesson.student_uid == u.id or (
                    u.role == "parent" and lesson.student_uid and
                    User.objects.filter(pk=lesson.student_uid, parent=u).exists()) or (
                    lesson.admission_id and (
                        lesson.admission.user_id == u.id or lesson.admission.parent_id == u.id)):
                out.append(lesson)
            elif lesson.admission_id and lesson.admission.code in adm_codes:
                out.append(lesson)
            elif lesson.student_code and lesson.student_code in adm_codes:
                out.append(lesson)
            elif any((s.get("studentUid") == ("u-%d" % u.id) or s.get("studentId") in adm_codes)
                     for s in (lesson.roster or [])):
                out.append(lesson)
            elif u.role != "student" and not lesson.student_uid and lesson.status == "scheduled" and not lesson.roster:
                out.append(lesson)  # open group class for staff/parents
            if len(out) >= 200:
                break
        return out

    def list(self, request, *args, **kwargs):
        try:
            policy.apply_unpaid_enforcement()
        except Exception:
            pass
        now = timezone.now()
        advance_lesson_lifecycle(now)
        lessons = list(self.get_queryset())
        live_ids = {l.id for l in lessons
                    if l.status in ("scheduled", "live") and l.starts_at
                    and now >= l.starts_at - timedelta(minutes=10)
                    and now <= l.starts_at + timedelta(minutes=l.duration_min + 30)}
        for l in lessons:
            l.live = l.id in live_ids
        ctx = {"live_ids": live_ids, "request": request}
        return Response({"ok": True, "lessons": LessonSerializer(lessons, many=True, context=ctx).data})

    @action(detail=False, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    @transaction.atomic
    def schedule(self, request):
        d = request.data
        me = request.user
        if not (me.role in ("teacher", "admin") or me.is_staff):
            return Response({"error": "forbidden"}, status=403)
        teacher_name = str(d.get("teacher") or "").strip()[:80]
        teacher = None
        if teacher_name:
            teacher = resolve_teacher(teacher_name)
            if not teacher:
                return Response({"error": "bad_teacher"}, status=400)
            teacher_name = teacher.name
        student_code = str(d.get("studentId") or "")[:40]
        student_uid = None
        adm = None
        if student_code:
            adm = reg_owner(student_code)
            if not adm:
                return Response({"error": "bad_student"}, status=400)
            student_uid = adm.user_id
        if me.role == "teacher":
            if adm and student_code not in teacher_student_codes(me):
                return Response({"error": "forbidden_student"}, status=403)
            if teacher and teacher.id != me.id:
                return Response({"error": "forbidden_teacher"}, status=403)
        blocked = policy.guard_timetable_change(adm, None, me)
        if blocked:
            return Response({"error": blocked}, status=403)
        try:
            start_ms = int(d.get("startTs") or 0)
        except (TypeError, ValueError):
            start_ms = 0
        now = ms_now()
        if not start_ms or start_ms < now - 86400000 or start_ms > now + 400 * 86400000:
            return Response({"error": "bad_time"}, status=400)
        dur = duration_from_request(d, adm)
        auto = False
        if not teacher and me.role == "teacher":
            teacher, teacher_name = me, me.name
        if not teacher and adm:
            teacher = resolve_teacher(adm.teacher)
            teacher_name = teacher.name if teacher else ""
        course_name = str(d.get("course") or "")[:60] or (adm.course if adm else "")
        if not teacher:
            prof = reserve_teacher(course_name, start_ms, dur)
            if prof:
                teacher, teacher_name, auto = prof.user, prof.user.name, True
        if teacher:
            teacher = User.objects.select_for_update().get(pk=teacher.pk)
            if not teacher_matches_course(teacher, course_name):
                return Response({"error": "teacher_course_mismatch"}, status=400)
            if teacher_has_overlap(teacher, from_ms(start_ms), dur):
                return Response({"error": "teacher_busy"}, status=400)
        try:
            seats = max(2, min(30, int(d.get("seats") or 2)))
        except (TypeError, ValueError):
            seats = 2
        title = str(d.get("title") or "")[:120]
        ltype = d.get("type")
        lesson_type = "group" if (ltype == "group" or seats > 2 or title) else "individual"
        room = str(d.get("room") or "")[:48] or None
        lesson = Lesson.objects.create(
            title=title, lesson_type=lesson_type, course=course_name,
            teacher=teacher, teacher_name=teacher_name, student_code=student_code,
            student_uid=student_uid, roster=[], room=room or "class-temp",
            seats=seats, starts_at=from_ms(start_ms), duration_min=dur,
            status="scheduled" if teacher else "requested", auto=auto)
        if not room:
            lesson.room = "class-%d" % lesson.id
            lesson.save()
        if teacher:
            link_admission_teacher(adm, teacher)
            notify(teacher, "lesson", "Class assigned to you: %s on %s."
                   % (lesson.course, lesson.starts_at))
        if student_uid:
            family_text = (("Class scheduled: %s with %s." % (lesson.course, teacher_name))
                           if teacher else ("Class requested: %s. Staff will assign a teacher."
                                            % lesson.course))
            notify(User.objects.get(pk=student_uid), "lesson", family_text)
            if adm and adm.parent_id and adm.parent_id != student_uid:
                notify(adm.parent, "lesson", family_text)
        if not teacher:
            notify_admins("lesson", "Class needs a teacher: %s for %s."
                          % (lesson.course, student_code or "group"))
        return Response({"ok": True, "lesson": LessonSerializer(lesson, context={"request": request}).data}, status=201)

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def request_lesson(self, request):
        d = request.data
        me = request.user
        if me.role == "student":
            return Response({"error": "forbidden"}, status=403)
        if me.role not in ("parent", "teacher", "admin"):
            return Response({"error": "forbidden"}, status=403)
        student_code = str(d.get("studentId") or "")[:40]
        if student_code and not (
                owns_reg(me, student_code) or
                (me.role == "teacher" and student_code in teacher_student_codes(me)) or
                me.role == "admin"):
            return Response({"error": "forbidden"}, status=403)
        if not student_code:
            adm = my_admission(me)
            if not adm:
                return Response({"error": "no_student"}, status=400)
            student_code = adm.code
        adm = reg_owner(student_code)
        blocked = policy.guard_timetable_change(adm, None, me)
        if blocked:
            return Response({"error": blocked}, status=403)
        try:
            start_ms = int(d.get("startTs") or 0)
        except (TypeError, ValueError):
            start_ms = 0
        if not start_ms or start_ms < ms_now() - 3600000 or start_ms > ms_now() + 400 * 86400000:
            return Response({"error": "bad_time"}, status=400)
        dur = duration_from_request(d, adm)
        course = str(d.get("course") or "")[:60] or (adm.course if adm else "") or "Quran Class"
        teacher = (me if me.role == "teacher" else resolve_teacher(adm.teacher)) if adm else None
        if teacher and not teacher_matches_course(teacher, course):
            return Response({"error": "course_mismatch"}, status=403)
        auto = False
        if not teacher:
            prof = reserve_teacher(course, start_ms, dur)
            if prof:
                teacher, auto = prof.user, True
        if teacher:
            teacher = User.objects.select_for_update().get(pk=teacher.pk)
            if teacher_has_overlap(teacher, from_ms(start_ms), dur):
                return Response({"error": "teacher_busy"}, status=400)
        lesson = Lesson.objects.create(
            lesson_type="individual", course=course,
            teacher=teacher, teacher_name=teacher.name if teacher else "",
            student_code=student_code, student_uid=adm.user_id if adm else me.id,
            roster=[{"studentId": student_code,
                      "studentUid": ("u-%d" % adm.user_id) if adm else ("u-%d" % me.id),
                      "name": adm.user.name if adm else me.name}],
            room="class-temp", starts_at=from_ms(start_ms), duration_min=dur,
            status="scheduled" if teacher else "requested", auto=auto,
            note=str(d.get("note") or "")[:200])
        lesson.room = "class-%d" % lesson.id
        lesson.save()
        if teacher:
            link_admission_teacher(adm, teacher)
            notify(teacher, "lesson", "Reserved for individual class: %s on %s."
                   % (course, lesson.starts_at))
            family_text = "Individual class scheduled: %s with %s." % (course, teacher.name)
        else:
            notify_admins("lesson", "Class needs a teacher: %s for %s." % (course, student_code))
            family_text = ("Individual class requested: %s. Staff will assign a teacher."
                           % course)
        if adm and adm.user_id:
            notify(adm.user, "lesson", family_text)
        if adm and adm.parent_id and adm.parent_id != adm.user_id:
            notify(adm.parent, "lesson", family_text)
        return Response({"ok": True, "lesson": LessonSerializer(lesson, context={"request": request}).data}, status=201)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def confirm(self, request, pk=None):
        if not (request.user.role in ("teacher", "admin") or request.user.is_staff):
            return Response({"error": "forbidden"}, status=403)
        lesson = self.get_object()
        me = request.user
        if lesson.status != "requested" or not lesson_editable(lesson):
            return Response({"error": "lesson_not_confirmable"}, status=400)
        if policy.lesson_access_blocked(lesson):
            return Response({"error": "account_terminated"}, status=403)
        override = str(request.data.get("teacher") or "").strip()[:80]
        teacher = None
        if me.role == "teacher":
            if lesson.teacher_id:
                if lesson.teacher_id != me.id:
                    return Response({"error": "forbidden"}, status=403)
            elif lesson.teacher_name and norm_text(lesson.teacher_name) not in {norm_text(n) for n in teacher_name_aliases(me)}:
                return Response({"error": "forbidden"}, status=403)
            if not teacher_matches_course(me, lesson.course):
                return Response({"error": "course_mismatch"}, status=403)
            linked_code = (lesson.admission.code if lesson.admission_id else lesson.student_code)
            if linked_code and linked_code not in teacher_student_codes(me):
                return Response({"error": "forbidden_student"}, status=403)
            if override:
                requested_teacher = resolve_teacher(override)
                if not requested_teacher:
                    return Response({"error": "bad_teacher"}, status=400)
                if requested_teacher.id != me.id:
                    return Response({"error": "forbidden_teacher"}, status=403)
            teacher = me
        elif override:
            teacher = resolve_teacher(override)
            if not teacher:
                return Response({"error": "bad_teacher"}, status=400)
            if not teacher_matches_course(teacher, lesson.course):
                return Response({"error": "teacher_course_mismatch"}, status=400)
        elif lesson.teacher_id:
            teacher = lesson.teacher
        elif lesson.teacher_name:
            teacher = resolve_teacher(lesson.teacher_name)
            if not teacher:
                return Response({"error": "bad_teacher"}, status=400)
        elif me.role == "admin" or me.is_staff:
            prof = reserve_teacher(
                lesson.course, ms_dt(lesson.starts_at), lesson.duration_min)
            teacher = prof.user if prof else None
        if not teacher:
            return Response({"error": "bad_teacher"}, status=400)
        teacher = User.objects.select_for_update().get(pk=teacher.pk)
        if not teacher_matches_course(teacher, lesson.course):
            return Response({"error": "teacher_course_mismatch"}, status=400)
        # Re-check availability at confirmation time; another booking may
        # have been accepted since this lesson request was first created.
        if lesson.starts_at:
            start = lesson.starts_at
            end = start + timedelta(minutes=lesson.duration_min or 30)
            possible = Lesson.objects.filter(
                teacher=teacher, starts_at__lt=end,
                starts_at__gt=start - timedelta(minutes=180),
                status__in=("scheduled", "live", "requested")
            ).exclude(pk=lesson.pk)
            if any(row.starts_at + timedelta(minutes=row.duration_min or 30) > start
                   for row in possible):
                return Response({"error": "teacher_busy"}, status=400)
        lesson.teacher = teacher
        lesson.teacher_name = teacher.name
        lesson.status = "scheduled"
        lesson.save()
        linked_admission = lesson.admission or reg_owner(lesson.student_code)
        link_admission_teacher(linked_admission, teacher)
        notify(teacher, "lesson", "Class confirmed for you: %s on %s."
               % (lesson.course, lesson.starts_at))
        if linked_admission and linked_admission.user_id:
            family_text = "Class confirmed: %s with %s." % (lesson.course, teacher.name)
            notify(linked_admission.user, "lesson", family_text)
            if linked_admission.parent_id and linked_admission.parent_id != linked_admission.user_id:
                notify(linked_admission.parent, "lesson", family_text)
        elif lesson.student_uid:
            notify(User.objects.get(pk=lesson.student_uid), "lesson",
                   "Class confirmed: %s with %s." % (lesson.course, teacher.name))
        return Response({"ok": True, "lesson": LessonSerializer(lesson, context={"request": request}).data})

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def cancel(self, request, pk=None):
        lesson = self.get_object()
        lesson = Lesson.objects.select_for_update().get(pk=lesson.pk)
        me = request.user
        staff = me.role == "admin" or me.is_staff
        is_own_teacher = me.role == "teacher" and (lesson.teacher_id == me.id or norm_text(lesson.teacher_name) in {norm_text(n) for n in teacher_name_aliases(me)})
        is_own_student = lesson.student_uid == me.id
        if not (staff or is_own_teacher or is_own_student):
            return Response({"error": "forbidden"}, status=403)
        # Students/parents cancel via availability requests; lesson cancel is staff/teacher only.
        if not (staff or is_own_teacher):
            return Response({"error": "forbidden"}, status=403)
        if not lesson_editable(lesson):
            return Response({"error": "lesson_not_editable"}, status=400)

        adm = lesson.admission or reg_owner(lesson.student_code)
        cr = None
        parts = str(lesson.series_key or "").split("-")
        if len(parts) == 2 and parts[0] == "CR" and parts[1].isdigit():
            cr = ClassRequest.objects.select_for_update().filter(pk=int(parts[1])).first()
        if cr:
            adm = cr.admission or adm

        cancelled_ids = [lesson.id]
        if staff and cr:
            # An admin cancelling a class cancels the generated timetable, not
            # just one instance. Past lessons stay for attendance history.
            future = Lesson.objects.filter(
                series_key=lesson.series_key, status__in=("scheduled", "requested")
            ).filter(Q(starts_at__isnull=True) | Q(starts_at__gte=timezone.now()))
            cancelled_ids = list(future.values_list("id", flat=True))
            future.update(status="cancelled")
            cr.status = "cancelled"
            cr.lesson = None
            cr.save(update_fields=["status", "lesson"])
            cr.selected_slot = None
            cr.save(update_fields=["selected_slot"])
            cr.slots.all().delete()
            policy.release_lock(adm, cr)
            what = "class timetable"
        else:
            lesson.status = "cancelled"
            lesson.save(update_fields=["status"])
            what = "class"

        label = "%s (%s)" % (lesson.course or "Class",
                             (adm.code if adm else lesson.student_code))
        text = "%s cancelled your %s: %s. Ask admin to arrange a new class." % (
            me.name, what, label)
        notified_users = set()
        if adm:
            notify(adm.user, "lesson", text)
            notified_users.add(adm.user_id)
            if adm.parent_id and adm.parent_id != adm.user_id:
                notify(adm.parent, "lesson", text)
                notified_users.add(adm.parent_id)
        # Group lessons have several enrolled families and no single
        # lesson.admission/student_code. Notify every roster member too.
        for member in (lesson.roster or []):
            member_adm = reg_owner(member.get("studentId"))
            member_user = member_adm.user if member_adm else None
            if not member_user:
                raw_uid = str(member.get("studentUid") or "")
                try:
                    uid = int(raw_uid[2:]) if raw_uid.startswith("u-") else int(raw_uid)
                except (TypeError, ValueError):
                    uid = None
                member_user = User.objects.filter(pk=uid).first() if uid else None
            if member_user and member_user.id not in notified_users:
                notify(member_user, "lesson", text)
                notified_users.add(member_user.id)
            member_parent = (member_adm.parent if member_adm else
                             (member_user.parent if member_user else None))
            if member_parent and member_parent.id not in notified_users:
                notify(member_parent, "lesson", text)
                notified_users.add(member_parent.id)
        if lesson.teacher:
            notify(lesson.teacher, "lesson",
                   "%s cancelled the %s you teach: %s." % (me.name, what, label))
        notify_admins("lesson", "%s cancelled the %s for %s."
                      % (me.name, what, label))
        return Response({"ok": True, "cancelled": cancelled_ids,
                         "series": bool(staff and cr)})

    @action(detail=True, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    @transaction.atomic
    def end(self, request, pk=None):
        """Save the teacher post-class report/homework; the clock ends the room."""
        lesson_obj = self.get_object()
        lesson = Lesson.objects.select_for_update().select_related(
            "teacher", "admission", "admission__user", "admission__parent"
        ).get(pk=lesson_obj.pk)
        me = request.user
        if not (me.role in ("teacher", "admin") or me.is_staff):
            return Response({"error": "forbidden"}, status=403)
        if me.role == "teacher" and not (lesson.teacher_id == me.id or norm_text(lesson.teacher_name) in {norm_text(n) for n in teacher_name_aliases(me)}):
            return Response({"error": "forbidden"}, status=403)
        if lesson.status != "ended":
            return Response({"error": "class_not_ended"}, status=400)
        progress_report = str(request.data.get("progressReport") or "").strip()[:3000]
        homework_detail = str(request.data.get("homeworkDetail") or "").strip()[:2000]
        teacher_remarks = str(request.data.get("teacherRemarks") or "").strip()[:2000]
        if not progress_report:
            return Response({"error": "progress_report_required"}, status=400)
        if not homework_detail:
            return Response({"error": "homework_required"}, status=400)
        codes = []
        if lesson.student_code: codes.append(lesson.student_code)
        if lesson.admission_id: codes.append(lesson.admission.code)
        if lesson.student_uid:
            codes.extend(Admission.objects.filter(user_id=lesson.student_uid).values_list("code", flat=True))
        for entry in (lesson.roster or []):
            if not isinstance(entry, dict): continue
            student_code = str(entry.get("studentId") or "").strip()
            if student_code:
                codes.append(student_code)
            else:
                uid_value = str(entry.get("studentUid") or "")
                if uid_value.startswith("u-") and uid_value[2:].isdigit():
                    codes.extend(Admission.objects.filter(user_id=int(uid_value[2:])).values_list("code", flat=True))
        codes = list(dict.fromkeys(code for code in codes if code and reg_owner(code)))
        if not codes:
            return Response({"error": "class_has_no_students"}, status=400)
        lesson.progress_report = progress_report
        lesson.homework_detail = homework_detail
        lesson.teacher_remarks = teacher_remarks
        lesson.status = "ended"
        lesson.save(update_fields=["progress_report", "homework_detail", "teacher_remarks", "status"])
        for code in codes:
            adm = reg_owner(code)
            if not adm: continue
            Assignment.objects.create(student_code=code, title=("Class homework: " + (lesson.course or "Quran lesson"))[:200], desc=homework_detail, status="assigned", by=me.name or "Teacher", feedback=teacher_remarks)
            message = "New homework: %s" % (lesson.course or "Quran lesson")
            if adm.user_id: notify(adm.user, "homework", message)
            parent = adm.parent or (adm.user.parent if adm.user_id else None)
            if parent and parent.id != adm.user_id: notify(parent, "homework", message)
        return Response({"ok": True, "lesson": LessonSerializer(lesson, context={"request": request}).data, "homeworkCreatedFor": codes})

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def join_group(self, request, pk=None):
        me = request.user
        if me.role not in ("admin", "parent"):
            return Response({"error": "forbidden"}, status=403)
        lesson = self.get_object()
        lesson = Lesson.objects.select_for_update().get(pk=lesson.pk)
        student_code = str(request.data.get("studentId") or "")[:40]
        if student_code and not owns_reg(me, student_code) and me.role != "admin":
            return Response({"error": "forbidden"}, status=403)
        if not student_code:
            adm = my_admission(me)
            if not adm:
                return Response({"error": "no_student"}, status=400)
            student_code = adm.code
        is_group = lesson.lesson_type == "group" or lesson.seats > 2 or bool(lesson.title)
        if not is_group:
            return Response({"error": "not_group"}, status=400)
        if lesson.status != "scheduled" or not lesson_editable(lesson):
            return Response({"error": "not_open"}, status=400)
        roster = lesson.roster or []
        if any(s.get("studentId") == student_code for s in roster):
            return Response({"error": "already_enrolled"}, status=400)
        if len(roster) >= (lesson.seats or 30):
            return Response({"error": "group_full"}, status=400)
        adm = reg_owner(student_code)
        if not adm:
            return Response({"error": "bad_student"}, status=400)
        if lesson.course and norm_text(adm.course) != norm_text(lesson.course):
            return Response({"error": "course_mismatch"}, status=400)
        blocked = policy.guard_timetable_change(adm, None, me)
        if blocked == "account_terminated":
            return Response({"error": blocked}, status=403)
        roster.append({"studentId": student_code,
                        "studentUid": ("u-%d" % adm.user_id) if adm else ("u-%d" % me.id),
                        "name": adm.user.name if adm else me.name})
        lesson.lesson_type = "group"
        lesson.roster = roster
        lesson.save()
        return Response({"ok": True, "lesson": LessonSerializer(lesson, context={"request": request}).data})

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def leave_group(self, request, pk=None):
        me = request.user
        lesson = self.get_object()
        lesson = Lesson.objects.select_for_update().get(pk=lesson.pk)
        if lesson.status != "scheduled" or not lesson_editable(lesson):
            return Response({"error": "not_open"}, status=400)
        student_code = str(request.data.get("studentId") or "")[:40]
        roster = lesson.roster or []
        idx = next((i for i, s in enumerate(roster) if s.get("studentId") == student_code), -1)
        if idx < 0:
            return Response({"error": "not_enrolled"}, status=404)
        entry = roster[idx]
        staff = (me.role == "admin" or
                 (me.role == "teacher" and
                  (lesson.teacher_id == me.id or norm_text(lesson.teacher_name) in {norm_text(n) for n in teacher_name_aliases(me)})))
        if not (owns_reg(me, student_code) or entry.get("studentUid") == ("u-%d" % me.id) or staff):
            return Response({"error": "forbidden"}, status=403)
        roster.pop(idx)
        lesson.roster = roster
        lesson.save()
        return Response({"ok": True, "lesson": LessonSerializer(lesson, context={"request": request}).data})

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def mark_attendance(self, request):
        d = request.data
        room = str(d.get("room") or "")[:64]
        if not room:
            return Response({"error": "missing_room"}, status=400)
        now = timezone.now()

        def norm(r):
            return r[6:] if r.startswith("class:") else r

        matched = None
        for lesson in Lesson.objects.select_for_update().filter(
                status__in=("scheduled", "live")).order_by("-starts_at")[:200]:
            rid = lesson.room if lesson.room.startswith("c") and "class:" not in lesson.room else lesson.room
            if norm(rid) != norm(room) and lesson.room != room:
                continue
            if not lesson.starts_at:
                continue
            if now < lesson.starts_at - timedelta(minutes=30):
                continue
            if now > lesson.starts_at + timedelta(minutes=lesson.duration_min + 30):
                continue
            matched = lesson
            break
        if not matched:
            return Response({"ok": True, "matched": False})
        if now > matched.starts_at + timedelta(minutes=matched.duration_min + 30):
            matched.status = "ended"
            matched.save()
            return Response({"ok": True, "matched": False})

        # Identity and authorization come from the token, never from the
        # client-supplied name/studentId/role fields.
        me = request.user
        staff = me.role == "admin" or me.is_staff
        if policy.lesson_access_blocked(matched) and not staff:
            return Response({"error": "account_terminated"}, status=403)
        teacher = me.role == "teacher"
        my_codes = set(Admission.objects.filter(
            Q(user=me) | Q(parent=me) | Q(user__parent=me) | Q(email=me.email)
        ).values_list("code", flat=True))
        lesson_codes = {matched.student_code} if matched.student_code else set()
        if matched.admission_id:
            lesson_codes.add(matched.admission.code)
        lesson_codes.update(s.get("studentId") for s in (matched.roster or []) if s.get("studentId"))
        lesson_codes.discard(None)
        my_lesson_codes = my_codes & lesson_codes
        direct_student = matched.student_uid == me.id
        if (me.role == "parent" and matched.student_uid and not direct_student):
            direct_student = User.objects.filter(
                pk=matched.student_uid, parent=me).exists()
        in_lesson = bool(my_codes & lesson_codes) or direct_student
        is_lesson_teacher = teacher and (
            matched.teacher_id == me.id or
            norm_text(matched.teacher_name) in {norm_text(n) for n in teacher_name_aliases(me)})

        # Never trust the role supplied by the browser. Derive it from the
        # authenticated account and the matched lesson membership.
        if staff or me.role == "parent":
            if not in_lesson and not staff:
                return Response({"error": "forbidden"}, status=403)
            role = "observer"
        elif teacher:
            if not is_lesson_teacher:
                return Response({"error": "forbidden"}, status=403)
            role = "teacher"
        else:
            if not in_lesson:
                return Response({"error": "forbidden"}, status=403)
            role = "student"
        # Payment gate is scoped to this user's student(s) in this lesson.
        # An unpaid invoice for a sibling must not block another child's class.
        if role != "observer" and not (staff or is_lesson_teacher) and in_lesson:
            my_lesson_codes = my_codes & lesson_codes
            my_student_ids = set(Admission.objects.filter(
                code__in=my_lesson_codes).values_list("user_id", flat=True))
            if me.role == "student":
                my_student_ids.add(me.id)
            unpaid_scope = Q(student_code__in=my_lesson_codes)
            if direct_student and matched.student_uid:
                my_student_ids.add(matched.student_uid)
            if my_student_ids:
                unpaid_scope |= Q(student_id__in=my_student_ids) | Q(student_uid__in=my_student_ids)
            # Legacy family-level invoices may be attached directly to the parent account.
            unpaid_scope |= (Q(student_code="") &
                             (Q(student_id=me.id) | Q(student_uid=me.id)))
            unpaid_q = Invoice.objects.filter(
                status__in=("unpaid", "pending_cash")).filter(unpaid_scope)
            if unpaid_q.exists():
                return Response({"error": "payment_required"}, status=402)
        if matched.status in ("scheduled", "requested") and now >= matched.starts_at:
            matched.status = "live"
        # A teacher may host only one live room at a time, including when
        # two separately scheduled classes happen to overlap.
        if role == "teacher":
            active_other = Lesson.objects.filter(
                status="live"
            ).exclude(pk=matched.pk).filter(
                Q(teacher=me) | Q(teacher_name__iexact=me.name)
            ).exists()
            if active_other:
                return Response({"error": "teacher_already_in_live_class"}, status=409)
        if role != "observer":
            now_ms = ms_now()
            if role == "teacher":
                matched.t_in = now_ms
            else:
                matched.s_in = now_ms
                linked_code = (matched.admission.code if matched.admission_id else "")
                requested_code = str(d.get("studentId") or "").strip()[:40]
                if requested_code:
                    if requested_code not in my_lesson_codes:
                        return Response({"error": "student_not_in_lesson"}, status=403)
                    who = requested_code
                else:
                    linked_code = matched.student_code or linked_code
                    if linked_code in my_lesson_codes:
                        who = linked_code
                    elif len(my_lesson_codes) == 1:
                        who = next(iter(my_lesson_codes))
                    elif len(my_lesson_codes) > 1:
                        return Response({"error": "student_selection_required"}, status=400)
                    else:
                        who = ""
                if who:
                    att = matched.attended or {}
                    if not att.get(who):
                        att[who] = 1
                        matched.attended = att
                        Admission.objects.filter(code=who).update(
                            attendance=F("attendance") + 1)
            matched.save()
        elif matched.status == "live":
            matched.save()
        return Response({"ok": True, "matched": True,
                         "lesson": {"id": "L-%d" % matched.id, "course": matched.course,
                                    "teacher": matched.teacher_name}})

    @action(detail=False, methods=["get"])
    def live_rooms(self, request):
        me = request.user
        now = timezone.now()
        advance_lesson_lifecycle(now)
        out = []
        adm_codes = set(Admission.objects.filter(
            Q(user=me) | Q(parent=me) | Q(user__parent=me) | Q(email=me.email)).values_list("code", flat=True))
        for lesson in Lesson.objects.filter(status__in=("scheduled", "live")).order_by("starts_at")[:200]:
            if not lesson.starts_at:
                continue
            # Include classes starting within five minutes so dashboards can
            # show the amber "get ready" state before the room opens.
            if not (now >= lesson.starts_at - timedelta(minutes=5) and
                    now <= lesson.starts_at + timedelta(minutes=lesson.duration_min + 30)):
                continue
            show = (me.role == "admin" or me.is_staff or
                    (me.role == "teacher" and
                     (lesson.teacher_id == me.id or norm_text(lesson.teacher_name) in {norm_text(n) for n in teacher_name_aliases(me)})) or
                    lesson.student_uid == me.id or
                    (me.role == "parent" and lesson.student_uid and
                     User.objects.filter(pk=lesson.student_uid, parent=me).exists()) or
                    (lesson.admission_id and (
                        lesson.admission.user_id == me.id or lesson.admission.parent_id == me.id
                        or lesson.admission.code in adm_codes)) or
                    (lesson.student_code and lesson.student_code in adm_codes) or
                    any(s.get("studentUid") == ("u-%d" % me.id) or s.get("studentId") in adm_codes
                        for s in (lesson.roster or [])))
            if not show and me.role == "parent" and me.email and lesson.student_code:
                adm = reg_owner(lesson.student_code)
                show = bool(adm and adm.email == me.email)
            if not show:
                continue
            roster = [entry for entry in (lesson.roster or []) if isinstance(entry, dict)]
            if me.role == "parent":
                roster = [entry for entry in roster if str(entry.get("studentId") or "") in adm_codes]
            students = [{"studentId": str(entry.get("studentId") or ""),
                         "name": str(entry.get("name") or entry.get("studentId") or "")}
                        for entry in roster if entry.get("studentId")]
            names = " ".join(entry["name"] for entry in students)
            if not names and lesson.admission_id and lesson.admission.code in adm_codes and lesson.admission.user_id:
                names = lesson.admission.user.name
                students = [{"studentId": lesson.admission.code, "name": names}]
            elif not names and lesson.student_code in adm_codes and lesson.student_uid:
                names = User.objects.filter(pk=lesson.student_uid).values_list("name", flat=True).first() or ""
                students = [{"studentId": lesson.student_code, "name": names}]
            short = lesson.room[6:] if lesson.room.startswith("class:") else lesson.room
            out.append({"room": "class:" + short, "short": short, "course": lesson.course or "",
                        "teacher": lesson.teacher_name or "", "student": names, "students": students,
                        "studentId": lesson.student_code or (lesson.admission.code if lesson.admission_id else ""),
                        "lessonId": "L-%d" % lesson.id, "status": lesson.status,
                        "since": ms_dt(lesson.starts_at), "members": [], "auto": True})
            if len(out) >= 50:
                break
        out.sort(key=lambda x: x["since"])
        return Response({"ok": True, "rooms": out})


# ---------------------------------------------------------------- quizzes & homework

class QuizViewSet(viewsets.ModelViewSet):
    queryset = Quiz.objects.all().order_by("-created_at")
    serializer_class = QuizSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve", "submit"):
            return [IsAuthenticated()]
        return [IsTeacherOrAdmin()]

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        staff = u.role == "admin" or u.is_staff
        teacher = u.role == "teacher"
        if not (staff or teacher or u.role == "parent"):
            qs = qs.filter(active=True)
        # Parent accounts are result viewers only: expose only quizzes for
        # which one of their linked children already has a marked attempt.
        if u.role == "parent" and self.action != "submit":
            child_codes = Admission.objects.filter(
                Q(parent=u) | Q(user__parent=u) | Q(email=u.email)
            ).values_list("code", flat=True)
            marked_quiz_ids = Attempt.objects.filter(
                Q(user__parent=u) | Q(student_code__in=child_codes)
            ).values_list("quiz_id", flat=True)
            qs = qs.filter(id__in=marked_quiz_ids)
        courses = None if u.role == "parent" and self.action == "submit" else quiz_courses_for(u)
        if courses is None:
            return qs
        scope = Q(course="")
        for name in courses:
            scope |= Q(course__iexact=name)
        return qs.filter(scope)

    def get_serializer_class(self):
        u = self.request.user
        if self.action in ("list", "retrieve") and not (
                getattr(u, "role", None) in ("teacher", "admin") or u.is_staff):
            return QuizPublicSerializer
        return QuizSerializer

    def perform_create(self, serializer):
        d = self.request.data
        course = str(d.get("course") or "").strip()
        if not course:
            raise serializers.ValidationError("course_required")
        if (self.request.user.role == "teacher" and
                norm_text(course) not in teacher_assigned_courses(self.request.user)):
            raise serializers.ValidationError("course_mismatch")
        qs = d.get("questions", [])
        if not isinstance(qs, list) or not (1 <= len(qs) <= 30):
            raise serializers.ValidationError("bad_questions")
        clean = []
        for q in qs:
            text = str((q or {}).get("q") or "")[:500]
            ch = (q or {}).get("choices", [])
            if not text or not isinstance(ch, list) or not (2 <= len(ch) <= 6):
                raise serializers.ValidationError("bad_question")
            try:
                ans = int((q or {}).get("answer", 0))
            except (TypeError, ValueError):
                raise serializers.ValidationError("bad_answer")
            if ans < 0 or ans >= len(ch):
                raise serializers.ValidationError("bad_answer")
            clean.append({"q": text, "choices": [str(c)[:200] for c in ch], "answer": ans})
        serializer.save(questions=clean, active=False, by=self.request.user.name)

    def perform_update(self, serializer):
        course = str(self.request.data.get("course") or serializer.instance.course or "").strip()
        if not course:
            raise serializers.ValidationError("course_required")
        if (self.request.user.role == "teacher" and
                norm_text(course) not in teacher_assigned_courses(self.request.user)):
            raise serializers.ValidationError("course_mismatch")
        # Visibility changes go through send(), which also notifies the course.
        serializer.validated_data.pop("active", None)
        serializer.save()

    @action(detail=True, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    def send(self, request, pk=None):
        """Release a draft quiz to every student enrolled in its course."""
        quiz = self.get_object()
        if (request.user.role == "teacher" and
                norm_text(quiz.course) not in teacher_assigned_courses(request.user)):
            return Response({"error": "course_mismatch"}, status=403)
        first_send = not quiz.active or not quiz.sent_at
        quiz.active = True
        if not quiz.sent_at:
            quiz.sent_at = ms_now()
        quiz.save(update_fields=["active", "sent_at"])
        notified = 0
        if first_send:
            adms = (Admission.objects.all() if not quiz.course else
                    Admission.objects.filter(course__iexact=quiz.course))
            users = {}
            for adm in adms.select_related("user"):
                if adm.user_id and adm.user_id not in users:
                    users[adm.user_id] = adm.user
            label = quiz.title[:80]
            for user in users.values():
                notify(user, "quiz", "New quiz to solve: %s (%s)." %
                       (label, quiz.course or "General"))
            notified = len(users)
            notify_admins("quiz", "Quiz sent to %d student(s): %s." % (notified, label))
        return Response({
            "ok": True, "active": True, "notified": notified, "sentTs": quiz.sent_at,
        })

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        quiz = self.get_object()
        me = request.user
        if me.role not in ("admin", "teacher", "parent", "student"):
            return Response({"error": "forbidden"}, status=403)
        if me.role == "parent":
            return Response({"error": "parents_cannot_attempt_quizzes"}, status=403)
        student_code = str(request.data.get("studentId") or "")[:40]
        if student_code:
            if not owns_reg(me, student_code) and me.role != "admin":
                return Response({"error": "forbidden"}, status=403)
        elif me.role not in ("admin", "student"):
            return Response({"error": "forbidden"}, status=403)
        adm = reg_owner(student_code) if student_code else None
        if not adm and me.role == "student":
            mine = Admission.objects.filter(user=me)
            if quiz.course:
                adm = mine.filter(course__iexact=quiz.course).order_by("-id").first()
            else:
                adm = mine.order_by("-id").first()
            if not adm:
                return Response({"error": "student_not_enrolled_in_quiz_course"}, status=403)
            student_code = adm.code
        if adm and quiz.course and norm_text(adm.course) != norm_text(quiz.course):
            return Response({"error": "student_not_enrolled_in_quiz_course"}, status=403)
        if me.role in ("student", "parent") and not adm:
            return Response({"error": "student_admission_required"}, status=400)
        target = adm.user if adm else me
        answers = request.data.get("answers", [])
        if not isinstance(answers, list):
            return Response({"error": "bad_answers"}, status=400)
        score = 0
        for i, q in enumerate(quiz.questions[:30]):
            try:
                if i < len(answers) and int(answers[i]) == int(q.get("answer")):
                    score += 1
            except (TypeError, ValueError):
                pass
        total = len(quiz.questions)
        Attempt.objects.create(quiz=quiz, user=target, student_code=student_code,
                               answers=answers[:30], score=score, total=total)
        if adm:
            adm.quiz_title = quiz.title[:200]
            adm.quiz_score = score
            adm.quiz_total = total
            adm.quiz_at = ms_now()
            adm.save(update_fields=["quiz_title", "quiz_score", "quiz_total", "quiz_at"])
            notify(adm.user, "progress",
                   "Quiz graded: %s — %d/%d." % (quiz.title[:80], score, total))
        return Response({
            "ok": True, "score": score, "total": total,
            "studentId": student_code, "progressUpdated": bool(adm),
        })


class AttemptViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Attempt.objects.all().order_by("-created_at")
    serializer_class = AttemptSerializer

    def get_queryset(self):
        u = self.request.user
        qs = super().get_queryset()
        code = self.request.query_params.get("student_code") or self.request.query_params.get("studentId")
        staff = u.role == "admin" or u.is_staff
        teacher_codes = teacher_student_codes(u)
        if code:
            if not staff and not owns_reg(u, code) and code not in teacher_codes:
                return qs.none()
            qs = qs.filter(student_code=code)
        if staff:
            return qs[:100]
        if teacher_codes:
            return qs.filter(student_code__in=teacher_codes)[:100]
        child_codes = Admission.objects.filter(
            Q(parent=u) | Q(user__parent=u) | Q(email=u.email)
        ).values_list("code", flat=True)
        return qs.filter(Q(user=u) | Q(user__parent=u) | Q(student_code__in=child_codes))[:50]

    def list(self, request, *args, **kwargs):
        return Response({"ok": True, "attempts": AttemptSerializer(self.get_queryset(), many=True).data})

    @action(detail=True, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    def remark(self, request, pk=None):
        attempt = Attempt.objects.select_related("quiz", "user").filter(pk=pk).first()
        if not attempt:
            return Response({"error": "not_found"}, status=404)
        if request.user.role == "teacher" and attempt.student_code not in teacher_student_codes(request.user):
            return Response({"error": "forbidden_student"}, status=403)
        attempt.remarks = str(request.data.get("remarks") or "").strip()[:1000]
        attempt.save(update_fields=["remarks"])
        return Response({"ok": True, "remarks": attempt.remarks})


class AssignmentViewSet(viewsets.ModelViewSet):
    queryset = Assignment.objects.all().order_by("-created_at")
    serializer_class = AssignmentSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve", "submit"):
            return [IsAuthenticated()]
        return [IsTeacherOrAdmin()]

    def get_queryset(self):
        u = self.request.user
        qs = super().get_queryset()
        if u.role == "admin" or u.is_staff:
            scoped = qs
        elif u.role == "teacher":
            scoped = qs.filter(student_code__in=teacher_student_codes(u))
        else:
            codes = set(Admission.objects.filter(
                Q(user=u) | Q(parent=u) | Q(user__parent=u) | Q(email=u.email)).values_list("code", flat=True))
            scoped = qs.filter(student_code__in=codes)
        return scoped[:200] if self.action == "list" else scoped

    def perform_update(self, serializer):
        me = self.request.user
        code = str(serializer.validated_data.get(
            "student_code", serializer.instance.student_code) or "")[:40]
        if me.role == "teacher":
            if code not in teacher_student_codes(me):
                raise serializers.ValidationError("forbidden_student")
            # Teachers update assignment instructions here; student work and
            # grading state must change only through the dedicated submit/grade actions.
            for field in ("by", "work", "grade", "feedback", "status"):
                serializer.validated_data.pop(field, None)
        serializer.save()

    def list(self, request, *args, **kwargs):
        return Response({"ok": True, "assignments": AssignmentSerializer(self.get_queryset(), many=True).data})

    def perform_create(self, serializer):
        d = self.request.data
        code = str(d.get("studentId") or "")[:40]
        adm = reg_owner(code)
        if not adm:
            raise serializers.ValidationError("bad_student")
        if self.request.user.role == "teacher" and code not in teacher_student_codes(self.request.user):
            raise serializers.ValidationError("forbidden_student")
        try:
            due_ts = int(d.get("dueTs") or 0)
        except (TypeError, ValueError):
            raise serializers.ValidationError("bad_due_ts")
        a = serializer.save(student_code=code, title=str(d.get("title") or "")[:120] or "Homework",
                            desc=str(d.get("desc") or "")[:1000],
                            due_ts=due_ts, status="assigned",
                            by=self.request.user.name)
        adm = reg_owner(code)
        if adm:
            notify(adm.user, "homework", "New homework: %s for %s" % (a.title, adm.user.name))

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        a = self.get_object()
        me = request.user
        if me.role == "parent":
            return Response({"error": "parents_cannot_submit_homework"}, status=403)
        if not owns_reg(me, a.student_code) and me.role != "admin":
            return Response({"error": "forbidden"}, status=403)
        a.work = str(request.data.get("work") or "")[:2000]
        a.status = "submitted"
        a.save()
        return Response({"ok": True})

    @action(detail=True, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    def grade(self, request, pk=None):
        a = self.get_object()
        a.grade = str(request.data.get("grade") or "")[:20]
        a.feedback = str(request.data.get("feedback") or "")[:1000]
        a.status = "graded"
        a.save()
        adm = reg_owner(a.student_code)
        if adm:
            notify(adm.user, "homework", "Homework graded (%s): %s" % (a.grade, a.title))
        return Response({"ok": True})


# ---------------------------------------------------------------- certs, money, messages, feedback

class CertViewSet(viewsets.ModelViewSet):
    queryset = Cert.objects.all().order_by("-created_at")
    serializer_class = CertSerializer
    http_method_names = ["get", "post", "head", "options"]

    def create(self, request, *args, **kwargs):
        return Response({"error": "use_issue_endpoint"}, status=405)

    def get_permissions(self):
        if self.action == "mine":
            return [IsAuthenticated()]
        if self.action in ("list", "retrieve"):
            return [IsAdmin()]
        if self.action == "verify":
            return [AllowAny()]
        return [IsTeacherOrAdmin()]

    @action(detail=False, methods=["get"])
    def mine(self, request):
        codes = set(Admission.objects.filter(
            Q(user=request.user) | Q(parent=request.user) |
            Q(user__parent=request.user) | Q(email=request.user.email)
        ).values_list("code", flat=True))
        # A parent sees only certificates/results belonging to their linked children.
        # A student sees only records attached to their own account or admission code.
        qs = Cert.objects.filter(
            Q(user=request.user) | Q(user__parent=request.user) |
            Q(student_code__in=codes)
        ).order_by("-created_at").distinct()
        return Response({"ok": True, "certs": CertSerializer(qs[:100], many=True).data})

    @action(detail=False, methods=["post"])
    def issue(self, request):
        code = str(request.data.get("studentId") or "")[:40]
        adm = reg_owner(code)
        if not adm:
            return Response({"error": "bad_student"}, status=400)
        course = str(request.data.get("course") or "")[:60] or adm.course
        if request.user.role == "teacher":
            if code not in teacher_student_codes(request.user):
                return Response({"error": "forbidden_student"}, status=403)
            if not teacher_matches_course(request.user, course):
                return Response({"error": "course_mismatch"}, status=403)
        c = Cert.objects.create(
            user=adm.user, student_code=code, student_name=adm.user.name,
            course=course,
            teacher=request.user.name, note=str(request.data.get("note") or "")[:300])
        notify(adm.user, "certificate",
               "Certificate issued for %s (%s). Code: %s" % (adm.user.name, c.course, c.code))
        return Response({"ok": True, "certificate": {"code": c.code, "studentName": adm.user.name,
                                         "course": c.course, "teacher": c.teacher,
                                         "ts": ms_dt(c.created_at)}})

    @action(detail=False, methods=["get"])
    def verify(self, request):
        code = "".join(ch for ch in (request.query_params.get("code") or "").upper()
                       if ch.isalnum() or ch == "-")[:20]
        c = Cert.objects.filter(code__iexact=code).first()
        if not c:
            return Response({"ok": True, "valid": False})
        return Response({"ok": True, "valid": True, "certificate": {
            "code": c.code, "studentName": c.student_name, "course": c.course,
            "teacher": c.teacher, "ts": ms_dt(c.created_at)}})


class InvoiceViewSet(viewsets.ModelViewSet):
    queryset = Invoice.objects.all().order_by("-created_at")
    serializer_class = InvoiceSerializer
    lookup_field = "ref"
    lookup_url_kwarg = "pk"

    def get_permissions(self):
        if self.action in ("bulk", "pay", "destroy", "update", "partial_update"):
            return [IsAdmin()]
        if self.action in ("create", "save"):
            return [IsTeacherOrAdmin()]
        return [IsAuthenticated()]

    def create(self, request, *args, **kwargs):
        return Response({"error": "use_save_endpoint"}, status=405)

    def get_queryset(self):
        u = self.request.user
        qs = super().get_queryset()
        if u.role == "admin" or u.is_staff:
            scoped = qs
        elif u.role == "teacher":
            codes = teacher_student_codes(u)
            student_ids = Admission.objects.filter(code__in=codes).values_list("user_id", flat=True)
            scoped = qs.filter(
                Q(student_code__in=codes) | Q(student_uid__in=student_ids) |
                Q(student_id__in=student_ids))
        else:
            admissions = Admission.objects.filter(
                Q(user=u) | Q(parent=u) | Q(user__parent=u) | Q(email=u.email))
            codes = admissions.values_list("code", flat=True)
            student_ids = admissions.values_list("user_id", flat=True)
            scoped = qs.filter(
                Q(student=u) | Q(student_code__in=codes) |
                Q(student_uid__in=student_ids) | Q(student_id__in=student_ids) |
                Q(student__parent=u))
        # Never slice here: detail actions call get_object(), which filters the
        # queryset by `ref` and Django forbids filtering a sliced queryset.
        return scoped[:200] if self.action == "list" else scoped

    def list(self, request, *args, **kwargs):
        try:
            policy.apply_unpaid_enforcement()
        except Exception:
            pass
        return Response({"ok": True, "invoices": InvoiceSerializer(self.get_queryset(), many=True).data})

    @action(detail=False, methods=["post"], permission_classes=[IsTeacherOrAdmin])
    def save(self, request):
        d = request.data
        me = request.user
        code = str(d.get("studentId") or "")[:40]
        adm = reg_owner(code)
        if not adm:
            return Response({"error": "bad_student"}, status=400)
        if me.role == "teacher" and code not in teacher_student_codes(me):
            return Response({"error": "forbidden_student"}, status=403)
        try:
            amount = max(1, min(10000, int(d.get("amount") or 0)))
        except (TypeError, ValueError):
            return Response({"error": "bad_amount"}, status=400)
        try:
            due_ts = int(d.get("dueTs") or (ms_now() + 7 * 86400000))
        except (TypeError, ValueError):
            due_ts = ms_now() + 7 * 86400000
        ref = str(d.get("id") or "")
        inv = Invoice.objects.filter(ref=ref).first() if ref else None
        if ref and not inv:
            return Response({"error": "invoice_not_found"}, status=404)
        if inv and me.role == "teacher":
            if not self.get_queryset().filter(pk=inv.pk).exists():
                return Response({"error": "forbidden_invoice"}, status=403)
            # A teacher may update only an unpaid invoice for the exact
            # admission being submitted. Do not let a teacher reassign an
            # invoice between two of their own students, or edit a cash
            # request / paid invoice after the family has acted on it.
            same_student = (
                inv.student_id == adm.user_id
                and (not inv.student_code or inv.student_code == code)
                and (not inv.student_uid or inv.student_uid == adm.user_id)
            )
            if not same_student:
                return Response({"error": "invoice_student_mismatch"}, status=403)
            if inv.status != "unpaid":
                return Response({"error": "invoice_not_editable"}, status=403)
        note = str(d.get("note") or "")[:300]
        title = str(d.get("title") or "")[:120] or "Monthly fee"
        admission_fee = bool(d.get("admission"))

        def apply_family_discount():
            """Recalculate on every save so updates cannot leave a stale discount."""
            inv.discount_pct = 0
            inv.family_kids = 0
            inv.note = note
            inv.amount = amount
            if admission_fee:
                return
            s = SiteSettings.load()
            pct = max(0, min(90, s.family_discount_pct))
            need = max(2, min(20, s.family_discount_min_kids))
            if pct <= 0:
                return
            fam_key = adm.parent_id or adm.user_id
            kids = Admission.objects.filter(
                Q(parent_id=fam_key) | Q(user_id=fam_key)
            ).exclude(user_id__isnull=True).values("user_id").distinct().count()
            if kids >= need:
                inv.amount = max(1, round(amount * (100 - pct) / 100))
                inv.discount_pct = pct
                inv.family_kids = kids
                inv.note = ((note + " " if note else "") +
                            "Family discount %d%% applied (%d family admissions)."
                            % (pct, kids))[:300]

        if inv:
            inv.student = adm.user
            inv.student_code = code
            inv.student_uid = adm.user_id
            inv.title = title
            inv.amount = amount
            inv.due_ts = due_ts
            inv.admission = admission_fee
            apply_family_discount()
            inv.save()
        else:
            inv = Invoice.objects.create(
                student=adm.user, student_code=code, student_uid=adm.user_id,
                title=title, amount=amount, due_ts=due_ts, note=note,
                admission=admission_fee, by=me.name)
            apply_family_discount()
            inv.save()
            notify(adm.user, "fee", "New fee: %s $%s for %s." % (inv.title, inv.amount, adm.user.name))
        return Response({"ok": True, "invoice": InvoiceSerializer(inv).data})

    @action(detail=False, methods=["post"], permission_classes=[IsAdmin])
    def bulk(self, request):
        """Create one fee voucher for a filtered group of students."""
        d = request.data
        me = request.user
        title = str(d.get("title") or "").strip()[:120] or "Fee"
        try:
            amount = max(1, min(10000, int(d.get("amount") or 0)))
        except (TypeError, ValueError):
            return Response({"error": "bad_amount"}, status=400)
        try:
            due_ts = int(d.get("dueTs") or (ms_now() + 7 * 86400000))
        except (TypeError, ValueError):
            due_ts = ms_now() + 7 * 86400000
        note = str(d.get("note") or "")[:300]

        audience = str(d.get("audience") or "all").lower()
        if audience not in ("all", "course", "unpaid", "terminated", "students"):
            return Response({"error": "bad_audience"}, status=400)
        status_filter = str(d.get("status") or "any").lower()
        if status_filter not in ("any", "active", "terminated"):
            return Response({"error": "bad_status"}, status=400)
        course = str(d.get("course") or "").strip()[:60]
        if audience == "course" and not course:
            return Response({"error": "course_required"}, status=400)
        codes = d.get("studentIds") or []
        if not isinstance(codes, list):
            codes = []
        codes = [str(x)[:40] for x in codes if x][:200]
        if audience == "students" and not codes:
            return Response({"error": "students_required"}, status=400)

        qs = Admission.objects.all()
        if audience == "course":
            qs = qs.filter(course__iexact=course)
        elif audience == "unpaid":
            qs = qs.filter(
                Q(paid=False) | Q(invoices__status__in=("unpaid", "pending_cash"))
            ).distinct()
        elif audience == "terminated":
            qs = qs.filter(access_status="terminated")
        elif audience == "students":
            qs = qs.filter(code__in=codes)
        if status_filter == "active":
            qs = qs.filter(access_status="active")
        elif status_filter == "terminated":
            qs = qs.filter(access_status="terminated")
        admissions = list(qs.order_by("code")[:200])
        if not admissions:
            return Response({"error": "no_students"}, status=400)

        created = []
        with transaction.atomic():
            for adm in admissions:
                inv = Invoice.objects.create(
                    student=adm.user, student_code=adm.code, student_uid=adm.user_id,
                    title=title, amount=amount, due_ts=due_ts, note=note, by=me.name)
                created.append(inv)
                notify(adm.user, "fee", "New fee: %s $%s." % (title, amount))
        notify_admins("fee", "Created %d fee vouchers: %s ($%s)."
                      % (len(created), title, amount))
        return Response({
            "ok": True,
            "created": len(created),
            "invoices": InvoiceSerializer(created, many=True).data,
        })

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def request_cash(self, request, pk=None):
        """Parent/student asks to pay cash. Only staff can confirm receipt."""
        inv = Invoice.objects.select_for_update().get(pk=self.get_object().pk)
        me = request.user
        if not owns_reg(me, inv.student_code):
            return Response({"error": "forbidden"}, status=403)
        if inv.status == "paid":
            return Response({"error": "already_paid"}, status=400)
        if inv.status == "pending_cash":
            return Response({"ok": True, "invoice": InvoiceSerializer(inv).data})
        inv.status = "pending_cash"
        inv.note = (inv.note + " " if inv.note else "") + "Cash payment requested — awaiting confirmation."
        inv.note = inv.note[:300]
        inv.save()
        notify_admins("fee", "Cash payment requested: %s $%s from %s."
                      % (inv.ref, inv.amount, me.name))
        return Response({"ok": True, "invoice": InvoiceSerializer(inv).data})

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    @transaction.atomic
    def pay(self, request, pk=None):
        inv = Invoice.objects.select_for_update().get(pk=self.get_object().pk)
        if inv.status == "paid":
            return Response({"ok": True, "invoice": InvoiceSerializer(inv).data})
        inv.status = "paid"
        inv.paid_at = timezone.now()
        inv.method = str(request.data.get("method") or inv.method or "cash")[:30]
        inv.by = request.user.name
        inv.save()
        policy.resume_access(inv)
        notify(inv.student, "fee", "Fee confirmed: %s $%s. You can now start your class." % (inv.title, inv.amount))
        code = inv.student_code
        uid = inv.student_uid or inv.student_id
        seen = set()
        for l in Lesson.objects.filter(status="scheduled").order_by("starts_at")[:300]:
            match = (code and (l.student_code == code or any(s.get("studentId") == code for s in (l.roster or [])))) or (uid and l.student_uid == uid)
            if not match or l.id in seen:
                continue
            seen.add(l.id)
            if l.teacher_id:
                notify(l.teacher, "lesson_paid", "Fee paid by %s (%s). Upcoming class: %s at %s." % (inv.student.name, code, l.course, l.starts_at))
            notify(inv.student, "lesson_paid", "Payment received. Upcoming class: %s at %s. You may join when it is time." % (l.course, l.starts_at))
        return Response({"ok": True, "invoice": InvoiceSerializer(inv).data})


class MessageViewSet(viewsets.ModelViewSet):
    queryset = Message.objects.all()
    serializer_class = MessageSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        u = self.request.user
        qs = super().get_queryset().filter(Q(sender=u) | Q(recipient=u))
        box = self.request.query_params.get("box", "all")
        if box == "unread":
            qs = qs.filter(recipient=u, read=False)
        other = self.request.query_params.get("with")
        if other:
            try:
                oid = num(other)
                qs = qs.filter(Q(sender_id=oid, recipient=u) | Q(sender=u, recipient_id=oid))
            except (TypeError, ValueError):
                qs = qs.none()
        return qs.order_by("created_at")

    def perform_create(self, serializer):
        to = self.request.data.get("to") or self.request.data.get("recipient")
        try:
            tou = User.objects.get(pk=num(to), is_active=True)
        except (User.DoesNotExist, TypeError, ValueError):
            raise serializers.ValidationError("not_found")
        me = self.request.user
        if tou.id == me.id:
            raise serializers.ValidationError("bad_request")
        if tou.id not in message_recipient_ids(me):
            raise serializers.ValidationError("forbidden_recipient")
        m = serializer.save(sender=me, recipient=tou)
        notify(tou, "message", "New message from %s: %s."
               % (self.request.user.name, m.text[:80]))

    @action(detail=False, methods=["get"])
    def contacts(self, request):
        me = request.user
        allowed_ids = message_recipient_ids(me)
        out = []
        contacts = User.objects.filter(pk__in=allowed_ids, is_active=True).order_by("name")[:200]
        for u in contacts:
            out.append({"id": uid_of(u), "name": u.name, "role": u.role})
        return Response({"ok": True, "contacts": out})

    @action(detail=False, methods=["get"])
    def threads(self, request):
        me = request.user
        msgs = Message.objects.filter(Q(sender=me) | Q(recipient=me)).order_by("-created_at")[:500]
        threads = {}
        for m in msgs:
            other = m.recipient if m.sender_id == me.id else m.sender
            key = other.id
            if key not in threads:
                threads[key] = {"withUid": uid_of(other), "withName": other.name,
                                 "withRole": other.role, "lastText": m.text,
                                 "lastTs": ms_dt(m.created_at), "unread": 0}
            if m.recipient_id == me.id and not m.read:
                threads[key]["unread"] += 1
        out = sorted(threads.values(), key=lambda t: t["lastTs"], reverse=True)[:30]
        return Response({"ok": True, "threads": out})

    @action(detail=False, methods=["get"])
    def history(self, request):
        me = request.user
        with_uid = request.query_params.get("withUid") or request.query_params.get("with")
        if not with_uid:
            return Response({"error": "missing_fields"}, status=400)
        try:
            oid = num(with_uid)
        except (TypeError, ValueError):
            return Response({"error": "missing_fields"}, status=400)
        if not isinstance(oid, int):
            return Response({"error": "bad_id"}, status=400)
        other = User.objects.filter(pk=oid, is_active=True).first()
        if not other:
            return Response({"error": "not_found"}, status=404)
        conversation = Message.objects.filter(
            Q(sender=me, recipient=other) | Q(sender=other, recipient=me))
        if oid not in message_recipient_ids(me) and not conversation.exists():
            return Response({"error": "forbidden_recipient"}, status=403)
        msgs = list(conversation.order_by("created_at"))
        Message.objects.filter(sender=other, recipient=me, read=False).update(read=True)
        return Response({"ok": True, "messages": MessageSerializer(msgs, many=True).data,
                         "other": {"id": uid_of(other), "name": other.name,
                                   "role": other.role}})

    @action(detail=False, methods=["post"])
    def mark_read(self, request):
        me = request.user
        uid = request.data.get("withUid") or request.data.get("id")
        if not uid or uid == "all":
            Message.objects.filter(recipient=me, read=False).update(read=True)
        else:
            try:
                Message.objects.filter(sender_id=num(uid), recipient=me).update(read=True)
            except (TypeError, ValueError):
                pass
        return Response({"ok": True})


class MaterialViewSet(viewsets.ModelViewSet):
    queryset = Material.objects.all().order_by("-created_at")
    serializer_class = MaterialSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [IsAuthenticated()]
        if self.action == "destroy":
            return [IsAdmin()]
        return [IsTeacherOrAdmin()]

    def get_object(self):
        material = super().get_object()
        me = self.request.user
        if self.action in ("update", "partial_update") and me.role == "teacher":
            aliases = {norm_text(n) for n in teacher_name_aliases(me)}
            if norm_text(material.by) not in aliases:
                raise PermissionDenied("Only the material author or an admin can edit it.")
            if material.course and not teacher_matches_course(me, material.course):
                raise PermissionDenied("course_mismatch")
        return material

    def list(self, request, *args, **kwargs):
        return Response({"ok": True, "materials": MaterialSerializer(
            self.get_queryset()[:200], many=True).data})

    def perform_create(self, serializer):
        d = self.request.data
        kind = str(d.get("kind") or "text")[:16]
        if kind not in ("text", "link", "video"):
            kind = "text"
        course = str(d.get("course") or "").strip()
        if (self.request.user.role == "teacher" and course and
                not teacher_matches_course(self.request.user, course)):
            raise serializers.ValidationError("course_mismatch")
        serializer.save(kind=kind, by=self.request.user.name)

    def perform_update(self, serializer):
        me = self.request.user
        course = str(serializer.validated_data.get(
            "course", serializer.instance.course) or "").strip()
        if me.role == "teacher":
            if course and not teacher_matches_course(me, course):
                raise serializers.ValidationError("course_mismatch")
            serializer.validated_data.pop("by", None)
        serializer.save()


class ComplaintViewSet(viewsets.ModelViewSet):
    queryset = Complaint.objects.all().order_by("-created_at")
    serializer_class = ComplaintSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        u = self.request.user
        qs = super().get_queryset()
        if u.role in ("admin", "staff") or u.is_staff:
            return qs[:200] if self.action == "list" else qs
        scoped = qs.filter(Q(from_user=u) | Q(against=u))
        return scoped[:200] if self.action == "list" else scoped

    def get_object(self):
        # Complaint IDs are exposed as CP-123 in the UI, while older clients
        # may send 123. Accept both forms for detail actions.
        raw_id = str(self.kwargs.get(self.lookup_url_kwarg or self.lookup_field, "")).strip()
        if raw_id.upper().startswith("CP-"):
            raw_id = raw_id[3:]
        try:
            complaint_id = int(raw_id)
        except (TypeError, ValueError):
            from django.http import Http404
            raise Http404
        obj = get_object_or_404(self.filter_queryset(self.get_queryset()), pk=complaint_id)
        self.check_object_permissions(self.request, obj)
        return obj

    def list(self, request, *args, **kwargs):
        return Response({"ok": True, "complaints": ComplaintSerializer(self.get_queryset(), many=True).data})

    def perform_create(self, serializer):
        me = self.request.user
        text = str(self.request.data.get("text") or "")[:2000].strip()
        if not text:
            raise serializers.ValidationError("missing_fields")
        kind = "feedback" if str(self.request.data.get("kind") or "") == "feedback" else "complaint"
        against = None
        auid = self.request.data.get("againstUid") or self.request.data.get("against")
        if auid:
            try:
                against = User.objects.get(pk=num(auid), is_active=True)
            except (User.DoesNotExist, TypeError, ValueError):
                raise serializers.ValidationError("not_found")
        c = serializer.save(from_user=me, kind=kind, text=text, against=against)
        notify_admins("complaint", "New %s from %s%s." % (
            kind, me.name, (" against " + against.name) if against else ""))
        if against:
            notify(against, "complaint",
                   "A %s mentions you (%s). Admin will review." % (kind, "CP-%d" % c.id))

    @action(detail=True, methods=["post"])
    def respond(self, request, pk=None):
        c = self.get_object()
        me = request.user
        is_admin = me.role == "admin" or me.is_staff
        if not is_admin and not (me.role == "teacher" and c.against_id == me.id):
            return Response({"error": "forbidden"}, status=403)
        if request.data.get("reply") is not None:
            c.reply = str(request.data["reply"])[:1000]
        if request.data.get("resolve") is not None and is_admin:
            c.status = "resolved" if request.data["resolve"] else "open"
        c.save()
        notify(c.from_user, "complaint", "Update on your %s: %s."
               % (c.kind, "resolved" if c.status == "resolved" else "replied"))
        return Response({"ok": True, "complaint": ComplaintSerializer(c).data})


class PayrollViewSet(viewsets.ModelViewSet):
    queryset = Payroll.objects.all().order_by("-created_at")
    serializer_class = PayrollSerializer

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [IsAuthenticated()]
        if self.action == "pay":
            return [IsAdmin()]
        return [IsAdmin()]

    def get_queryset(self):
        u = self.request.user
        qs = super().get_queryset()
        if u.role == "admin" or u.is_staff:
            scoped = qs
        elif u.role == "teacher":
            scoped = qs.filter(teacher=u)
        else:
            scoped = qs.none()
        return scoped[:200] if self.action == "list" else scoped

    def list(self, request, *args, **kwargs):
        return Response({"ok": True, "payrolls": PayrollSerializer(self.get_queryset(), many=True).data})

    def perform_create(self, serializer):
        d = self.request.data
        try:
            teacher = User.objects.get(
                pk=num(d.get("teacherUid") or d.get("teacher")),
                is_active=True, role="teacher")
        except (User.DoesNotExist, TypeError, ValueError):
            raise serializers.ValidationError("bad_teacher")
        try:
            amount = max(1, min(100000, int(d.get("amount") or 0)))
        except (TypeError, ValueError):
            raise serializers.ValidationError("bad_amount")
        p = serializer.save(teacher=teacher, amount=amount,
                            period=str(d.get("period") or "")[:60] or "Monthly",
                            note=str(d.get("note") or "")[:300], by=self.request.user.name,
                            status="pending", paid_at=None)
        notify(teacher, "salary", "Salary added: $%d for %s." % (amount, p.period))

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def pay(self, request, pk=None):
        p = Payroll.objects.select_for_update().get(pk=self.get_object().pk)
        if p.status == "paid":
            return Response({"ok": True, "payroll": PayrollSerializer(p).data})
        p.status = "paid"
        p.paid_at = timezone.now()
        p.save(update_fields=["status", "paid_at"])
        notify(p.teacher, "salary", "Salary paid: $%s for %s. Jazakum Allahu Khairan!"
               % (p.amount, p.period))
        return Response({"ok": True, "payroll": PayrollSerializer(p).data})


class NotificationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = NotificationSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        important_kinds = ("approval", "admission", "lesson", "progress", "complaint", "fee", "lesson_paid", "certificate")
        return Notification.objects.filter(
            user=self.request.user, kind__in=important_kinds
        )[:50]

    def list(self, request, *args, **kwargs):
        try:
            policy.apply_unpaid_enforcement()
        except Exception:
            pass
        # Action reminders are omitted; these tasks are already visible in dashboard queues.
        notifs = list(self.get_queryset())
        important_kinds = ("approval", "admission", "lesson", "progress", "complaint", "fee", "lesson_paid", "certificate")
        notifs = [n for n in notifs if n.kind in important_kinds]
        unread = Notification.objects.filter(user=request.user, read=False, kind__in=important_kinds).count()
        return Response({"ok": True, "notifications": NotificationSerializer(notifs, many=True).data,
                         "unread": unread})

    @action(detail=False, methods=["post"])
    def mark_read(self, request):
        nid = request.data.get("id")
        if not nid or nid == "all":
            Notification.objects.filter(user=request.user, read=False, kind__in=("approval", "admission", "lesson", "progress", "complaint", "fee", "lesson_paid", "certificate")).update(read=True)
        else:
            try:
                Notification.objects.filter(user=request.user, pk=num(nid)).update(read=True)
            except (TypeError, ValueError):
                pass
        return Response({"ok": True})



# ---------------------------------------------------------------- startup wizard
class StartupSetupView(APIView):
    """Admin-only, resumable setup draft and explicitly confirmed test-data cleanup."""

    permission_classes = [IsAdmin]

    CLEANUP_GROUPS = {
        "students": {
            "admissions": Admission,
            "student_accounts": User.objects.filter(role="student"),
        },
        "teachers": {
            "teacher_profile_changes": TeacherProfileChange,
            "teacher_profiles": TeacherProfile,
            "teacher_accounts": User.objects.filter(role="teacher"),
        },
        "courses_packages": {
            "packages": Package,
            "courses": Course,
        },
        "classes": {
            "teacher_interests": TeacherInterest,
            "class_slots": ClassSlot,
            "class_requests": ClassRequest,
            "lessons": Lesson,
            "trial_bookings": Booking,
            "account_requests": AccountRequest,
        },
        "finance": {
            "invoices": Invoice,
            "payroll": Payroll,
        },
        "feedback": {
            "complaints": Complaint,
            "reviews": Review,
        },
        "learning": {
            "quiz_attempts": Attempt,
            "quizzes": Quiz,
            "assignments": Assignment,
            "certificates": Cert,
            "materials": Material,
        },
        "communications": {
            "messages": Message,
            "notifications": Notification,
        },
        "site_content": {
            "faqs": Faq,
            "time_slots": Slot,
            "steps": Step,
            "news": NewsItem,
        },
    }

    def _snapshot(self, setup):
        return {
            "ok": True,
            "status": setup.status,
            "currentStep": setup.current_step,
            "completedSteps": setup.completed_steps or [],
            "data": setup.data or {},
            "updatedAt": setup.updated_at.isoformat() if setup.updated_at else None,
            "completedAt": setup.completed_at.isoformat() if setup.completed_at else None,
        }

    def get(self, request):
        return Response(self._snapshot(StartupSetup.load()))

    def patch(self, request):
        setup = StartupSetup.load()
        payload = request.data if isinstance(request.data, dict) else {}
        incoming = payload.get("data", {})
        if not isinstance(incoming, dict):
            return Response({"error": "data_must_be_object"}, status=400)
        # Keep each autosave bounded and merge by top-level step key.
        if len(str(incoming)) > 1500000:
            return Response({"error": "draft_too_large"}, status=413)
        merged = dict(setup.data or {})
        merged.update(incoming)
        setup.data = merged
        step = str(payload.get("currentStep") or setup.current_step)[:40]
        setup.current_step = step
        done = payload.get("completedSteps")
        if isinstance(done, list):
            setup.completed_steps = list(dict.fromkeys(
                str(x)[:40] for x in done if isinstance(x, str)
            ))[:30]
        if setup.status != "completed":
            setup.status = "in_progress"
        setup.save()
        return Response(self._snapshot(setup))

    def post(self, request):
        setup = StartupSetup.load()
        action_name = str(request.data.get("action") or "").strip()

        if action_name == "preview_cleanup":
            categories = request.data.get("categories") or []
            if not isinstance(categories, list):
                return Response({"error": "invalid_categories"}, status=400)
            unknown = set(categories) - set(self.CLEANUP_GROUPS)
            if unknown:
                return Response({"error": "invalid_categories", "categories": sorted(unknown)}, status=400)
            counts = {}
            total = 0
            for category in categories:
                counts[category] = {}
                for label, source in self.CLEANUP_GROUPS[category].items():
                    qs = source if hasattr(source, "count") and not hasattr(source, "objects") else source.objects.all()
                    n = qs.count()
                    counts[category][label] = n
                    total += n
            return Response({"ok": True, "counts": counts, "total": total,
                             "protected": ["admin accounts", "site settings", "legal pages", "startup wizard"]})

        if action_name == "cleanup":
            categories = request.data.get("categories") or []
            if not isinstance(categories, list) or not categories:
                return Response({"error": "select_cleanup_categories"}, status=400)
            unknown = set(categories) - set(self.CLEANUP_GROUPS)
            if unknown:
                return Response({"error": "invalid_categories"}, status=400)
            if request.data.get("confirmation") != "DELETE TEST DATA":
                return Response({"error": "confirmation_required"}, status=400)
            deleted = {}
            with transaction.atomic():
                # Reverse dependency order; Django handles FK cascades inside the transaction.
                for category in categories:
                    deleted[category] = {}
                    entries = list(self.CLEANUP_GROUPS[category].items())
                    for label, source in entries:
                        qs = source if hasattr(source, "count") and not hasattr(source, "objects") else source.objects.all()
                        count = qs.count()
                        qs.delete()
                        deleted[category][label] = count
                history = list(setup.cleanup_history or [])
                history.append({"at": timezone.now().isoformat(), "by": request.user.email,
                                "categories": categories, "deleted": deleted})
                setup.cleanup_history = history[-20:]
                setup.save(update_fields=["cleanup_history", "updated_at"])
            return Response({"ok": True, "deleted": deleted})

        if action_name == "import_roster":
            role = str(request.data.get("role") or "").strip()
            password = str(request.data.get("password") or "")
            rows = request.data.get("users") or []
            if role not in ("teacher", "student") or len(password) < 6 or not isinstance(rows, list):
                return Response({"error": "invalid_import"}, status=400)
            created, skipped, errors = 0, 0, []
            with transaction.atomic():
                for index, row in enumerate(rows[:500], start=1):
                    if not isinstance(row, dict):
                        errors.append({"row": index, "error": "invalid_row"})
                        continue
                    name = str(row.get("name") or "").strip()[:80]
                    email = str(row.get("email") or "").strip().lower()
                    phone = str(row.get("phone") or "").strip()[:30]
                    if not name or (email and "@" not in email):
                        errors.append({"row": index, "error": "name_or_email_invalid"})
                        continue
                    if email and User.objects.filter(email=email).exists():
                        skipped += 1
                        continue
                    if not email and role == "student" and Admission.objects.filter(
                            user__name__iexact=name, phone=phone).exists():
                        skipped += 1
                        continue
                    if not email and role != "student":
                        errors.append({"row": index, "error": "email_required_for_teacher"})
                        continue
                    email = email or ("%s+%s@import.local" % (
                        slugify(name.split()[0]) or "student", secrets.token_hex(4)))
                    user = User.objects.create_user(
                        email=email, password=password, name=name, phone=phone,
                        role=role, is_active=True, is_staff=False)
                    if role == "teacher":
                        profile = TeacherProfile.objects.create(
                            user=user, name=name,
                            spec=str(row.get("spec") or row.get("subject") or "")[:120],
                            subjects=str(row.get("subjects") or row.get("subject") or "")[:200],
                            exp=str(row.get("experience") or "")[:40],
                            edu=str(row.get("education") or "")[:120],
                            active=False)
                    else:
                        course = str(row.get("course") or "")[:60]
                        parent_name = str(row.get("parentName") or row.get("parent") or "")[:80]
                        Admission.objects.create(
                            user=user, parent_name=parent_name, phone=phone,
                            email=email, course=course, age=str(row.get("age") or "")[:10],
                            gender=str(row.get("gender") or "")[:16])
                    created += 1
            return Response({"ok": True, "created": created, "skipped": skipped,
                             "errors": errors[:50]})

        if action_name == "complete":
            setup.status = "completed"
            setup.completed_at = timezone.now()
            setup.current_step = "complete"
            setup.save(update_fields=["status", "completed_at", "current_step", "updated_at"])
            return Response(self._snapshot(setup))

        return Response({"error": "unknown_action"}, status=400)


class DashboardGuideView(APIView):
    """Read and update the signed-in user's quick dashboard guide state."""

    permission_classes = [IsAuthenticated]

    def _progress(self, user):
        obj, _ = DashboardGuideProgress.objects.get_or_create(user=user)
        return obj

    def get(self, request):
        obj = self._progress(request.user)
        return Response({"completed": obj.completed, "dismissed": obj.dismissed})

    def put(self, request):
        obj = self._progress(request.user)
        data = request.data if isinstance(request.data, dict) else {}
        if "completed" in data:
            obj.completed = bool(data.get("completed"))
        if "dismissed" in data:
            obj.dismissed = bool(data.get("dismissed"))
        obj.save(update_fields=["completed", "dismissed", "updated_at"])
        return Response({"ok": True, "completed": obj.completed, "dismissed": obj.dismissed})
