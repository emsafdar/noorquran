"""Shared authorization rules for joining a live classroom.

A room id is not a credential. Access is granted only to the lesson's teacher,
its student/parent, or an admin, and only while the lesson is open.
"""
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from . import package_policy as policy
from .models import Admission, Lesson, User
from .lifecycle import advance_lesson_lifecycle


def norm_room(value):
    value = str(value or "")
    return value[6:] if value.startswith("class:") else value


def lesson_for_room(room):
    """Find the lesson a WebSocket room id refers to (inside its open window)."""
    room = str(room or "")[:64]
    if not room:
        return None
    wanted = norm_room(room)
    now = timezone.now()
    advance_lesson_lifecycle(now)
    for lesson in Lesson.objects.filter(status="live").order_by("-starts_at")[:300]:
        if not lesson.starts_at:
            continue
        if not (lesson.starts_at <= now <
                lesson.starts_at + timedelta(minutes=max(1, lesson.duration_min or 30))):
            continue
        candidates = {norm_room(lesson.room), lesson.student_code, "class-%d" % lesson.id}
        if lesson.room and lesson.room.isdigit():
            candidates.update({lesson.room, "class-%s" % lesson.room})
        candidates.update(
            str(s.get("studentId") or "") for s in (lesson.roster or [])
            if isinstance(s, dict)
        )
        candidates.discard("")
        if wanted in candidates or room in candidates:
            return lesson
    return None


def student_has_unpaid_invoice(user, lesson):
    """Check only the current user's student(s), not unrelated group classmates."""
    codes = {lesson.student_code} if lesson.student_code else set()
    if lesson.admission_id:
        codes.add(lesson.admission.code)
    roster = [entry for entry in (lesson.roster or []) if isinstance(entry, dict)]
    codes.update(str(entry.get("studentId") or "") for entry in roster)
    codes.discard("")

    student_ids = {lesson.student_uid} if lesson.student_uid else set()
    if lesson.admission_id and lesson.admission.user_id:
        student_ids.add(lesson.admission.user_id)
    for entry in roster:
        uid = str(entry.get("studentUid") or "")
        if uid.startswith("u-") and uid[2:].isdigit():
            student_ids.add(int(uid[2:]))
    student_ids.discard(None)

    own_codes = set(Admission.objects.filter(
        Q(user=user) | Q(parent=user) | Q(user__parent=user) | Q(email=user.email)
    ).values_list("code", flat=True))
    my_codes = own_codes & codes
    my_student_ids = set(Admission.objects.filter(
        code__in=my_codes).values_list("user_id", flat=True))
    if user.id in student_ids:
        my_student_ids.add(user.id)
    if user.role == "parent":
        child_ids = User.objects.filter(
            pk__in=student_ids, parent=user).values_list("id", flat=True)
        my_student_ids.update(child_ids)
    elif user.role == "student" and user.parent_id:
        # Legacy family-level invoices may be attached to the parent account.
        account_ids = {user.id, user.parent_id}
    else:
        account_ids = {user.id}

    if user.role == "parent":
        account_ids = {user.id}
    if not my_codes and not my_student_ids and not account_ids:
        return False

    from .models import Invoice
    unpaid = Invoice.objects.filter(status__in=("unpaid", "pending_cash"))
    scope = Q(student_code__in=my_codes)
    if my_student_ids:
        scope |= Q(student_id__in=my_student_ids) | Q(student_uid__in=my_student_ids)
    # Include account-level invoices only when they have no student code.
    scope |= Q(student_code="") & (
        Q(student_id__in=account_ids) | Q(student_uid__in=account_ids))
    return unpaid.filter(scope).exists()

def user_can_join_lesson(user, lesson):
    """Token-derived user check. Never trust a client-supplied role or name."""
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if user.role == "admin" or user.is_staff:
        return True
    # A terminated fee state stops teaching on both sides of the classroom.
    if policy.lesson_access_blocked(lesson):
        return False
    if user.role == "teacher":
        names = {str(user.name or "").strip().casefold()}
        try:
            profile = user.profile
            if profile.name:
                names.add(str(profile.name).strip().casefold())
            if profile.display_name():
                names.add(str(profile.display_name()).strip().casefold())
        except Exception:
            pass
        return (lesson.teacher_id == user.id or
                str(lesson.teacher_name or "").strip().casefold() in names)
    codes = set(Admission.objects.filter(
        Q(user=user) | Q(parent=user) | Q(email=user.email)
    ).values_list("code", flat=True))
    if lesson.student_uid == user.id or (
            user.role == "parent" and lesson.student_uid and
            User.objects.filter(pk=lesson.student_uid, parent=user).exists()):
        allowed = True
    elif lesson.admission_id and (
            lesson.admission.user_id == user.id or lesson.admission.parent_id == user.id or
            lesson.admission.code in codes):
        allowed = True
    elif lesson.student_code and lesson.student_code in codes:
        allowed = True
    else:
        allowed = False
        for entry in (lesson.roster or []):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("studentUid") or "") in ("u-%d" % user.id, str(user.id)):
                allowed = True
                break
            if entry.get("studentId") and entry["studentId"] in codes:
                allowed = True
                break
    if not allowed:
        return False
    # Payment gate for normal registrations: block student/parent join when fee unpaid.
    if user.role in ("student", "parent") and student_has_unpaid_invoice(user, lesson):
        return False
    return True


def role_for_room(user):
    """Role we put on the wire, derived from the token rather than the client."""
    if user.role == "admin" or user.is_staff:
        return "observer"
    if user.role == "teacher":
        return "teacher"
    if user.role == "parent":
        return "observer"
    if user.role == "student":
        return "student"
    return "observer"


def parent_observer_student_uid(parent, lesson, student_code):
    """Return the linked child's user id only when that child belongs to this lesson."""
    if not parent or getattr(parent, "role", None) != "parent":
        return None
    code = str(student_code or "").strip()[:64]
    if not code:
        return None
    admission = Admission.objects.select_related("user").filter(code=code).first()
    if not admission or not (
            admission.parent_id == parent.id or
            admission.user_id == parent.id or
            getattr(admission.user, "parent_id", None) == parent.id):
        return None
    lesson_codes = {str(lesson.student_code or "")}
    lesson_student_uids = {lesson.student_uid} if lesson.student_uid else set()
    if lesson.admission_id:
        lesson_codes.add(str(lesson.admission.code or ""))
    for entry in (lesson.roster or []):
        if isinstance(entry, dict):
            lesson_codes.add(str(entry.get("studentId") or ""))
            raw_uid = str(entry.get("studentUid") or "").strip()
            if raw_uid.startswith("u-") and raw_uid[2:].isdigit():
                lesson_student_uids.add(int(raw_uid[2:]))
            elif raw_uid.isdigit():
                lesson_student_uids.add(int(raw_uid))
    lesson_codes.discard("")
    if code not in lesson_codes and admission.user_id not in lesson_student_uids:
        return None
    return admission.user_id
