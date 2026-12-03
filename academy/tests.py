"""Regression tests for the LMS security rules.

Run locally with:
    python manage.py test academy -v 2
"""
from datetime import timedelta
from types import SimpleNamespace

from asgiref.sync import async_to_sync
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .models import (
    AccountRequest, Admission, Assignment, Attempt, Booking, Cert, ClassRequest, ClassSlot, Course, Invoice,
    Lesson, Material, Notification, Package, PackageSlot, Payroll, Quiz, Review, TeacherInterest, TeacherProfile,
    TeacherProfileChange, SiteSettings, StartupSetup, User,
)
from .access import parent_observer_student_uid, user_can_join_lesson
from .routing import websocket_urlpatterns
from .serializers import LessonSerializer


def make_user(email, role, name, **extra):
    return User.objects.create_user(
        email=email, password="test-pass-123", name=name, role=role, **extra
    )


class TeacherApplyTests(TestCase):
    def test_application_does_not_create_a_login(self):
        res = self.client.post("/api/auth/teacher-apply/", {
            "name": "Ayesha Khan", "email": "ayesha@example.com",
            "phone": "+923001234567", "course": "Tajweed",
        }, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["status"], "pending")
        self.assertFalse(User.objects.filter(email="ayesha@example.com").exists())
        req = AccountRequest.objects.get(email="ayesha@example.com")
        self.assertEqual(req.role, "teacher")
        self.assertEqual(req.status, "open")

    def test_admin_approval_creates_teacher_with_chosen_password(self):
        req = AccountRequest.objects.create(
            name="Ayesha", email="ayesha@example.com", phone="+923001234567",
            role="teacher",
        )
        admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        client = APIClient()
        client.force_authenticate(admin)
        res = client.post("/api/requests/%d/decide/" % req.pk, {
            "approve": True, "role": "teacher", "password": "chosen-pass-123",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["temporary_password"], "chosen-pass-123")
        user = User.objects.get(email="ayesha@example.com")
        self.assertTrue(user.is_active)
        self.assertEqual(user.role, "teacher")
        self.assertTrue(user.check_password("chosen-pass-123"))

    def test_approval_requires_a_password(self):
        req = AccountRequest.objects.create(
            name="Ayesha", email="ayesha@example.com", phone="+923001234567",
            role="teacher",
        )
        admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        client = APIClient()
        client.force_authenticate(admin)
        res = client.post("/api/requests/%d/decide/" % req.pk,
                          {"approve": True, "role": "teacher"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(User.objects.filter(email="ayesha@example.com").exists())


class TeacherProfileApprovalTests(TestCase):
    def setUp(self):
        self.teacher = make_user(
            "teacher@example.com", "teacher", "Old Name", phone="+923001111111")
        self.profile = TeacherProfile.objects.create(
            user=self.teacher, name="Old Name", spec="Old specialty", active=True)
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.teacher)

    def test_teacher_save_stages_changes_without_mutating_approved_profile(self):
        res = self.client.put("/api/teachers/mine/", {
            "name": "New Name", "phone": "+923002222222", "spec": "New specialty",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["pending"])
        change = TeacherProfileChange.objects.get(user=self.teacher, status="open")
        self.assertEqual(change.name, "New Name")
        self.assertEqual(change.phone, "+923002222222")

        self.teacher.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual(self.teacher.name, "Old Name")
        self.assertEqual(self.teacher.phone, "+923001111111")
        self.assertEqual(self.profile.spec, "Old specialty")

    def test_direct_update_profile_route_also_requires_approval(self):
        res = self.client.post("/api/auth/update-profile/", {
            "name": "Another Name", "phone": "+923003333333",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.teacher.refresh_from_db()
        self.assertEqual(self.teacher.name, "Old Name")
        self.assertEqual(self.teacher.phone, "+923001111111")
        self.assertTrue(TeacherProfileChange.objects.filter(
            user=self.teacher, status="open", name="Another Name").exists())

    def test_new_request_supersedes_the_previous_open_request(self):
        self.client.put("/api/teachers/mine/", {
            "name": "First", "phone": "+923004444444",
        }, format="json")
        self.client.put("/api/teachers/mine/", {
            "name": "Second", "phone": "+923005555555",
        }, format="json")
        self.assertEqual(TeacherProfileChange.objects.filter(
            user=self.teacher, status="open").count(), 1)
        self.assertTrue(TeacherProfileChange.objects.filter(
            user=self.teacher, status="superseded", name="First").exists())

    def test_admin_approval_applies_every_field_and_notifies_teacher(self):
        self.client.put("/api/teachers/mine/", {
            "name": "Approved Name", "phone": "+923006666666",
            "spec": "Tajweed", "exp": "8 years", "edu": "Al-Azhar",
            "lang": "Urdu, English", "tag": "Qari", "gender": "Male",
            "subjects": "Noorani Qaida, Tajweed",
        }, format="json")
        admin_client = APIClient()
        admin_client.force_authenticate(self.admin)
        listing = admin_client.get("/api/teachers/profile_changes/").json()
        self.assertEqual(listing["total"], 1)
        change = listing["changes"][0]

        res = admin_client.post(
            "/api/teachers/%s/decide_change/" % change["teacherId"],
            {"approve": True}, format="json")
        self.assertEqual(res.status_code, 200)

        self.teacher.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual(self.teacher.name, "Approved Name")
        self.assertEqual(self.teacher.phone, "+923006666666")
        self.assertEqual(self.profile.spec, "Tajweed")
        self.assertEqual(self.profile.exp, "8 years")
        self.assertTrue(TeacherProfileChange.objects.get(
            pk=change["id"].replace("PC-", "")).status == "approved")
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="approval").exists())

    def test_non_admin_cannot_review_or_decide_profile_changes(self):
        self.client.put("/api/teachers/mine/", {
            "name": "New Name", "phone": "+923002222222",
        }, format="json")
        self.assertEqual(self.client.get("/api/teachers/profile_changes/").status_code, 403)
        res = self.client.post(
            "/api/teachers/%d/decide_change/" % self.profile.pk,
            {"approve": True}, format="json")
        self.assertIn(res.status_code, (403, 404))


class TeacherCourseAssignmentTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.course = Course.objects.create(name="Noorani Qaida", fee=40)
        self.hidden = Course.objects.create(name="Hidden Course", fee=10, active=False)
        self.profile = TeacherProfile.objects.create(name="Teacher One", active=False)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_unpublished_teacher_profiles_are_hidden_from_public_list(self):
        no_course = TeacherProfile.objects.create(
            name="Active Without Course", active=True)
        public = APIClient().get("/api/teachers/")
        admin = self.client.get("/api/teachers/")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(admin.status_code, 200)
        self.assertFalse(any(row["id"] == "t-%d" % self.profile.pk
                             for row in public.json()))
        self.assertFalse(any(row["id"] == "t-%d" % no_course.pk
                             for row in public.json()))
        self.assertTrue(any(row["id"] == "t-%d" % self.profile.pk
                            for row in admin.json()))
        self.assertTrue(any(row["id"] == "t-%d" % no_course.pk
                            for row in admin.json()))

    def test_inactive_courses_and_packages_are_hidden_from_public_catalog(self):
        hidden_package = Package.objects.create(
            name="Hidden Plan", slug="hidden-plan", active=False)
        visible_package = Package.objects.create(
            name="Visible Plan", slug="visible-plan", active=True)

        public_courses = APIClient().get("/api/courses/").json()
        admin_courses = self.client.get("/api/courses/").json()
        self.assertFalse(any(row["id"] == self.hidden.slug for row in public_courses))
        self.assertTrue(any(row["id"] == self.hidden.slug for row in admin_courses))

        public_packages = APIClient().get("/api/packages/").json()
        admin_packages = self.client.get("/api/packages/").json()
        self.assertFalse(any(row["name"] == hidden_package.name for row in public_packages))
        self.assertTrue(any(row["name"] == hidden_package.name for row in admin_packages))
        self.assertTrue(any(row["name"] == visible_package.name for row in public_packages))

    def test_teacher_endpoint_accepts_teacher_id_and_publishes_courses(self):
        res = self.client.post("/api/teachers/%d/set_courses/" % self.profile.pk,
                               {"courses": [self.course.slug]}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["courses"], [self.course.slug])

        listing = APIClient().get("/api/teachers/").json()
        row = next(t for t in listing if t["id"] == "t-%d" % self.profile.pk)
        self.assertEqual(row["courses"], [self.course.slug])
        self.assertTrue(row["active"])

    def test_legacy_user_endpoint_accepts_prefixed_teacher_id(self):
        res = self.client.post("/api/users/t-%d/set_courses/" % self.profile.pk,
                               {"courses": [self.course.slug]}, format="json")
        self.assertEqual(res.status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(list(self.profile.courses.values_list("slug", flat=True)),
                         [self.course.slug])

    def test_django_admin_assignment_is_visible_to_the_website(self):
        self.profile.courses.add(self.course)
        listing = APIClient().get("/api/teachers/").json()
        row = next(t for t in listing if t["id"] == "t-%d" % self.profile.pk)
        self.assertEqual(row["courses"], [self.course.slug])

    def test_inactive_courses_are_ignored_and_clearing_unpublishes(self):
        res = self.client.post("/api/teachers/%d/set_courses/" % self.profile.pk,
                               {"courses": [self.hidden.slug]}, format="json")
        self.assertEqual(res.json()["courses"], [])
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.active)

        res = self.client.post("/api/teachers/%d/set_courses/" % self.profile.pk,
                               {"courses": [self.course.slug]}, format="json")
        self.assertEqual(res.json()["courses"], [self.course.slug])
        res = self.client.post("/api/teachers/%d/set_courses/" % self.profile.pk,
                               {"courses": []}, format="json")
        self.assertEqual(res.json()["courses"], [])
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.active)

    def test_django_admin_course_change_publishes_teacher(self):
        from django import forms
        from django.contrib.admin.sites import AdminSite

        from .admin import TeacherProfileAdmin

        form_class = forms.modelform_factory(
            TeacherProfile, fields=["name", "courses", "active"])
        form = form_class(instance=self.profile, data={
            "name": "Teacher One", "courses": [self.course.pk], "active": False,
        })
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        obj.save()
        TeacherProfileAdmin(TeacherProfile, AdminSite()).save_related(None, form, [], True)
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.active)
        listing = APIClient().get("/api/teachers/").json()
        row = next(t for t in listing if t["id"] == "t-%d" % self.profile.pk)
        self.assertEqual(row["courses"], [self.course.slug])

    def test_non_admin_cannot_assign_courses(self):
        teacher = make_user("teacher@example.com", "teacher", "Teacher Two")
        client = APIClient()
        client.force_authenticate(teacher)
        res = client.post("/api/teachers/%d/set_courses/" % self.profile.pk,
                          {"courses": [self.course.slug]}, format="json")
        self.assertIn(res.status_code, (403, 404))


class CertificateTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.parent = make_user("parent@example.com", "parent", "Parent")
        Cert.objects.create(user=self.parent, code="CERT-123", student_name="Child",
                            course="Noorani Qaida")

    def test_admin_can_list_all_certificates(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        res = client.get("/api/certs/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 1)

    def test_non_admin_cannot_list_all_certificates(self):
        client = APIClient()
        client.force_authenticate(self.parent)
        res = client.get("/api/certs/")
        self.assertIn(res.status_code, (403, 404))

    def test_parent_results_include_only_linked_children(self):
        child = make_user("result-child@example.com", "student", "Linked Child",
                          parent=self.parent)
        linked = Admission.objects.create(
            user=child, parent=self.parent, code="NQ-RESULT1", course="Tajweed")
        other_parent = make_user("other-result-parent@example.com", "parent", "Other Parent")
        other_child = make_user("other-result-child@example.com", "student", "Other Child",
                                parent=other_parent)
        Cert.objects.create(user=child, student_code=linked.code,
                            student_name=child.name, course="Tajweed")
        Cert.objects.create(user=other_child, student_code="NQ-RESULT2",
                            student_name=other_child.name, course="Hifz")
        client = APIClient()
        client.force_authenticate(self.parent)
        response = client.get("/api/certs/mine/")
        self.assertEqual(response.status_code, 200)
        codes = [row["studentId"] for row in response.json()["certs"]]
        self.assertIn("NQ-RESULT1", codes)
        self.assertNotIn("NQ-RESULT2", codes)
    def test_teacher_can_issue_certificates_only_for_linked_students_and_courses(self):
        teacher = make_user("cert-teacher@example.com", "teacher", "Certificate Teacher")
        course = Course.objects.create(name="Tajweed")
        profile = TeacherProfile.objects.create(user=teacher, active=True)
        profile.courses.add(course)
        linked_student = make_user("cert-linked@example.com", "student", "Linked Student")
        linked = Admission.objects.create(
            user=linked_student, code="NQ-CERTL", course="Tajweed", teacher=teacher.name)
        other_student = make_user("cert-other@example.com", "student", "Other Student")
        other = Admission.objects.create(
            user=other_student, code="NQ-CERTO", course="Tajweed", teacher="Another Teacher")
        client = APIClient()
        client.force_authenticate(teacher)

        allowed = client.post("/api/certs/issue/", {
            "studentId": linked.code, "course": "Tajweed",
        }, format="json")
        self.assertEqual(allowed.status_code, 200)
        self.assertTrue(Cert.objects.filter(student_code=linked.code).exists())

        denied_student = client.post("/api/certs/issue/", {
            "studentId": other.code, "course": "Tajweed",
        }, format="json")
        self.assertEqual(denied_student.status_code, 403)

        denied_course = client.post("/api/certs/issue/", {
            "studentId": linked.code, "course": "Other Course",
        }, format="json")
        self.assertEqual(denied_course.status_code, 403)



class StudentOnboardingTests(TestCase):
    """Registration -> teacher assignment -> first scheduled class."""

    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.parent = make_user("parent@example.com", "parent", "Parent")
        self.student = make_user("student@example.com", "student", "Child", parent=self.parent)
        self.teacher = make_user("teacher@example.com", "teacher", "Teacher One")
        self.course = Course.objects.create(name="Noorani Qaida", fee=40)
        self.profile = TeacherProfile.objects.create(user=self.teacher, active=True)
        self.profile.courses.set([self.course])
        self.adm = Admission.objects.create(
            user=self.student, parent=self.parent, course="noorani qaida")
        self.start = int((timezone.now() + timedelta(days=1)).timestamp() * 1000)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_admin_teacher_field_only_accepts_published_teachers(self):
        res = self.client.post("/api/admissions/save/", {
            "id": self.adm.code, "studentName": "Child", "course": "noorani qaida",
            "teacher": "Teacher One",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.adm.refresh_from_db()
        self.assertEqual(self.adm.teacher, "Teacher One")

        bad = self.client.post("/api/admissions/save/", {
            "id": self.adm.code, "studentName": "Child", "course": "noorani qaida",
            "teacher": "Typo Teacher",
        }, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["error"], "bad_teacher")

    def test_schedule_uses_assigned_teacher_and_keeps_roster_in_sync(self):
        self.adm.teacher = "Teacher One"
        self.adm.save()
        res = self.client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": "Noorani Qaida",
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        lesson = Lesson.objects.get(pk=res.json()["lesson"]["id"].split("-")[1])
        self.assertEqual(lesson.teacher_id, self.teacher.id)
        self.assertEqual(lesson.status, "scheduled")
        self.adm.refresh_from_db()
        self.assertEqual(self.adm.teacher, "Teacher One")

    def test_schedule_rejects_teacher_not_assigned_to_course(self):
        unassigned = make_user(
            "unassigned-course-teacher@example.com", "teacher", "Unassigned Course Teacher")
        TeacherProfile.objects.create(user=unassigned, active=True)
        res = self.client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": "Noorani Qaida",
            "teacher": unassigned.name, "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "teacher_course_mismatch")
        self.assertFalse(Lesson.objects.filter(student_code=self.adm.code).exists())

    def test_schedule_rejects_an_explicit_teacher_with_overlapping_class(self):
        Lesson.objects.create(
            lesson_type="individual", course=self.course.name,
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_code="NQ-OTHER", starts_at=timezone.now() + timedelta(days=1),
            duration_min=45, status="scheduled", room="class-overlap-existing")
        res = self.client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": self.course.name,
            "teacher": self.teacher.name, "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "teacher_busy")
        self.assertEqual(Lesson.objects.filter(student_code=self.adm.code).count(), 0)

    def test_request_lesson_rejects_assigned_teacher_with_overlapping_class(self):
        self.adm.teacher = self.teacher.name
        self.adm.save(update_fields=["teacher"])
        Lesson.objects.create(
            lesson_type="individual", course=self.course.name,
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_code="NQ-OTHER", starts_at=timezone.now() + timedelta(days=1),
            duration_min=45, status="scheduled", room="class-overlap-request")
        parent_client = APIClient()
        parent_client.force_authenticate(self.parent)
        res = parent_client.post("/api/lessons/request_lesson/", {
            "studentId": self.adm.code, "course": self.course.name,
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "teacher_busy")
        self.assertFalse(Lesson.objects.filter(student_code=self.adm.code).exists())

    def test_schedule_without_a_teacher_stays_requested(self):
        res = self.client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": "Course Nobody Teaches",
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["lesson"]["status"], "requested")
        self.assertFalse(Lesson.objects.get(pk=res.json()["lesson"]["id"].split("-")[1]).teacher_id)

    def test_reserve_matches_course_case_insensitively(self):
        parent_client = APIClient()
        parent_client.force_authenticate(self.parent)
        res = parent_client.post("/api/lessons/request_lesson/", {
            "studentId": self.adm.code, "course": "NOORANI QAIDA",
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["lesson"]["teacher"], "Teacher One")
        self.assertEqual(res.json()["lesson"]["status"], "scheduled")

    def test_student_cannot_directly_request_legacy_lesson(self):
        student_client = APIClient()
        student_client.force_authenticate(self.student)
        res = student_client.post("/api/lessons/request_lesson/", {
            "studentId": self.adm.code, "course": "Noorani Qaida",
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 403)

    def test_request_uses_student_assigned_teacher_first(self):
        other = make_user("other@example.com", "teacher", "Other Teacher")
        other_prof = TeacherProfile.objects.create(user=other, active=True)
        other_prof.courses.set([self.course])
        self.adm.teacher = "Other Teacher"
        self.adm.save()
        parent_client = APIClient()
        parent_client.force_authenticate(self.parent)
        res = parent_client.post("/api/lessons/request_lesson/", {
            "studentId": self.adm.code, "course": "Noorani Qaida",
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.json()["lesson"]["teacher"], "Other Teacher")

    def test_confirm_requires_a_real_published_teacher(self):
        lesson = Lesson.objects.create(
            lesson_type="individual", course="Noorani Qaida", student_code=self.adm.code,
            student_uid=self.student.id, starts_at=timezone.now() + timedelta(days=1),
            duration_min=30, status="requested")
        bad = self.client.post("/api/lessons/%d/confirm/" % lesson.pk, {}, format="json")
        self.assertEqual(bad.status_code, 400)
        good = self.client.post("/api/lessons/%d/confirm/" % lesson.pk,
                                {"teacher": "Teacher One"}, format="json")
        self.assertEqual(good.status_code, 200)
        lesson.refresh_from_db()
        self.assertEqual(lesson.teacher_id, self.teacher.id)
        self.assertEqual(lesson.status, "scheduled")


    def test_teacher_cannot_request_class_for_course_outside_profile(self):
        self.adm.teacher = self.teacher.name
        self.adm.save(update_fields=["teacher"])
        teacher_client = APIClient()
        teacher_client.force_authenticate(self.teacher)
        res = teacher_client.post("/api/lessons/request_lesson/", {
            "studentId": self.adm.code, "course": "Other Course",
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "course_mismatch")
        self.assertFalse(Lesson.objects.filter(student_code=self.adm.code).exists())

    def test_teacher_request_lesson_uses_student_identity_and_notifies_family(self):
        self.adm.teacher = self.teacher.name
        self.adm.save(update_fields=["teacher"])
        teacher_client = APIClient()
        teacher_client.force_authenticate(self.teacher)
        res = teacher_client.post("/api/lessons/request_lesson/", {
            "studentId": self.adm.code, "course": self.course.name,
            "startTs": self.start, "durMin": 30,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        lesson = Lesson.objects.get(student_code=self.adm.code)
        self.assertEqual(lesson.student_uid, self.student.id)
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="lesson").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.parent, kind="lesson").exists())


class SignupPackageFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.course = Course.objects.create(name="Noorani Qaida", slug="qaida", fee=20)
        self.pkg = Package.objects.create(name="Starter", slug="starter", price=30, duration_min=30, course=self.course)
        self.teacher = make_user("t@example.com","teacher","Teacher One")
        TeacherProfile.objects.create(user=self.teacher, active=True)
        self.pkg.slots.create(teacher=self.teacher, teacher_name=self.teacher.name, label="Mon", weekday=0, start_time="17:00", duration_min=30, active=True, order=0)

    def test_fixed_package_signup_creates_voucher_and_teacher_notified(self):
        c=APIClient()
        res=c.post("/api/auth/family-signup/", {"kind":"self","name":"Kid","email":"kid@example.com","password":"secret12","course":self.course.name,"package":self.pkg.slug}, format="json")
        self.assertEqual(res.status_code, 200)
        st=res.json()["students"][0]
        self.assertTrue(st["invoiceRef"])
        inv=Invoice.objects.get(ref=st["invoiceRef"])
        self.assertEqual(inv.status, "unpaid")
        self.assertTrue(Notification.objects.filter(user=self.teacher, kind="fee_wait").exists())
        adm=Admission.objects.get(code=st["id"])
        self.assertEqual(adm.package_mode, "fixed")
        self.assertTrue(ClassRequest.objects.filter(admission=adm, package_mode="fixed").exists())

    def test_custom_package_signup_requires_slots_and_no_voucher(self):
        c=APIClient()
        bad=c.post("/api/auth/family-signup/", {"kind":"self","name":"Kid2","email":"kid2@example.com","password":"secret12","course":self.course.name,"customPackage":True,"customSlots":[{"label":"Mon 5pm"}]}, format="json")
        self.assertEqual(bad.status_code, 400)
        now=int(timezone.now().timestamp()*1000)
        slots=[now+36*3600000, now+60*3600000, now+84*3600000]
        ok=c.post("/api/auth/family-signup/", {"kind":"self","name":"Kid3","email":"kid3@example.com","password":"secret12","course":self.course.name,"customPackage":True,"customSlots":[{"startTs":slots[0]},{"startTs":slots[1]},{"startTs":slots[2]}], "durationMin":45}, format="json")
        self.assertEqual(ok.status_code, 200)
        st=ok.json()["students"][0]
        self.assertFalse(st["invoiceRef"])
        adm=Admission.objects.get(code=st["id"])
        self.assertEqual(adm.package_mode, "custom")
        cr=ClassRequest.objects.get(admission=adm)
        self.assertEqual(cr.package_mode, "custom")
        self.assertEqual(cr.slots.count(), 3)
        self.assertEqual(Invoice.objects.filter(student_code=adm.code).count(), 0)

    def test_signup_without_package_defers_selection_to_availability(self):
        c = APIClient()
        res = c.post("/api/auth/family-signup/", {
            "kind": "self", "name": "No Package", "email": "nopkg@example.com",
            "password": "secret12", "course": self.course.name,
        }, format="json")
        self.assertEqual(res.status_code, 200)
        st = res.json()["students"][0]
        self.assertEqual(st["packageMode"], "")
        self.assertFalse(st["invoiceRef"])
        adm = Admission.objects.get(code=st["id"])
        self.assertIsNone(adm.package_id)
        self.assertEqual(adm.package_mode, "")
        self.assertFalse(ClassRequest.objects.filter(admission=adm).exists())
        self.assertFalse(Invoice.objects.filter(student_code=adm.code).exists())

    def test_family_and_add_child_without_package_create_bare_admissions(self):
        c = APIClient()
        res = c.post("/api/auth/family-signup/", {
            "kind": "family", "name": "Parent", "email": "parent-nopkg@example.com",
            "password": "secret12",
            "kids": [{"name": "Kid A", "course": self.course.name, "password": "kid1234"}],
        }, format="json")
        self.assertEqual(res.status_code, 200)
        st = res.json()["students"][0]
        self.assertFalse(st["invoiceRef"])
        adm = Admission.objects.get(code=st["id"])
        self.assertFalse(ClassRequest.objects.filter(admission=adm).exists())

        parent = User.objects.get(email="parent-nopkg@example.com")
        c.force_authenticate(parent)
        add = c.post("/api/auth/add-child/", {
            "name": "Kid B", "course": self.course.name, "password": "kid5678",
        }, format="json")
        self.assertEqual(add.status_code, 200)
        child = add.json()["student"]
        self.assertFalse(child["invoiceRef"])
        child_adm = Admission.objects.get(code=child["id"])
        self.assertEqual(child_adm.package_mode, "")
        self.assertFalse(ClassRequest.objects.filter(admission=child_adm).exists())

    def test_package_can_be_selected_after_registration(self):
        c = APIClient()
        signup = c.post("/api/auth/family-signup/", {
            "kind": "self", "name": "Later Package", "email": "later@example.com",
            "password": "secret12", "course": self.course.name,
        }, format="json")
        self.assertEqual(signup.status_code, 200)
        student = User.objects.get(email="later@example.com")
        c.force_authenticate(student)
        res = c.post("/api/class_requests/", {
            "course": self.course.name, "package": self.pkg.slug,
            "preference": "any", "slots": [],
        }, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.json().get("invoice"))
        adm = Admission.objects.get(code=signup.json()["students"][0]["id"])
        self.assertEqual(adm.package_id, self.pkg.pk)
        self.assertTrue(Invoice.objects.filter(student_code=adm.code, status="unpaid").exists())


    def test_family_signup_rejects_missing_child_name_without_creating_parent(self):
        c = APIClient()
        res = c.post("/api/auth/family-signup/", {
            "kind": "family", "name": "Parent", "email": "invalid-family@example.com",
            "password": "secret12", "kids": [{"name": "   "}],
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "child_name_required")
        self.assertFalse(User.objects.filter(email="invalid-family@example.com").exists())

    def test_family_signup_rejects_more_than_six_children_without_truncating(self):
        c = APIClient()
        res = c.post("/api/auth/family-signup/", {
            "kind": "family", "name": "Parent", "email": "large-family@example.com",
            "password": "secret12", "kids": [{"name": "Child %d" % i} for i in range(7)],
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "too_many_children")
        self.assertFalse(User.objects.filter(email="large-family@example.com").exists())

    def test_add_child_accepts_three_valid_one_off_custom_times(self):
        parent = make_user("parent-times@example.com", "parent", "Parent")
        c = APIClient()
        c.force_authenticate(parent)
        now = int(timezone.now().timestamp() * 1000)
        slots = [{"startTs": now + hours * 3600000} for hours in (36, 60, 84)]
        res = c.post("/api/auth/add-child/", {
            "name": "Timed Child", "password": "kid1234", "course": self.course.name,
            "customPackage": True, "customSlots": slots, "durationMin": 45,
        }, format="json")
        self.assertEqual(res.status_code, 200)
        adm = Admission.objects.get(code=res.json()["student"]["id"])
        self.assertEqual(adm.package_mode, "custom")
        self.assertEqual(ClassRequest.objects.get(admission=adm).slots.count(), 3)

    def test_self_signup_rejects_invalid_email_and_case_variant_duplicate(self):
        c = APIClient()
        invalid = c.post("/api/auth/family-signup/", {
            "kind": "self", "name": "Invalid", "email": "not-an-email",
            "password": "secret12",
        }, format="json")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()["error"], "bad_email")

        make_user("CaseSensitive@example.com", "student", "Existing")
        duplicate = c.post("/api/auth/family-signup/", {
            "kind": "self", "name": "Duplicate", "email": "casesensitive@example.com",
            "password": "secret12",
        }, format="json")
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(duplicate.json()["error"], "email_taken")


class PaymentJoinGateTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com","admin","Admin", is_staff=True)
        self.teacher = make_user("t@example.com","teacher","Teacher")
        self.parent = make_user("p@example.com","parent","Parent")
        self.student = make_user("s@example.com","student","Student", parent=self.parent)
        self.adm = Admission.objects.create(user=self.student, parent=self.parent, code="NQ-PAY01", course="Qaida")
        self.lesson = Lesson.objects.create(title="Qaida", course="Qaida", teacher=self.teacher, teacher_name=self.teacher.name,
            student_code=self.adm.code, student_uid=self.student.id, room="class-temp", starts_at=timezone.now()+timedelta(minutes=5), duration_min=30, status="scheduled")
        self.lesson.room = "class-%d" % self.lesson.id
        self.lesson.save()

    def test_student_mark_attendance_blocked_when_unpaid(self):
        Invoice.objects.create(student=self.student, student_code=self.adm.code, student_uid=self.student.id, title="Fee", amount=30, due_ts=0, status="unpaid")
        c=APIClient(); c.force_authenticate(self.student)
        res=c.post("/api/lessons/mark_attendance/", {"room": self.lesson.room, "role":"student"}, format="json")
        self.assertEqual(res.status_code, 402)
        self.assertEqual(res.json()["error"], "payment_required")

    def test_student_mark_attendance_allowed_after_paid(self):
        Invoice.objects.create(student=self.student, student_code=self.adm.code, student_uid=self.student.id, title="Fee", amount=30, due_ts=0, status="paid")
        c=APIClient(); c.force_authenticate(self.student)
        res=c.post("/api/lessons/mark_attendance/", {"room": self.lesson.room, "role":"student"}, format="json")
        self.assertEqual(res.status_code, 200)


class ClassRequestFlowTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.teacher = make_user("teacher@example.com", "teacher", "Teacher One")
        self.other = make_user("other@example.com", "teacher", "Teacher Two")
        self.waiting = make_user("waiting@example.com", "teacher", "Waiting Teacher")
        self.parent = make_user("parent@example.com", "parent", "Parent")
        self.student = make_user("student@example.com", "student", "Child",
                                 parent=self.parent)
        self.course = Course.objects.create(name="Noorani Qaida")
        self.pkg = Package.objects.create(name="Starter", slug="starter",
                                          price=30, class_len="30 min class",
                                          duration_min=30)
        self.profile = TeacherProfile.objects.create(user=self.teacher, active=True)
        self.profile.courses.set([self.course])
        self.other_profile = TeacherProfile.objects.create(user=self.other, active=True)
        self.other_profile.courses.set([self.course])
        self.adm = Admission.objects.create(
            user=self.student, parent=self.parent, course=self.course.name,
            email=self.parent.email, package=self.pkg)
        base = timezone.now() + timedelta(days=1)
        self.slots = [int((base + timedelta(hours=h)).timestamp() * 1000)
                      for h in (1, 2, 3)]
        self.parent_client = APIClient()
        self.parent_client.force_authenticate(self.parent)
        self.student_client = APIClient()
        self.student_client.force_authenticate(self.student)
        self.teacher_client = APIClient()
        self.teacher_client.force_authenticate(self.teacher)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)

    def make_request(self):
        return self.parent_client.post("/api/class_requests/", {
            "studentId": self.adm.code, "course": self.course.name,
            "package": self.pkg.slug, "preference": "any",
            "note": "Beginner, please be patient",
            "slots": self.slots[:2],
        }, format="json")

    def test_availability_submission_notifies_teacher_without_exposing_candidates(self):
        res = self.make_request()
        self.assertEqual(res.status_code, 201)
        cr = ClassRequest.objects.get(pk=res.json()["request"]["id"].split("-")[1])
        self.assertEqual(cr.status, "open")
        self.assertEqual(cr.duration_min, 30)
        self.assertEqual(cr.slots.count(), 2)
        self.assertEqual(res.json()["request"]["durationMin"], 30)
        self.assertNotIn("interests", res.json()["request"]["slots"][0])
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="availability",
            text__contains=self.student.name).exists())
        self.assertTrue(Notification.objects.filter(
            user=self.admin, kind="availability").exists())

    def test_teacher_interest_notifies_family_without_a_teacher_name(self):
        res = self.make_request()
        cr_id = res.json()["request"]["id"].split("-")[1]
        slot_id = ClassSlot.objects.filter(request_id=cr_id).first().id
        res = self.teacher_client.post(
            "/api/class_requests/%s/interest/" % cr_id,
            {"slotIds": ["S-%d" % slot_id], "note": "Free at this time"},
            format="json")
        self.assertEqual(res.status_code, 200)
        cr = ClassRequest.objects.get(pk=cr_id)
        self.assertTrue(cr.student_notified)
        self.assertTrue(TeacherInterest.objects.filter(
            slot_id=slot_id, teacher=self.teacher).exists())
        note = Notification.objects.filter(user=self.student, kind="availability").last()
        self.assertIsNotNone(note)
        self.assertNotIn(self.teacher.name, note.text)
        self.assertTrue(Notification.objects.filter(
            user=self.admin, text__contains=self.teacher.name).exists())

    def test_confirm_then_assign_creates_a_lesson_in_both_panels(self):
        cr_id = self.make_request().json()["request"]["id"].split("-")[1]
        slot_id = ClassSlot.objects.filter(request_id=cr_id).first().id
        self.teacher_client.post("/api/class_requests/%s/interest/" % cr_id,
                                 {"slotIds": [slot_id]}, format="json")
        confirm = self.parent_client.post(
            "/api/class_requests/%s/confirm_slot/" % cr_id,
            {"slotId": "S-%d" % slot_id}, format="json")
        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(confirm.json()["request"]["status"], "ready")
        assign = self.admin_client.post(
            "/api/class_requests/%s/assign/" % cr_id,
            {"teacher": self.teacher.name}, format="json")
        self.assertEqual(assign.status_code, 201)
        lesson_id = assign.json()["lesson"]["id"].split("-")[1]
        lesson = Lesson.objects.get(pk=lesson_id)
        self.assertEqual(lesson.teacher_id, self.teacher.id)
        self.assertEqual(lesson.student_uid, self.student.id)
        self.assertEqual(lesson.duration_min, 30)
        self.assertEqual(lesson.status, "scheduled")
        self.assertTrue(lesson.room.startswith("class-"))
        cr = ClassRequest.objects.get(pk=cr_id)
        self.assertEqual(cr.status, "scheduled")
        self.assertEqual(cr.lesson_id, lesson.id)
        self.assertEqual(cr.slots.count(), 0)
        self.assertEqual(assign.json()["request"]["slots"], [])
        self.assertTrue(assign.json()["request"]["timetable"])
        self.adm.refresh_from_db()
        self.assertEqual(self.adm.teacher, self.teacher.name)
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="lesson").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="lesson").exists())
        student_view = APIClient()
        student_view.force_authenticate(self.student)
        teacher_view = APIClient()
        teacher_view.force_authenticate(self.teacher)
        self.assertIn(lesson_id,
                      [x["id"].split("-")[1] for x in
                       student_view.get("/api/lessons/").json()["lessons"]])
        self.assertIn(lesson_id,
                      [x["id"].split("-")[1] for x in
                       teacher_view.get("/api/lessons/").json()["lessons"]])

    def test_cancelled_lesson_is_not_reported_as_finalized_availability(self):
        cr_id = self.make_request().json()["request"]["id"].split("-")[1]
        slot_id = ClassSlot.objects.filter(request_id=cr_id).first().id
        self.teacher_client.post(
            "/api/class_requests/%s/interest/" % cr_id,
            {"slotIds": [slot_id]}, format="json")
        self.parent_client.post(
            "/api/class_requests/%s/confirm_slot/" % cr_id,
            {"slotId": "S-%d" % slot_id}, format="json")
        assign = self.admin_client.post(
            "/api/class_requests/%s/assign/" % cr_id,
            {"teacher": self.teacher.name}, format="json")
        lesson_id = assign.json()["lesson"]["id"].split("-")[1]
        Lesson.objects.filter(pk=lesson_id).update(status="cancelled")

        row = next((x for x in
                    self.admin_client.get("/api/class_requests/").json()["requests"]
                    if x["id"] == "CR-%s" % cr_id), None)
        self.assertIsNotNone(row)
        self.assertEqual(row["lessonStatus"], "cancelled")
        self.assertFalse(row["finalized"])
        self.assertEqual(row["timetable"], [])

    def test_unpublished_teacher_cannot_show_interest(self):
        cr_id = self.make_request().json()["request"]["id"].split("-")[1]
        client = APIClient()
        client.force_authenticate(self.waiting)
        res = client.post("/api/class_requests/%s/interest/" % cr_id,
                          {"slotIds": [1]}, format="json")
        self.assertIn(res.status_code, (403, 404))
        self.assertFalse(TeacherInterest.objects.filter(teacher=self.waiting).exists())

    def test_other_family_cannot_see_the_request(self):
        cr_id = self.make_request().json()["request"]["id"].split("-")[1]
        other_parent = make_user("otherparent@example.com", "parent", "Other Parent")
        client = APIClient()
        client.force_authenticate(other_parent)
        self.assertEqual(client.get("/api/class_requests/%s/" % cr_id).status_code, 404)
        self.assertEqual(client.get("/api/class_requests/").json()["requests"], [])

    def test_admin_can_assign_an_interested_or_uninterested_teacher(self):
        cr_id = self.make_request().json()["request"]["id"].split("-")[1]
        slot_id = ClassSlot.objects.filter(request_id=cr_id).first().id
        res = self.admin_client.post("/api/class_requests/%s/assign/" % cr_id, {
            "slotId": slot_id, "teacher": self.other.name,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        lesson = Lesson.objects.get(pk=res.json()["lesson"]["id"].split("-")[1])
        self.assertEqual(lesson.teacher_id, self.other.id)

    def test_string_false_does_not_force_assignment_over_teacher_conflict(self):
        cr_id = self.make_request().json()["request"]["id"].split("-")[1]
        slot = ClassSlot.objects.filter(request_id=cr_id).order_by("rank").first()
        Lesson.objects.create(
            lesson_type="individual", course=self.course.name, teacher=self.teacher,
            teacher_name=self.teacher.name, student_code=self.adm.code,
            student_uid=self.student.id, admission=self.adm,
            starts_at=timezone.now() + timedelta(days=1, hours=1),
            duration_min=30, status="scheduled",
        )
        res = self.admin_client.post("/api/class_requests/%s/assign/" % cr_id, {
            "teacher": self.teacher.name, "slotId": slot.pk, "force": "false",
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "teacher_busy")
        self.assertFalse(ClassRequest.objects.get(pk=cr_id).lesson_id)

    def test_admin_cannot_create_assignment_with_past_start_timestamp(self):
        cr = ClassRequest.objects.create(
            student=self.student, admission=self.adm, course=self.course.name,
            duration_min=30, package_mode="custom", status="open",
        )
        past = int((timezone.now() - timedelta(days=1)).timestamp() * 1000)
        res = self.admin_client.post("/api/class_requests/%s/assign/" % cr.pk, {
            "teacher": self.teacher.name, "startTs": past,
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "bad_time")
        self.assertEqual(cr.slots.count(), 0)
        self.assertFalse(Lesson.objects.filter(series_key="CR-%d" % cr.pk).exists())

    def test_new_request_is_not_created_while_teacher_approval_is_pending(self):
        first = self.make_request()
        cr_id = first.json()["request"]["id"].split("-")[1]
        proposed = self.admin_client.post(
            "/api/class_requests/%s/assign/" % cr_id,
            {"teacher": self.teacher.name}, format="json")
        self.assertEqual(proposed.status_code, 200)
        self.assertEqual(proposed.json()["request"]["status"], "awaiting_student_approval")

        duplicate = self.make_request()
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.json()["existing"])
        self.assertEqual(ClassRequest.objects.filter(admission=self.adm).count(), 1)

    def test_expired_pending_request_does_not_block_a_new_request(self):
        stale = ClassRequest.objects.create(
            student=self.student, admission=self.adm, course=self.course.name,
            duration_min=30, status="awaiting_student_approval",
            expires_at=timezone.now() - timedelta(hours=1),
        )
        res = self.make_request()
        self.assertEqual(res.status_code, 201)
        stale.refresh_from_db()
        self.assertEqual(stale.status, "expired")
        self.assertEqual(ClassRequest.objects.filter(admission=self.adm).count(), 2)

    def test_two_or_three_slots_are_required(self):
        res = self.parent_client.post("/api/class_requests/", {
            "studentId": self.adm.code, "package": self.pkg.slug,
            "slots": self.slots[:1],
        }, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["error"], "need_two_or_three_slots")

    def test_direct_schedule_uses_package_duration_without_override(self):
        long_pkg = Package.objects.create(
            name="Long Session", slug="long-session", price=50, duration_min=45)
        self.adm.package = long_pkg
        self.adm.save(update_fields=["package"])
        res = self.admin_client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": self.course.name,
            "startTs": self.slots[0],
        }, format="json")
        self.assertEqual(res.status_code, 201)
        lesson = Lesson.objects.get(pk=res.json()["lesson"]["id"].split("-")[1])
        self.assertEqual(lesson.duration_min, 45)

    def test_custom_60_minute_package_uses_80_dollar_voucher(self):
        client = APIClient()
        client.force_authenticate(self.parent)
        res = client.post("/api/class_requests/", {
            "studentId": self.adm.code, "course": self.course.name,
            "package": "custom", "durationMin": 60,
            "slots": [{"weekday": 0, "startTime": "17:00", "durationMin": 60}],
        }, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["request"]["durationMin"], 60)
        cr_id = res.json()["request"]["id"].split("-")[1]
        self.admin_client.post("/api/class_requests/%s/assign/" % cr_id,
                               {"teacher": self.teacher.name}, format="json")
        self.student_client.post("/api/class_requests/%s/confirm_teacher/" % cr_id,
                                 {"approve": True}, format="json")
        inv = Invoice.objects.filter(student_code=self.adm.code,
                                     note__contains="nq-custom:CR-%s" % cr_id).first()
        self.assertIsNotNone(inv)
        self.assertEqual(inv.amount, 80)

    def test_custom_days_and_times_make_three_recurring_options(self):
        client = APIClient()
        client.force_authenticate(self.parent)
        # Two days and three times = three options, each repeating on both days.
        slots = [{"weekdays": [0, 1], "startTime": t, "durationMin": 30}
                 for t in ("16:00", "17:00", "18:00")]
        res = client.post("/api/class_requests/", {
            "studentId": self.adm.code, "course": self.course.name,
            "package": "custom", "durationMin": 30, "slots": slots,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        request = res.json()["request"]
        self.assertEqual(len(request["timetable"]), 3)
        self.assertEqual([s["weekdays"] for s in request["timetable"]],
                         [[0, 1], [0, 1], [0, 1]])
        cr_id = request["id"].split("-")[1]
        slots = list(ClassSlot.objects.filter(request_id=cr_id).order_by("rank", "id"))
        self.assertEqual(len(slots), 3)
        self.assertTrue(all(list(s.weekdays) == [0, 1] for s in slots))

    def test_custom_schedule_repeats_only_the_chosen_time(self):
        client = APIClient()
        client.force_authenticate(self.parent)
        slots = [{"weekdays": [0, 1], "startTime": t, "durationMin": 30}
                 for t in ("16:00", "17:00")]
        res = client.post("/api/class_requests/", {
            "studentId": self.adm.code, "course": self.course.name,
            "package": "custom", "durationMin": 30, "slots": slots,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        cr_id = res.json()["request"]["id"].split("-")[1]
        chosen = ClassSlot.objects.filter(request_id=cr_id).order_by("rank", "id")[1]
        assigned = self.admin_client.post(
            "/api/class_requests/%s/assign/" % cr_id,
            {"teacher": self.teacher.name, "slotId": "S-%d" % chosen.pk}, format="json")
        self.assertEqual(assigned.status_code, 201)

        lessons = Lesson.objects.filter(series_key="CR-%s" % cr_id)
        self.assertTrue(lessons.exists())
        self.assertTrue(all(x.starts_at.hour == 17 for x in lessons))
        cr = ClassRequest.objects.get(pk=int(cr_id))
        self.assertEqual(len(cr.timetable), 1)
        self.assertEqual(cr.timetable[0]["startTime"], "17:00")

    def test_custom_teacher_approval_locks_and_publishes_timetable(self):
        res = self.parent_client.post("/api/class_requests/", {
            "studentId": self.adm.code, "course": self.course.name,
            "package": "custom",
            "slots": [{"weekday": 0, "startTime": "17:00", "durationMin": 30}],
        }, format="json")
        self.assertEqual(res.status_code, 201)
        cr_id = res.json()["request"]["id"].split("-")[1]
        proposed = self.admin_client.post(
            "/api/class_requests/%s/assign/" % cr_id,
            {"teacher": self.teacher.name}, format="json")
        self.assertEqual(proposed.status_code, 200)
        self.assertEqual(proposed.json()["request"]["status"], "awaiting_student_approval")
        approved = self.student_client.post(
            "/api/class_requests/%s/confirm_teacher/" % cr_id,
            {"approve": True}, format="json")
        self.assertEqual(approved.status_code, 200)
        self.assertFalse(approved.json()["request"]["canEditSchedule"])
        cr = ClassRequest.objects.get(pk=cr_id)
        self.assertEqual(cr.status, "scheduled")
        self.assertEqual(cr.slots.count(), 0)
        self.assertEqual(approved.json()["request"]["slots"], [])
        self.assertTrue(approved.json()["request"]["timetable"])
        self.assertIsNotNone(cr.lock_until)
        self.assertGreater(cr.lock_until, timezone.now())
        self.assertTrue(Lesson.objects.filter(series_key="CR-%s" % cr_id).exists())
        self.assertTrue(Invoice.objects.filter(
            student_code=self.adm.code, note__contains="nq-custom:CR-%s" % cr_id).exists())


class CertMineTests(TestCase):
    def setUp(self):
        self.parent = make_user("p@example.com", "parent", "Parent")
        self.student = make_user("s@example.com", "student", "Student", parent=self.parent)
        self.other = make_user("o@example.com", "parent", "Other")
        self.adm = Admission.objects.create(user=self.student, parent=self.parent, code="NQ-CERT01")
        Cert.objects.create(user=self.student, student_code=self.adm.code, student_name="Student",
                            course="Noorani Qaida", teacher="Teacher", note="Done")

    def test_student_and_parent_can_list_own_certs(self):
        c = APIClient(); c.force_authenticate(self.student)
        res = c.get("/api/certs/mine/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()["certs"]), 1)
        c2 = APIClient(); c2.force_authenticate(self.parent)
        self.assertEqual(len(c2.get("/api/certs/mine/").json()["certs"]), 1)
        c3 = APIClient(); c3.force_authenticate(self.other)
        self.assertEqual(len(c3.get("/api/certs/mine/").json()["certs"]), 0)


class LessonPermissionTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.teacher = make_user("teacher@example.com", "teacher", "Teacher One")
        self.other = make_user("other@example.com", "teacher", "Teacher Two")
        self.parent = make_user("parent@example.com", "parent", "Parent")
        self.course = Course.objects.create(name="Noorani Qaida")
        self.teacher_profile = TeacherProfile.objects.create(user=self.teacher, active=True)
        self.teacher_profile.courses.add(self.course)
        self.adm = Admission.objects.create(user=self.parent, code="NQ-TEST01",
                                            email=self.parent.email, course=self.course.name)
        self.client = APIClient()

    def make_lesson(self, status="scheduled", when=None, teacher=None):
        lesson = Lesson.objects.create(
            title="Qaida", course="Noorani Qaida", teacher=teacher or self.teacher,
            teacher_name=(teacher or self.teacher).name, student_code=self.adm.code,
            starts_at=when or timezone.now() + timedelta(days=2),
            duration_min=30, status=status, room="class-temp",
        )
        lesson.room = "class-%d" % lesson.pk
        lesson.save()
        return lesson

    def test_scheduled_class_starts_at_its_time_without_teacher_action(self):
        lesson = self.make_lesson(status="scheduled", when=timezone.now() - timedelta(minutes=1))
        self.client.force_authenticate(self.teacher)
        response = self.client.get("/api/lessons/")
        self.assertEqual(response.status_code, 200)
        lesson.refresh_from_db()
        self.assertEqual(lesson.status, "live")

    def test_live_class_ends_at_its_scheduled_end_without_teacher_report(self):
        lesson = self.make_lesson(status="live", when=timezone.now() - timedelta(hours=3))
        self.client.force_authenticate(self.teacher)
        response = self.client.get("/api/lessons/")
        self.assertEqual(response.status_code, 200)
        lesson.refresh_from_db()
        self.assertEqual(lesson.status, "ended")
        self.assertEqual(lesson.progress_report, "")
        self.assertEqual(lesson.homework_detail, "")

    def test_only_owner_or_admin_can_edit(self):
        lesson = self.make_lesson()
        self.client.force_authenticate(self.other)
        res = self.client.patch("/api/lessons/%d/" % lesson.pk, {"title": "Hacked"},
                                format="json")
        self.assertEqual(res.status_code, 403)

        self.client.force_authenticate(self.parent)
        res = self.client.patch("/api/lessons/%d/" % lesson.pk, {"title": "Hacked"},
                                format="json")
        self.assertEqual(res.status_code, 403)

        self.client.force_authenticate(self.teacher)
        res = self.client.patch("/api/lessons/%d/" % lesson.pk, {"title": "Updated"},
                                format="json")
        self.assertEqual(res.status_code, 200)

        self.client.force_authenticate(self.admin)
        res = self.client.delete("/api/lessons/%d/" % lesson.pk)
        self.assertEqual(res.status_code, 204)

    def test_cancelled_lesson_cannot_be_confirmed_again(self):
        lesson = self.make_lesson(status="cancelled")
        self.client.force_authenticate(self.admin)
        response = self.client.post("/api/lessons/%d/confirm/" % lesson.pk, {}, format="json")
        self.assertEqual(response.status_code, 400)
        lesson.refresh_from_db()
        self.assertEqual(lesson.status, "cancelled")

    def test_confirm_rejects_teacher_with_overlapping_class(self):
        requested = self.make_lesson(status="requested", teacher=None)
        requested.teacher_name = ""
        requested.save(update_fields=["teacher_name"])
        existing = self.make_lesson(status="scheduled", teacher=self.teacher)
        existing.starts_at = requested.starts_at + timedelta(minutes=10)
        existing.save(update_fields=["starts_at"])
        self.client.force_authenticate(self.admin)
        response = self.client.post("/api/lessons/%d/confirm/" % requested.pk,
                                    {"teacher": self.teacher.name}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "teacher_busy")
        requested.refresh_from_db()
        self.assertEqual(requested.status, "requested")

    def test_group_enrollment_closes_before_class_starts(self):
        group = self.make_lesson()
        group.lesson_type = "group"
        group.seats = 5
        group.starts_at = timezone.now() + timedelta(minutes=5)
        group.save(update_fields=["lesson_type", "seats", "starts_at"])
        self.client.force_authenticate(self.parent)
        response = self.client.post("/api/lessons/%d/join_group/" % group.pk,
                                    {"studentId": self.adm.code}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "not_open")
        group.refresh_from_db()
        self.assertEqual(group.roster, [])

    def test_group_member_cannot_leave_after_class_opens(self):
        group = self.make_lesson()
        group.lesson_type = "group"
        group.seats = 5
        group.roster = [{"studentId": self.adm.code, "studentUid": "u-%d" % self.parent.id}]
        group.starts_at = timezone.now() + timedelta(minutes=5)
        group.save(update_fields=["lesson_type", "seats", "roster", "starts_at"])
        self.client.force_authenticate(self.parent)
        response = self.client.post("/api/lessons/%d/leave_group/" % group.pk,
                                    {"studentId": self.adm.code}, format="json")
        self.assertEqual(response.status_code, 400)
        group.refresh_from_db()
        self.assertEqual(len(group.roster), 1)

    def test_group_cancellation_notifies_each_enrolled_family(self):
        child = make_user("group-cancel-child@example.com", "student",
                          "Group Child", parent=self.parent)
        child_adm = Admission.objects.create(
            user=child, parent=self.parent, code="NQ-GCANCEL", course=self.course.name)
        group = self.make_lesson()
        group.lesson_type = "group"
        group.student_code = ""
        group.student_uid = None
        group.roster = [{"studentId": child_adm.code,
                         "studentUid": "u-%d" % child.id, "name": child.name}]
        group.save(update_fields=["lesson_type", "student_code", "student_uid", "roster"])
        self.client.force_authenticate(self.admin)
        response = self.client.post("/api/lessons/%d/cancel/" % group.pk, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Notification.objects.filter(
            user=child, kind="lesson", text__contains="cancelled").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.parent, kind="lesson", text__contains="cancelled").exists())

    def test_unconfirmed_lesson_request_cannot_be_marked_live_by_attendance(self):
        lesson = self.make_lesson(status="requested", when=timezone.now())
        lesson.student_uid = self.parent.id
        lesson.save(update_fields=["student_uid"])
        self.client.force_authenticate(self.parent)
        response = self.client.post("/api/lessons/mark_attendance/",
                                    {"room": lesson.room}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["matched"])
        lesson.refresh_from_db()
        self.assertEqual(lesson.status, "requested")
        self.adm.refresh_from_db()
        self.assertEqual(self.adm.attendance, 0)

    def test_student_attendance_is_counted_only_once_per_lesson(self):
        child = make_user("attendance-once-child@example.com", "student",
                          "Attendance Child", parent=self.parent)
        admission = Admission.objects.create(
            user=child, parent=self.parent, code="NQ-ATTENDONCE",
            course=self.course.name)
        lesson = Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_code=admission.code, student_uid=child.id,
            starts_at=timezone.now(), duration_min=30, status="scheduled",
            room="class-attendance-once")
        student_client = APIClient()
        student_client.force_authenticate(child)
        payload = {"room": lesson.room}
        first = student_client.post("/api/lessons/mark_attendance/", payload, format="json")
        second = student_client.post("/api/lessons/mark_attendance/", payload, format="json")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        admission.refresh_from_db()
        self.assertEqual(admission.attendance, 1)

    def test_open_lesson_cannot_be_edited_or_deleted(self):
        lesson = self.make_lesson(status="live", when=timezone.now())
        self.client.force_authenticate(self.teacher)
        res = self.client.patch("/api/lessons/%d/" % lesson.pk, {"title": "Changed"},
                                format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.delete("/api/lessons/%d/" % lesson.pk)
        self.assertEqual(res.status_code, 400)

    def test_student_cannot_create_join_or_cancel_lessons(self):
        student = make_user("student@example.com", "student", "Child", parent=self.parent)
        self.adm.user = student
        self.adm.save(update_fields=["user"])
        self.client.force_authenticate(student)
        create = self.client.post("/api/lessons/", {
            "course": "Noorani Qaida", "student_code": self.adm.code,
            "starts_at": timezone.now() + timedelta(days=1), "duration_min": 30,
        }, format="json")
        self.assertEqual(create.status_code, 403)
        schedule = self.client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": "Noorani Qaida",
            "startTs": int((timezone.now() + timedelta(days=1)).timestamp() * 1000),
        }, format="json")
        self.assertEqual(schedule.status_code, 403)
        group = self.make_lesson()
        group.lesson_type = "group"
        group.seats = 5
        group.status = "scheduled"
        group.save()
        self.assertEqual(self.client.post("/api/lessons/%d/join_group/" % group.pk,
                                          {"studentId": self.adm.code}, format="json").status_code, 403)
        own = self.make_lesson()
        own.student_uid = student.id
        own.save(update_fields=["student_uid"])
        self.assertEqual(self.client.post("/api/lessons/%d/cancel/" % own.pk).status_code, 403)


    def test_group_payment_gate_ignores_unrelated_classmates_unpaid_invoices(self):
        own_child = make_user(
            "group-own-child@example.com", "student", "Own Child", parent=self.parent)
        other_parent = make_user("group-other-parent@example.com", "parent", "Other Parent")
        other_child = make_user(
            "group-other-child@example.com", "student", "Other Child", parent=other_parent)
        own_adm = Admission.objects.create(
            user=own_child, parent=self.parent, code="NQ-GPAY1",
            course=self.course.name)
        other_adm = Admission.objects.create(
            user=other_child, parent=other_parent, code="NQ-GPAY2",
            course=self.course.name)
        lesson = Lesson.objects.create(
            lesson_type="group", teacher=self.teacher, teacher_name=self.teacher.name,
            course=self.course.name, roster=[
                {"studentId": own_adm.code, "studentUid": "u-%d" % own_child.id},
                {"studentId": other_adm.code, "studentUid": "u-%d" % other_child.id},
            ], starts_at=timezone.now(), duration_min=30,
            status="scheduled", room="class-group-payment")
        Invoice.objects.create(
            student=other_child, student_code=other_adm.code,
            title="Other student's fee", amount=20, status="unpaid")
        self.assertTrue(user_can_join_lesson(self.parent, lesson))

        Invoice.objects.create(
            student=own_child, student_code=own_adm.code,
            title="Own child's fee", amount=20, status="unpaid")
        self.assertFalse(user_can_join_lesson(self.parent, lesson))

    def test_parent_can_access_legacy_lesson_linked_only_by_child_user_id(self):
        child = make_user("legacy-child@example.com", "student", "Legacy Child",
                          parent=self.parent)
        lesson = Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_uid=child.id, student_code="", starts_at=timezone.now(),
            duration_min=30, status="scheduled", room="class-legacy-child")
        self.client.force_authenticate(self.parent)

        listing = self.client.get("/api/lessons/")
        self.assertTrue(any(row["id"] == "L-%d" % lesson.id
                            for row in listing.json()["lessons"]))
        self.assertTrue(user_can_join_lesson(self.parent, lesson))
        attendance = self.client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room, "role": "observer",
        }, format="json")
        self.assertEqual(attendance.status_code, 200)
        self.assertTrue(attendance.json()["matched"])

    def test_parent_sees_all_open_group_classes_not_only_the_first(self):
        lessons = [
            Lesson.objects.create(
                lesson_type="group", title="Open group %d" % n,
                course=self.course.name, teacher=self.teacher,
                starts_at=timezone.now() + timedelta(days=n),
                duration_min=30, status="scheduled", room="class-open-group-%d" % n)
            for n in range(1, 4)
        ]
        self.client.force_authenticate(self.parent)
        response = self.client.get("/api/lessons/")
        self.assertEqual(response.status_code, 200)
        visible = {row["id"] for row in response.json()["lessons"]}
        self.assertTrue(all("L-%d" % lesson.id in visible for lesson in lessons))

    def test_parent_observes_group_without_marking_attendance_for_a_child(self):
        child_one = make_user("attend-child-one@example.com", "student",
                              "Child One", parent=self.parent)
        child_two = make_user("attend-child-two@example.com", "student",
                              "Child Two", parent=self.parent)
        adm_one = Admission.objects.create(user=child_one, parent=self.parent,
            code="NQ-ATTEND1", course=self.course.name)
        adm_two = Admission.objects.create(user=child_two, parent=self.parent,
            code="NQ-ATTEND2", course=self.course.name)
        lesson = Lesson.objects.create(
            lesson_type="group", teacher=self.teacher, teacher_name=self.teacher.name,
            course=self.course.name, roster=[
                {"studentId": adm_one.code, "studentUid": "u-%d" % child_one.id},
                {"studentId": adm_two.code, "studentUid": "u-%d" % child_two.id},
            ], starts_at=timezone.now(), duration_min=30,
            status="scheduled", room="class-group-attendance-selection")
        self.client.force_authenticate(self.parent)
        observed = self.client.post("/api/lessons/mark_attendance/",
            {"room": lesson.room, "studentId": adm_two.code}, format="json")
        self.assertEqual(observed.status_code, 200)
        lesson.refresh_from_db()
        self.assertEqual(lesson.attended, {})
        student_client = APIClient()
        student_client.force_authenticate(child_two)
        joined = student_client.post("/api/lessons/mark_attendance/",
            {"room": lesson.room}, format="json")
        self.assertEqual(joined.status_code, 200)
        lesson.refresh_from_db()
        self.assertEqual(lesson.attended, {adm_two.code: 1})
        adm_one.refresh_from_db()
        adm_two.refresh_from_db()
        self.assertEqual(adm_one.attendance, 0)
        self.assertEqual(adm_two.attendance, 1)

    def test_parent_must_select_child_when_multiple_siblings_share_group(self):
        child_one = make_user("attend-ambig-one@example.com", "student",
                              "Child One", parent=self.parent)
        child_two = make_user("attend-ambig-two@example.com", "student",
                              "Child Two", parent=self.parent)
        adm_one = Admission.objects.create(
            user=child_one, parent=self.parent, code="NQ-AMBIG1",
            course=self.course.name)
        adm_two = Admission.objects.create(
            user=child_two, parent=self.parent, code="NQ-AMBIG2",
            course=self.course.name)
        lesson = Lesson.objects.create(
            lesson_type="group", teacher=self.teacher, teacher_name=self.teacher.name,
            course=self.course.name, roster=[
                {"studentId": adm_one.code, "studentUid": "u-%d" % child_one.id},
                {"studentId": adm_two.code, "studentUid": "u-%d" % child_two.id},
            ], starts_at=timezone.now(), duration_min=30,
            status="scheduled", room="class-group-attendance-ambiguous")
        self.client.force_authenticate(self.parent)
        response = self.client.post("/api/lessons/mark_attendance/",
                                    {"room": lesson.room}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["matched"])
        lesson.refresh_from_db()
        self.assertEqual(lesson.attended, {})

    def test_parent_cannot_join_group_class_for_different_course(self):
        other_student = make_user("group-other@example.com", "student", "Other Child",
                                   parent=self.parent)
        other_admission = Admission.objects.create(
            user=other_student, parent=self.parent, code="NQ-GROUPOTHER",
            course="Tajweed")
        group = self.make_lesson()
        group.lesson_type = "group"
        group.seats = 5
        group.save(update_fields=["lesson_type", "seats"])
        self.client.force_authenticate(self.parent)
        response = self.client.post(
            "/api/lessons/%d/join_group/" % group.pk,
            {"studentId": other_admission.code}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "course_mismatch")
        group.refresh_from_db()
        self.assertEqual(group.roster, [])

    def test_unpaid_sibling_invoice_does_not_block_other_child_attendance(self):
        child_one = make_user(
            "multi-child-one@example.com", "student", "Child One", parent=self.parent)
        child_two = make_user(
            "multi-child-two@example.com", "student", "Child Two", parent=self.parent)
        adm_one = Admission.objects.create(
            user=child_one, parent=self.parent, code="NQ-MULTI1",
            course=self.course.name)
        adm_two = Admission.objects.create(
            user=child_two, parent=self.parent, code="NQ-MULTI2",
            course=self.course.name)
        Invoice.objects.create(
            student=child_two, student_code=adm_two.code,
            title="Sibling fee", amount=20, status="unpaid")
        lesson = Lesson.objects.create(
            teacher=self.teacher, course=self.course.name,
            student_code=adm_one.code, student_uid=child_one.id,
            starts_at=timezone.now(), duration_min=30,
            status="scheduled", room="class-multi-child")
        student_client = APIClient()
        student_client.force_authenticate(child_one)
        allowed = student_client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room,
        }, format="json")
        self.assertEqual(allowed.status_code, 200)
        self.assertTrue(allowed.json()["matched"])

        Invoice.objects.create(
            student=child_one, student_code=adm_one.code,
            title="Child one fee", amount=20, status="unpaid")
        blocked = student_client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room,
        }, format="json")
        self.assertEqual(blocked.status_code, 402)
        self.assertEqual(blocked.json()["error"], "payment_required")

    def test_attendance_role_is_derived_from_token_not_request_body(self):
        lesson = self.make_lesson(when=timezone.now())
        Invoice.objects.create(
            student=self.parent, student_code=self.adm.code,
            title="Unpaid class fee", amount=10, status="unpaid")

        self.client.force_authenticate(self.other)
        stranger = self.client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room, "role": "observer",
        }, format="json")
        self.assertEqual(stranger.status_code, 403)

        self.client.force_authenticate(self.parent)
        spoofed = self.client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room, "role": "teacher",
        }, format="json")
        self.assertEqual(spoofed.status_code, 200)
        self.assertTrue(spoofed.json()["matched"])
        self.assertFalse(user_can_join_lesson(self.parent, lesson))
        lesson.refresh_from_db()
        self.assertEqual(lesson.attended, {})


    def test_legacy_teacher_name_keeps_existing_lessons_accessible_after_rename(self):
        self.teacher_profile.name = "Legacy Teacher Name"
        self.teacher_profile.save(update_fields=["name"])
        lesson = Lesson.objects.create(
            teacher=None, teacher_name="Legacy Teacher Name",
            student_code=self.adm.code, starts_at=timezone.now() + timedelta(days=1),
            duration_min=30, status="scheduled", room="class-legacy-teacher")
        self.client.force_authenticate(self.teacher)

        lessons = self.client.get("/api/lessons/")
        self.assertEqual(lessons.status_code, 200)
        self.assertTrue(any(row["id"] == "L-%d" % lesson.id
                            for row in lessons.json()["lessons"]))
        admissions = self.client.get("/api/admissions/")
        self.assertEqual(admissions.status_code, 200)
        self.assertIn(self.adm.code, [row["id"] for row in admissions.json()["regs"]])
        self.assertTrue(user_can_join_lesson(self.teacher, lesson))

    def test_teacher_must_use_validated_schedule_action_for_new_lessons(self):
        before = Lesson.objects.count()
        self.client.force_authenticate(self.teacher)
        response = self.client.post("/api/lessons/", {
            "lesson_type": "group", "course": "Noorani Qaida",
            "teacher_name": self.teacher.name,
            "roster": [{"studentId": "NQ-UNRELATED", "studentUid": "u-999"}],
            "status": "scheduled",
        }, format="json")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()["error"], "use_schedule_endpoint")
        self.assertEqual(Lesson.objects.count(), before)

    def test_teacher_can_schedule_only_a_linked_student(self):
        self.adm.teacher = self.teacher.name
        self.adm.save(update_fields=["teacher"])
        self.client.force_authenticate(self.teacher)
        start = int((timezone.now() + timedelta(days=1)).timestamp() * 1000)

        allowed = self.client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": "Noorani Qaida", "startTs": start,
        }, format="json")
        self.assertEqual(allowed.status_code, 201)
        lesson = Lesson.objects.get(student_code=self.adm.code)
        self.assertEqual(lesson.teacher_id, self.teacher.id)
        self.assertEqual(lesson.student_uid, self.adm.user_id)

        unrelated = Admission.objects.create(
            user=self.other, code="NQ-OTHER1", course="Noorani Qaida")
        denied = self.client.post("/api/lessons/schedule/", {
            "studentId": unrelated.code, "course": "Noorani Qaida",
            "startTs": start + 3600000,
        }, format="json")
        self.assertEqual(denied.status_code, 403)

    def test_teacher_cannot_confirm_another_teachers_lesson(self):
        lesson = self.make_lesson(status="requested", teacher=None)
        lesson.teacher_name = ""
        lesson.save(update_fields=["teacher_name"])
        self.client.force_authenticate(self.other)
        denied = self.client.post("/api/lessons/%d/confirm/" % lesson.pk, {}, format="json")
        self.assertEqual(denied.status_code, 403)

        self.adm.teacher = self.teacher.name
        self.adm.save(update_fields=["teacher"])
        self.client.force_authenticate(self.teacher)
        allowed = self.client.post("/api/lessons/%d/confirm/" % lesson.pk, {}, format="json")
        self.assertEqual(allowed.status_code, 200)
        lesson.refresh_from_db()
        self.assertEqual(lesson.teacher_id, self.teacher.id)

    def test_teacher_can_issue_certificates_only_for_linked_students(self):
        self.adm.teacher = self.teacher.name
        self.adm.save(update_fields=["teacher"])
        unrelated = Admission.objects.create(
            user=self.other, code="NQ-CERTX1", course="Noorani Qaida")
        self.client.force_authenticate(self.teacher)
        denied = self.client.post("/api/certs/issue/", {
            "studentId": unrelated.code, "course": "Noorani Qaida",
        }, format="json")
        self.assertEqual(denied.status_code, 403)
        allowed = self.client.post("/api/certs/issue/", {
            "studentId": self.adm.code, "course": "Noorani Qaida",
        }, format="json")
        self.assertEqual(allowed.status_code, 200)


