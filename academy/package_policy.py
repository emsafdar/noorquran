"""Shared package timetable, invoice, and access-policy helpers.

Registration creates a bare admission; packages are selected later from the
Availability card, with admin admission editing as an override. Keeping the
lock, schedule, voucher, and unpaid-access rules here prevents those entry
points from drifting.
"""
from datetime import datetime, time, timedelta, timezone as dt_timezone
from django.db.models import Q
from django.utils import timezone

from .models import Admission, ClassRequest, Invoice, Lesson, SiteSettings, User

PAYMENT_GRACE_DAYS = 3
DEFAULT_LOCK_DAYS = 30
WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _notify(user, kind, text):
    if not user:
        return None
    from .views_auth import notify
    return notify(user, kind, text)


def _notify_admins(kind, text):
    from .views_auth import notify_admins
    notify_admins(kind, text)


def _notify_family(adm, kind, text):
    if not adm:
        return
    _notify(adm.user, kind, text)
    if adm.parent_id and adm.parent_id != adm.user_id:
        _notify(adm.parent, kind, text)


def _ms(dt):
    return int(dt.timestamp() * 1000) if dt else 0


def _lock_days(pkg=None, cr=None):
    days = getattr(cr, "schedule_horizon_days", 0) or 0
    if not days and pkg:
        days = int(getattr(pkg, "lock_period_days", 0) or 0)
    if not days and cr and cr.package_id:
        days = int(getattr(cr.package, "lock_period_days", 0) or 0)
    return max(1, min(365, int(days or DEFAULT_LOCK_DAYS)))


def lock_until_for(pkg=None, cr=None):
    return timezone.now() + timedelta(days=_lock_days(pkg, cr))


def is_locked(obj):
    """Admission/ClassRequest timetable lock is derived from its timestamp."""
    until = getattr(obj, "lock_until", None)
    return bool(until and until > timezone.now())


def purge_scheduling_slots(cr):
    """Delete one-off availability slots once a real class has been assigned.

    ClassSlot rows only exist while teachers/admin choose a concrete slot. The
    published weekly timetable lives in ``ClassRequest.timetable`` and the
    scheduled lessons, so keeping the temporary rows only produces stale
    "timeslot1 — waiting for teacher interest" lines in every portal.
    """
    if not cr or not getattr(cr, "assigned_teacher_id", None) or not getattr(cr, "lesson_id", None):
        return False
    if getattr(cr, "status", "") not in ("scheduled", "ready", "cancelled"):
        return False
    slots = list(cr.slots.all().order_by("rank", "id"))
    if not slots:
        return False
    if not cr.timetable:
        cr.timetable = [{
            "id": "TS-%d" % (s.rank or i + 1),
            "label": s.start_time or ("timeslot%d" % (s.rank or i + 1)),
            "weekday": s.weekday,
            "startTime": s.start_time or "",
            "startTs": s.start_ts or 0,
            "durationMin": s.duration_min or cr.duration_min or 30,
            "teacherName": cr.assigned_teacher.name,
        } for i, s in enumerate(slots)]
    cr.selected_slot = None
    cr.save(update_fields=["timetable", "selected_slot"])
    cr.slots.all().delete()
    return True


def release_lock(adm, cr=None):
    """Clear a timetable lock when its last active request is cancelled."""
    if not adm:
        return False
    remaining = ClassRequest.objects.filter(admission=adm).exclude(
        status__in=("cancelled", "expired"))
    if cr:
        remaining = remaining.exclude(pk=cr.pk)
    if remaining.filter(lock_until__gt=timezone.now()).exists():
        return False
    changed = False
    if getattr(adm, "lock_until", None):
        adm.lock_started_at = None
        adm.lock_until = None
        adm.save(update_fields=["lock_started_at", "lock_until"])
        changed = True
    if cr and (cr.lock_until or cr.schedule_generated_until or cr.lock_notified):
        cr.lock_until = None
        cr.schedule_generated_until = None
        cr.lock_notified = False
        cr.save(update_fields=["lock_until", "schedule_generated_until", "lock_notified"])
        changed = True
    return changed


