"""All database tables for the NoorQuran Academy platform.

Record layouts mirror the previous server's shapes so the existing frontend
works unchanged through a thin API adapter (see the static frontend config).
"""
import secrets
import string
from functools import partial

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


def gen_code(prefix="NQ", length=6):
    alphabet = string.ascii_uppercase + string.digits
    return "%s-%s" % (prefix, "".join(secrets.choice(alphabet) for _ in range(length)))


def gen_cert_code():
    # Long, random code: the old 6 digits were trivially brute-forceable on
    # the public verification endpoint.
    return gen_code("NQ", 12)


class UserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra):
        if not email:
            raise ValueError("Email required")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra):
        extra.setdefault("role", "admin")
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        extra.setdefault("is_active", True)
        return self.create_user(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    ROLE_CHOICES = [
        ("admin", "Admin"),
        ("teacher", "Teacher"),
        ("parent", "Parent"),
        ("student", "Student"),
    ]
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30, blank=True, default="")
    role = models.CharField(max_length=16, choices=ROLE_CHOICES, default="parent")
    # For child sub-accounts: the parent login that pays and monitors.
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children"
    )
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    objects = UserManager()

    def old_id(self):
        return "u-%d" % self.id

    def __str__(self):
        return "%s <%s> (%s)" % (self.name, self.email, self.role)


class Course(models.Model):
    slug = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=120, unique=True)
    desc = models.TextField(blank=True, default="")
    level = models.CharField(max_length=60, blank=True, default="")
    dur = models.CharField(max_length=60, blank=True, default="")
    fee = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:40] or ("c-%d" % (Course.objects.count() + 1))
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class TeacherProfile(models.Model):
    """Public teacher record. user=None means waiting-list entry with no login yet."""

    user = models.OneToOneField(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="profile"
    )
    name = models.CharField(max_length=80, blank=True, default="")
    spec = models.CharField(max_length=120, blank=True, default="")
    exp = models.CharField(max_length=40, blank=True, default="")
    edu = models.CharField(max_length=120, blank=True, default="")
    lang = models.CharField(max_length=80, blank=True, default="")
    tag = models.CharField(max_length=80, blank=True, default="")
    gender = models.CharField(max_length=16, blank=True, default="")
    subjects = models.CharField(max_length=200, blank=True, default="")
    courses = models.ManyToManyField(Course, blank=True, related_name="teachers")
    active = models.BooleanField(default=False)  # True once on the public list

    def display_name(self):
        if self.user:
            return self.user.name
        return self.name

    def __str__(self):
        return "Profile of %s" % self.display_name()


class TeacherProfileChange(models.Model):
    """A teacher's proposed profile edits, held until an admin approves them."""

    STATUS_CHOICES = [
        ("open", "Open"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
        ("superseded", "Superseded"),
    ]
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="profile_changes")
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30, blank=True, default="")
    spec = models.CharField(max_length=120, blank=True, default="")
    exp = models.CharField(max_length=40, blank=True, default="")
    edu = models.CharField(max_length=120, blank=True, default="")
    lang = models.CharField(max_length=80, blank=True, default="")
    tag = models.CharField(max_length=80, blank=True, default="")
    gender = models.CharField(max_length=16, blank=True, default="")
    subjects = models.CharField(max_length=200, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")
    note = models.CharField(max_length=300, blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return "%s profile change (%s)" % (self.name or self.user, self.status)


class Package(models.Model):
    """Monthly fee plan shown on Home (distinct from courses)."""

    slug = models.SlugField(max_length=40, unique=True)
    name = models.CharField(max_length=120, unique=True)
    course = models.ForeignKey(
        Course, null=True, blank=True, on_delete=models.SET_NULL, related_name="packages")
    price = models.PositiveIntegerField(default=0)
    days = models.CharField(max_length=120, blank=True, default="")
    class_len = models.CharField(max_length=120, blank=True, default="")
    duration_min = models.PositiveIntegerField(default=30)
    subjects = models.CharField(max_length=200, blank=True, default="")
    reports = models.CharField(max_length=200, blank=True, default="")
    support = models.CharField(max_length=200, blank=True, default="")
    popular = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    lock_period_days = models.PositiveIntegerField(default=30)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:40] or ("p-%d" % (Package.objects.count() + 1))
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class PackageSlot(models.Model):
    """Fixed timetable slot for a package. Teacher is pre-assigned/available."""

    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name="slots")
    teacher = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="package_slots")
    teacher_name = models.CharField(max_length=80, blank=True, default="")
    label = models.CharField(max_length=120, blank=True, default="")
    weekday = models.PositiveSmallIntegerField(default=0)  # 0=Mon .. 6=Sun
    start_time = models.CharField(max_length=16, blank=True, default="")  # HH:MM 24h
    duration_min = models.PositiveIntegerField(default=0)  # 0 = use package duration
    active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return "%s: %s" % (self.package.name, self.label or self.start_time)