class AdmissionPrivacyTests(TestCase):
    def setUp(self):
        self.parent = make_user("p@example.com", "parent", "Parent")
        self.other = make_user("o@example.com", "parent", "Other")
        self.adm = Admission.objects.create(user=self.parent, code="NQ-TEST02",
                                            email=self.parent.email, sabaq="Surah 1")
        self.client = APIClient()

    def test_guest_lookup_is_rejected(self):
        self.assertEqual(self.client.get("/api/admissions/mine/?phone=%s" %
                                         self.parent.phone).status_code, 401)
        self.assertEqual(self.client.get("/api/admissions/progress_value/?code=%s" %
                                         self.adm.code).status_code, 401)

    def test_progress_is_limited_to_owner(self):
        self.client.force_authenticate(self.other)
        res = self.client.get("/api/admissions/progress_value/?code=%s" % self.adm.code)
        self.assertEqual(res.status_code, 403)
        self.client.force_authenticate(self.parent)
        res = self.client.get("/api/admissions/progress_value/?code=%s" % self.adm.code)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["progress"]["sabaq"], "Surah 1")


class CashPaymentTests(TestCase):
    def setUp(self):
        self.parent = make_user("p@example.com", "parent", "Parent")
        self.admin = make_user("a@example.com", "admin", "Admin", is_staff=True)
        self.adm = Admission.objects.create(user=self.parent, code="NQ-TEST03")
        self.inv = Invoice.objects.create(student=self.parent, student_code=self.adm.code,
                                          title="Fee", amount=100)
        self.client = APIClient()

    def test_parent_cannot_use_staff_invoice_creation_action(self):
        self.client.force_authenticate(self.parent)
        response = self.client.post("/api/invoices/save/", {
            "studentId": self.adm.code, "amount": 50, "title": "Unauthorized invoice",
        }, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertFalse(Invoice.objects.filter(title="Unauthorized invoice").exists())

    def test_teacher_cannot_edit_invoice_status_directly(self):
        teacher = make_user("invoice-edit-teacher@example.com", "teacher", "Invoice Editor")
        client = APIClient()
        client.force_authenticate(teacher)
        response = client.patch("/api/invoices/%s/" % self.inv.ref, {
            "status": "paid", "amount": 1,
        }, format="json")
        self.assertEqual(response.status_code, 403)
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.status, "unpaid")
        self.assertEqual(self.inv.amount, 100)

    def test_teacher_cannot_delete_invoice(self):
        teacher = make_user("invoice-delete-teacher@example.com", "teacher", "Invoice Teacher")
        client = APIClient()
        client.force_authenticate(teacher)
        response = client.delete("/api/invoices/%s/" % self.inv.ref)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Invoice.objects.filter(pk=self.inv.pk).exists())

    def test_teacher_cannot_confirm_manual_payment(self):
        teacher = make_user("cash-teacher@example.com", "teacher", "Cash Teacher")
        client = APIClient()
        client.force_authenticate(teacher)
        response = client.post("/api/invoices/%s/pay/" % self.inv.ref,
                               {"method": "cash"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.status, "unpaid")

    def test_request_cash_then_staff_confirms(self):
        self.client.force_authenticate(self.parent)
        res = self.client.post("/api/invoices/%s/request_cash/" % self.inv.ref)
        self.assertEqual(res.status_code, 200)
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.status, "pending_cash")

        res = self.client.post("/api/invoices/%s/pay/" % self.inv.ref, {"method": "cash"})
        self.assertEqual(res.status_code, 403)

        self.client.force_authenticate(self.admin)
        res = self.client.post("/api/invoices/%s/pay/" % self.inv.ref, {"method": "cash"})
        self.assertEqual(res.status_code, 200)
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.status, "paid")
        self.assertEqual(self.inv.method, "cash")


