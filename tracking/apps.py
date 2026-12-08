from django.apps import AppConfig


class TrackingConfig(AppConfig):
    name = 'tracking'

    def ready(self):
        # Customer email on every tracking update (see tracking/notify.py)
        from . import notify  # noqa: F401