class Review(models.Model):
    name = models.CharField(max_length=80)
    text = models.TextField()
    stars = models.PositiveSmallIntegerField(default=5)
    active = models.BooleanField(default=False)  # published on Home only if True
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s (%s*)" % (self.name, self.stars)


class SiteSettings(models.Model):
    """Singleton row (id=1): everything editable under Admin -> Website."""

    whatsapp = models.CharField(max_length=30, default="+923000000000")
    display_phone = models.CharField(max_length=30, default="+92 300 0000000")
    facebook = models.URLField(blank=True, default="")
    youtube = models.URLField(blank=True, default="")
    instagram = models.URLField(blank=True, default="")
    admission_fee = models.PositiveIntegerField(default=10)
    admission_waived = models.BooleanField(default=True)
    family_discount_pct = models.PositiveIntegerField(default=20)
    family_discount_min_kids = models.PositiveIntegerField(default=3)
    trial_days = models.PositiveIntegerField(default=3)
    trial_confirm_hours = models.PositiveIntegerField(default=24)
    hero_title = models.CharField(max_length=120, default="Learn Quran Online with")
    hero_highlight = models.CharField(max_length=120, default="Certified Qaris & Ustadhas")
    hero_sub = models.TextField(blank=True, default="")
    hero_badges = models.JSONField(default=list)
    brand = models.CharField(max_length=60, default="Noor-E-Quran")
    tagline = models.CharField(max_length=120, default="Learn Quran Online")
    news_label = models.CharField(max_length=40, default="Daily Dua")
    footer_note = models.CharField(max_length=120, default="Jazakum Allahu Khairan")
    kpi_students = models.CharField(max_length=20, blank=True, default="")
    kpi_teachers = models.CharField(max_length=20, blank=True, default="")
    kpi_rating = models.CharField(max_length=20, blank=True, default="")
    kpi_countries = models.CharField(max_length=20, blank=True, default="")
    tiktok = models.URLField(blank=True, default="")
    contact_email = models.EmailField(blank=True, default="")
    address = models.CharField(max_length=300, blank=True, default="")
    logo_url = models.URLField(blank=True, default="")

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return "Site settings"


class Faq(models.Model):
    q = models.CharField(max_length=200)
    a = models.TextField()
    active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]


class Slot(models.Model):
    label = models.CharField(max_length=60)
    active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]


class Step(models.Model):
    text = models.CharField(max_length=300)
    active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]


class NewsItem(models.Model):
    title = models.CharField(max_length=200)
    detail = models.CharField(max_length=500, blank=True, default="")
    active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]


class Page(models.Model):
    SLUG_CHOICES = [("terms", "Terms & Conditions"), ("privacy", "Privacy Policy"), ("refund", "Fee & Refund Policy")]
    slug = models.CharField(max_length=16, choices=SLUG_CHOICES, unique=True)
    title = models.CharField(max_length=120)
    body = models.TextField(blank=True, default="")
    custom = models.BooleanField(default=False)
    attachment_url = models.URLField(blank=True, default="")

    def __str__(self):
        return self.title


