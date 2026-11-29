"""Regression tests for the LMS security rules.

Run locally with:
    python manage.py test academy -v 2
"""
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .models import AccountRequest, Admission, Cert, Course, Invoice, Lesson, TeacherProfile, User
from .routing import websocket_urlpatterns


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


class TeacherCourseAssignmentTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.course = Course.objects.create(name="Noorani Qaida", fee=40)
        self.hidden = Course.objects.create(name="Hidden Course", fee=10, active=False)
        self.profile = TeacherProfile.objects.create(name="Teacher One", active=False)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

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


class LessonPermissionTests(TestCase):
    def setUp(self):
        self.admin = make_user("admin@example.com", "admin", "Admin", is_staff=True)
        self.teacher = make_user("teacher@example.com", "teacher", "Teacher One")
        self.other = make_user("other@example.com", "teacher", "Teacher Two")
        self.parent = make_user("parent@example.com", "parent", "Parent")
        self.adm = Admission.objects.create(user=self.parent, code="NQ-TEST01",
                                            email=self.parent.email)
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

    def test_open_lesson_cannot_be_edited_or_deleted(self):
        lesson = self.make_lesson(status="live", when=timezone.now())
        self.client.force_authenticate(self.teacher)
        res = self.client.patch("/api/lessons/%d/" % lesson.pk, {"title": "Changed"},
                                format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.delete("/api/lessons/%d/" % lesson.pk)
        self.assertEqual(res.status_code, 400)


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
                "name": "Fake Name", "role": "admin",
            })
            msg = await comm.receive_json_from()
            self.assertEqual(msg["kind"], "roster")
            self.assertEqual(msg["members"][0]["role"], "student")
            self.assertEqual(msg["members"][0]["name"], "Parent")
            await comm.disconnect()
        async_to_sync(run)()

    def test_unknown_room_is_rejected(self):
        async def run():
            comm = self.communicator(self.teacher, room="class-does-not-exist")
            connected, _ = await comm.connect()
            self.assertFalse(connected)
        async_to_sync(run)()