def _admin_override(actor):
    """Admins may schedule around a timetable lock; termination still applies."""
    return bool(actor and (getattr(actor, "role", "") == "admin" or
                           getattr(actor, "is_staff", False)))


def admission_blocked(adm, actor=None):
    if not adm:
        return ""
    if getattr(adm, "access_status", "active") == "terminated":
        return "account_terminated"
    if not _admin_override(actor) and is_locked(adm):
        return "schedule_locked"
    return ""


def guard_timetable_change(adm, cr=None, actor=None):
    """Return an error code if a timetable-changing action must be rejected.

    Staff can reschedule a locked class; families and teachers cannot. A
    terminated account remains blocked for everyone.
    """
    blocked = admission_blocked(adm, actor)
    if blocked:
        return blocked
    if cr and not _admin_override(actor) and is_locked(cr):
        return "schedule_locked"
    return ""


def _teachers_for(adm, cr=None, pkg=None, explicit=None):
    found = []
    seen = set()

    def add(t):
        if t and getattr(t, "id", None) and t.id not in seen:
            seen.add(t.id)
            found.append(t)

    for t in (explicit or []):
        add(t)
    if cr and cr.assigned_teacher_id:
        add(cr.assigned_teacher)
    if cr:
        for slot in cr.slots.all():
            for interest in slot.interests.select_related("teacher"):
                add(interest.teacher)
    if pkg:
        for slot in pkg.slots.filter(active=True).select_related("teacher"):
            add(slot.teacher)
    if adm and getattr(adm, "teacher", ""):
        add(_resolve_teacher(adm.teacher))
    return found


def _resolve_teacher(value):
    if value is None or value == "":
        return None
    if hasattr(value, "id"):
        return value if getattr(value, "role", "") == "teacher" else None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.startswith("u-") and raw[2:].isdigit():
        return User.objects.filter(pk=int(raw[2:]), role="teacher").first()
    if raw.isdigit():
        return User.objects.filter(pk=int(raw), role="teacher").first()
    return User.objects.filter(Q(name__iexact=raw) | Q(email__iexact=raw), role="teacher").first()


def _parse_hhmm(value):
    try:
        hh, mm = [int(x) for x in str(value or "00:00").split(":", 1)]
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except Exception:
        pass
    return None


def _slot_times(slots, horizon_days, now=None):
    """Yield (slot, rank, timestamp_ms, day_offset) for recurring weekly slots.

    A custom time applies to every selected weekday, so one slot can produce
    lessons on several days. Legacy slots with a single ``weekday`` still work.
    """
    now = now or timezone.now()
    for rank, slot in enumerate(slots or [], 1):
        if not isinstance(slot, dict):
            continue
        weekdays = []
        raw_weekdays = slot.get("weekdays")
        if isinstance(raw_weekdays, (list, tuple)):
            for value in raw_weekdays:
                try:
                    wd = int(value)
                except (TypeError, ValueError):
                    continue
                if 0 <= wd <= 6 and wd not in weekdays:
                    weekdays.append(wd)
        if not weekdays:
            try:
                wd = slot.get("weekday")
                wd = int(wd) if wd is not None else None
            except (TypeError, ValueError):
                wd = None
            if wd is not None and 0 <= wd <= 6:
                weekdays = [wd]
        hhmm = _parse_hhmm(slot.get("startTime") or slot.get("time"))
        if not weekdays or hhmm is None:
            try:
                ts = int(slot.get("startTs") or 0)
            except (TypeError, ValueError):
                ts = 0
            if ts > _ms(now) + 5 * 60 * 1000:
                yield slot, rank, ts, 0
            continue
        for wd in weekdays:
            for offset in range(0, int(horizon_days) + 1):
                day = (now + timedelta(days=offset)).date()
                if day.weekday() != wd:
                    continue
                naive = datetime.combine(day, time(hhmm[0], hhmm[1]))
                try:
                    aware = timezone.make_aware(naive, timezone.get_current_timezone())
                except Exception:
                    aware = naive.replace(tzinfo=dt_timezone.utc)
                if aware <= now + timedelta(minutes=5):
                    continue
                yield slot, rank, int(aware.timestamp() * 1000), offset


