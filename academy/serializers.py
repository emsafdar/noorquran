"""JSON shapes mirror the previous server's records (u-/L-/NQ- ids etc.)
so the existing frontend works unchanged through the API adapter."""
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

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
    Slot,
    Step,
    TeacherInterest,
    TeacherProfile,
    TeacherProfileChange,
    User,
)


def ms(dt):
    if not dt:
        return 0
    try:
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def uid_of_id(pk):
    return ("u-%d" % pk) if pk else ""


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    studentId = serializers.SerializerMethodField()
    parentUid = serializers.SerializerMethodField()
    active = serializers.SerializerMethodField()
    ts = serializers.SerializerMethodField()
    createdAt = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "name", "email", "phone", "role", "parent", "studentId",
                  "parentUid", "active", "ts", "createdAt", "password"]
        read_only_fields = ["id", "createdAt", "ts"]
        extra_kwargs = {"parent": {"write_only": True}}

    def get_studentId(self, obj):
        adm = obj.admissions.order_by("created_at").first()
        return adm.code if adm else ""

    def get_parentUid(self, obj):
        return uid_of_id(obj.parent_id)

    def get_active(self, obj):
        return bool(obj.is_active)

    def get_ts(self, obj):
        return ms(obj.created_at)

    def get_createdAt(self, obj):
        return ms(obj.created_at)

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "u-%d" % obj.id
        return data

    def create(self, validated_data):
        pw = validated_data.pop("password", None) or ""
        user = User(**validated_data)
        user.set_password(pw)
        user.save()
        return user

    def update(self, instance, validated_data):
        pw = validated_data.pop("password", None)
        for k, v in validated_data.items():
            setattr(instance, k, v)
        if pw:
            instance.set_password(pw)
        instance.save()
        return instance


class TeacherProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = TeacherProfile
        fields = ["id", "user", "name", "spec", "exp", "edu", "lang", "tag",
                  "gender", "subjects", "courses", "active"]

    def to_representation(self, obj):
        courses = [c.slug for c in obj.courses.all()]
        return {
            "id": "t-%d" % obj.id,
            "name": obj.display_name(),
            "spec": obj.spec or "",
            "exp": obj.exp or "",
            "edu": obj.edu or "",
            "lang": obj.lang or "",
            "tag": obj.tag or "",
            "gender": obj.gender or "",
            "subjects": obj.subjects or "",
            "courses": courses,
            "active": bool(obj.active),
            "ownerUid": uid_of_id(obj.user_id),
        }


class TeacherProfileChangeSerializer(serializers.ModelSerializer):
    class Meta:
        model = TeacherProfileChange
        fields = [
            "id", "user", "name", "phone", "spec", "exp", "edu", "lang", "tag",
            "gender", "subjects", "status", "note", "created_at", "decided_at",
        ]

    def to_representation(self, obj):
        prof = None
        if obj.user_id:
            prof = TeacherProfile.objects.filter(user_id=obj.user_id).first()
        return {
            "id": "PC-%d" % obj.id,
            "teacherId": ("t-%d" % prof.id) if prof else "",
            "userId": uid_of_id(obj.user_id),
            "name": obj.name or "",
            "phone": obj.phone or "",
            "spec": obj.spec or "",
            "exp": obj.exp or "",
            "edu": obj.edu or "",
            "lang": obj.lang or "",
            "tag": obj.tag or "",
            "gender": obj.gender or "",
            "subjects": obj.subjects or "",
            "status": obj.status,
            "note": obj.note or "",
            "ts": ms(obj.created_at),
            "decidedAt": ms(obj.decided_at),
        }


