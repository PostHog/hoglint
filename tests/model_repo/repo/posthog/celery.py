from celery import Celery
from django.dispatch import Signal

app = Celery("posthog")
app.autodiscover_tasks()

worker_ready = Signal()