class LessonAttendancePrivacyTests(TestCase):
    def test_group_attendance_map_is_filtered_to_the_viewing_family(self):
        parent_one = make_user("privacy-parent-one@example.com", "parent", "Parent One")
        parent_two = make_user("privacy-parent-two@example.com", "parent", "Parent Two")
        children = []
        for index, parent in enumerate((parent_one, parent_one, parent_two), start=1):
            child = make_user("privacy-child-%d@example.com" % index, "student",
                              "Child %d" % index, parent=parent)
            admission = Admission.objects.create(
                user=child, parent=parent, code="NQ-PRIV%d" % index)
            children.append((child, admission))
        lesson = Lesson.objects.create(
            lesson_type="group", room="class-privacy", starts_at=timezone.now(),
            status="scheduled", attended={
                children[0][1].code: 1,
                children[1][1].code: 1,
                children[2][1].code: 1,
            },
            roster=[{"studentId": admission.code} for _, admission in children],
        )
        own = LessonSerializer(
            lesson, context={"request": SimpleNamespace(user=parent_one)}).data
        other = LessonSerializer(
            lesson, context={"request": SimpleNamespace(user=parent_two)}).data
        self.assertEqual(set(own["attended"]), {
            children[0][1].code, children[1][1].code})
        self.assertEqual(set(other["attended"]), {children[2][1].code})

