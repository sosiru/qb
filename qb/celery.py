import os

from celery import Celery
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "qb.settings")
app = Celery("qb")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
app.conf.beat_schedule = {
    "holiday-greetings": {"task": "notifications.tasks.holiday_greetings", "schedule": crontab(hour=9, minute=0)},
    "monthly-reviews": {"task": "notifications.tasks.monthly_reviews", "schedule": crontab(day_of_month=1, hour=8, minute=0)},
}
