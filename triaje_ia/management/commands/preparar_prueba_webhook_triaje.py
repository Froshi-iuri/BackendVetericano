import json
import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from peticiones.models import Peticiones
from triaje_ia.escenarios_demo import ESCENARIOS_DEMO
from triaje_ia.models import TriajePeticion
from triaje_ia.services import (
    HEADER_DISPATCH_TOKEN,
    HEADER_IDEMPOTENCY_KEY,
    HEADER_TRIAJE_WEBHOOK_SECRET,
    _ahora_local,
    coincide_con_escenario_demo,
    evaluar_privacidad_para_gemini,
    sanitizar_texto_pii_para_ia,
    triaje_django_activo,
)


class Command(BaseCommand):
    help = (
        'Autoriza y encola un escenario sintético para Django o prepara el despacho de prueba de n8n.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--id-peticion', type=int, required=True, help='ID de la petición ficticia de prueba.')
        parser.add_argument(
            '--escenario', choices=ESCENARIOS_DEMO, required=True,
            help='Escenario sintético cuya descripción exacta se coteja antes de autorizar el despacho.',
        )
        parser.add_argument(
            '--foto-duplicados-url', default='',
            help='URL Cloudinary del único adjunto sintético del caso urgente, para la comparación DINOv2.',
        )

    @transaction.atomic
    def handle(self, *args, **options):
        id_peticion = int(options['id_peticion'])
        escenario = options['escenario']
        foto_duplicados = options['foto_duplicados_url'].strip()
        usar_django = triaje_django_activo()
        triaje_existente = TriajePeticion.objects.select_for_update().filter(peticion_id=id_peticion).first()
        peticion = (
            Peticiones.objects.select_for_update()
            .prefetch_related('evidenciapeticiones_set')
            .filter(pk=id_peticion)
            .first()
        )
        if not peticion:
            raise CommandError(f'La petición #{id_peticion} no existe.')

        descripcion = str(peticion.descripcion or '').strip()
        if not coincide_con_escenario_demo(peticion, escenario, foto_duplicados=foto_duplicados):
            raise CommandError(
                'La petición debe tener la descripción exacta del escenario, estar sin asignación '
                'y cumplir la lista de IDs si está configurada. Se permite un único adjunto con '
                'la URL aprobada para duplicados, solo en el caso urgente y con coordenadas válidas.'
            )

        es_seguro, motivos = evaluar_privacidad_para_gemini(
            descripcion,
            sanitizar_texto_pii_para_ia(descripcion),
            permitir_denuncias_reales=False,
            prueba_ficticia_autorizada=True,
        )
        if not es_seguro:
            raise CommandError(
                f'Seguridad: la petición contiene datos confidenciales o PII residual ({", ".join(motivos)}).'
            )

        if triaje_existente and (
            triaje_existente.estado_analisis == TriajePeticion.ANALISIS_COMPLETADO
            or (usar_django and triaje_existente.estado_analisis == TriajePeticion.ANALISIS_EN_PROCESO)
            or triaje_existente.decision_prioridad != TriajePeticion.DECISION_PENDIENTE
            or triaje_existente.decision_veterinario != TriajePeticion.DECISION_PENDIENTE
        ):
            raise CommandError(
                f'La petición #{id_peticion} tiene un triaje en proceso, completado o con decisión humana.'
            )

        if usar_django:
            from triaje_ia.worker import encolar_triaje_django

            resultado = encolar_triaje_django(peticion, reintentar=True)
            if not resultado['ejecutado']:
                raise CommandError('El triaje de prueba no se puede encolar en su estado actual.')
            TriajePeticion.objects.filter(pk=resultado['id_triaje']).update(resultado_raw={
                'escenario_demo': escenario, 'foto_duplicados_demo': foto_duplicados,
            })
            self.stdout.write(json.dumps(resultado, ensure_ascii=False))
            return

        ahora = _ahora_local() or timezone.now()
        token = uuid.uuid4().hex
        clave_idem = f'triaje-pet-{id_peticion}'

        triaje, _ = TriajePeticion.objects.update_or_create(
            peticion_id=id_peticion,
            defaults={
                'clave_idempotencia': clave_idem,
                'despacho_token': token,
                'estado_envio': TriajePeticion.ENVIO_ENVIADO,
                'estado_analisis': TriajePeticion.ANALISIS_EN_PROCESO,
                'enviado_en': ahora,
                'lease_expira_en': None,
                'proximo_reintento_en': None,
                'prioridad_original': peticion.prioridad,
                'resultado_raw': {
                    'escenario_demo': escenario,
                    'foto_duplicados_demo': foto_duplicados,
                },
            },
        )

        salida = {
            'id_peticion': id_peticion,
            'id_triaje': triaje.id_triaje,
            'clave_idempotencia': triaje.clave_idempotencia,
            'despacho_token': token,
            'headers_requeridos': {
                'Content-Type': 'application/json',
                HEADER_TRIAJE_WEBHOOK_SECRET: '<TRIAJE_N8N_WEBHOOK_SECRET>',
                HEADER_IDEMPOTENCY_KEY: triaje.clave_idempotencia,
                HEADER_DISPATCH_TOKEN: token,
            },
            'payload_webhook': {
                'id_peticion': id_peticion,
                'clave_idempotencia': triaje.clave_idempotencia,
                'despacho_token': token,
            },
        }
        self.stdout.write(json.dumps(salida, ensure_ascii=False, indent=2))