class Admission(models.Model):
    """One student admission. `code` (NQ-...) is the public Student ID."""

    code = models.CharField(max_length=16, unique=True, default=partial(gen_code, "NQ"))
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="admissions")
    parent = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="child_admissions"
    )
    parent_name = models.CharField(max_length=80, blank=True, default="")
    phone = models.CharField(max_length=30, blank=True, default="")
    email = models.CharField(max_length=80, blank=True, default="")
    course = models.CharField(max_length=60, blank=True, default="")
    package = models.ForeignKey(
        Package, null=True, blank=True, on_delete=models.SET_NULL, related_name="admissions")
    package_mode = models.CharField(max_length=16, blank=True, default="")  # fixed/custom
    package_snapshot = models.JSONField(default=dict, blank=True)
    custom_slots = models.JSONField(default=list, blank=True)
    teacher = models.CharField(max_length=80, blank=True, default="")
    slot = models.CharField(max_length=60, blank=True, default="")
    age = models.CharField(max_length=10, blank=True, default="")
    gender = models.CharField(max_length=16, blank=True, default="")
    paid = models.BooleanField(default=False)
    ACCESS_STATUS_CHOICES = [
        ("active", "Active"),
        ("suspended", "Suspended"),
        ("terminated", "Terminated - unpaid fee"),
    ]
    access_status = models.CharField(max_length=12, choices=ACCESS_STATUS_CHOICES, default="active")
    lock_started_at = models.DateTimeField(null=True, blank=True)
    lock_until = models.DateTimeField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    terminated_at = models.DateTimeField(null=True, blank=True)
    access_notice_key = models.CharField(max_length=16, blank=True, default="")
    # Progress tracking (Sabaq / Sabqi / Manzil + attendance + notes)
    sabaq = models.CharField(max_length=200, blank=True, default="")
    sabqi = models.CharField(max_length=200, blank=True, default="")
    manzil = models.CharField(max_length=200, blank=True, default="")
    attendance = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True, default="")
    quiz_title = models.CharField(max_length=200, blank=True, default="")
    quiz_score = models.PositiveIntegerField(default=0)
    quiz_total = models.PositiveIntegerField(default=0)
    quiz_at = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s (%s)" % (self.code, self.user.name)


class Booking(models.Model):
    """Free trial class booking (TR-...)."""

    STATUS_CHOICES = [("open", "Open"), ("approved", "Approved"), ("rejected", "Rejected")]
    ref = models.CharField(max_length=16, unique=True, default=partial(gen_code, "TR"))
    name = models.CharField(max_length=80)
    phone = models.CharField(max_length=30)
    course = models.CharField(max_length=60, blank=True, default="")
    slot = models.CharField(max_length=60, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")
    lesson = models.ForeignKey("Lesson", null=True, blank=True, on_delete=models.SET_NULL)
    lesson_start = models.DateTimeField(null=True, blank=True)
    lesson_teacher = models.CharField(max_length=80, blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s (%s)" % (self.ref, self.status)


class AccountRequest(models.Model):
    STATUS_CHOICES = [("open", "Open"), ("approved", "Approved"), ("rejected", "Rejected")]
    name = models.CharField(max_length=80)
    email = models.EmailField()
    phone = models.CharField(max_length=30, blank=True, default="")
    role = models.CharField(max_length=16, default="parent")
    course = models.CharField(max_length=120, blank=True, default="")
    note = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")
    decided_at = models.DateTimeField(null=True, blank=True)
    login_email = models.CharField(max_length=120, blank=True, default="")
    student_code = models.CharField(max_length=16, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s (%s)" % (self.email, self.status)


class Lesson(models.Model):
    TYPE_CHOICES = [("individual", "Individual"), ("group", "Group")]
    STATUS_CHOICES = [
        ("scheduled", "Scheduled"),
        ("requested", "Requested"),
        ("live", "Live"),
        ("done", "Done"),
        ("ended", "Ended"),
        ("cancelled", "Cancelled"),
    ]
    title = models.CharField(max_length=200, blank=True, default="")
    lesson_type = models.CharField(max_length=16, choices=TYPE_CHOICES, default="individual")
    course = models.CharField(max_length=60, blank=True, default="")
    teacher_name = models.CharField(max_length=80, blank=True, default="")
    teacher = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="taught_lessons"
    )
    student_code = models.CharField(max_length=16, blank=True, default="")
    student_uid = models.IntegerField(null=True, blank=True)
    # roster entries: [{studentId: "NQ-..", studentUid: "u-N", name: ".."}]
    roster = models.JSONField(default=list)
    room = models.CharField(max_length=64, default="demo-class-1")
    seats = models.PositiveIntegerField(default=2)
    starts_at = models.DateTimeField(null=True, blank=True)
    duration_min = models.PositiveIntegerField(default=30)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="scheduled")
    t_in = models.BigIntegerField(default=0)
    s_in = models.BigIntegerField(default=0)
    attended = models.JSONField(default=dict)
    auto = models.BooleanField(default=False)
    note = models.CharField(max_length=300, blank=True, default="")
    progress_report = models.TextField(blank=True, default="")
    homework_detail = models.TextField(blank=True, default="")
    teacher_remarks = models.TextField(blank=True, default="")
    trial_booking = models.CharField(max_length=16, blank=True, default="")
    admission = models.ForeignKey(
        Admission, null=True, blank=True, on_delete=models.SET_NULL, related_name="lessons")
    series_key = models.CharField(max_length=64, blank=True, default="")
    series_index = models.PositiveIntegerField(default=0)
    source = models.CharField(max_length=20, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "L-%d %s (%s)" % (self.id or 0, self.course, self.status)


class ClassRequest(models.Model):
    """Student availability request; teacher candidates stay private to admins."""

    STATUS_CHOICES = [
        ("open", "Open - collecting interest"),
        ("awaiting_student_slot", "Awaiting student slot selection"),
        ("awaiting_student_approval", "Awaiting student teacher approval"),
        ("ready", "Ready - slot confirmed"),
        ("scheduled", "Scheduled"),
        ("cancelled", "Cancelled"),
        ("expired", "Expired"),
    ]
    PREFERENCE_CHOICES = [
        ("any", "Any teacher"),
        ("male", "Male teacher"),
        ("female", "Female teacher"),
        ("named", "Named teacher"),
    ]
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="class_requests")
    admission = models.ForeignKey(
        Admission, on_delete=models.CASCADE, related_name="class_requests")
    course = models.CharField(max_length=60, blank=True, default="")
    package = models.ForeignKey(
        Package, null=True, blank=True, on_delete=models.SET_NULL, related_name="class_requests")
    duration_min = models.PositiveIntegerField(default=30)
    package_mode = models.CharField(max_length=16, blank=True, default="")  # fixed/custom
    package_snapshot = models.JSONField(default=dict, blank=True)
    timetable = models.JSONField(default=list, blank=True)
    preference = models.CharField(max_length=10, choices=PREFERENCE_CHOICES, default="any")
    preferred_teacher = models.CharField(max_length=80, blank=True, default="")
    note = models.CharField(max_length=300, blank=True, default="")
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default="open")
    student_notified = models.BooleanField(default=False)
    selected_slot = models.ForeignKey(
        "ClassSlot", null=True, blank=True, on_delete=models.SET_NULL, related_name="selected_for")
    assigned_teacher = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="assigned_class_requests")
    lesson = models.ForeignKey(
        Lesson, null=True, blank=True, on_delete=models.SET_NULL, related_name="class_request")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    rejected_teachers = models.JSONField(default=list, blank=True)
    lock_until = models.DateTimeField(null=True, blank=True)
    schedule_horizon_days = models.PositiveIntegerField(default=30)
    schedule_generated_until = models.DateTimeField(null=True, blank=True)
    lock_notified = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return "CR-%d %s (%s)" % (self.id or 0, self.admission.code, self.status)