class ClassroomWebsocketTests(TransactionTestCase):
    def setUp(self):
        self.teacher = make_user("t@example.com", "teacher", "Teacher One")
        self.parent = make_user("p@example.com", "parent", "Parent")
        self.stranger = make_user("s@example.com", "parent", "Stranger")
        self.adm = Admission.objects.create(user=self.parent, code="NQ-WS0001")
        lesson = Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_code=self.adm.code, starts_at=timezone.now() + timedelta(minutes=1),
            duration_min=30, status="scheduled", room="class-temp",
        )
        lesson.room = "class-%d" % lesson.pk
        lesson.save()
        self.room = lesson.room
        self.app = URLRouter(websocket_urlpatterns)
        # Create tokens in sync context; async test code must not touch the ORM.
        self.keys = {u: Token.objects.create(user=u).key
                     for u in (self.teacher, self.parent, self.stranger)}

    def communicator(self, user=None, room=None, subprotocol=True):
        protocols = []
        if user:
            key = self.keys[user]
            if subprotocol:
                protocols = ["nq-" + key]
            else:
                protocols = []
        return WebsocketCommunicator(
            self.app, "/ws/class/%s/" % (room or self.room), subprotocols=protocols
        )

    def test_anonymous_and_unrelated_users_are_rejected(self):
        async def run():
            anon = self.communicator()
            connected, _ = await anon.connect()
            self.assertFalse(connected)
            stranger = self.communicator(self.stranger)
            connected, _ = await stranger.connect()
            self.assertFalse(connected)
        async_to_sync(run)()

    def test_member_can_join_with_server_derived_role(self):
        async def run():
            comm = self.communicator(self.parent)
            connected, agreed = await comm.connect()
            self.assertTrue(connected)
            self.assertTrue(agreed.startswith("nq-"))
            await comm.send_json_to({
                "t": "join", "room": self.room, "clientId": "c1",
                "name": "Fake Name", "role": "admin", "studentId": self.adm.code,
            })
            msg = await comm.receive_json_from()
            self.assertEqual(msg["kind"], "roster")
            self.assertEqual(msg["members"][0]["role"], "observer")
            self.assertEqual(msg["members"][0]["name"], "Parent")
            self.assertNotEqual(msg["you"], "c1")
            self.assertEqual(msg["members"][0]["id"], msg["you"])
            await comm.disconnect()
        async_to_sync(run)()

    def test_relayed_chat_sender_identity_comes_from_authenticated_user(self):
        async def run():
            parent = self.communicator(self.parent)
            teacher = self.communicator(self.teacher)
            self.assertTrue((await parent.connect())[0])
            self.assertTrue((await teacher.connect())[0])

            await parent.send_json_to({"t": "join", "room": self.room,
                                       "clientId": "parent-spoof", "name": "Admin",
                                       "role": "admin", "studentId": self.adm.code})
            parent_roster = await parent.receive_json_from()
            self.assertEqual(parent_roster["kind"], "roster")

            await teacher.send_json_to({"t": "join", "room": self.room,
                                        "clientId": "teacher-spoof", "name": "Parent",
                                        "role": "student"})
            teacher_roster = await teacher.receive_json_from()
            self.assertEqual(teacher_roster["kind"], "roster")

            await teacher.send_json_to({
                "t": "chat", "room": self.room, "fromId": "parent-spoof",
                "fromName": "Fake Admin", "text": "Hello class",
            })
            received = None
            for _ in range(4):
                event = await parent.receive_json_from()
                if event.get("kind") == "chat":
                    received = event
                    break
            self.assertIsNotNone(received)
            self.assertEqual(received["fromName"], "Teacher One")
            self.assertEqual(received["fromId"], teacher_roster["you"])
            self.assertNotEqual(received["fromId"], "teacher-spoof")

            await teacher.send_json_to({
                "t": "signal", "room": self.room, "to": parent_roster["you"],
                "from": "parent-spoof", "payload": {"type": "offer", "sdp": "fake-sdp"},
            })
            signal = None
            for _ in range(3):
                event = await parent.receive_json_from()
                if event.get("kind") == "signal":
                    signal = event
                    break
            self.assertIsNotNone(signal)
            self.assertEqual(signal["from"], teacher_roster["you"])
            self.assertNotEqual(signal["from"], "parent-spoof")
            await parent.disconnect()
            await teacher.disconnect()
        async_to_sync(run)()

    def test_unconfirmed_lesson_room_is_not_open_to_websocket_members(self):
        pending = Lesson.objects.create(
            teacher=None, teacher_name="", student_code=self.adm.code,
            student_uid=self.parent.id, starts_at=timezone.now() + timedelta(minutes=1),
            duration_min=30, status="requested", room="class-pending-ws")
        async def run():
            comm = self.communicator(self.parent, room=pending.room)
            connected, _ = await comm.connect()
            self.assertFalse(connected)
        async_to_sync(run)()

    def test_unknown_room_is_rejected(self):
        async def run():
            comm = self.communicator(self.teacher, room="class-does-not-exist")
            connected, _ = await comm.connect()
            self.assertFalse(connected)
        async_to_sync(run)()

    def test_parent_observer_can_select_only_a_child_in_the_live_group(self):
        own_child = make_user("ws-own-child@example.com", "student", "Own Child",
                              parent=self.parent)
        own_adm = Admission.objects.create(
            user=own_child, parent=self.parent, code="NQ-WSOWN1")
        other_parent = make_user("ws-other-parent@example.com", "parent", "Other Parent")
        other_child = make_user("ws-other-child@example.com", "student", "Other Child",
                                parent=other_parent)
        other_adm = Admission.objects.create(
            user=other_child, parent=other_parent, code="NQ-WSOTH1")
        lesson = Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            starts_at=timezone.now() + timedelta(minutes=1),
            duration_min=30, status="live", room="class-group-observer",
            roster=[{"studentId": own_adm.code}, {"studentId": other_adm.code}],
        )
        self.assertEqual(
            parent_observer_student_uid(self.parent, lesson, own_adm.code),
            own_child.id)
        self.assertIsNone(
            parent_observer_student_uid(self.parent, lesson, other_adm.code))


