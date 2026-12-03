from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views, views_auth

router = DefaultRouter()
router.register("users", views.UserViewSet, basename="user")
router.register("teachers", views.TeacherProfileViewSet, basename="teacher")
router.register("courses", views.CourseViewSet, basename="course")
router.register("packages", views.PackageViewSet, basename="package")
router.register("reviews", views.ReviewViewSet, basename="review")
router.register("faqs", views.FaqViewSet, basename="faq")
router.register("slots", views.SlotViewSet, basename="slot")
router.register("steps", views.StepViewSet, basename="step")
router.register("news", views.NewsViewSet, basename="news")
router.register("pages", views.PageViewSet, basename="page")
router.register("admissions", views.AdmissionViewSet, basename="admission")
router.register("class_requests", views.ClassRequestViewSet, basename="class_request")
router.register("bookings", views.BookingViewSet, basename="booking")
router.register("requests", views.AccountRequestViewSet, basename="request")
router.register("lessons", views.LessonViewSet, basename="lesson")
router.register("quizzes", views.QuizViewSet, basename="quiz")
router.register("attempts", views.AttemptViewSet, basename="attempt")
router.register("assignments", views.AssignmentViewSet, basename="assignment")
router.register("certs", views.CertViewSet, basename="cert")
router.register("invoices", views.InvoiceViewSet, basename="invoice")
router.register("messages", views.MessageViewSet, basename="message")
router.register("materials", views.MaterialViewSet, basename="material")
router.register("complaints", views.ComplaintViewSet, basename="complaint")
router.register("payrolls", views.PayrollViewSet, basename="payroll")
router.register("notifications", views.NotificationViewSet, basename="notification")

urlpatterns = [
    # --- auth ---
    path("auth/family-signup/", views_auth.FamilySignupView.as_view()),
    path("auth/add-child/", views_auth.AddChildView.as_view()),
    path("auth/teacher-apply/", views_auth.TeacherApplyView.as_view()),
    path("auth/login/", views_auth.LoginView.as_view()),
    path("auth/logout/", views_auth.LogoutView.as_view()),
    path("auth/me/", views_auth.MeView.as_view()),
    path("auth/change-password/", views_auth.ChangePasswordView.as_view()),
    path("auth/update-profile/", views_auth.UpdateProfileView.as_view()),
    path("auth/request-reset/", views_auth.RequestResetView.as_view()),
    path("auth/confirm-reset/", views_auth.ConfirmResetView.as_view()),
    path("auth/setup-needed/", views_auth.SetupNeededView.as_view()),
    # --- public site content (old getContent) ---
    path("content/", views.ContentView.as_view()),
    path("settings/", views.SettingsView.as_view()),
    path("startup-setup/", views.StartupSetupView.as_view()),
    path("dashboard-guide/", views.DashboardGuideView.as_view()),
    path("cron/lesson-lifecycle/", views.LessonLifecycleCronView.as_view()),
    path("", include(router.urls)),
]