class ClassSlot(models.Model):
    request = models.ForeignKey(ClassRequest, on_delete=models.CASCADE, related_name="slots")
    start_ts = models.BigIntegerField(default=0)
    weekday = models.SmallIntegerField(null=True, blank=True)  # first day; legacy single-day slots
    weekdays = models.JSONField(default=list, blank=True)  # all selected weekdays for one recurring time
    start_time = models.CharField(max_length=16, blank=True, default="")  # HH:MM
    duration_min = models.PositiveIntegerField(default=30)
    rank = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["rank", "id"]

    def __str__(self):
        return "S-%d" % (self.id or 0)


class TeacherInterest(models.Model):
    STATUS_CHOICES = [
        ("interested", "Interested"),
        ("accepted", "Accepted"),
        ("declined", "Declined"),
    ]
    slot = models.ForeignKey(ClassSlot, on_delete=models.CASCADE, related_name="interests")
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, related_name="class_interests")
    note = models.CharField(max_length=200, blank=True, default="")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="interested")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("slot", "teacher")

    def __str__(self):
        return "%s @ S-%d" % (self.teacher.name, self.slot_id)


class Quiz(models.Model):
    title = models.CharField(max_length=200)
    course = models.CharField(max_length=60, blank=True, default="")
    questions = models.JSONField(default=list)  # [{q, choices[], answer}]
    active = models.BooleanField(default=False)  # True once sent to the course
    sent_at = models.BigIntegerField(default=0)
    by = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title