class PackageLockAndFeeTests(TestCase):
    def setUp(self):
        self.admin = make_user("lock-admin@example.com", "admin", "Admin", is_staff=True)
        self.teacher = make_user("lock-teacher@example.com", "teacher", "Lock Teacher")
        self.parent = make_user("lock-parent@example.com", "parent", "Lock Parent")
        self.student = make_user("lock-student@example.com", "student", "Lock Child",
                                 parent=self.parent)
        self.course = Course.objects.create(name="Tajweed Lock")
        self.profile = TeacherProfile.objects.create(user=self.teacher, active=True)
        self.profile.courses.set([self.course])
        self.pkg = Package.objects.create(
            name="Lock Package", slug="lock-package", price=30, duration_min=30,
            lock_period_days=45)
        PackageSlot.objects.create(
            package=self.pkg, teacher=self.teacher, weekday=0,
            start_time="17:00", duration_min=30, order=1)
        self.adm = Admission.objects.create(
            user=self.student, parent=self.parent, course=self.course.name,
            package=self.pkg)
        self.parent_client = APIClient()
        self.parent_client.force_authenticate(self.parent)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)

    def select_package(self):
        return self.parent_client.post("/api/class_requests/", {
            "studentId": self.adm.code, "package": self.pkg.slug,
        }, format="json")

    def test_fixed_package_creates_invoice_lock_and_recurring_lessons(self):
        res = self.select_package()
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.json().get("invoice"))
        cr = ClassRequest.objects.get(pk=res.json()["request"]["id"].split("-")[1])
        self.assertEqual(cr.status, "scheduled")
        self.assertEqual(cr.slots.count(), 0)
        self.assertEqual(res.json()["request"]["slots"], [])
        self.assertTrue(res.json()["request"]["timetable"])
        self.adm.refresh_from_db()
        self.assertIsNotNone(self.adm.lock_until)
        self.assertGreater((self.adm.lock_until - timezone.now()).days, 43)
        self.assertTrue(cr.lock_notified)
        self.assertEqual(cr.schedule_horizon_days, 45)
        self.assertTrue(res.json()["request"]["locked"])
        self.assertFalse(res.json()["request"]["canEditSchedule"])
        lessons = Lesson.objects.filter(series_key="CR-%d" % cr.id)
        self.assertGreaterEqual(lessons.count(), 4)
        self.assertTrue(all(x.room.startswith("class-") for x in lessons))
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="schedule_locked").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="schedule_locked").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="fee_voucher").exists())

    def test_admin_cancel_clears_the_generated_class_timetable(self):
        res = self.select_package()
        cr = ClassRequest.objects.get(pk=res.json()["request"]["id"].split("-")[1])
        lesson = Lesson.objects.filter(series_key="CR-%d" % cr.id).order_by("starts_at").first()
        self.assertIsNotNone(lesson)
        self.assertEqual(self.admin_client.post(
            "/api/lessons/%d/cancel/" % lesson.id, format="json").status_code, 200)

        cr.refresh_from_db()
        self.assertEqual(cr.status, "cancelled")
        self.assertIsNone(cr.lesson_id)
        self.assertEqual(cr.slots.count(), 0)
        self.assertFalse(Lesson.objects.filter(
            series_key="CR-%d" % cr.id, status__in=("scheduled", "requested")).exists())
        self.adm.refresh_from_db()
        self.assertIsNone(self.adm.lock_until)
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="lesson", text__contains="cancelled").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="lesson", text__contains="cancelled").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.admin, kind="lesson", text__contains="cancelled").exists())

    def test_teacher_cancel_only_cancels_the_selected_class(self):
        res = self.select_package()
        cr = ClassRequest.objects.get(pk=res.json()["request"]["id"].split("-")[1])
        lessons = list(Lesson.objects.filter(series_key="CR-%d" % cr.id).order_by("starts_at"))
        teacher_client = APIClient()
        teacher_client.force_authenticate(self.teacher)
        result = teacher_client.post("/api/lessons/%d/cancel/" % lessons[0].id, format="json")
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["series"])
        lessons[0].refresh_from_db()
        self.assertEqual(lessons[0].status, "cancelled")
        self.assertTrue(all(
            Lesson.objects.get(pk=x.id).status == "scheduled" for x in lessons[1:]))
        cr.refresh_from_db()
        self.assertEqual(cr.status, "scheduled")

    def test_locked_timetable_rejects_a_new_schedule_request(self):
        self.assertEqual(self.select_package().status_code, 201)
        res = self.parent_client.post("/api/class_requests/", {
            "studentId": self.adm.code, "package": self.pkg.slug,
        }, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "schedule_locked")

    def test_admin_can_schedule_while_timetable_is_locked(self):
        self.assertEqual(self.select_package().status_code, 201)
        start_ms = int((timezone.now() + timedelta(days=60)).timestamp() * 1000)
        res = self.admin_client.post("/api/lessons/schedule/", {
            "studentId": self.adm.code, "course": self.course.name,
            "startTs": start_ms,
        }, format="json")
        self.assertEqual(res.status_code, 201)

    def test_unpaid_fee_terminates_classes_and_payment_resumes_teaching(self):
        self.assertEqual(self.select_package().status_code, 201)
        inv = Invoice.objects.filter(student_code=self.adm.code).first()
        self.assertIsNotNone(inv)
        lesson = Lesson.objects.filter(series_key__startswith="CR-").first()
        self.assertIsNotNone(lesson)
        self.assertTrue(user_can_join_lesson(self.teacher, lesson))

        Invoice.objects.filter(pk=inv.pk).update(
            created_at=timezone.now() - timedelta(days=4))
        self.parent_client.get("/api/lessons/")  # lazy enforcement
        self.adm.refresh_from_db()
        self.assertEqual(self.adm.access_status, "terminated")
        self.assertFalse(user_can_join_lesson(self.teacher, lesson))
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="access_terminated").exists())

        res = self.admin_client.post("/api/invoices/%s/pay/" % inv.ref,
                                     {"method": "cash"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.adm.refresh_from_db()
        self.assertEqual(self.adm.access_status, "active")
        self.assertTrue(self.adm.paid)
        self.assertTrue(user_can_join_lesson(self.teacher, lesson))
        self.assertTrue(Notification.objects.filter(
            user=self.teacher, kind="access_restored").exists())

    def test_lock_is_course_specific_and_student_uses_own_admission(self):
        self.assertEqual(self.select_package().status_code, 201)
        other = Admission.objects.create(
            user=self.student, parent=self.parent, course="Second Course")
        student_client = APIClient()
        student_client.force_authenticate(self.student)
        res = student_client.post("/api/class_requests/", {
            "course": "Second Course", "package": self.pkg.slug,
        }, format="json")
        self.assertEqual(res.status_code, 201)
        cr = ClassRequest.objects.get(pk=res.json()["request"]["id"].split("-")[1])
        self.assertEqual(cr.admission_id, other.id)
        other.refresh_from_db()
        self.assertGreater(other.lock_until, timezone.now())
        self.adm.refresh_from_db()
        self.assertGreater(self.adm.lock_until, timezone.now())
        blocked = student_client.post("/api/class_requests/", {
            "course": "Second Course", "package": self.pkg.slug,
        }, format="json")
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["error"], "schedule_locked")


class AdminDashboardTests(TestCase):
    def test_dashboard_uses_complete_database_aggregates_and_is_admin_only(self):
        admin = make_user("dashboard-admin@example.com", "admin", "Dashboard Admin")
        teacher = make_user("dashboard-teacher@example.com", "teacher", "Dashboard Teacher")
        make_user("dashboard-pending-teacher@example.com", "teacher",
                  "Pending Teacher", is_active=False)
        student = make_user("dashboard-student@example.com", "student", "Dashboard Student")
        TeacherProfile.objects.create(user=teacher, active=True)
        admission = Admission.objects.create(
            user=student, code="NQ-DASH1", course="Tajweed")
        Invoice.objects.create(
            student=student, student_code=admission.code,
            title="Outstanding fee", amount=75, status="unpaid")
        Invoice.objects.create(
            student=student, student_code=admission.code,
            title="Paid fee", amount=25, status="paid")
        Payroll.objects.create(teacher=teacher, amount=100, status="pending")
        Payroll.objects.create(teacher=teacher, amount=50, status="paid")
        AccountRequest.objects.create(
            name="New teacher", email="dashboard-request@example.com",
            phone="123456789", role="teacher", status="open")
        Lesson.objects.create(
            teacher=teacher, student_code=admission.code, course="Tajweed",
            starts_at=timezone.now() + timedelta(days=1), duration_min=30,
            status="requested", room="class-dashboard-requested")

        client = APIClient()
        client.force_authenticate(admin)
        response = client.get("/api/users/dashboard/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["students"], 1)
        self.assertEqual(data["activeTeachers"], 1)
        self.assertEqual(data["pendingTeachers"], 1)
        self.assertEqual(data["profilesNeedCourses"], 1)
        self.assertEqual(data["openRequests"], 1)
        self.assertEqual(data["requestedLessons"], 1)
        self.assertEqual(data["unpaidInvoices"], 1)
        self.assertEqual(data["unpaidInvoiceAmount"], 75)
        self.assertEqual(data["pendingPayroll"], 1)
        self.assertEqual(data["pendingPayrollAmount"], 100)
        self.assertEqual(data["paidInvoiceAmount"], 25)
        self.assertEqual(data["paidPayrollAmount"], 50)

        parent = make_user("dashboard-parent@example.com", "parent", "Dashboard Parent")
        client.force_authenticate(parent)
        self.assertEqual(client.get("/api/users/dashboard/").status_code, 403)

class PayrollWorkflowTests(TestCase):
    def setUp(self):
        self.admin = make_user("payroll-admin@example.com", "admin", "Payroll Admin")
        self.teacher = make_user("payroll-teacher@example.com", "teacher", "Payroll Teacher")
        self.student = make_user("payroll-student@example.com", "student", "Payroll Student")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_payroll_creation_forces_pending_and_requires_a_teacher(self):
        response = self.client.post("/api/payrolls/", {
            "teacherUid": "u-%d" % self.teacher.id,
            "period": "December", "amount": 500, "status": "paid",
        }, format="json")
        self.assertEqual(response.status_code, 201)
        payroll = Payroll.objects.get()
        self.assertEqual(payroll.status, "pending")
        self.assertIsNone(payroll.paid_at)

        invalid = self.client.post("/api/payrolls/", {
            "teacherUid": "u-%d" % self.student.id,
            "period": "December", "amount": 500,
        }, format="json")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(Payroll.objects.count(), 1)

    def test_admin_can_pay_payroll_detail_and_repeat_is_idempotent(self):
        payroll = Payroll.objects.create(
            teacher=self.teacher, amount=500, period="December")
        first = self.client.post("/api/payrolls/%d/pay/" % payroll.id, {}, format="json")
        self.assertEqual(first.status_code, 200)
        payroll.refresh_from_db()
        self.assertEqual(payroll.status, "paid")
        self.assertIsNotNone(payroll.paid_at)

        second = self.client.post("/api/payrolls/%d/pay/" % payroll.id, {}, format="json")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Notification.objects.filter(
            user=self.teacher, kind="salary").count(), 1)

    def test_teacher_can_only_read_their_own_payroll_records(self):
        other_teacher = make_user("payroll-other@example.com", "teacher", "Other Teacher")
        own = Payroll.objects.create(teacher=self.teacher, amount=100)
        Payroll.objects.create(teacher=other_teacher, amount=200)
        client = APIClient()
        client.force_authenticate(self.teacher)
        listing = client.get("/api/payrolls/")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual([x["id"] for x in listing.json()["payrolls"]], ["PR-%d" % own.id])
        self.assertEqual(client.get("/api/payrolls/%d/" % own.id).status_code, 200)

class QuizPortalTests(TestCase):
    def setUp(self):
        self.student = make_user("quiz-student@example.com", "student", "Quiz Student")
        self.client = APIClient()
        self.client.force_authenticate(self.student)
        self.admission = Admission.objects.create(
            user=self.student, code="NQ-QZ0", course="Tajweed")
        self.quiz = Quiz.objects.create(
            title="Tajweed Basics", course="Tajweed", by="Teacher",
            active=True, sent_at=1,
            questions=[
                {"q": "One?", "choices": ["A", "B"], "answer": 1},
                {"q": "Two?", "choices": ["A", "B"], "answer": 0},
            ],
        )

    def test_student_quiz_list_hides_answers_and_includes_created_ts(self):
        res = self.client.get("/api/quizzes/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        quizzes = data["quizzes"] if isinstance(data, dict) else data
        quiz = quizzes[0]
        self.assertEqual(quiz["id"], "Q-%d" % self.quiz.id)
        self.assertTrue(quiz["createdTs"])
        self.assertTrue(all("answer" not in q for q in quiz["questions"]))

    def test_student_can_submit_own_quiz_without_student_id(self):
        res = self.client.post("/api/quizzes/%d/submit/" % self.quiz.id,
                               {"answers": [1, 1]}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["score"], 1)
        self.assertEqual(res.json()["total"], 2)
        attempt = Attempt.objects.get()
        self.assertEqual(attempt.user_id, self.student.id)
        self.assertEqual(attempt.student_code, "NQ-QZ0")

        mine = self.client.get("/api/attempts/").json()
        self.assertEqual(len(mine["attempts"]), 1)
        self.assertEqual(mine["attempts"][0]["quizId"], "Q-%d" % self.quiz.id)
        self.assertTrue(mine["attempts"][0]["ts"])

    def test_parent_cannot_submit_a_quiz_for_a_child_in_another_course(self):
        parent = make_user("quiz-parent@example.com", "parent", "Quiz Parent")
        tajweed_child = make_user("quiz-tajweed-child@example.com", "student",
                                  "Tajweed Child", parent=parent)
        qaida_child = make_user("quiz-qaida-child@example.com", "student",
                                "Qaida Child", parent=parent)
        tajweed_admission = Admission.objects.create(
            user=tajweed_child, parent=parent, code="NQ-QZTAJ", course="Tajweed")
        wrong_admission = Admission.objects.create(
            user=qaida_child, parent=parent, code="NQ-QZQAI", course="Qaida")
        client = APIClient()
        client.force_authenticate(parent)
        response = client.post("/api/quizzes/%d/submit/" % self.quiz.id, {
            "studentId": wrong_admission.code, "answers": [1, 0],
        }, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "parents_cannot_attempt_quizzes")
        self.assertFalse(Attempt.objects.filter(quiz=self.quiz).exists())

        allowed = client.post("/api/quizzes/%d/submit/" % self.quiz.id, {
            "studentId": tajweed_admission.code, "answers": [1, 0],
        }, format="json")
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["studentId"], tajweed_admission.code)
        self.assertEqual(Attempt.objects.get().user_id, tajweed_child.id)

    def test_submit_updates_student_quiz_progress(self):
        adm = Admission.objects.create(
            user=self.student, code="NQ-QZ1", course="Tajweed", teacher="Quiz Teacher")
        other = Admission.objects.create(
            user=self.student, code="NQ-QZQ", course="Qaida", teacher="Quiz Teacher")
        res = self.client.post("/api/quizzes/%d/submit/" % self.quiz.id,
                               {"answers": [1, 0]}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["progressUpdated"])
        adm.refresh_from_db()
        self.assertEqual(adm.quiz_title, "Tajweed Basics")
        self.assertEqual(adm.quiz_score, 2)
        self.assertEqual(adm.quiz_total, 2)
        self.assertGreater(adm.quiz_at, 0)
        other.refresh_from_db()
        self.assertEqual(other.quiz_title, "")
        progress = self.client.get("/api/admissions/progress_value/?code=NQ-QZ1").json()
        self.assertEqual(progress["progress"]["quizScore"], 2)

    def test_teacher_must_choose_course_when_creating_a_quiz(self):
        teacher = make_user("quiz-create@example.com", "teacher", "Quiz Creator")
        course = Course.objects.create(name="Tajweed")
        profile = TeacherProfile.objects.create(user=teacher, active=True)
        profile.courses.add(course)
        client = APIClient()
        client.force_authenticate(teacher)
        payload = {
            "title": "New Quiz", "course": "",
            "questions": [{"q": "One?", "choices": ["A", "B"], "answer": 0}],
        }
        self.assertEqual(client.post("/api/quizzes/", payload, format="json").status_code, 400)
        payload["course"] = "Tajweed"
        self.assertEqual(client.post("/api/quizzes/", payload, format="json").status_code, 201)
        created = Quiz.objects.get(title="New Quiz")
        self.assertFalse(created.active)
        self.assertEqual(created.sent_at, 0)

        payload["title"] = "Out of scope"
        payload["course"] = "Other Course"
        denied = client.post("/api/quizzes/", payload, format="json")
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(denied.json()["non_field_errors"][0], "course_mismatch")

    def test_teacher_cannot_send_quiz_for_unassigned_course(self):
        teacher = make_user("quiz-outside@example.com", "teacher", "Quiz Outside")
        TeacherProfile.objects.create(user=teacher, active=True)
        draft = Quiz.objects.create(
            title="Out of scope draft", course="Other Course", by=teacher.name,
            questions=[{"q": "One?", "choices": ["A", "B"], "answer": 0}],
        )
        client = APIClient()
        client.force_authenticate(teacher)
        response = client.post("/api/quizzes/%d/send/" % draft.id, {}, format="json")
        self.assertEqual(response.status_code, 403)
        draft.refresh_from_db()
        self.assertFalse(draft.active)
        self.assertEqual(draft.sent_at, 0)

    def test_teacher_send_releases_draft_quiz_and_notifies_course_students(self):
        teacher = make_user("quiz-sender@example.com", "teacher", "Quiz Sender")
        course = Course.objects.create(name="Tajweed")
        profile = TeacherProfile.objects.create(user=teacher, active=True)
        profile.courses.add(course)
        teacher_client = APIClient()
        teacher_client.force_authenticate(teacher)
        draft = Quiz.objects.create(
            title="Draft Quiz", course="Tajweed", by="Quiz Sender",
            questions=[{"q": "One?", "choices": ["A", "B"], "answer": 0}],
        )
        self.assertFalse(draft.active)

        # Students cannot see or submit a draft.
        self.assertEqual(len(self.client.get("/api/quizzes/").json()), 1)
        self.assertEqual(self.client.post("/api/quizzes/%d/submit/" % draft.id,
                                          {"answers": [0]}, format="json").status_code, 404)
        # Teachers see their own draft.
        teacher_quizzes = teacher_client.get("/api/quizzes/").json()
        teacher_quizzes = teacher_quizzes["quizzes"] if isinstance(teacher_quizzes, dict) else teacher_quizzes
        self.assertTrue(any(q["id"] == "Q-%d" % draft.id for q in teacher_quizzes))

        # Sending publishes it and notifies every student enrolled in the course.
        Notification.objects.all().delete()
        res = teacher_client.post("/api/quizzes/%d/send/" % draft.id, {}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["notified"], 1)
        draft.refresh_from_db()
        self.assertTrue(draft.active)
        self.assertGreater(draft.sent_at, 0)

        student_quizzes = self.client.get("/api/quizzes/").json()
        student_quizzes = student_quizzes["quizzes"] if isinstance(student_quizzes, dict) else student_quizzes
        self.assertEqual(len(student_quizzes), 2)
        notif = Notification.objects.filter(user=self.student, kind="quiz").get()
        self.assertIn("Draft Quiz", notif.text)

        # Sending again does not duplicate notifications.
        Notification.objects.all().delete()
        teacher_client.post("/api/quizzes/%d/send/" % draft.id, {}, format="json")
        self.assertFalse(Notification.objects.filter(user=self.student, kind="quiz").exists())

    def test_quiz_belongs_to_course_and_is_reusable_by_course_students(self):
        Admission.objects.create(user=self.student, code="NQ-QZ1", course="Tajweed")
        other_student = make_user("quiz-other-course@example.com", "student", "Other Course")
        other_client = APIClient()
        other_client.force_authenticate(other_student)
        Admission.objects.create(user=other_student, code="NQ-QZ2", course="Qaida")
        same_course_student = make_user("quiz-same-course@example.com", "student", "Same Course")
        same_client = APIClient()
        same_client.force_authenticate(same_course_student)
        Admission.objects.create(user=same_course_student, code="NQ-QZ3", course="Tajweed")

        def quiz_list(client):
            data = client.get("/api/quizzes/").json()
            return data["quizzes"] if isinstance(data, dict) else data
        self.assertEqual(len(quiz_list(self.client)), 1)
        self.assertEqual(len(quiz_list(other_client)), 0)
        self.assertEqual(len(quiz_list(same_client)), 1)

        self.client.post("/api/quizzes/%d/submit/" % self.quiz.id,
                         {"answers": [1, 0]}, format="json")
        same_client.post("/api/quizzes/%d/submit/" % self.quiz.id,
                         {"answers": [1, 1]}, format="json")
        self.assertEqual(Attempt.objects.filter(quiz=self.quiz).count(), 2)
        self.assertEqual(same_client.get("/api/attempts/").json()["attempts"][0]["score"], 1)

    def test_teacher_sees_only_course_quizzes_and_own_students_graded_quizzes(self):
        teacher = make_user("quiz-teacher@example.com", "teacher", "Quiz Teacher")
        teacher_client = APIClient()
        teacher_client.force_authenticate(teacher)
        Quiz.objects.create(title="Qaida Basics", course="Qaida", by="Teacher",
                            questions=[{"q": "One?", "choices": ["A", "B"], "answer": 0}])
        mine = Admission.objects.create(
            user=self.student, code="NQ-QZ1", course="Tajweed", teacher=teacher.name)
        other_student = make_user("quiz-other@example.com", "student", "Other Student")
        other = Admission.objects.create(
            user=other_student, code="NQ-QZ2", course="Tajweed", teacher="Someone Else")
        self.client.post("/api/quizzes/%d/submit/" % self.quiz.id,
                         {"studentId": mine.code, "answers": [1, 0]}, format="json")
        other_client = APIClient()
        other_client.force_authenticate(other_student)
        other_client.post("/api/quizzes/%d/submit/" % self.quiz.id,
                          {"studentId": other.code, "answers": [0, 0]}, format="json")

        visible_data = teacher_client.get("/api/quizzes/").json()
        visible_quizzes = visible_data["quizzes"] if isinstance(visible_data, dict) else visible_data
        self.assertEqual([q["course"] for q in visible_quizzes], ["Tajweed"])

        res = teacher_client.get("/api/attempts/")
        self.assertEqual(res.status_code, 200)
        attempts = res.json()["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["studentId"], "NQ-QZ1")
        self.assertEqual(attempts[0]["studentName"], "Quiz Student")
        self.assertEqual(attempts[0]["quizTitle"], "Tajweed Basics")
        self.assertEqual(attempts[0]["course"], "Tajweed")
        self.assertEqual(attempts[0]["score"], 2)
        self.assertEqual(attempts[0]["total"], 2)


class FamilyDiscountTests(TestCase):
    def setUp(self):
        self.admin = make_user("family-discount-admin@example.com", "admin", "Admin")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        SiteSettings.objects.update_or_create(
            pk=1, defaults={"family_discount_pct": 20, "family_discount_min_kids": 3})

    def test_discount_counts_distinct_children_not_multiple_course_admissions(self):
        parent = make_user("family-discount-parent@example.com", "parent", "Parent")
        child_one = make_user("family-discount-one@example.com", "student",
                              "Child One", parent=parent)
        codes = []
        for suffix in ("A", "B", "C"):
            adm = Admission.objects.create(
                user=child_one, parent=parent, code="NQ-FAM%s" % suffix,
                course="Tajweed")
            codes.append(adm.code)

        first = self.client.post("/api/invoices/save/", {
            "studentId": codes[0], "title": "Monthly fee", "amount": 100,
        }, format="json")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["invoice"]["amount"], 100)
        self.assertEqual(first.json()["invoice"]["discountPct"], 0)
        self.assertEqual(first.json()["invoice"]["familyKids"], 1)

        for suffix in ("2", "3"):
            child = make_user("family-discount-child%s@example.com" % suffix,
                              "student", "Child " + suffix, parent=parent)
            Admission.objects.create(
                user=child, parent=parent, code="NQ-FAM%s" % suffix,
                course="Tajweed")
        second = self.client.post("/api/invoices/save/", {
            "studentId": codes[1], "title": "Monthly fee", "amount": 100,
        }, format="json")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["invoice"]["amount"], 80)
        self.assertEqual(second.json()["invoice"]["discountPct"], 20)
        self.assertEqual(second.json()["invoice"]["familyKids"], 3)

