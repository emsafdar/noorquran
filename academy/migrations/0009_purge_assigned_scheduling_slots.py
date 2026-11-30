from django.db import migrations


def purge_final_availability_slots(apps, schema_editor):
    """Remove temporary availability slots from already-scheduled requests."""
    ClassRequest = apps.get_model("academy", "ClassRequest")
    weekday_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for cr in ClassRequest.objects.filter(
        status__in=("scheduled", "ready", "cancelled"),
        assigned_teacher__isnull=False,
        lesson__isnull=False,
    ):
        slots = list(cr.slots.all().order_by("rank", "id"))
        if not slots:
            continue
        if not cr.timetable:
            cr.timetable = [{
                "id": "TS-%d" % (s.rank or i + 1),
                "label": s.start_time or ("timeslot%d" % (s.rank or i + 1)),
                "weekday": s.weekday,
                "weekdayLabel": weekday_names[s.weekday]
                if s.weekday is not None and 0 <= s.weekday <= 6 else "",
                "startTime": s.start_time or "",
                "startTs": s.start_ts or 0,
                "durationMin": s.duration_min or cr.duration_min or 30,
                "teacherName": cr.assigned_teacher.name,
                "teacher": cr.assigned_teacher.name,
            } for i, s in enumerate(slots)]
        cr.selected_slot = None
        cr.save(update_fields=["timetable", "selected_slot"])
        cr.slots.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("academy", "0008_package_lock_schedule_access"),
    ]

    operations = [
        migrations.RunPython(purge_final_availability_slots, migrations.RunPython.noop),
    ]
