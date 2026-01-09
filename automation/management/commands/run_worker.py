from django.core.management.base import BaseCommand

# Importamos la CLASE del adaptador, no la funcion (lo dejamos por compatibilidad aunque el worker use execute_task)
from automation.adapters.interaction_adapter import InteractionAdapter  # noqa: F401
from automation.services.worker_service import WorkerService


class Command(BaseCommand):
    help = "Procesa InteractionTasks pendientes usando el bot de interaccion rapida."

    def handle(self, *args, **options):
        self.stdout.write("[worker] Iniciando worker de InteractionTasks...")
        WorkerService().run_forever()