class CourseSerializer(serializers.ModelSerializer):
    slug = serializers.SlugField(required=False, allow_blank=True)

    class Meta:
        model = Course
        fields = ["slug", "name", "desc", "level", "dur", "fee", "active"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = obj.slug
        return data


class PackageSlotSerializer(serializers.ModelSerializer):
    class Meta:
        model = PackageSlot
        fields = ["id", "teacher", "teacher_name", "label", "weekday", "start_time",
                  "duration_min", "active", "order"]

    def to_representation(self, obj):
        return {
            "id": "PS-%d" % obj.id,
            "teacherUid": uid_of_id(obj.teacher_id),
            "teacherName": obj.teacher_name or (obj.teacher.name if obj.teacher_id else ""),
            "label": obj.label or "",
            "weekday": obj.weekday,
            "startTime": obj.start_time or "",
            "durationMin": obj.duration_min or 0,
            "active": bool(obj.active),
            "order": obj.order or 0,
        }


class PackageSerializer(serializers.ModelSerializer):
    slug = serializers.SlugField(required=False, allow_blank=True)
    slots = PackageSlotSerializer(many=True, read_only=True)

    class Meta:
        model = Package
        fields = ["slug", "name", "course", "price", "days", "class_len", "duration_min",
                  "subjects", "reports", "support", "popular", "active", "lock_period_days",
                  "slots"]

    def to_internal_value(self, data):
        data = dict(data)
        if "classLen" in data and "class_len" not in data:
            data["class_len"] = data.pop("classLen")
        if "durationMin" in data:
            data["duration_min"] = data.pop("durationMin")
        if "lockPeriodDays" in data and "lock_period_days" not in data:
            data["lock_period_days"] = data.pop("lockPeriodDays")
        course = data.get("course")
        if isinstance(course, str):
            data["course"] = course.strip()
        return super().to_internal_value(data)

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = obj.slug
        data["courseId"] = obj.course.slug if obj.course_id else ""
        data["courseName"] = obj.course.name if obj.course_id else ""
        data["classLen"] = data.pop("class_len")
        data["durationMin"] = data.pop("duration_min")
        data["lockPeriodDays"] = data.pop("lock_period_days")
        data["slots"] = PackageSlotSerializer(obj.slots.all().order_by("order", "id"), many=True).data
        return data


class ReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = Review
        fields = ["id", "name", "text", "stars", "active", "created_at"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "r-%d" % obj.id
        return data


class SettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = SiteSettings
        exclude = ["id"]


def nested_settings(s):
    """Old getContent/saveSettings shape: nested contact/fees/trial/hero/site/kpis."""
    badges = s.hero_badges
    if not isinstance(badges, list):
        badges = []
    return {
        "contact": {
            "whatsapp": s.whatsapp or "",
            "display": s.display_phone or "",
            "facebook": s.facebook or "",
            "youtube": s.youtube or "",
            "instagram": s.instagram or "",
            "tiktok": s.tiktok or "",
            "email": s.contact_email or "",
            "address": s.address or "",
        },
        "fees": {
            "admissionFee": s.admission_fee or 0,
            "admissionWaived": bool(s.admission_waived),
            "familyDiscountPct": s.family_discount_pct or 0,
            "familyDiscountMinKids": s.family_discount_min_kids or 3,
        },
        "trial": {
            "days": s.trial_days or 3,
            "confirmHours": s.trial_confirm_hours or 24,
        },
        "hero": {
            "title": s.hero_title or "",
            "highlight": s.hero_highlight or "",
            "sub": s.hero_sub or "",
            "badges": badges,
        },
        "site": {
            "brand": s.brand or "",
            "logoUrl": s.logo_url or "",
            "tagline": s.tagline or "",
            "newsLabel": s.news_label or "",
            "footerNote": s.footer_note or "",
        },
        "kpis": {
            "students": s.kpi_students or "",
            "teachers": s.kpi_teachers or "",
            "rating": s.kpi_rating or "",
            "countries": s.kpi_countries or "15+",
        },
    }


def apply_nested_settings(s, o):
    """Apply an old-shape nested settings payload onto the flat model."""
    c = o.get("contact") or {}
    if isinstance(c, dict):
        if isinstance(c.get("whatsapp"), str) and c["whatsapp"].strip():
            s.whatsapp = c["whatsapp"].strip()[:30]
        if isinstance(c.get("display"), str):
            s.display_phone = c["display"].strip()[:30]
        for f in ("facebook", "youtube", "instagram", "tiktok"):
            if isinstance(c.get(f), str):
                setattr(s, f, c[f].strip()[:200])
        if isinstance(c.get("email"), str):
            s.contact_email = c["email"].strip()[:254]
        if isinstance(c.get("address"), str):
            s.address = c["address"].strip()[:300]
    f = o.get("fees") or {}
    if isinstance(f, dict):
        if f.get("admissionFee") is not None:
            try:
                s.admission_fee = max(0, min(1000, int(f["admissionFee"] or 0)))
            except (TypeError, ValueError):
                pass
        if f.get("admissionWaived") is not None:
            s.admission_waived = f["admissionWaived"] is True
        if f.get("familyDiscountPct") is not None:
            try:
                s.family_discount_pct = max(0, min(90, int(f["familyDiscountPct"] or 0)))
            except (TypeError, ValueError):
                pass
        if f.get("familyDiscountMinKids") is not None:
            try:
                s.family_discount_min_kids = max(2, min(20, int(f["familyDiscountMinKids"] or 3)))
            except (TypeError, ValueError):
                pass
    t = o.get("trial") or {}
    if isinstance(t, dict):
        if t.get("days") is not None:
            try:
                s.trial_days = max(1, min(30, int(t["days"] or 3)))
            except (TypeError, ValueError):
                pass
        if t.get("confirmHours") is not None:
            try:
                s.trial_confirm_hours = max(1, min(168, int(t["confirmHours"] or 24)))
            except (TypeError, ValueError):
                pass
    hh = o.get("hero") or {}
    if isinstance(hh, dict):
        if isinstance(hh.get("title"), str):
            s.hero_title = hh["title"][:120]
        if isinstance(hh.get("highlight"), str):
            s.hero_highlight = hh["highlight"][:120]
        if isinstance(hh.get("sub"), str):
            s.hero_sub = hh["sub"][:400]
        if isinstance(hh.get("badges"), list):
            bg = [str(b)[:60].strip() for b in hh["badges"][:6]]
            bg = [b for b in bg if b]
            if bg:
                s.hero_badges = bg
    st = o.get("site") or {}
    if isinstance(st, dict):
        if isinstance(st.get("brand"), str) and st["brand"].strip():
            s.brand = st["brand"].strip()[:60]
        if isinstance(st.get("logoUrl"), str):
            s.logo_url = st["logoUrl"].strip()[:200]
        if isinstance(st.get("tagline"), str):
            s.tagline = st["tagline"][:120]
        if isinstance(st.get("newsLabel"), str):
            s.news_label = st["newsLabel"][:40]
        if isinstance(st.get("footerNote"), str):
            s.footer_note = st["footerNote"][:120]
    k = o.get("kpis") or {}
    if isinstance(k, dict):
        for key, attr in (("students", "kpi_students"), ("teachers", "kpi_teachers"),
                          ("rating", "kpi_rating"), ("countries", "kpi_countries")):
            if isinstance(k.get(key), str):
                setattr(s, attr, k[key].strip()[:20])
    return s


class FaqSerializer(serializers.ModelSerializer):
    class Meta:
        model = Faq
        fields = ["id", "q", "a", "active"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "f-%d" % obj.id
        return data


class SlotSerializer(serializers.ModelSerializer):
    class Meta:
        model = Slot
        fields = ["id", "label", "active"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "s-%d" % obj.id
        return data


class StepSerializer(serializers.ModelSerializer):
    class Meta:
        model = Step
        fields = ["id", "text", "active"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "h-%d" % obj.id
        return data


class NewsSerializer(serializers.ModelSerializer):
    class Meta:
        model = NewsItem
        fields = ["id", "title", "detail", "active"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "n-%d" % obj.id
        return data


class PageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Page
        fields = ["slug", "title", "body", "attachment_url", "custom"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = obj.slug
        return data


class AdmissionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Admission
        fields = ["code", "phone", "email", "course", "package", "teacher", "slot", "age",
                  "gender", "paid", "sabaq", "sabqi", "manzil", "attendance", "notes"]

    def to_representation(self, obj):
        snap = obj.package_snapshot if isinstance(obj.package_snapshot, dict) else {}
        return {
            "id": obj.code,
            "studentId": obj.code,
            "studentName": obj.user.name,
            "parentName": obj.parent_name or (obj.parent.name if obj.parent else ""),
            "phone": obj.phone or obj.user.phone,
            "email": obj.email or obj.user.email,
            "age": obj.age,
            "gender": obj.gender,
            "course": obj.course,
            "package": obj.package.slug if obj.package_id else "",
            "packageName": obj.package.name if obj.package_id else (snap.get("name") or ""),
            "packageMode": obj.package_mode or "",
            "packageSnapshot": snap,
            "customSlots": obj.custom_slots if isinstance(obj.custom_slots, list) else [],
            "durationMin": obj.package.duration_min if obj.package_id else int(snap.get("durationMin") or 30),
            "teacher": obj.teacher,
            "slot": obj.slot,
            "paid": obj.paid,
            "accessStatus": obj.access_status,
            "lockStartedTs": ms(obj.lock_started_at),
            "lockUntilTs": ms(obj.lock_until),
            "lockDays": int(getattr(obj.package, "lock_period_days", 0) or 30),
            "ts": ms(obj.created_at),
            "uid": uid_of_id(obj.user_id),
            "parentUid": uid_of_id(obj.parent_id),
        }


class BookingSerializer(serializers.ModelSerializer):
    class Meta:
        model = Booking
        fields = ["ref", "name", "phone", "course", "slot", "status"]

    def to_representation(self, obj):
        return {
            "id": obj.ref,
            "name": obj.name,
            "phone": obj.phone,
            "course": obj.course or "",
            "slot": obj.slot or "",
            "status": obj.status,
            "ts": ms(obj.created_at),
            "decidedAt": ms(obj.decided_at),
            "lessonId": ("L-%d" % obj.lesson_id) if obj.lesson_id else "",
            "lessonStart": ms(obj.lesson_start),
            "lessonTeacher": obj.lesson_teacher or "",
        }


class AccountRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = AccountRequest
        fields = ["id", "name", "email", "phone", "role", "course", "status", "created_at"]

    def to_representation(self, obj):
        return {
            "id": "RQ-%d" % obj.id,
            "name": obj.name,
            "phone": obj.phone or "",
            "email": obj.email or "",
            "course": obj.course or "",
            "note": obj.note or "",
            "role": obj.role or "",
            "status": obj.status,
            "ts": ms(obj.created_at),
            "decidedAt": ms(obj.decided_at),
            "loginEmail": obj.login_email or "",
            "studentId": obj.student_code or "",
        }


def norm_roster(roster):
    """Roster entries with old string ids: {studentId, studentUid: 'u-N', name}."""
    out = []
    for s in (roster or []):
        if not isinstance(s, dict):
            continue
        uid = s.get("studentUid")
        try:
            uid = "u-%d" % int(uid) if str(uid).strip().lstrip("-").isdigit() and int(uid) else ""
        except (TypeError, ValueError):
            uid = uid if isinstance(uid, str) and uid.startswith("u-") else ""
        out.append({
            "studentId": s.get("studentId") or "",
            "studentUid": uid,
            "name": s.get("name") or "",
        })
    return out


class ClassRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassRequest
        fields = ["id", "course", "package", "duration_min", "preference",
                  "preferred_teacher", "note", "status", "student_notified",
                  "selected_slot", "assigned_teacher", "lesson", "created_at",
                  "expires_at", "decided_at"]

    def to_representation(self, obj):
        req = self.context.get("request")
        user = getattr(req, "user", None)
        admin = bool(user and (getattr(user, "role", None) == "admin" or
                               getattr(user, "is_staff", False)))
        teacher = bool(user and getattr(user, "role", None) == "teacher")
        slots = []
        teacher_interest_map = {}
        weekday_names = ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"]
        for slot in obj.slots.all():
            interests = list(slot.interests.select_related("teacher"))
            wd = slot.weekday if slot.weekday is not None and 0 <= int(slot.weekday) <= 6 else None
            weekdays = []
            for value in (getattr(slot, "weekdays", None) or []):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    continue
                if 0 <= value <= 6 and value not in weekdays:
                    weekdays.append(value)
            if not weekdays and wd is not None:
                weekdays = [wd]
            day_label = ", ".join(weekday_names[value] for value in weekdays)
            time_label = slot.start_time or ""
            recurring = bool(weekdays and time_label)
            label = (day_label + (" " + time_label if time_label else "")).strip() or ("timeslot%d" % slot.rank)
            row = {
                "id": "S-%d" % slot.id,
                "startTs": slot.start_ts,
                "weekday": wd,
                "weekdays": weekdays,
                "weekdayLabel": day_label,
                "startTime": time_label,
                "durationMin": slot.duration_min,
                "rank": slot.rank,
                "label": label,
                "recurring": recurring,
                "teacherAvailable": bool(interests),
                "forAssignedTeacher": bool(obj.assigned_teacher_id and any(i.teacher_id == obj.assigned_teacher_id for i in interests)),
            }
            if admin:
                row["interests"] = [{
                    "teacher": i.teacher.name,
                    "teacherUid": uid_of_id(i.teacher_id),
                    "note": i.note,
                    "status": i.status,
                } for i in interests]
            if teacher:
                row["interestCount"] = len(interests)
                row["myInterest"] = any(i.teacher_id == user.id for i in interests)
            for i in interests:
                tm = teacher_interest_map.setdefault(i.teacher_id, {"id": i.teacher_id, "name": i.teacher.name, "uid": uid_of_id(i.teacher_id), "slotIds": [], "slotLabels": []})
                sid = "S-%d" % slot.id
                if sid not in tm["slotIds"]:
                    tm["slotIds"].append(sid)
                    tm["slotLabels"].append(label)
            slots.append(row)
        assigned_teacher_name = obj.assigned_teacher.name if obj.assigned_teacher_id else ""
        lesson_status = ""
        if obj.lesson_id:
            try:
                lesson_status = str(obj.lesson.status or "")
            except Exception:
                lesson_status = ""
        finalized = bool(obj.assigned_teacher_id and obj.lesson_id and
                         obj.status in ("scheduled", "ready") and
                         lesson_status.lower() not in ("cancelled", "canceled", "ended"))
        if finalized:
            # Availability slots are scheduling-only. Once a real teacher and
            # lesson exist, only the published timetable should be exposed.
            slots = []
        selected = "S-%d" % obj.selected_slot_id if obj.selected_slot_id else ""
        snap = obj.package_snapshot if isinstance(obj.package_snapshot, dict) else {}
        timetable = []
        for i, raw in enumerate(obj.timetable if isinstance(obj.timetable, list) else []):
            if not isinstance(raw, dict):
                continue
            wd = raw.get("weekday")
            try:
                wd = int(wd) if wd is not None and str(wd) != "" else None
            except (TypeError, ValueError):
                wd = None
            if wd is not None and not 0 <= wd <= 6:
                wd = None
            weekdays = []
            for value in (raw.get("weekdays") or []):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    continue
                if 0 <= value <= 6 and value not in weekdays:
                    weekdays.append(value)
            if not weekdays and wd is not None:
                weekdays = [wd]
            timetable.append({
                "id": raw.get("id") or ("T-%d" % (i + 1)),
                "label": raw.get("label") or "",
                "weekday": wd,
                "weekdays": weekdays,
                "weekdayLabel": ", ".join(weekday_names[value] for value in weekdays),
                "startTime": str(raw.get("startTime") or raw.get("start_time") or ""),
                "startTs": raw.get("startTs") or raw.get("start_ts") or 0,
                "durationMin": raw.get("durationMin") or raw.get("duration_min") or obj.duration_min or 30,
                "teacher": raw.get("teacherName") or raw.get("teacher") or assigned_teacher_name,
            })
        if lesson_status.lower() in ("cancelled", "canceled", "ended"):
            # A cancelled class has no live timetable, even if a stale request
            # row still carries its old status.
            timetable = []
        locked = bool(obj.lock_until and obj.lock_until > timezone.now())
        terminated = getattr(obj.admission, "access_status", "active") == "terminated"
        out = {
            "id": "CR-%d" % obj.id,
            "studentId": obj.admission.code,
            "studentName": obj.admission.user.name,
            "course": obj.course,
            "package": obj.package.slug if obj.package_id else "",
            "packageName": obj.package.name if obj.package_id else (snap.get("name") or ""),
            "packageMode": obj.package_mode or "",
            "packageSnapshot": snap,
            "timetable": timetable,
            "durationMin": obj.duration_min,
            "preference": obj.preference,
            "preferredTeacher": obj.preferred_teacher,
            "note": obj.note,
            "status": obj.status,
            "teacherAvailable": any(s["teacherAvailable"] for s in slots),
            "studentNotified": obj.student_notified,
            "slots": slots,
            "selectedSlotId": selected,
            "assignedTeacher": assigned_teacher_name,
            "assignedTeacherUid": uid_of_id(obj.assigned_teacher_id) if obj.assigned_teacher_id else "",
            "lessonId": ("L-%d" % obj.lesson_id) if obj.lesson_id else "",
            "lessonStatus": lesson_status,
            "createdTs": ms(obj.created_at),
            "expiresTs": ms(obj.expires_at),
            "decidedTs": ms(obj.decided_at),
            "lockUntilTs": ms(obj.lock_until),
            "scheduleHorizonDays": int(obj.schedule_horizon_days or 30),
            "scheduleGeneratedUntilTs": ms(obj.schedule_generated_until),
            "locked": locked,
            "finalized": finalized,
            "terminated": terminated,
            # A lock restricts families/teachers only; staff can still assign
            # or reschedule a class while the published timetable is locked.
            "canEditSchedule": bool(not terminated and (admin or not locked)),
            "canConfirm": bool(not terminated and obj.status == "open" and
                               (admin or (not locked and not admin)) and
                               any(s["teacherAvailable"] for s in slots)),
            "canAssign": bool(not terminated and admin and obj.status in ("open", "ready", "awaiting_student_slot", "awaiting_student_approval")),
            "canConfirmTeacher": bool(not terminated and obj.status == "awaiting_student_approval" and
                                      (admin or not locked)),
            "canSelectTeacherSlot": bool(not terminated and obj.status == "awaiting_student_slot" and
                                         (admin or not locked)),
        }
        if admin:
            from .models import TeacherProfile as TP
            rejected = set(obj.rejected_teachers or [])
            q = TP.objects.filter(active=True, user__is_active=True, user__role="teacher").select_related("user")
            course_teachers = []
            for tp in q:
                courses = tp.courses if isinstance(tp.courses, list) else []
                if not courses or not obj.course or obj.course in courses:
                    course_teachers.append(tp.user)
            if not course_teachers:
                course_teachers = [tp.user for tp in q]
            teacher_options = []
            for t in course_teachers:
                if t.id in rejected:
                    continue
                tm = teacher_interest_map.get(t.id)
                slot_ids = tm["slotIds"] if tm else []
                slot_labels = tm["slotLabels"] if tm else []
                label = t.name
                if slot_labels:
                    label = "%s (%s)" % (t.name, ") (".join(slot_labels))
                else:
                    label = "%s (registered - no slot choosen)" % t.name
                teacher_options.append({
                    "id": uid_of_id(t.id),
                    "name": t.name,
                    "label": label,
                    "interested": bool(tm),
                    "slotIds": slot_ids,
                    "slotLabels": slot_labels,
                })
            teacher_options.sort(key=lambda x: (0 if x["interested"] else 1, -len(x["slotIds"]), x["name"].lower()))
            out["teacherOptions"] = teacher_options
            out["studentEmail"] = obj.admission.email or obj.student.email
        out["rejectedTeacherIds"] = [uid_of_id(i) for i in (obj.rejected_teachers or []) if i]
        return out
        if admin:
            out["studentEmail"] = obj.admission.email or obj.student.email
        return out


class LessonSerializer(serializers.ModelSerializer):
    startTs = serializers.SerializerMethodField()
    durMin = serializers.SerializerMethodField()

    class Meta:
        model = Lesson
        fields = ["id", "lesson_type", "title", "course", "teacher_name", "room",
                  "seats", "startTs", "durMin", "status", "roster", "attended",
                  "note", "progress_report", "homework_detail", "teacher_remarks", "auto", "t_in", "s_in"]

    def get_startTs(self, obj):
        return ms(obj.starts_at)

    def get_durMin(self, obj):
        return obj.duration_min

    def to_representation(self, obj):
        attended = obj.attended or {}
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False) and user.role in ("parent", "student"):
            visible_codes = self.context.get("visible_student_codes")
            if visible_codes is None:
                visible_codes = set(Admission.objects.filter(
                    Q(user=user) | Q(parent=user) | Q(user__parent=user) | Q(email=user.email)
                ).values_list("code", flat=True))
            attended = {code: value for code, value in attended.items()
                        if code in visible_codes}
        parent_group = bool(
            user and getattr(user, "is_authenticated", False) and user.role == "parent"
            and (obj.lesson_type == "group" or len(norm_roster(obj.roster)) > 1)
        )
        progress_report = "" if parent_group else (obj.progress_report or "")
        teacher_remarks = "" if parent_group else (obj.teacher_remarks or "")
        return {
            "id": "L-%d" % obj.id,
            "type": obj.lesson_type,
            "teacher": obj.teacher_name or "",
            "teacherUid": uid_of_id(obj.teacher_id),
            "studentId": obj.student_code or (obj.admission.code if obj.admission_id else ""),
            "studentUid": uid_of_id(obj.student_uid or (obj.admission.user_id if obj.admission_id else None)),
            "students": norm_roster(obj.roster),
            "course": obj.course or "",
            "title": obj.title or "",
            "seats": obj.seats,
            "startTs": ms(obj.starts_at),
            "durMin": obj.duration_min,
            "room": obj.room,
            "status": obj.status,
            "tIn": obj.t_in or 0,
            "sIn": obj.s_in or 0,
            "attended": attended,
            "note": obj.note or "",
            "progressReport": progress_report,
            "homeworkDetail": obj.homework_detail or "",
            "teacherRemarks": teacher_remarks,
            "studentName": (obj.admission.user.name if obj.admission_id and obj.admission.user_id else (User.objects.filter(pk=obj.student_uid).values_list("name", flat=True).first() or "")),
            "auto": bool(obj.auto),
            "trialBooking": obj.trial_booking or "",
            "source": obj.source or "",
            "seriesKey": obj.series_key or "",
            "seriesIndex": obj.series_index or 0,
            "live": bool(self.context.get("live_ids") and obj.id in self.context["live_ids"]),
        }


class QuizSerializer(serializers.ModelSerializer):
    class Meta:
        model = Quiz
        fields = ["id", "title", "course", "questions", "active", "by"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "Q-%d" % obj.id
        data["createdTs"] = ms(obj.created_at)
        data["sentTs"] = obj.sent_at or 0
        return data


class QuizPublicSerializer(serializers.ModelSerializer):
    """Students get questions WITHOUT answers."""

    class Meta:
        model = Quiz
        fields = ["id", "title", "course", "questions", "active", "by"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "Q-%d" % obj.id
        data["createdTs"] = ms(obj.created_at)
        data["sentTs"] = obj.sent_at or 0
        data["questions"] = [
            {k: v for k, v in q.items() if k != "answer"}
            for q in (data.get("questions") or [])
        ]
        return data


class AttemptSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attempt
        fields = ["id", "quiz", "student_code", "score", "total", "remarks", "created_at"]

    def to_representation(self, obj):
        student_name = obj.user.name
        if obj.student_code:
            adm = Admission.objects.filter(code=obj.student_code).values_list(
                "user__name", flat=True).first()
            if adm:
                student_name = adm
        return {
            "id": "A-%d" % obj.id,
            "quizId": "Q-%d" % obj.quiz_id,
            "quizTitle": obj.quiz.title if obj.quiz_id else "",
            "course": obj.quiz.course if obj.quiz_id else "",
            "studentId": obj.student_code or "",
            "studentName": student_name,
            "by": "u-%d" % obj.user_id,
            "score": obj.score,
            "total": obj.total,
            "remarks": obj.remarks or "",
            "ts": ms(obj.created_at),
            "quizTs": ms(obj.quiz.created_at) if obj.quiz_id else 0,
        }


class AssignmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Assignment
        fields = ["id", "student_code", "title", "desc", "due_ts", "status",
                  "work", "grade", "feedback", "by"]

    def to_representation(self, obj):
        return {
            "id": "H-%d" % obj.id,
            "studentId": obj.student_code or "",
            "title": obj.title,
            "desc": obj.desc or "",
            "dueTs": obj.due_ts or 0,
            "status": obj.status,
            "work": obj.work or "",
            "grade": obj.grade or "",
            "feedback": obj.feedback or "",
            "by": obj.by or "",
            "updatedAt": ms(obj.created_at),
            "studentName": (Admission.objects.filter(code=obj.student_code).select_related("user").values_list("user__name", flat=True).first() or obj.student_code),
        }


class CertSerializer(serializers.ModelSerializer):
    class Meta:
        model = Cert
        fields = ["id", "code", "student_code", "student_name", "course",
                  "teacher", "note", "created_at"]

    def to_representation(self, obj):
        return {
            "id": "C-%d" % obj.id,
            "code": obj.code,
            "studentId": obj.student_code or "",
            "studentName": obj.student_name or "",
            "course": obj.course or "",
            "teacher": obj.teacher or "",
            "note": obj.note or "",
            "ts": ms(obj.created_at),
        }


class InvoiceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Invoice
        fields = ["ref", "student_code", "title", "amount", "due_ts", "status",
                  "note", "method", "discount_pct", "family_kids", "admission", "by"]

    def to_representation(self, obj):
        return {
            "id": obj.ref,
            "studentId": obj.student_code or "",
            "studentUid": uid_of_id(obj.student_uid),
            "title": obj.title,
            "amount": obj.amount,
            "dueTs": obj.due_ts or 0,
            "note": obj.note or "",
            "status": obj.status,
            "by": obj.by or "",
            "createdAt": ms(obj.created_at),
            "paidAt": ms(obj.paid_at),
            "method": obj.method or "",
            "discountPct": obj.discount_pct or 0,
            "familyKids": obj.family_kids or 0,
            "package": obj.package.slug if obj.package_id else "",
            "packageName": obj.package.name if obj.package_id else "",
        }


class MessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Message
        fields = ["id", "text", "read", "created_at"]

    def to_representation(self, obj):
        return {
            "id": "M-%d" % obj.id,
            "from": "u-%d" % obj.sender_id,
            "fromName": obj.sender.name,
            "to": "u-%d" % obj.recipient_id,
            "toName": obj.recipient.name,
            "text": obj.text,
            "ts": ms(obj.created_at),
            "read": bool(obj.read),
        }


class MaterialSerializer(serializers.ModelSerializer):
    class Meta:
        model = Material
        fields = ["id", "title", "kind", "course", "body", "url", "by"]

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["id"] = "MT-%d" % obj.id
        return data


class ComplaintSerializer(serializers.ModelSerializer):
    class Meta:
        model = Complaint
        fields = ["id", "kind", "text", "status", "reply", "created_at"]

    def to_representation(self, obj):
        return {
            "id": "CP-%d" % obj.id,
            "kind": obj.kind,
            "fromUid": "u-%d" % obj.from_user_id,
            "fromName": obj.from_user.name,
            "fromRole": obj.from_user.role,
            "againstUid": uid_of_id(obj.against_id),
            "againstName": obj.against.name if obj.against else "",
            "text": obj.text,
            "status": obj.status,
            "reply": obj.reply or "",
            "ts": ms(obj.created_at),
        }


class PayrollSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payroll
        fields = ["id", "period", "amount", "note", "status", "created_at"]

    def to_representation(self, obj):
        return {
            "id": "PR-%d" % obj.id,
            "teacherUid": "u-%d" % obj.teacher_id,
            "teacherName": obj.teacher.name,
            "amount": obj.amount,
            "period": obj.period or "",
            "note": obj.note or "",
            "status": obj.status,
            "by": obj.by or "",
            "ts": ms(obj.created_at),
            "paidAt": ms(obj.paid_at),
        }


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ["id", "kind", "text", "read", "created_at"]

    def to_representation(self, obj):
        return {
            "id": "n-%d" % obj.id,
            "uid": "u-%d" % obj.user_id,
            "kind": obj.kind,
            "text": obj.text,
            "read": bool(obj.read),
            "ts": ms(obj.created_at),
        }