def ensure_invoice(adm, pkg=None, snapshot=None, marker="", amount=None,
                   title="", by_name="System", teachers=None, notify_users=True):
    """Create one fee voucher for a package/custom class and return (invoice, created)."""
    if not adm:
        return None, False
    qs = Invoice.objects.filter(Q(student=adm.user) | Q(student_code=adm.code))
    if pkg and pkg.pk:
        qs = qs.filter(package_id=pkg.pk)
    elif marker:
        qs = qs.filter(note__icontains=marker)
    existing = qs.order_by("-created_at").first()
    if existing:
        return existing, False

    snap = snapshot if isinstance(snapshot, dict) else {}
    try:
        value = int(amount if amount is not None else
                    (getattr(pkg, "price", 0) if pkg else snap.get("price") or 50))
    except (TypeError, ValueError):
        value = 50
    value = max(0, value)
    label = title or (
        ("%s - %s" % (pkg.name, adm.course or "Course"))[:120] if pkg
        else ("Custom availability - %s" % (adm.course or "Course"))[:120]
    )
    note = ("%s. %s" % (
        ("Package: %s" % pkg.name) if pkg else ("Custom schedule: %s" % (snap.get("name") or "Custom package")),
        marker or "nq-fee",
    ))[:300]
    inv = Invoice.objects.create(
        student=adm.user, student_code=adm.code, student_uid=adm.user_id,
        title=label, amount=value,
        due_ts=_ms(timezone.now() + timedelta(days=PAYMENT_GRACE_DAYS)),
        status="unpaid", note=note, package=pkg if pkg and pkg.pk else None,
        by=str(by_name or "System")[:80],
    )
    try:
        site = SiteSettings.load()
        pct = max(0, min(90, int(site.family_discount_pct or 0)))
        min_kids = max(2, min(20, int(site.family_discount_min_kids or 3)))
        kids = User.objects.filter(parent=adm.parent, role="student").count() if adm.parent_id else 0
        if pct > 0 and kids >= min_kids:
            inv.discount_pct = pct
            inv.family_kids = kids
            inv.amount = max(0, value - ((value * pct) // 100))
            inv.note = (inv.note + " Family discount %d%% for %d kids." % (pct, kids))[:300]
            inv.save()
    except Exception:
        pass

    if notify_users:
        _notify_family(adm, "fee_voucher",
                       "Fee voucher %s ($%s) generated for %s. Please pay within %d days to keep your classes active."
                       % (inv.ref, inv.amount, adm.user.name, PAYMENT_GRACE_DAYS))
        people = list(teachers or [])
        if people:
            for teacher in people:
                _notify(teacher, "fee_wait",
                        "Student %s (%s) has fee voucher %s ($%s) waiting for payment."
                        % (adm.user.name, adm.code, inv.ref, inv.amount))
        else:
            _notify_admins("fee_wait",
                           "Fee voucher %s ($%s) for %s (%s) is waiting for payment."
                           % (inv.ref, inv.amount, adm.user.name, adm.code))
    return inv, True


def apply_lock(adm, cr=None, pkg=None, teachers=None, notify_users=True):
    """Lock the timetable for the package/custom duration and notify both sides."""
    if not adm:
        return None
    now = timezone.now()
    chosen_pkg = pkg or getattr(adm, "package", None)
    # A fixed package's configured duration overrides the 30-day default;
    # custom requests without a package use their scheduled horizon.
    days = _lock_days(chosen_pkg, None if chosen_pkg else cr)
    until = now + timedelta(days=days)
    if not adm.lock_started_at or not adm.lock_until or adm.lock_until <= now:
        adm.lock_started_at = now
    adm.lock_until = until
    if adm.access_status not in ("active", "suspended", "terminated"):
        adm.access_status = "active"
    adm.save(update_fields=["lock_started_at", "lock_until", "access_status"])
    if cr:
        cr.lock_until = until
        cr.schedule_horizon_days = days
        if not cr.schedule_generated_until or cr.schedule_generated_until <= now:
            cr.schedule_generated_until = until
        cr.save(update_fields=["lock_until", "schedule_horizon_days", "schedule_generated_until"])

    if notify_users and cr and not cr.lock_notified:
        text = ("Your class timetable for %s is locked until %s (%d days). Times cannot be changed during this period. "
                "After it ends you may continue with the same slots or choose new ones."
                % (adm.course or "your course", until.strftime("%d %b %Y"), days))
        _notify_family(adm, "schedule_locked", text)
        people = _teachers_for(adm, cr, pkg, teachers)
        for teacher in people:
            _notify(teacher, "schedule_locked",
                    "Timetable for %s (%s) is locked until %s (%d days). Please teach the published slots; times cannot be changed."
                    % (adm.user.name, adm.code, until.strftime("%d %b %Y"), days))
        _notify_admins("schedule_locked",
                       "Timetable locked for %s (%s) until %s (%d days)."
                       % (adm.user.name, adm.code, until.strftime("%d %b %Y"), days))
        cr.lock_notified = True
        cr.save(update_fields=["lock_notified"])
    return until


def generate_schedule(adm, cr, slots, horizon_days=None, teacher=None,
                      by_name="System", notify_users=True):
    """Create the exact weekly lessons for the lock window, without duplicates."""
    if not adm or not cr:
        return []
    days = int(horizon_days or getattr(cr, "schedule_horizon_days", 0) or _lock_days(None, cr))
    key = "CR-%d" % cr.id
    now = timezone.now()
    created = []
    first = None
    chosen = None
    for slot, rank, ts, offset in _slot_times(slots, days, now):
        series_index = max(0, (rank - 1) * 1000 + offset)
        if Lesson.objects.filter(series_key=key, series_index=series_index).exists():
            continue
        dur = slot.get("durationMin") or getattr(cr, "duration_min", 0) or 30
        try:
            dur = max(15, min(180, int(dur)))
        except (TypeError, ValueError):
            dur = 30
        chosen = _resolve_teacher(slot.get("teacherUid") or slot.get("teacherId") or
                                  slot.get("teacherName") or teacher)
        if not chosen and cr.assigned_teacher_id:
            chosen = cr.assigned_teacher
        start = datetime.fromtimestamp(ts / 1000, tz=timezone.get_current_timezone())
        lesson = Lesson.objects.create(
            lesson_type="individual", course=cr.course or adm.course,
            teacher=chosen, teacher_name=(chosen.name if chosen else (slot.get("teacherName") or "")[:80]),
            student_code=adm.code, student_uid=adm.user_id,
            roster=[{"studentId": adm.code, "studentUid": ("u-%d" % adm.user_id),
                     "name": adm.user.name}],
            room="class-temp", seats=2, starts_at=start, duration_min=dur,
            status="scheduled" if chosen else "requested",
            admission=adm, series_key=key, series_index=series_index,
            source="fixed_package" if cr.package_id else "custom_availability",
            note=("Package timetable (%s). Payment required before join." % by_name)[:300],
        )
        lesson.room = "class-%d" % lesson.id
        lesson.save()
        created.append(lesson)
        if first is None:
            first = lesson

    if first and (not cr.lesson_id or cr.lesson_id == first.id or
                  (cr.lesson and cr.lesson.starts_at and cr.lesson.starts_at > first.starts_at)):
        cr.lesson = first
    cr.schedule_generated_until = now + timedelta(days=days)
    cr.save(update_fields=["lesson", "schedule_generated_until"])
    if chosen and adm and adm.teacher != chosen.name:
        adm.teacher = chosen.name
        adm.save(update_fields=["teacher"])
    if notify_users and created:
        _notify_family(cr.admission, "lesson",
                       "%d class(es) scheduled for %s from %s to %s. Timetable is locked until %s."
                       % (len(created), cr.course or adm.course,
                          now.strftime("%d %b"), (now + timedelta(days=days)).strftime("%d %b %Y"),
                          (cr.lock_until or (now + timedelta(days=days))).strftime("%d %b %Y")))
    return created


def _admissions_for_invoice(inv):
    if not inv:
        return []
    # A student can have several course admissions. An invoice belongs to one
    # course, so scope it by student code before falling back to older invoices.
    if inv.student_code:
        qs = Admission.objects.filter(code=inv.student_code)
    else:
        q = Q()
        if inv.student_id:
            q = q | Q(user_id=inv.student_id) | Q(parent_id=inv.student_id)
        if inv.student and inv.student.email:
            q = q | Q(email=inv.student.email)
        if not q:
            return []
        qs = Admission.objects.filter(q)
    return list(qs.distinct().select_related("user", "parent"))


def apply_unpaid_enforcement(now=None):
    """Terminate package/custom classes 3 days after an unpaid voucher is issued."""
    now = now or timezone.now()
    cutoff = now - timedelta(days=PAYMENT_GRACE_DAYS)
    changed = 0
    for inv in Invoice.objects.filter(
        status__in=("unpaid", "pending_cash"), created_at__lte=cutoff
    ).select_related("student"):
        for adm in _admissions_for_invoice(inv):
            if getattr(adm, "access_status", "active") == "terminated":
                continue
            adm.access_status = "terminated"
            adm.terminated_at = now
            adm.paid = False
            adm.save(update_fields=["access_status", "terminated_at", "paid"])
            changed += 1
            if getattr(adm, "access_notice_key", "") != inv.ref:
                _notify_family(adm, "access_terminated",
                               "Fee voucher %s ($%s) was not paid within %d days. Classes for %s are terminated; teaching resumes after payment."
                               % (inv.ref, inv.amount, PAYMENT_GRACE_DAYS, adm.code))
                teacher = _resolve_teacher(adm.teacher)
                if teacher:
                    _notify(teacher, "access_terminated",
                            "Classes for %s (%s) are terminated because the fee was unpaid. Teaching resumes after payment."
                            % (adm.user.name, adm.code))
                _notify_admins("access_terminated",
                               "%s (%s) classes terminated: voucher %s unpaid for %d days."
                               % (adm.user.name, adm.code, inv.ref, PAYMENT_GRACE_DAYS))
                adm.access_notice_key = inv.ref
                adm.save(update_fields=["access_notice_key"])
    return changed


def resume_access(inv):
    """Restore teaching after staff confirms payment."""
    changed = 0
    for adm in _admissions_for_invoice(inv):
        if getattr(adm, "access_status", "active") == "active" and adm.paid:
            continue
        adm.access_status = "active"
        adm.terminated_at = None
        adm.suspended_at = None
        adm.paid = True
        adm.access_notice_key = ""
        adm.save(update_fields=["access_status", "terminated_at", "suspended_at", "paid", "access_notice_key"])
        changed += 1
        _notify_family(adm, "access_restored",
                       "Payment received for %s (%s). Classes and teaching activities are active again."
                       % (inv.title, inv.ref))
        teacher = _resolve_teacher(adm.teacher)
        if teacher:
            _notify(teacher, "access_restored",
                    "Fee paid by %s (%s). You may resume teaching their classes."
                    % (adm.user.name, adm.code))
    return changed


def lesson_admission(lesson):
    if not lesson:
        return None
    if getattr(lesson, "admission_id", None):
        # Query fresh state: a classroom connection may hold an old cached copy.
        return Admission.objects.filter(pk=lesson.admission_id).first()
    codes = {lesson.student_code} if lesson.student_code else set()
    codes.update(str(s.get("studentId") or "") for s in (lesson.roster or []) if isinstance(s, dict))
    codes.discard("")
    q = Q()
    if codes:
        q |= Q(code__in=codes)
    if lesson.student_uid:
        q |= Q(user_id=lesson.student_uid)
    if not q:
        return None
    return Admission.objects.filter(q).distinct().first()


def lesson_access_blocked(lesson):
    adm = lesson_admission(lesson)
    return bool(adm and getattr(adm, "access_status", "active") == "terminated")


def user_access_blocked(user, lesson=None):
    if not user or not user.is_authenticated:
        return False
    if getattr(user, "role", "") == "admin" or getattr(user, "is_staff", False):
        return False
    if lesson and lesson_access_blocked(lesson):
        return True
    return Admission.objects.filter(
        Q(user=user) | Q(parent=user) | Q(email=user.email),
        access_status="terminated",
    ).exists()
