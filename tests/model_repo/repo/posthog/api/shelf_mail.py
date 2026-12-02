from django.conf import settings
from django.utils.module_loading import import_string


def mailer():
    return import_string(settings.EMAIL_BACKEND)()
