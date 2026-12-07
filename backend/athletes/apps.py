from django.apps import AppConfig


class AthletesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "athletes"

    def ready(self) -> None:
        from celery.signals import task_postrun, task_prerun

        from . import rebuild_lock

        # weak=False: the handlers are module functions, but keep them connected regardless.
        task_prerun.connect(rebuild_lock._task_started, weak=False)
        task_postrun.connect(rebuild_lock._task_finished, weak=False)
