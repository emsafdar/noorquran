# NoorQuran Academy — Django Backend

This is the **complete backend** for the NoorQuran online-academy platform,
replacing the Perchance server-plugin. It gives you your own server with a
**real database (PostgreSQL)** of unlimited size.

No programming knowledge needed to follow this file — just follow the steps.
Any Django developer (or hosting support) can deploy it from here.

---

## Option A — Try it on your own computer (5 minutes, free)

You need **Python 3.12** installed (from python.org).

```bash
cd noorquran-django-backend
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser     # <-- your admin login (email + password)
python manage.py runserver
```

Open **http://127.0.0.1:8000/api/content/** — you should see `{"settings": ...}`.
That means the backend is alive.

Log into the free staff panel at **http://127.0.0.1:8000/admin/** with the
email + password you just created. Everything (users, courses, reviews,
settings…) can also be managed here.

> This mode uses a small local database file (`db.sqlite3`) and is only for
> testing — not for real students.

## Option B — Real production server (recommended)

You need **Docker** on any VPS (Hetzner, Contabo, DigitalOcean… cheapest
server is enough to start).

```bash
cd noorquran-django-backend
# edit docker-compose.yml: set DJANGO_SECRET_KEY to a long random string
docker compose up --build -d
docker compose exec web python manage.py createsuperuser
```

Your API is now live at `http://YOUR-SERVER-IP:8000/api/`. This setup uses
**PostgreSQL** (big database, safe storage) + **Redis** (live classroom +
notifications). Data survives restarts (stored in the `pgdata` volume —
back it up regularly).

## First setup (same as the old system)

1. The **first user ever created is the admin**: either `createsuperuser`
   above, or sign up once through the app.
