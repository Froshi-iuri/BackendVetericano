"""Ejecutar con vetericano.test_settings y TRIAJE_PRUEBA_POSTGRES=1."""
import os
import subprocess
import sys
import threading
import time
import unittest
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.db import connection, connections
from django.db.backends.signals import connection_created
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from peticiones.models import HistorialAsignacionPeticion, NotificacionPeticion, PeticionPosibleDuplicado
from peticiones.services.alertas_duplicados_service import descartar_duplicado
from triaje_ia.escenarios_demo import ESCENARIOS_DEMO
from triaje_ia.models import TriajePeticion
from triaje_ia.recovery import detener_recuperador_automatico, iniciar_recuperador_automatico_si_aplica
from triaje_ia.services import obtener_config_triaje, recuperar_trabajos_interrumpidos, registrar_resultado_triaje
from peticiones.models import Peticiones
from triaje_ia.tests import _BaseTriajeSqliteTestCase, _MODELOS_AISLADOS
from triaje_ia.worker import _reclamar_siguiente, encolar_triaje_django, procesar_ciclo_django


@unittest.skipUnless(os.getenv('TRIAJE_PRUEBA_POSTGRES') == '1', 'Requiere PostgreSQL local de pruebas')
@override_settings(TRIAJE_ASIGNACION_AUTOMATICA=True, TRIAJE_MAX_CASOS_ACTIVOS_VETERINARIO=1)
class AsignacionPostgresTests(_BaseTriajeSqliteTestCase):
    def setUp(self):
        self.assertEqual(connection.vendor, 'postgresql')
        self.assertIn(connection.settings_dict['HOST'], ('127.0.0.1', 'localhost'))
        self.assertEqual(connection.settings_dict['NAME'], 'test_vetericano')
        self.schema = 'triaje_test_' + uuid.uuid4().hex
        with connection.cursor() as cur:
            cur.execute('CREATE SCHEMA ' + self.schema)
        self.addCleanup(self.limpiar)
        self.usar_schema()
        with connection.schema_editor() as editor:
            for modelo in _MODELOS_AISLADOS:
                editor.create_model(modelo)
        self._crear_datos_base()

    def usar_schema(self):
        with connection.cursor() as cur:
            cur.execute('SET search_path TO ' + self.schema + ', public')
            cur.execute("SET lock_timeout TO '8s'")

    def limpiar(self):
        with connection.cursor() as cur:
            cur.execute('RESET search_path')
            cur.execute('DROP SCHEMA ' + self.schema + ' CASCADE')
        connection.close()

    def completar(self, pk, candidatos=None):
        return registrar_resultado_triaje(pk, {
            'posibles_duplicados': candidatos or [], 'prioridad_sugerida': 'MEDIA',
            'resultado_raw': {'duplicados_meta': {'texto_activo': True}},
        })

    @override_settings(TRIAJE_N8N_ACTIVO=True, TRIAJE_N8N_ASYNC_THREAD=True,
                       TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False)
    def test_registro_android_dispara_asignacion(self):
        with connection.cursor() as cur:
            cur.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
        def usar_schema_del_test(sender, connection, **kwargs):
            with connection.cursor() as cur:
                cur.execute('SET search_path TO ' + self.schema + ', public')
        connection_created.connect(usar_schema_del_test)
        self.addCleanup(connection_created.disconnect, usar_schema_del_test)
        cliente = APIClient()
        cliente.force_authenticate(user=self.ciudadano)
        resp = cliente.post('/api/peticiones/iniciar/', {
            'id_tipo': self.tipo.pk, 'descripcion': 'Simulación de un animal imaginario con collar violeta.',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        pk = resp.data['id_peticion']
        fin = time.monotonic() + 15
        while time.monotonic() < fin:
            if NotificacionPeticion.objects.filter(id_peticion_id=pk, tipo='ASIGNACION').exists():
                break
            time.sleep(0.1)
        p = Peticiones.objects.get(pk=pk)
        self.assertEqual(p.asignado_a_id, self.vet_1.pk)
        self.assertEqual(p.triaje_ia.decision_prioridad, 'PENDIENTE')
        self.assertEqual(p.triaje_ia.modelo_texto_usado, 'reglas_locales_privacidad')
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=p, tipo='ASIGNACION').count(), 1)

    @override_settings(TRIAJE_N8N_ACTIVO=True)
    def test_recuperacion_de_cupo(self):
        ocupada = self._crear_peticion(asignado_a=self.vet_1)
        self._crear_peticion(asignado_a=self.vet_2)
        p = self._crear_peticion()
        self.completar(p.pk)
        recuperar_trabajos_interrumpidos()
        p.refresh_from_db()
        self.assertIsNone(p.asignado_a_id)
        ocupada.id_estado = self.estado_fin
        ocupada.save(update_fields=['id_estado'])
        recuperar_trabajos_interrumpidos()
        recuperar_trabajos_interrumpidos()
        p.refresh_from_db()
        self.assertEqual(p.asignado_a_id, self.vet_1.pk)
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=p, tipo='ASIGNACION').count(), 1)
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=p, tipo='SIN_VETERINARIO').count(), 1)

    @override_settings(TRIAJE_N8N_ACTIVO=True)
    def test_cupo_liberado_con_alerta_sigue_en_revision(self):
        a = self._crear_peticion(asignado_a=self.vet_1)
        self._crear_peticion(asignado_a=self.vet_2)
        p = self._crear_peticion()
        self.completar(p.pk)
        alerta = PeticionPosibleDuplicado.objects.create(peticion_menor=a, peticion_mayor=p)
        a.id_estado = self.estado_fin
        a.save(update_fields=['id_estado'])
        recuperar_trabajos_interrumpidos()
        p.refresh_from_db()
        self.assertIsNone(p.asignado_a_id)
        descartar_duplicado(alerta.pk, usuario_revisor=self.juridico, observacion='Casos independientes')
        p.refresh_from_db()
        self.assertEqual(p.asignado_a_id, self.vet_1.pk)

    def test_ráfaga_con_reintentos_y_cupo(self):
        casos = [self._crear_peticion() for _ in range(4)]
        ids = [p.pk for p in casos] * 2
        barrera = threading.Barrier(len(ids))
        def enviar(pk):
            try:
                self.usar_schema()
                barrera.wait(timeout=10)
                self.completar(pk)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            list(pool.map(enviar, ids))
        for p in casos:
            p.refresh_from_db()
            asignado = p.asignado_a_id is not None
            self.assertEqual(HistorialAsignacionPeticion.objects.filter(id_peticion=p).count(), int(asignado))
            aviso = NotificacionPeticion.objects.get(id_peticion=p)
            self.assertEqual(aviso.tipo, 'ASIGNACION' if asignado else 'SIN_VETERINARIO')
            self.assertEqual(aviso.id_usuario_destino_id, p.asignado_a_id or self.juridico.pk)
        self.assertEqual(Counter(p.asignado_a_id for p in casos), {None: 2, self.vet_1.pk: 1, self.vet_2.pk: 1})

    def test_descartar_ultima_alerta_desbloquea(self):
        a, b, c = [self._crear_peticion() for _ in range(3)]
        alertas = [PeticionPosibleDuplicado.objects.create(peticion_menor=a, peticion_mayor=p) for p in (b, c)]
        self.completar(a.pk, [{'id_peticion': b.pk}, {'id_peticion': c.pk}])
        for alerta, esperado in zip(alertas, (None, self.vet_1.pk)):
            descartar_duplicado(alerta.pk, usuario_revisor=self.juridico, observacion='Casos independientes')
            a.refresh_from_db()
            self.assertEqual(a.asignado_a_id, esperado)
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=a, tipo='ASIGNACION').count(), 1)

    @override_settings(TRIAJE_DJANGO_ACTIVO=True, TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False,
                       DUPLICADOS_DETECCION_AUTOMATICA_ACTIVA=False)
    def test_workers_simultaneos_respetan_cupo_y_asignan_una_vez(self):
        cantidad = 4
        barrera = threading.Barrier(cantidad)

        def radicar(indice):
            try:
                self.usar_schema()
                barrera.wait(timeout=10)
                cliente = APIClient()
                cliente.force_authenticate(user=self.ciudadano)
                respuesta = cliente.post('/api/peticiones/iniciar/', {
                    'id_tipo': self.tipo.pk, 'descripcion': f'Reporte ficticio simultáneo número {indice}.',
                }, format='json')
                self.assertEqual(respuesta.status_code, 201, respuesta.data)
                return respuesta.data['id_peticion'], respuesta.data['numero_radicado']
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=cantidad) as pool:
            radicados = list(pool.map(radicar, range(cantidad)))
        self.assertEqual(len({numero for _, numero in radicados}), cantidad)
        casos = list(Peticiones.objects.filter(pk__in=[pk for pk, _ in radicados]))
        self.assertEqual(len(casos), cantidad)
        self.assertEqual(TriajePeticion.objects.filter(estado_analisis='PENDIENTE').count(), cantidad)

        def procesar(_):
            try:
                self.usar_schema()
                barrera.wait(timeout=10)
                return procesar_ciclo_django(limite=1)['procesados']
            finally:
                connections.close_all()

        with patch('triaje_ia.worker.ejecutar_deteccion_duplicados_triaje', return_value={
            'posibles_duplicados': [], 'parametros': {'texto_activo': True},
        }) as detector, ThreadPoolExecutor(max_workers=len(casos)) as pool:
            self.assertEqual(sum(pool.map(procesar, casos)), 4)
            self.assertEqual(detector.call_count, 4)

        for caso in casos:
            caso.refresh_from_db()
            self.assertEqual(caso.triaje_ia.intentos_envio, 1)
            self.assertEqual(caso.triaje_ia.estado_analisis, 'PARCIAL')
            tipo = 'ASIGNACION' if caso.asignado_a_id else 'SIN_VETERINARIO'
            self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=caso, tipo=tipo).count(), 1)
        self.assertEqual(Counter(caso.asignado_a_id for caso in casos),
                         {None: 2, self.vet_1.pk: 1, self.vet_2.pk: 1})

    @override_settings(TRIAJE_DJANGO_ACTIVO=True, TRIAJE_N8N_ACTIVO=False)
    def test_reinicio_de_proceso_reutiliza_checkpoint_y_asigna_una_vez(self):
        # Windows usa TerminateProcess para ambas operaciones de Popen.
        terminaciones = ('terminate',) if os.name == 'nt' else ('terminate', 'kill')
        for terminacion in terminaciones:
            with self.subTest(terminacion=terminacion):
                caso = self._crear_peticion(con_evidencia=False)
                encolar_triaje_django(caso)
                codigo = """
import sys
from time import sleep
import django
from unittest.mock import patch
from diagnostico_ia.apps import DiagnosticoIaConfig
with patch('dotenv.load_dotenv', return_value=False), patch.object(DiagnosticoIaConfig, 'ready', return_value=None):
    django.setup()
from django.db import connection
from django.test import override_settings
from triaje_ia.worker import procesar_ciclo_django
assert connection.settings_dict['HOST'] in ('127.0.0.1', 'localhost')
connection.settings_dict['NAME'] = 'test_vetericano'
assert sys.argv[1].startswith('triaje_test_') and sys.argv[1].isidentifier()
with connection.cursor() as cur:
    cur.execute('SET search_path TO ' + sys.argv[1] + ', public')
resultado = {'prioridad_sugerida': 'MEDIA', 'justificacion': 'Análisis de prueba',
             'resultado_raw': {'revision_humana_requerida': False}}
with override_settings(TRIAJE_DJANGO_ACTIVO=True, TRIAJE_N8N_ACTIVO=False,
                       TRIAJE_ASIGNACION_AUTOMATICA=True, TRIAJE_MAX_CASOS_ACTIVOS_VETERINARIO=1):
    with patch('triaje_ia.worker._analizar', return_value=resultado), patch(
            'triaje_ia.worker.detectar_y_registrar_duplicados_al_iniciar', side_effect=lambda *a, **kw: sleep(60)):
        procesar_ciclo_django(limite=1)
"""
                proceso = subprocess.Popen([sys.executable, '-B', '-c', codigo, self.schema])
                try:
                    limite = time.monotonic() + 20
                    while time.monotonic() < limite and proceso.poll() is None:
                        triaje = TriajePeticion.objects.get(peticion=caso)
                        if triaje.resultado_raw.get('checkpoint_django'):
                            break
                        time.sleep(0.1)
                    else:
                        self.fail(f'El proceso no guardó el checkpoint. Código: {proceso.poll()}')
                    self.assertIsNone(_reclamar_siguiente(obtener_config_triaje()))
                    getattr(proceso, terminacion)()
                    proceso.wait(timeout=10)
                finally:
                    if proceso.poll() is None:
                        proceso.kill()
                        proceso.wait(timeout=10)

                TriajePeticion.objects.filter(pk=triaje.pk).update(lease_expira_en=timezone.now())
                with patch('triaje_ia.worker._analizar') as gemini, patch(
                    'triaje_ia.worker.ejecutar_deteccion_duplicados_triaje',
                    return_value={'posibles_duplicados': [], 'parametros': {'texto_activo': True}},
                ):
                    self.assertEqual(procesar_ciclo_django()['procesados'], 1)
                    gemini.assert_not_called()
                caso.refresh_from_db()
                self.assertIsNotNone(caso.asignado_a_id)
                self.assertEqual(HistorialAsignacionPeticion.objects.filter(id_peticion=caso).count(), 1)
                self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=caso, tipo='ASIGNACION').count(), 1)

    @override_settings(TRIAJE_DJANGO_ACTIVO=True, TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False,
                       DUPLICADOS_IA_DINOV2_ACTIVA=False, DUPLICADOS_DETECCION_AUTOMATICA_ACTIVA=True)
    def test_worker_verifica_duplicados_con_pg_trgm(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
        anterior = self._crear_peticion(con_evidencia=False)
        nueva = self._crear_peticion(con_evidencia=False)
        encolar_triaje_django(nueva)
        procesar_ciclo_django()
        nueva.refresh_from_db()
        self.assertIsNone(nueva.asignado_a_id)
        alerta = PeticionPosibleDuplicado.objects.get(peticion_menor=anterior, peticion_mayor=nueva)
        self.assertEqual(alerta.estado_revision, 'PENDIENTE')
        self.assertEqual(nueva.triaje_ia.posibles_duplicados[0]['id_peticion'], anterior.pk)

    @override_settings(
        TRIAJE_DJANGO_ACTIVO=True, TRIAJE_N8N_ACTIVO=False, TRIAJE_GEMINI_DEMOS_AUTOMATICAS=True,
        TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False, TRIAJE_GEMINI_IDS_PRUEBA_PERMITIDOS=(),
        TRIAJE_GEMINI_ENVIAR_FOTOS=True, DUPLICADOS_IA_DINOV2_ACTIVA=False,
        DUPLICADOS_DETECCION_AUTOMATICA_ACTIVA=True, TRIAJE_RECOVERY_INTERVAL_SEGUNDOS=5,
    )
    def test_recuperador_automatico_procesa_radicacion_interrumpida_sin_n8n(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')

        def dirigir_hilo_al_esquema(sender, connection, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute('SET search_path TO ' + self.schema + ', public')

        connection_created.connect(dirigir_hilo_al_esquema)
        self.addCleanup(connection_created.disconnect, dirigir_hilo_al_esquema)
        self.addCleanup(detener_recuperador_automatico)
        cliente = APIClient()
        cliente.force_authenticate(user=self.ciudadano)
        respuesta = cliente.post('/api/peticiones/iniciar/', {
            'id_tipo': self.tipo.pk, 'descripcion': ESCENARIOS_DEMO['urgente'],
        }, format='json')
        self.assertEqual(respuesta.status_code, 201, respuesta.data)
        pk = respuesta.data['id_peticion']
        lease_anterior, _ = _reclamar_siguiente(obtener_config_triaje())
        TriajePeticion.objects.filter(pk=lease_anterior.pk).update(lease_expira_en=timezone.now())
        salida_ia = {
            'prioridad_sugerida': 'URGENTE', 'justificacion': 'Sangrado activo tras impacto.',
            'resumen_texto': 'Inmovilidad reportada.', 'resumen_vision': 'Animal inmóvil en la escena.',
            'signos_reportados': ['sangrado activo'], 'signos_fotografia': ['animal inmóvil'],
            'contradiccion_foto_descripcion': False, 'advertencias_contradiccion': [],
            'modelo_texto_usado': 'gemini-simulado', 'modelo_vision_usado': 'gemini-simulado',
        }
        with patch('triaje_ia.worker.analizar_con_gemini', return_value=salida_ia) as gemini:
            self.assertTrue(iniciar_recuperador_automatico_si_aplica(force=True))
            plazo = time.monotonic() + 12
            while time.monotonic() < plazo:
                if NotificacionPeticion.objects.filter(id_peticion_id=pk, tipo='ASIGNACION').exists():
                    break
                time.sleep(0.10)
            detener_recuperador_automatico()
            gemini.assert_called_once()
            self.assertTrue(gemini.call_args.args[1][0].startswith(b'\xff\xd8'))

        peticion = Peticiones.objects.get(pk=pk)
        self.assertEqual(peticion.asignado_a_id, self.vet_1.pk)
        self.assertEqual(peticion.id_estado.nombre, 'Asignada')
        self.assertEqual(peticion.triaje_ia.intentos_envio, 2)
        self.assertNotEqual(peticion.triaje_ia.despacho_token, lease_anterior.despacho_token)
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion_id=pk, tipo='ASIGNACION').count(), 1)
        for actor in (self.admin, self.juridico):
            cliente.force_authenticate(user=actor)
            detalle = cliente.get(f'/api/triaje-ia/peticiones/{pk}/')
            self.assertEqual(detalle.status_code, 200, detalle.data)
            self.assertEqual(detalle.data['prioridad_sugerida'], 'URGENTE')
            self.assertIn('Sangrado activo', detalle.data['justificacion'])
            self.assertEqual(detalle.data['veterinario_asignado_decision_id'], self.vet_1.pk)

    def test_asignacion_manual_persiste_tras_callback(self):
        p = self._crear_peticion()
        cliente = APIClient()
        cliente.force_authenticate(user=self.juridico)
        with override_settings(TRIAJE_ASIGNACION_AUTOMATICA=False):
            resp = cliente.patch(f'/api/peticiones/{p.pk}/asignar/', {'asignado_a': self.vet_2.pk, 'motivo': 'Manual'}, format='json')
            self.assertEqual(resp.status_code, 200, resp.data)
        self.completar(p.pk)
        p.refresh_from_db()
        self.assertEqual(p.asignado_a_id, self.vet_2.pk)
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=p, tipo='ASIGNACION').count(), 1)
