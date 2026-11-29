"""Free staff admin panel (Django's built-in). Visit /admin/ after createsuperuser."""
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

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
    Review,
    SiteSettings,
    Slot,
    Step,
    TeacherInterest,
    TeacherProfile,
    User,
)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("name", "email", "role", "is_active", "created_at")
    list_filter = ("role", "is_active")
    search_fields = ("name", "email")
    ordering = ("-created_at",)
    fieldsets = (
        (None, {"fields": ("email", "password", "name", "phone", "role", "parent")}),
        ("Status", {"fields": ("is_active", "is_staff", "is_superuser")}),
    )
    add_fieldsets = (
        (None, {"fields": ("email", "name", "role", "password1", "password2")}),
    )


@admin.register(TeacherProfile)
class TeacherProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "name", "course_list", "active")
    list_filter = ("active",)
    filter_horizontal = ("courses",)

    def course_list(self, obj):
        return ", ".join(c.name for c in obj.courses.all()) or "—"
    course_list.short_description = "Courses"

    def save_related(self, request, form, formsets, change):
        had = set(form.instance.courses.values_list("pk", flat=True))
        super().save_related(request, form, formsets, change)
        now = set(form.instance.courses.values_list("pk", flat=True))
        if now != had:
            form.instance.active = bool(now)
            form.instance.save(update_fields=["active"])


for _model, _opts in [
    (Course, ("name", "fee", "active")),
    (Package, ("name", "course", "price", "popular", "active")),
    (PackageSlot, ("package", "label", "weekday", "start_time", "teacher_name", "active")),
    (Review, ("name", "stars", "active", "created_at")),
    (Faq, ("q", "active")),
    (Slot, ("label", "active")),
    (Step, ("text", "active")),
    (NewsItem, ("title", "active")),
    (Admission, ("code", "user", "course", "package", "teacher", "created_at")),
    (ClassRequest, ("id", "admission", "course", "status", "selected_slot", "created_at")),
    (ClassSlot, ("id", "request", "start_ts", "rank")),
    (TeacherInterest, ("slot", "teacher", "status", "created_at")),
    (Booking, ("ref", "name", "course", "status", "created_at")),
    (AccountRequest, ("email", "name", "role", "status", "created_at")),
    (Lesson, ("course", "room", "status", "starts_at")),
    (Quiz, ("title", "course", "active")),
    (Assignment, ("title", "student_code", "status", "created_at")),
    (Cert, ("code", "user", "course", "created_at")),
    (Invoice, ("student", "title", "amount", "status", "due_ts")),
    (Material, ("title", "kind", "course", "created_at")),
    (Complaint, ("kind", "from_user", "status", "created_at")),
    (Payroll, ("teacher", "period", "amount", "status")),
    (Notification, ("user", "kind", "read", "created_at")),
    (Attempt, ("quiz", "user", "score", "created_at")),
    (Message, ("sender", "recipient", "read", "created_at")),
    (Page, ("slug", "title", "custom")),
    (PasswordReset, ("user", "used", "created_at")),
]:
    admin.site.register(_model, type("AutoAdmin", (admin.ModelAdmin,),
                                     {"list_display": _opts}))

admin.site.register(SiteSettings)
