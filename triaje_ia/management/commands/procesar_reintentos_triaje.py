import time

from django.conf import settings
from django.core.management.base import BaseCommand

from triaje_ia.recovery import _ejecutar_ciclo_recuperacion
from triaje_ia.services import recuperar_trabajos_interrumpidos


class Command(BaseCommand):
    help = 'Procesa la cola persistente y recupera trabajos interrumpidos del motor de triaje activo.'

    def add_arguments(self, parser):
        parser.add_argument('--limite', type=int, default=20, help='Máximo de registros a procesar por ciclo.')
        parser.add_argument('--continuo', action='store_true', help='Ejecuta el recuperador de forma periódica.')
        parser.add_argument('--intervalo', type=float, default=settings.TRIAJE_RECOVERY_INTERVAL_SEGUNDOS,
                            help='Segundos entre ciclos en modo --continuo.')

    def handle(self, *args, **options):
        limite = options['limite']
        if not options['continuo']:
            resultado = recuperar_trabajos_interrumpidos(limite=limite)
            self.stdout.write(str(resultado))
            return

        intervalo = max(5.0, float(options['intervalo']))
        while True:
            _ejecutar_ciclo_recuperacion(limite=limite)
            time.sleep(intervalo)