class BulkFeeTests(TestCase):
    def setUp(self):
        self.admin = make_user("fee-admin@example.com", "admin", "Fee Admin")
        self.teacher = make_user("fee-teacher@example.com", "teacher", "Fee Teacher")
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.a1 = Admission.objects.create(
            user=make_user("fee-a1@example.com", "student", "A One"),
            code="NQ-F1", course="Tajweed", paid=True)
        self.a2 = Admission.objects.create(
            user=make_user("fee-a2@example.com", "student", "A Two"),
            code="NQ-F2", course="Tajweed", paid=True)
        self.a3 = Admission.objects.create(
            user=make_user("fee-a3@example.com", "student", "A Three"),
            code="NQ-F3", course="Qaida", paid=True)

    def test_course_filter_creates_one_fee_per_student(self):
        res = self.admin_client.post("/api/invoices/bulk/", {
            "title": "Absence fine", "amount": 20,
            "audience": "course", "course": "tajweed",
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["created"], 2)
        self.assertEqual(
            sorted(v["studentId"] for v in res.json()["invoices"]),
            ["NQ-F1", "NQ-F2"])
        self.assertTrue(all(v["title"] == "Absence fine" for v in res.json()["invoices"]))

    def test_selected_students_filter(self):
        res = self.admin_client.post("/api/invoices/bulk/", {
            "title": "Book fine", "amount": 10,
            "audience": "students", "studentIds": ["NQ-F3"],
        }, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["created"], 1)
        self.assertEqual(res.json()["invoices"][0]["studentId"], "NQ-F3")

    def test_teacher_cannot_create_bulk_fees(self):
        client = APIClient()
        client.force_authenticate(self.teacher)
        res = client.post("/api/invoices/bulk/", {
            "title": "Fine", "amount": 10, "audience": "all",
        }, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(Invoice.objects.count(), 0)

class TeacherLinkedStudentScopeTests(TestCase):
    """A teacher's lesson history grants access only to those linked students."""

    def setUp(self):
        self.teacher = make_user("scope-teacher@example.com", "teacher", "Scope Teacher")
        self.tajweed = Course.objects.create(name="Tajweed")
        self.teacher_profile = TeacherProfile.objects.create(user=self.teacher, active=True)
        self.teacher_profile.courses.add(self.tajweed)
        self.other_teacher = make_user(
            "scope-other-teacher@example.com", "teacher", "Other Teacher")
        self.parent = make_user("scope-parent@example.com", "parent", "Linked Parent")
        self.student = make_user(
            "scope-student@example.com", "student", "Linked Student", parent=self.parent)
        self.other_student = make_user(
            "scope-other-student@example.com", "student", "Unlinked Student")
        self.linked = Admission.objects.create(
            user=self.student, parent=self.parent, code="NQ-SCOPE1", course="Tajweed")
        self.linked_by_admission = Admission.objects.create(
            user=self.student, parent=self.parent, code="NQ-SCOPE3", course="Qaida")
        self.unlinked = Admission.objects.create(
            user=self.other_student, code="NQ-SCOPE2", course="Tajweed")
        Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_code=self.linked.code, student_uid=self.student.id,
            starts_at=timezone.now() + timedelta(days=1), status="scheduled")
        Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            admission=self.linked_by_admission, student_uid=self.student.id,
            starts_at=timezone.now() + timedelta(days=1), status="scheduled")
        Lesson.objects.create(
            teacher=self.other_teacher, teacher_name=self.other_teacher.name,
            student_code=self.unlinked.code, student_uid=self.other_student.id,
            starts_at=timezone.now() + timedelta(days=1), status="scheduled")
        self.client = APIClient()
        self.client.force_authenticate(self.teacher)

    def test_admissions_list_count_and_detail_are_teacher_scoped(self):
        response = self.client.get("/api/admissions/?limit=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 2)
        self.assertEqual(len(response.json()["regs"]), 1)
        self.assertIn(response.json()["regs"][0]["id"],
                      {self.linked.code, self.linked_by_admission.code})
        page_two = self.client.get("/api/admissions/?limit=1&offset=1")
        self.assertEqual(page_two.status_code, 200)
        self.assertEqual(page_two.json()["total"], 2)
        self.assertNotEqual(
            response.json()["regs"][0]["id"], page_two.json()["regs"][0]["id"])

        allowed = self.client.get("/api/admissions/%s/" % self.linked.pk)
        allowed_fk = self.client.get(
            "/api/admissions/%s/" % self.linked_by_admission.pk)
        denied = self.client.get("/api/admissions/%s/" % self.unlinked.pk)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed_fk.status_code, 200)
        self.assertEqual(denied.status_code, 404)

    def test_legacy_teacher_name_linked_lesson_keeps_student_in_roster(self):
        legacy_student = make_user(
            "scope-legacy-student@example.com", "student", "Legacy Linked Student")
        legacy_admission = Admission.objects.create(
            user=legacy_student, code="NQ-SCOPE4", course="Tajweed")
        Lesson.objects.create(
            teacher=None, teacher_name=self.teacher.name,
            student_code=legacy_admission.code, student_uid=legacy_student.id,
            starts_at=timezone.now() + timedelta(days=1), status="scheduled")

        response = self.client.get("/api/admissions/")
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["regs"]}
        self.assertIn(legacy_admission.code, ids)

    def test_group_roster_students_are_in_teacher_scope(self):
        group_student = make_user(
            "scope-group-student@example.com", "student", "Group Student")
        group_admission = Admission.objects.create(
            user=group_student, code="NQ-SCOPE5", course="Tajweed")
        Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            lesson_type="group", roster=[{
                "studentId": group_admission.code,
                "studentUid": "u-%d" % group_student.id,
                "name": group_student.name,
            }],
            starts_at=timezone.now() + timedelta(days=1), status="scheduled")

        response = self.client.get("/api/admissions/")
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["regs"]}
        self.assertIn(group_admission.code, ids)

    def test_progress_read_and_write_require_a_linked_student(self):
        denied = self.client.get(
            "/api/admissions/progress_value/?code=%s" % self.unlinked.code)
        self.assertEqual(denied.status_code, 403)
        denied = self.client.post("/api/admissions/update_progress/", {
            "studentId": self.unlinked.code, "sabaq": "Unauthorized change",
        }, format="json")
        self.assertEqual(denied.status_code, 403)

        allowed = self.client.post("/api/admissions/update_progress/", {
            "studentId": self.linked.code, "sabaq": "Alif",
        }, format="json")
        self.assertEqual(allowed.status_code, 200)
        self.linked.refresh_from_db()
        self.assertEqual(self.linked.sabaq, "Alif")

    def test_progress_edit_preserves_attendance_and_notifies_parent(self):
        self.linked.teacher = self.teacher.name
        self.linked.attendance = 6
        self.linked.save(update_fields=["teacher", "attendance"])
        response = self.client.post("/api/admissions/update_progress/", {
            "studentId": self.linked.code, "sabaq": "New lesson",
            "note": "Good recitation",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        self.linked.refresh_from_db()
        self.assertEqual(self.linked.sabaq, "New lesson")
        self.assertEqual(self.linked.attendance, 6)
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="progress").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.parent, kind="progress").exists())

    def test_progress_rejects_invalid_manual_attendance_value(self):
        response = self.client.post("/api/admissions/update_progress/", {
            "studentId": self.linked.code, "attendance": "not-a-number",
        }, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "attendance_is_automatic")

    def test_admin_live_room_monitor_lists_only_active_classes(self):
        active = self.make_lesson(status="live", when=timezone.now())
        scheduled = self.make_lesson(status="scheduled", when=timezone.now())
        admin_client = APIClient()
        admin_client.force_authenticate(self.admin)
        response = admin_client.get("/api/lessons/live_rooms/")
        self.assertEqual(response.status_code, 200)
        room_ids = {row["short"] for row in response.json()["rooms"]}
        self.assertIn(active.room, room_ids)
        self.assertNotIn(scheduled.room, room_ids)

    def test_parent_sees_and_can_join_lesson_linked_only_by_admission_fk(self):
        lesson = Lesson.objects.create(
            teacher=self.teacher, admission=self.linked_by_admission,
            starts_at=timezone.now() + timedelta(minutes=1),
            duration_min=30, status="scheduled", room="class-admission-only")
        parent_client = APIClient()
        parent_client.force_authenticate(self.parent)

        listing = parent_client.get("/api/lessons/")
        self.assertEqual(listing.status_code, 200)
        row = next(x for x in listing.json()["lessons"] if x["id"] == "L-%d" % lesson.id)
        self.assertEqual(row["studentId"], self.linked_by_admission.code)
        self.assertEqual(row["studentUid"], "u-%d" % self.student.id)

        rooms = parent_client.get("/api/lessons/live_rooms/")
        self.assertEqual(rooms.status_code, 200)
        self.assertTrue(any(x["short"] == "class-admission-only" for x in rooms.json()["rooms"]))
        child_room = next(x for x in rooms.json()["rooms"] if x["short"] == "class-admission-only")
        self.assertEqual(child_room["students"][0]["studentId"], self.linked_by_admission.code)
        self.assertEqual(child_room["students"][0]["name"], self.student.name)
        self.assertTrue(user_can_join_lesson(self.parent, lesson))
        attendance = parent_client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room, "role": "teacher",
        }, format="json")
        self.assertEqual(attendance.status_code, 200)
        self.linked_by_admission.refresh_from_db()
        self.assertEqual(self.linked_by_admission.attendance, 0)
        student_client = APIClient()
        student_client.force_authenticate(self.student)
        joined = student_client.post("/api/lessons/mark_attendance/",
            {"room": lesson.room}, format="json")
        self.assertEqual(joined.status_code, 200)
        self.linked_by_admission.refresh_from_db()
        self.assertEqual(self.linked_by_admission.attendance, 1)

    def test_homework_list_create_and_detail_are_teacher_scoped(self):
        from .models import Assignment

        own = Assignment.objects.create(student_code=self.linked.code, title="Own homework")
        foreign = Assignment.objects.create(student_code=self.unlinked.code, title="Other homework")
        response = self.client.get("/api/assignments/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["studentId"] for row in response.json()["assignments"]],
            [self.linked.code])

        self.assertEqual(self.client.get("/api/assignments/%s/" % own.pk).status_code, 200)
        self.assertEqual(self.client.get("/api/assignments/%s/" % foreign.pk).status_code, 404)
        denied = self.client.post("/api/assignments/", {
            "studentId": self.unlinked.code, "title": "Should not be assigned",
            "dueTs": 123456,
        }, format="json")
        self.assertEqual(denied.status_code, 400)
        allowed = self.client.post("/api/assignments/", {
            "studentId": self.linked.code, "title": "Linked homework",
            "dueTs": 123456,
        }, format="json")
        self.assertEqual(allowed.status_code, 201)

    def test_teacher_cannot_overwrite_student_work_or_grading_via_generic_edit(self):
        assignment = Assignment.objects.create(
            student_code=self.linked.code, title="Read lesson",
            work="Student's submitted work", status="submitted")
        response = self.client.patch("/api/assignments/%d/" % assignment.id, {
            "title": "Updated instructions", "work": "Tampered work",
            "grade": "A", "feedback": "Changed feedback", "status": "graded",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        assignment.refresh_from_db()
        self.assertEqual(assignment.title, "Updated instructions")
        self.assertEqual(assignment.work, "Student's submitted work")
        self.assertEqual(assignment.grade, "")
        self.assertEqual(assignment.feedback, "")
        self.assertEqual(assignment.status, "submitted")

    def test_teacher_material_create_and_edit_are_course_scoped(self):
        allowed = self.client.post("/api/materials/", {
            "title": "Tajweed lesson", "kind": "text",
            "course": "Tajweed", "body": "Madd rules",
        }, format="json")
        self.assertEqual(allowed.status_code, 201)
        material_id = allowed.json()["id"].split("-")[1]

        denied = self.client.post("/api/materials/", {
            "title": "Qaida lesson", "kind": "text",
            "course": "Qaida", "body": "Letters",
        }, format="json")
        self.assertEqual(denied.status_code, 400)

        foreign = Material.objects.create(
            title="Other teacher resource", kind="text", course="Tajweed",
            body="Private edit target", by=self.other_teacher.name)
        denied_edit = self.client.patch("/api/materials/%d/" % foreign.id, {
            "title": "Changed by another teacher",
        }, format="json")
        self.assertEqual(denied_edit.status_code, 403)

        allowed_edit = self.client.patch("/api/materials/%s/" % material_id, {
            "title": "Updated Tajweed lesson",
        }, format="json")
        self.assertEqual(allowed_edit.status_code, 200)

    def test_raw_invoice_and_certificate_create_routes_cannot_bypass_validated_actions(self):
        before_invoices = Invoice.objects.count()
        before_certs = Cert.objects.count()
        invoice = self.client.post("/api/invoices/", {
            "student_code": self.unlinked.code, "title": "Raw invoice", "amount": 10,
        }, format="json")
        certificate = self.client.post("/api/certs/", {
            "user": self.other_student.id, "student_code": self.unlinked.code,
            "student_name": self.other_student.name, "course": "Tajweed",
        }, format="json")
        self.assertEqual(invoice.status_code, 405)
        self.assertEqual(certificate.status_code, 405)
        self.assertEqual(Invoice.objects.count(), before_invoices)
        self.assertEqual(Cert.objects.count(), before_certs)

    def test_linked_student_and_parent_can_submit_homework(self):
        assignment = Assignment.objects.create(
            student_code=self.linked.code, title="Read lesson")
        student_client = APIClient()
        student_client.force_authenticate(self.student)
        student_response = student_client.post(
            "/api/assignments/%d/submit/" % assignment.pk,
            {"work": "Completed"}, format="json")
        self.assertEqual(student_response.status_code, 200)

        parent_client = APIClient()
        parent_client.force_authenticate(self.parent)
        parent_response = parent_client.post(
            "/api/assignments/%d/submit/" % assignment.pk,
            {"work": "Parent submitted"}, format="json")
        self.assertEqual(parent_response.status_code, 403)
        self.assertEqual(parent_response.json()["error"], "parents_cannot_submit_homework")

    def test_invoice_list_detail_and_creation_are_teacher_scoped(self):
        own = Invoice.objects.create(
            student=self.student, student_code=self.linked.code, title="Own fee", amount=10)
        legacy = Invoice.objects.create(
            student=self.student, student_uid=self.student.id, student_code="",
            title="Legacy own fee", amount=5)
        foreign = Invoice.objects.create(
            student=self.other_student, student_code=self.unlinked.code,
            title="Other fee", amount=20)
        response = self.client.get("/api/invoices/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["invoices"]), 2)
        self.assertEqual(
            {row["studentId"] for row in response.json()["invoices"]},
            {self.linked.code, ""})

        self.assertEqual(self.client.get("/api/invoices/%s/" % own.ref).status_code, 200)
        self.assertEqual(self.client.get("/api/invoices/%s/" % legacy.ref).status_code, 200)
        self.assertEqual(self.client.get("/api/invoices/%s/" % foreign.ref).status_code, 404)
        denied = self.client.post("/api/invoices/save/", {
            "studentId": self.unlinked.code, "amount": 10,
        }, format="json")
        self.assertEqual(denied.status_code, 403)
        denied_update = self.client.post("/api/invoices/save/", {
            "id": foreign.ref, "studentId": self.linked.code, "amount": 10,
        }, format="json")
        self.assertEqual(denied_update.status_code, 403)
        allowed = self.client.post("/api/invoices/save/", {
            "studentId": self.linked.code, "amount": 10,
        }, format="json")
        self.assertEqual(allowed.status_code, 200)

    def test_teacher_cannot_reassign_invoice_between_linked_admissions(self):
        other_linked = Admission.objects.create(
            user=self.student, parent=self.parent, code="NQ-SCOPE4", course="Tajweed")
        Lesson.objects.create(
            teacher=self.teacher, teacher_name=self.teacher.name,
            student_code=other_linked.code, student_uid=self.student.id,
            starts_at=timezone.now() + timedelta(days=2), status="scheduled")
        invoice = Invoice.objects.create(
            student=self.student, student_code=self.linked.code,
            student_uid=self.student.id, title="Original fee", amount=25)

        response = self.client.post("/api/invoices/save/", {
            "id": invoice.ref, "studentId": other_linked.code,
            "amount": 1, "title": "Reassigned fee",
        }, format="json")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "invoice_student_mismatch")
        invoice.refresh_from_db()
        self.assertEqual(invoice.student_code, self.linked.code)
        self.assertEqual(invoice.amount, 25)
        self.assertEqual(invoice.title, "Original fee")

    def test_stale_invoice_reference_does_not_create_a_duplicate_fee(self):
        before = Invoice.objects.count()
        response = self.client.post("/api/invoices/save/", {
            "id": "INV-DOES-NOT-EXIST", "studentId": self.linked.code,
            "amount": 30, "title": "Duplicate prevention",
        }, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "invoice_not_found")
        self.assertEqual(Invoice.objects.count(), before)

    def test_teacher_cannot_edit_paid_or_pending_cash_invoice(self):
        for payment_status in ("paid", "pending_cash"):
            with self.subTest(status=payment_status):
                invoice = Invoice.objects.create(
                    student=self.student, student_code=self.linked.code,
                    student_uid=self.student.id, title="Protected fee",
                    amount=30, status=payment_status)
                response = self.client.post("/api/invoices/save/", {
                    "id": invoice.ref, "studentId": self.linked.code,
                    "amount": 1, "title": "Changed fee",
                }, format="json")
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"], "invoice_not_editable")
                invoice.refresh_from_db()
                self.assertEqual(invoice.status, payment_status)
                self.assertEqual(invoice.amount, 30)
                self.assertEqual(invoice.title, "Protected fee")

class InboxRecipientScopeTests(TestCase):
    def setUp(self):
        self.teacher = make_user("inbox-teacher@example.com", "teacher", "Inbox Teacher")
        self.admin = make_user("inbox-admin@example.com", "admin", "Inbox Admin", is_staff=True)
        self.parent = make_user("inbox-parent@example.com", "parent", "Linked Parent")
        self.other_parent = make_user(
            "inbox-other-parent@example.com", "parent", "Unlinked Parent")
        self.student = make_user(
            "inbox-student@example.com", "student", "Linked Student", parent=self.parent)
        self.admission = Admission.objects.create(
            user=self.student, parent=self.parent, code="NQ-INBOX1")
        # This newer record links through admission FK, not the legacy student_code.
        Lesson.objects.create(
            teacher=self.teacher, admission=self.admission,
            starts_at=timezone.now() + timedelta(days=1), status="scheduled")
        self.teacher_client = APIClient()
        self.teacher_client.force_authenticate(self.teacher)
        self.parent_client = APIClient()
        self.parent_client.force_authenticate(self.parent)

    def test_teacher_contacts_include_lesson_linked_parent_only(self):
        response = self.teacher_client.get("/api/messages/contacts/")
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["contacts"]}
        self.assertIn("u-%d" % self.parent.id, ids)
        self.assertIn("u-%d" % self.admin.id, ids)
        self.assertNotIn("u-%d" % self.other_parent.id, ids)

    def test_teacher_cannot_send_to_unrelated_parent_or_another_teacher(self):
        allowed = self.teacher_client.post("/api/messages/", {
            "to": "u-%d" % self.parent.id, "text": "Assalamu alaikum",
        }, format="json")
        self.assertEqual(allowed.status_code, 201)

        denied = self.teacher_client.post("/api/messages/", {
            "to": "u-%d" % self.other_parent.id, "text": "Private message",
        }, format="json")
        self.assertEqual(denied.status_code, 400)

        other_teacher = make_user(
            "inbox-other-teacher@example.com", "teacher", "Other Teacher")
        denied_teacher = self.teacher_client.post("/api/messages/", {
            "to": "u-%d" % other_teacher.id, "text": "Hello",
        }, format="json")
        self.assertEqual(denied_teacher.status_code, 400)

    def test_message_history_does_not_disclose_unrelated_user_identity(self):
        denied = self.teacher_client.get(
            "/api/messages/history/?withUid=u-%d" % self.other_parent.id)
        self.assertEqual(denied.status_code, 403)
        allowed = self.teacher_client.get(
            "/api/messages/history/?withUid=u-%d" % self.parent.id)
        self.assertEqual(allowed.status_code, 200)

    def test_parent_can_message_teachers_and_admin_but_not_unrelated_parent(self):
        allowed = self.parent_client.post("/api/messages/", {
            "to": "u-%d" % self.teacher.id, "text": "Please contact me",
        }, format="json")
        self.assertEqual(allowed.status_code, 201)

        denied = self.parent_client.post("/api/messages/", {
            "to": "u-%d" % self.other_parent.id, "text": "Hello",
        }, format="json")
        self.assertEqual(denied.status_code, 400)

class TrialBookingFlowTests(TestCase):
    def setUp(self):
        self.admin = make_user("trial-admin@example.com", "admin", "Trial Admin", is_staff=True)
        self.parent = make_user("trial-parent@example.com", "parent", "Trial Parent")
        self.student = make_user(
            "trial-student@example.com", "student", "Trial Student", parent=self.parent)
        self.teacher = make_user("trial-teacher@example.com", "teacher", "Trial Teacher")
        self.profile = TeacherProfile.objects.create(user=self.teacher, active=True)
        self.course = Course.objects.create(name="Noorani Qaida")
        self.profile.courses.add(self.course)
        self.admission = Admission.objects.create(
            user=self.student, parent=self.parent, code="NQ-TRIAL1", course="Noorani Qaida")
        self.public_client = APIClient()
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(self.admin)
        self.parent_client = APIClient()
        self.parent_client.force_authenticate(self.parent)

    def test_public_trial_request_requires_course(self):
        response = self.public_client.post("/api/bookings/", {
            "name": "Trial Parent", "phone": "+923001234567", "slot": "Evening",
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "missing_fields")
        self.assertEqual(Booking.objects.count(), 0)

    def test_trial_approval_rejects_teacher_not_assigned_to_course(self):
        other = make_user("trial-other-teacher@example.com", "teacher", "Other Trial Teacher")
        TeacherProfile.objects.create(user=other, active=True)
        created = self.public_client.post("/api/bookings/", {
            "name": "Trial Parent", "phone": "+923001234567",
            "course": "Noorani Qaida", "slot": "Evening",
        }, format="json")
        start = int((timezone.now() + timedelta(days=1)).timestamp() * 1000)
        denied = self.admin_client.post("/api/bookings/%s/decide/" % created.json()["id"], {
            "approve": True, "studentId": self.admission.code,
            "startTs": start, "teacher": other.name,
        }, format="json")
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(denied.json()["error"], "teacher_course_mismatch")
        self.assertFalse(Lesson.objects.filter(trial_booking=created.json()["id"]).exists())

    def test_trial_approval_rejects_student_admission_for_another_course(self):
        other_course_student = make_user(
            "trial-other-course@example.com", "student", "Other Course Student")
        other_admission = Admission.objects.create(
            user=other_course_student, code="NQ-TRIAL2", course="Tajweed")
        created = self.public_client.post("/api/bookings/", {
            "name": "Trial Parent", "phone": "+923001234567",
            "course": "Noorani Qaida", "slot": "Evening",
        }, format="json")
        start = int((timezone.now() + timedelta(days=1)).timestamp() * 1000)
        denied = self.admin_client.post("/api/bookings/%s/decide/" % created.json()["id"], {
            "approve": True, "studentId": other_admission.code,
            "startTs": start, "teacher": self.teacher.name,
        }, format="json")
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(denied.json()["error"], "student_course_mismatch")
        self.assertFalse(Lesson.objects.filter(
            trial_booking=created.json()["id"]).exists())

    def test_trial_approval_requires_and_links_student_admission(self):
        created = self.public_client.post("/api/bookings/", {
            "name": "Trial Parent", "phone": "+923001234567",
            "course": "Noorani Qaida", "slot": "Evening",
        }, format="json")
        self.assertEqual(created.status_code, 201)
        ref = created.json()["id"]
        start = int((timezone.now() + timedelta(days=1)).timestamp() * 1000)

        missing = self.admin_client.post("/api/bookings/%s/decide/" % ref, {
            "approve": True, "startTs": start, "teacher": self.teacher.name,
        }, format="json")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.json()["error"], "student_required")

        approved = self.admin_client.post("/api/bookings/%s/decide/" % ref, {
            "approve": True, "studentId": self.admission.code,
            "startTs": start, "teacher": self.teacher.name,
        }, format="json")
        self.assertEqual(approved.status_code, 200)
        lesson = Lesson.objects.get(trial_booking=ref)
        self.assertEqual(lesson.student_code, self.admission.code)
        self.assertEqual(lesson.student_uid, self.student.id)
        self.assertEqual(lesson.admission_id, self.admission.id)
        self.assertTrue(Notification.objects.filter(
            user=self.student, kind="lesson").exists())
        self.assertTrue(Notification.objects.filter(
            user=self.parent, kind="lesson").exists())
        self.assertTrue(user_can_join_lesson(self.parent, lesson))
        duplicate = self.admin_client.post("/api/bookings/%s/decide/" % ref, {
            "approve": True, "studentId": self.admission.code,
            "startTs": start, "teacher": self.teacher.name,
        }, format="json")
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(Lesson.objects.filter(trial_booking=ref).count(), 1)

        visible = self.parent_client.get("/api/lessons/")
        self.assertEqual(visible.status_code, 200)
        self.assertTrue(any(x["id"] == "L-%d" % lesson.id
                            for x in visible.json()["lessons"]))

class ReviewSubmissionTests(TestCase):
    def test_parent_and_student_can_submit_hidden_reviews(self):
        parent = make_user("review-parent@example.com", "parent", "Review Parent")
        student = make_user(
            "review-student@example.com", "student", "Review Student", parent=parent)
        parent_client = APIClient()
        parent_client.force_authenticate(parent)
        student_client = APIClient()
        student_client.force_authenticate(student)

        parent_response = parent_client.post("/api/reviews/submit/", {
            "name": parent.name, "text": "The lessons are clear and helpful.", "stars": 5,
        }, format="json")
        student_response = student_client.post("/api/reviews/submit/", {
            "name": student.name, "text": "I enjoy learning here every week.", "stars": 5,
        }, format="json")
        self.assertEqual(parent_response.status_code, 200)
        self.assertEqual(student_response.status_code, 200)
        self.assertEqual(Review.objects.count(), 2)
        self.assertFalse(Review.objects.filter(active=True).exists())

    def test_unrelated_role_cannot_submit_family_review(self):
        teacher = make_user("review-teacher@example.com", "teacher", "Review Teacher")
        client = APIClient()
        client.force_authenticate(teacher)
        response = client.post("/api/reviews/submit/", {
            "name": teacher.name, "text": "A review from a teacher account.", "stars": 5,
        }, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Review.objects.count(), 0)

class AdminAdmissionAccountFlowTests(TestCase):
    def setUp(self):
        self.admin = make_user(
            "admission-admin@example.com", "admin", "Admission Admin", is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_admin_can_create_parent_login_with_child_admission(self):
        response = self.client.post("/api/admissions/save/", {
            "studentName": "Trial Child", "parentName": "Trial Parent",
            "email": "trial-parent@example.com", "password": "trial-pass-123",
            "phone": "+923001234567", "course": "Tajweed",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        admission = Admission.objects.get(code=response.json()["id"])
        self.assertEqual(admission.parent.email, "trial-parent@example.com")
        self.assertEqual(admission.parent.role, "parent")
        self.assertEqual(admission.user.role, "student")
        self.assertEqual(admission.user.name, "Trial Child")
        self.assertEqual(admission.email, "trial-parent@example.com")

        login = APIClient().post("/api/auth/login/", {
            "email": "trial-parent@example.com", "password": "trial-pass-123",
        }, format="json")
        self.assertEqual(login.status_code, 200)
        parent_client = APIClient()
        parent_client.credentials(HTTP_AUTHORIZATION="Token " + login.json()["token"])
        mine = parent_client.get("/api/admissions/mine/")
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine.json()["regs"][0]["studentName"], "Trial Child")

    def test_existing_parent_email_creates_child_without_changing_parent_login(self):
        parent = make_user(
            "existing-parent@example.com", "parent", "Existing Parent", phone="+923009876543")
        response = self.client.post("/api/admissions/save/", {
            "studentName": "Existing Parent Child", "parentName": parent.name,
            "email": parent.email, "phone": parent.phone, "course": "Noorani Qaida",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        admission = Admission.objects.get(code=response.json()["id"])
        self.assertEqual(admission.parent_id, parent.id)
        self.assertEqual(admission.user.role, "student")
        self.assertEqual(admission.user.parent_id, parent.id)
        self.assertEqual(admission.email, parent.email)
        parent.refresh_from_db()
        self.assertEqual(parent.name, "Existing Parent")
        self.assertTrue(parent.check_password("test-pass-123"))

    def test_editing_child_admission_updates_parent_login_email(self):
        parent = make_user(
            "old-parent-email@example.com", "parent", "Parent Email", phone="+923001122334")
        child = make_user(
            "email-child@child.local", "student", "Email Child",
            phone=parent.phone, parent=parent)
        admission = Admission.objects.create(
            user=child, parent=parent, parent_name=parent.name,
            phone=parent.phone, email=parent.email, course="Tajweed")
        response = self.client.post("/api/admissions/save/", {
            "id": admission.code, "studentName": child.name,
            "parentName": parent.name, "email": "new-parent-email@example.com",
            "phone": parent.phone, "course": "Tajweed",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        parent.refresh_from_db()
        child.refresh_from_db()
        admission.refresh_from_db()
        self.assertEqual(parent.email, "new-parent-email@example.com")
        self.assertEqual(child.email, "email-child@child.local")
        self.assertEqual(admission.email, "new-parent-email@example.com")

    def test_repeated_trial_admission_creation_reuses_existing_child_record(self):
        parent = make_user(
            "repeat-parent@example.com", "parent", "Repeat Parent")
        payload = {
            "studentName": "Repeat Child", "parentName": parent.name,
            "email": parent.email, "course": "Tajweed",
        }
        first = self.client.post("/api/admissions/save/", payload, format="json")
        second = self.client.post("/api/admissions/save/", payload, format="json")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(Admission.objects.filter(parent=parent).count(), 1)

    def test_new_admission_requires_a_login_email(self):
        response = self.client.post("/api/admissions/save/", {
            "studentName": "No Login Email", "course": "Tajweed",
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "email_required")
        self.assertFalse(Admission.objects.filter(course="Tajweed").exists())

    def test_new_student_login_requires_password(self):
        response = self.client.post("/api/admissions/save/", {
            "studentName": "No Password", "email": "no-password@example.com",
            "course": "Tajweed",
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "password_required")
        self.assertFalse(User.objects.filter(email="no-password@example.com").exists())

    def test_editing_child_admission_does_not_replace_child_email_with_parent_email(self):
        parent = make_user(
            "edit-parent@example.com", "parent", "Edit Parent", phone="+923001112233")
        child = make_user(
            "child-internal@child.local", "student", "Edit Child",
            phone=parent.phone, parent=parent)
        admission = Admission.objects.create(
            user=child, parent=parent, parent_name=parent.name, phone=parent.phone,
            email=parent.email, course="Tajweed")
        response = self.client.post("/api/admissions/save/", {
            "id": admission.code, "studentName": "Updated Child",
            "parentName": parent.name, "email": parent.email,
            "phone": parent.phone, "course": "Tajweed",
        }, format="json")
        self.assertEqual(response.status_code, 200)
        child.refresh_from_db()
        admission.refresh_from_db()
        self.assertEqual(child.email, "child-internal@child.local")
        self.assertEqual(child.name, "Updated Child")
        self.assertEqual(admission.email, parent.email)

class PublicContentVisibilityTests(TestCase):
    def test_public_content_excludes_unpublished_drafts(self):
        from .models import Faq, NewsItem, SiteSettings, Slot, Step

        Faq.objects.create(q="Visible question", a="Visible answer", active=True)
        Faq.objects.create(q="Draft question", a="Draft answer", active=False)
        Slot.objects.create(label="Visible slot", active=True)
        Slot.objects.create(label="Draft slot", active=False)
        Step.objects.create(text="Visible step", active=True)
        Step.objects.create(text="Draft step", active=False)
        NewsItem.objects.create(title="Visible news", active=True)
        NewsItem.objects.create(title="Draft news", active=False)
        SiteSettings.load()

        response = APIClient().get("/api/content/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([row["q"] for row in data["faqs"]], ["Visible question"])
        self.assertEqual([row["label"] for row in data["slots"]], ["Visible slot"])
        self.assertEqual([row["text"] for row in data["steps"]], ["Visible step"])
        self.assertEqual([row["title"] for row in data["news"]], ["Visible news"])

        public_faqs = APIClient().get("/api/faqs/").json()
        self.assertEqual([row["q"] for row in public_faqs], ["Visible question"])
        admin = make_user("content-admin@example.com", "admin", "Content Admin", is_staff=True)
        admin_client = APIClient()
        admin_client.force_authenticate(admin)
        admin_faqs = admin_client.get("/api/faqs/").json()
        self.assertEqual(len(admin_faqs), 2)


class ProductionLearningJourneyTests(TestCase):
    """Exercise the customer journey across the same REST endpoints used by the UI."""

    def test_registration_payment_scheduling_attendance_and_progress(self):
        course = Course.objects.create(name="Journey Tajweed", fee=100)
        package = Package.objects.create(
            name="Journey Monthly", slug="journey-monthly", course=course,
            price=100, duration_min=30)
        teacher = make_user(
            "journey-teacher@example.com", "teacher", "Journey Teacher")
        profile = TeacherProfile.objects.create(
            user=teacher, name=teacher.name, active=True)
        profile.courses.set([course])
        admin = make_user(
            "journey-admin@example.com", "admin", "Journey Admin", is_staff=True)

        # 1. Public family registration creates a parent, child and admission.
        public = APIClient()
        signup = public.post("/api/auth/family-signup/", {
            "kind": "family",
            "name": "Journey Parent",
            "email": "journey-parent@example.com",
            "password": "parent-pass-123",
            "kids": [{
                "name": "Journey Student",
                "password": "student-pass-123",
                "course": course.name,
                "package": package.slug,
            }],
        }, format="json")
        self.assertEqual(signup.status_code, 200, signup.json())
        student_data = signup.json()["students"][0]
        admission = Admission.objects.get(code=student_data["id"])
        parent = User.objects.get(email="journey-parent@example.com")
        self.assertEqual(admission.parent_id, parent.id)
        self.assertEqual(admission.user.name, "Journey Student")

        # 2. Package selection creates an unpaid invoice; parent requests cash,
        #    and only an admin can confirm receipt.
        invoice_ref = student_data["invoiceRef"]
        self.assertTrue(invoice_ref)
        invoice = Invoice.objects.get(ref=invoice_ref)
        self.assertEqual(invoice.status, "unpaid")
        parent_client = APIClient()
        parent_client.force_authenticate(parent)
        cash_request = parent_client.post(
            "/api/invoices/%s/request_cash/" % invoice_ref, format="json")
        self.assertEqual(cash_request.status_code, 200, cash_request.json())
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "pending_cash")

        admin_client = APIClient()
        admin_client.force_authenticate(admin)
        confirmed = admin_client.post(
            "/api/invoices/%s/pay/" % invoice_ref,
            {"method": "cash"}, format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.json())
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "paid")

        # 3. Admin schedules the selected teacher for the registered student.
        start_ts = int((timezone.now() + timedelta(minutes=5)).timestamp() * 1000)
        scheduled = admin_client.post("/api/lessons/schedule/", {
            "studentId": admission.code,
            "course": course.name,
            "teacher": teacher.name,
            "startTs": start_ts,
            "durMin": 30,
        }, format="json")
        self.assertEqual(scheduled.status_code, 201, scheduled.json())
        lesson_data = scheduled.json()["lesson"]
        lesson = Lesson.objects.get(pk=lesson_data["id"].split("-")[1])
        self.assertEqual(lesson.teacher_id, teacher.id)
        self.assertEqual(lesson.student_code, admission.code)
        self.assertEqual(lesson.status, "scheduled")

        # 4. Student logs in with the Student ID and joins the correct room.
        student_client = APIClient()
        login = student_client.post("/api/auth/login/", {
            "email": admission.code,
            "password": "student-pass-123",
        }, format="json")
        self.assertEqual(login.status_code, 200, login.json())
        student_client.credentials(
            HTTP_AUTHORIZATION="Token " + login.json()["token"])
        joined = student_client.post("/api/lessons/mark_attendance/", {
            "room": lesson.room,
            "role": "teacher",  # untrusted client role must not override the student token
            "studentId": admission.code,
        }, format="json")
        self.assertEqual(joined.status_code, 200, joined.json())
        self.assertTrue(joined.json()["matched"])
        lesson.refresh_from_db()
        self.assertEqual(lesson.attended.get(admission.code), 1)
        admission.refresh_from_db()
        self.assertEqual(admission.attendance, 1)

        # 5. Assigned teacher records learning progress; the family can read it.
        teacher_client = APIClient()
        teacher_client.force_authenticate(teacher)
        saved = teacher_client.post("/api/admissions/update_progress/", {
            "studentId": admission.code,
            "sabaq": "Surah Al-Fatiha",
            "sabqi": "Previous lesson revision",
            "manzil": "Last week's revision",
            "note": "Good progress",
        }, format="json")
        self.assertEqual(saved.status_code, 200, saved.json())

        progress = parent_client.get(
            "/api/admissions/progress_value/?studentId=%s" % admission.code)
        self.assertEqual(progress.status_code, 200, progress.json())
        self.assertEqual(progress.json()["progress"]["sabaq"], "Surah Al-Fatiha")
        self.assertEqual(progress.json()["progress"]["attendance"], 1)
        self.assertEqual(progress.json()["progress"]["note"], "Good progress")


class ParentHomeworkAndLessonReportTests(TestCase):
    def setUp(self):
        self.parent = make_user("report-parent@example.com", "parent", "Parent")
        self.child = make_user("report-child@example.com", "student", "Child", parent=self.parent)
        self.teacher = make_user("report-teacher@example.com", "teacher", "Teacher")
        self.admission = Admission.objects.create(
            user=self.child, parent=self.parent, code="NQ-RPT001",
            email=self.parent.email, course="Noorani Qaida",
        )
        self.lesson = Lesson.objects.create(
            course="Noorani Qaida", teacher=self.teacher, teacher_name=self.teacher.name,
            student_code=self.admission.code, student_uid=self.child.id,
            starts_at=timezone.now(), duration_min=30, status="live",
            room="class-report-001",
        )
        self.teacher_client = APIClient()
        self.teacher_client.force_authenticate(self.teacher)
        self.parent_client = APIClient()
        self.parent_client.force_authenticate(self.parent)

    def test_parent_cannot_end_a_child_class(self):
        response = self.parent_client.post(
            "/api/lessons/%d/end/" % self.lesson.id,
            {"progressReport": "Report", "homeworkDetail": "Homework"}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_teacher_cannot_end_class_without_report_and_homework(self):
        response = self.teacher_client.post(
            "/api/lessons/%d/end/" % self.lesson.id,
            {"progressReport": "Completed today's lesson."}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "homework_required")
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, "live")

    def test_teacher_report_and_homework_are_saved_before_class_ends(self):
        response = self.teacher_client.post(
            "/api/lessons/%d/end/" % self.lesson.id,
            {"progressReport": "Read Al-Fatiha with correct makharij.",
             "homeworkDetail": "Revise Al-Fatiha five times.",
             "teacherRemarks": "Good effort."}, format="json")
        self.assertEqual(response.status_code, 200, response.json())
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, "ended")
        self.assertEqual(self.lesson.progress_report, "Read Al-Fatiha with correct makharij.")
        assignment = Assignment.objects.get(student_code=self.admission.code)
        self.assertEqual(assignment.desc, "Revise Al-Fatiha five times.")
        self.assertEqual(assignment.feedback, "Good effort.")
        listing = self.parent_client.get("/api/assignments/").json()["assignments"]
        self.assertEqual(listing[0]["studentName"], "Child")
        self.assertEqual(listing[0]["desc"], "Revise Al-Fatiha five times.")
        denied = self.parent_client.post(
            "/api/assignments/%d/submit/" % assignment.id,
            {"work": "I completed it."}, format="json")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"], "parents_cannot_submit_homework")


class ParentQuizResultRemarkTests(TestCase):
    def test_parent_sees_child_marks_and_teacher_remarks_but_cannot_attempt(self):
        parent = make_user("remark-parent@example.com", "parent", "Parent")
        child = make_user("remark-child@example.com", "student", "Child", parent=parent)
        admin = make_user("remark-admin@example.com", "admin", "Admin", is_staff=True)
        Admission.objects.create(user=child, parent=parent, code="NQ-RMK001",
                                 email=parent.email, course="Tajweed")
        quiz = Quiz.objects.create(title="Tajweed Quiz", course="Tajweed", active=True,
                                   questions=[{"q": "Q?", "choices": ["A", "B"], "answer": 1}])
        attempt = Attempt.objects.create(quiz=quiz, user=child, student_code="NQ-RMK001",
                                         score=1, total=1)
        admin_client = APIClient()
        admin_client.force_authenticate(admin)
        remark = admin_client.post("/api/attempts/%d/remark/" % attempt.id,
                                   {"remarks": "Excellent recitation."}, format="json")
        self.assertEqual(remark.status_code, 200, remark.json())

        parent_client = APIClient()
        parent_client.force_authenticate(parent)
        quiz_response = parent_client.get("/api/quizzes/").json()
        quizzes = quiz_response["quizzes"] if isinstance(quiz_response, dict) else quiz_response
        attempts = parent_client.get("/api/attempts/").json()["attempts"]
        self.assertEqual([q["title"] for q in quizzes], ["Tajweed Quiz"])
        self.assertEqual(attempts[0]["studentName"], "Child")
        self.assertEqual(attempts[0]["score"], 1)
        self.assertEqual(attempts[0]["total"], 1)
        self.assertEqual(attempts[0]["remarks"], "Excellent recitation.")
        denied = parent_client.post("/api/quizzes/%d/submit/" % quiz.id,
                                    {"studentId": "NQ-RMK001", "answers": [1]}, format="json")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"], "parents_cannot_attempt_quizzes")



class StartupSetupWizardTests(TestCase):
    def setUp(self):
        self.admin = make_user("wizard-admin@example.com", "admin", "Wizard Admin", is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_admin_can_autosave_and_resume_draft(self):
        response = self.client.patch("/api/startup-setup/", {
            "currentStep": "identity",
            "completedSteps": ["welcome"],
            "data": {"identity": {"name": "NoorQuran Test", "tagline": "Learn Quran"}},
        }, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "in_progress")
        resumed = self.client.get("/api/startup-setup/")
        self.assertEqual(resumed.json()["data"]["identity"]["name"], "NoorQuran Test")
        self.assertEqual(resumed.json()["currentStep"], "identity")

    def test_cleanup_requires_confirmation_and_never_deletes_admin(self):
        student = make_user("wizard-student@example.com", "student", "Test Student")
        Admission.objects.create(user=student, course="Qaida")
        preview = self.client.post("/api/startup-setup/", {
            "action": "preview_cleanup", "categories": ["students"],
        }, format="json")
        self.assertEqual(preview.status_code, 200)
        self.assertGreaterEqual(preview.json()["total"], 2)
        denied = self.client.post("/api/startup-setup/", {
            "action": "cleanup", "categories": ["students"], "confirmation": "wrong",
        }, format="json")
        self.assertEqual(denied.status_code, 400)
        deleted = self.client.post("/api/startup-setup/", {
            "action": "cleanup", "categories": ["students"], "confirmation": "DELETE TEST DATA",
        }, format="json")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(User.objects.filter(pk=student.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

    def test_non_admin_cannot_access_startup_setup(self):
        parent = make_user("wizard-parent@example.com", "parent", "Parent")
        client = APIClient()
        client.force_authenticate(parent)
        response = client.get("/api/startup-setup/")
        self.assertEqual(response.status_code, 403)