2. Open `/admin/` (or your academy's Admin panel later) and fill in:
   **Site settings** (contact number, brand, fees), **Courses**, **Packages**,
   **FAQs**, **Slots**, **News**, **Legal pages**.
3. Create teacher logins; assign them courses (moves them to active staff).
4. Register students/parents.

## Connecting your website to it

Use the ready-made static frontend (see `../noorquran-static-frontend/`,
deployed to Cloudflare Pages). Before uploading it, set its two values:

- `window.NQ_API_BASE = "https://YOUR-DJANGO-HOST"` (REST under `/api/`)
- `window.NQ_WS_BASE = "wss://YOUR-DJANGO-HOST"` (classroom sockets)

The endpoint table below is the full specification (it also mirrors the
previous server's record shapes: `u-`/`t-`/`L-`/`NQ-` ids, `{ok: ...}`
responses, same error strings).

## API endpoints (for your developer)

Base URL: `/api/`. Login returns a token — send it as
`Authorization: Token <token>` on every later request.

| Old RPC            | New endpoint                                  |
|--------------------|-----------------------------------------------|
| signup (first user = admin; afterwards `request_only`) | POST /api/auth/signup/ |
| teacherSignup (instant teacher login) | POST /api/auth/teacher-signup/ |
| familySignup (self → `{students:[{id,course}]}`) | POST /api/auth/family-signup/ |
| addChild → `{student:{id,name,course}}` | POST /api/auth/add-child/ |
| login (email OR Student ID + password) | POST /api/auth/login/ |
| logout / me        | POST /api/auth/logout/, GET /api/auth/me/     |
| changePassword / updateProfile | POST /api/auth/change-password/, /api/auth/update-profile/ |
| requestReset / confirmReset | POST /api/auth/request-reset/ (returns `demoCode`; also printed to console — wire SMS/WhatsApp here), POST /api/auth/confirm-reset/ `{email,code,newPassword}` → `{token,user}` |
| setupNeeded        | GET /api/auth/setup-needed/                   |
| getContent (settings nested + all lists + kpis) | GET /api/content/ |
| saveSettings (nested `{contact,fees,trial,hero,site,kpis}`) | PUT /api/settings/ (admin) |
| listCourses/saveCourse/deleteCourse | GET /api/courses/, POST, PATCH/DELETE /api/courses/:slug/ (create: `id` accepted as slug) |
| packages (full list incl. hidden) | /api/packages/ (same pattern) |
| listReviews (full list)/saveReview/deleteReview | /api/reviews/ (same pattern, `r-` ids) |
| **submitReview** (parents/students only) | POST /api/reviews/submit/ (throttled 5/hour, saved hidden) |
| faqs/slots/steps/news (full lists)/pages | /api/faqs/, /api/slots/, /api/steps/, /api/news/ (`f-`/`s-`/`h-`/`n-` ids), PUT /api/pages/:slug/ |
| myRegs/listRegs (`{regs,total}`) | GET /api/admissions/mine/ (`?phone=` logged-out), GET /api/admissions/?limit= |
| saveReg/deleteReg/updateProgress/getProgress | POST /api/admissions/save/ (`{ok,id}`), DELETE /api/admissions/remove/?code=, POST /api/admissions/update_progress/, GET /api/admissions/progress_value/?studentId= |
| bookTrial/listBookings/decideBooking | POST /api/bookings/ (public → `{ok,id}`), GET /api/bookings/ (`{ok,total,bookings}`), POST /api/bookings/:ref/decide/ (approve auto-reserves teacher + creates lesson) |
| fileRequest/listRequests/decideRequest | POST /api/requests/ (public → `{ok,id}`), GET /api/requests/, POST /api/requests/:id/decide/ (`{ok,request}`, creates login + admission, teacher link) |
| scheduleLesson/requestLesson/confirmLesson/cancelLesson/listLessons | POST /api/lessons/schedule|request_lesson/ (`{ok,lesson}`), POST /api/lessons/:id/confirm|cancel|join_group|leave_group/ (`L-` ids), GET /api/lessons/?from=&to=, POST /api/lessons/mark_attendance/ (public), GET /api/lessons/live_rooms/ |
| saveQuiz/listQuizzes/submitQuiz/myAttempts | /api/quizzes/ (students never receive answers), POST /api/quizzes/:id/submit/, GET /api/attempts/?studentId= |
| saveAssignment/listAssignments/submitAssignment/gradeAssignment | /api/assignments/ (`H-` ids) + POST .../:id/submit|grade/ |
| issueCertificate/verifyCertificate | POST /api/certs/issue/, GET /api/certs/verify/?code=NQ-... (public) |
| saveInvoice/listInvoices/payInvoice/deleteInvoice | POST /api/invoices/save/ (family discount auto-applies), GET /api/invoices/, POST /api/invoices/:ref/pay/, DELETE /api/invoices/:ref/ |
| sendMessage/listContacts/listThreads/listMessages/markMsgRead | POST /api/messages/ (`M-` ids), GET /api/messages/contacts|threads|history/?withUid=, POST /api/messages/mark_read/ |
| saveMaterial/listMaterials/deleteMaterial | /api/materials/ (`MT-` ids) |
| fileComplaint/listComplaints/respondComplaint | POST /api/complaints/ (`CP-` ids), GET, POST /api/complaints/:id/respond/ |
| savePayroll/listPayrolls/payPayroll/deletePayroll | /api/payrolls/ (`PR-` ids) + POST .../:id/pay/ |
| listNotifications/markNotifRead | GET /api/notifications/ (`{notifications,unread}`), POST /api/notifications/mark_read/ |
| admin users (`{ok,total,users}` + parentUid/studentId) | GET /api/users/, POST /api/users/:id/set_role|set_active|reset_password|approve_teacher/, POST /api/users/create_user/, GET /api/users/export/, POST /api/users/import_users/ |
| teacher profile + courses | GET+PUT /api/teachers/mine/, POST /api/users/:id/set_courses/ |
| Live classroom WS  | `ws(s)://HOST/ws/class/<room>/` — JSON `{t: signal|chat|sync|join|leave, ...}` relayed to the room |
| Live notifications WS | `ws(s)://HOST/ws/notifs/?token=<token>` |

## Production checklist (for your developer)

- Set `DJANGO_DEBUG=0`, a long `DJANGO_SECRET_KEY`, and real `DJANGO_ALLOWED_HOSTS`
- Serve behind HTTPS (Caddy/Nginx) — required for camera/mic in browsers
- Set `CORS_ALLOWED_ORIGINS` to your website address
- Back up Postgres daily (`pg_dump`) and store it off-server
- Wire the reset-code sender (currently printed to console) to SMS/WhatsApp
- Replace demo invoice payment with JazzCash/Stripe webhook before taking money
