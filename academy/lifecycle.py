"""Time-based lesson lifecycle shared by API requests and the scheduled cron."""
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from .models import Lesson


def _room_group(room):
    value = str(room or "")[:64]
    return "class_%s" % "".join(
        char if (char.isalnum() or char in "-_") else "_"
        for char in value
    )


def advance_lesson_lifecycle(now=None):
    """Promote scheduled lessons at start and close them at their exact end.

    This is idempotent, so it is safe to run from Vercel Cron and opportunistically
    before API/WebSocket access. Teacher/student presence never changes the clock.
    """
    now = now or timezone.now()
    started_ids, ended = [], []
    with transaction.atomic():
        lessons = list(
            Lesson.objects.select_for_update()
            .filter(status__in=("scheduled", "live"), starts_at__isnull=False,
                    starts_at__lte=now)
            .order_by("starts_at")[:2000]
        )
        for lesson in lessons:
            end_at = lesson.starts_at + timedelta(minutes=max(1, lesson.duration_min or 30))
            if end_at <= now:
                if lesson.status != "ended":
                    lesson.status = "ended"
                    lesson.save(update_fields=["status"])
                    ended.append((lesson.id, lesson.room))
            elif lesson.status == "scheduled":
                lesson.status = "live"
                lesson.save(update_fields=["status"])
                started_ids.append(lesson.id)

    # Close connected clients at scheduled end, independent of teacher actions.
    layer = get_channel_layer()
    if layer:
        for lesson_id, room in ended:
            try:
                async_to_sync(layer.group_send)(
                    _room_group(room),
                    {"type": "class.ended", "lessonId": "L-%d" % lesson_id},
                )
            except Exception:
                # The database state remains authoritative; clients also re-check
                # the lesson window when reconnecting.
                pass
    return {"started": started_ids, "ended": [lesson_id for lesson_id, _ in ended]}