class Attempt(models.Model):
    quiz = models.ForeignKey(Quiz, on_delete=models.CASCADE, related_name="attempts")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="attempts")
    student_code = models.CharField(max_length=16, blank=True, default="")
    answers = models.JSONField(default=list)
    score = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    remarks = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)


class Assignment(models.Model):
    """One homework item per student (flat record, mirrors old shape)."""

    student_code = models.CharField(max_length=16, blank=True, default="")
    title = models.CharField(max_length=200, default="Homework")
    desc = models.TextField(blank=True, default="")
    due_ts = models.BigIntegerField(default=0)
    status = models.CharField(max_length=16, default="assigned")
    work = models.TextField(blank=True, default="")
    grade = models.CharField(max_length=20, blank=True, default="")
    feedback = models.TextField(blank=True, default="")
    by = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s for %s" % (self.title, self.student_code)


class Cert(models.Model):
    code = models.CharField(max_length=16, unique=True, default=gen_cert_code)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="certs")
    student_code = models.CharField(max_length=16, blank=True, default="")
    student_name = models.CharField(max_length=80, blank=True, default="")
    course = models.CharField(max_length=60, blank=True, default="")
    teacher = models.CharField(max_length=80, blank=True, default="")
    note = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.code


class Invoice(models.Model):
    STATUS_CHOICES = [
        ("unpaid", "Unpaid"),
        ("pending_cash", "Cash payment requested"),
        ("paid", "Paid"),
    ]
    ref = models.CharField(max_length=16, unique=True, default=partial(gen_code, "INV"))
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="invoices")
    student_code = models.CharField(max_length=16, blank=True, default="")
    student_uid = models.IntegerField(null=True, blank=True)
    title = models.CharField(max_length=200, default="Monthly fee")
    amount = models.PositiveIntegerField(default=0)
    due_ts = models.BigIntegerField(default=0)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="unpaid")
    note = models.CharField(max_length=300, blank=True, default="")
    method = models.CharField(max_length=30, blank=True, default="")
    discount_pct = models.PositiveIntegerField(default=0)
    family_kids = models.PositiveIntegerField(default=0)
    admission = models.BooleanField(default=False)
    package = models.ForeignKey(
        Package, null=True, blank=True, on_delete=models.SET_NULL, related_name="invoices")
    by = models.CharField(max_length=80, blank=True, default="")
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s $%s (%s)" % (self.ref, self.amount, self.status)


class Message(models.Model):
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name="sent_messages")
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name="received_messages")
    text = models.TextField()
    read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]


class Material(models.Model):
    KIND_CHOICES = [("text", "Text"), ("link", "Link"), ("video", "Video")]
    title = models.CharField(max_length=200)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default="text")
    body = models.TextField(blank=True, default="")
    url = models.URLField(blank=True, default="")
    course = models.CharField(max_length=60, blank=True, default="")
    by = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title


class Complaint(models.Model):
    KIND_CHOICES = [("feedback", "Feedback"), ("complaint", "Complaint")]
    STATUS_CHOICES = [("open", "Open"), ("resolved", "Resolved")]
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default="feedback")
    from_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="complaints")
    against = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="complaints_against"
    )
    text = models.TextField()
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")
    reply = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s from %s (%s)" % (self.kind, self.from_user.name, self.status)


class Payroll(models.Model):
    STATUS_CHOICES = [("pending", "Pending"), ("paid", "Paid")]
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, related_name="payrolls")
    period = models.CharField(max_length=60, blank=True, default="Monthly")
    amount = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=300, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="pending")
    by = models.CharField(max_length=80, blank=True, default="")
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Notification(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    kind = models.CharField(max_length=24, default="info")
    text = models.CharField(max_length=300)
    read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class PasswordReset(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    # Stores a Django password hash of the emailed code, never the code itself.
    code = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

class StartupSetup(models.Model):
    """Singleton, database-backed draft for the admin startup wizard."""

    status = models.CharField(max_length=16, default="not_started")
    current_step = models.CharField(max_length=40, default="welcome")
    completed_steps = models.JSONField(default=list, blank=True)
    data = models.JSONField(default=dict, blank=True)
    cleanup_history = models.JSONField(default=list, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return "Startup setup (%s)" % self.status


class DashboardGuideProgress(models.Model):
    """Per-user completion state for the short role-based dashboard guide."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="dashboard_guide")
    completed = models.BooleanField(default=False)
    dismissed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "Dashboard guide (%s)" % self.user.email
