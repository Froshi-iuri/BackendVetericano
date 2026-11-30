import json
import os
from datetime import timedelta
from io import StringIO
from unittest import skipUnless
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from peticiones.models import EvidenciaPeticiones, HistorialAsignacionPeticion, NotificacionPeticion, PeticionPosibleDuplicado
from triaje_ia.escenarios_demo import ESCENARIOS_DEMO, dibujar_imagen_demo
from triaje_ia.gemini import GeminiError, analizar_con_gemini
from triaje_ia.models import TriajePeticion
from triaje_ia import recovery
from triaje_ia.services import (
    StaleTriajeCallbackError,
    _reemplazar_imagen_sin_metadatos_jpeg,
    calcular_carga_veterinarios,
    obtener_config_triaje,
    registrar_resultado_triaje,
    sanitizar_texto_pii_para_ia,
)
from triaje_ia.tests import CLAVES_RESPUESTA_INICIAR, _BaseTriajeSqliteTestCase
from triaje_ia.worker import _reclamar_siguiente, encolar_triaje_django, procesar_ciclo_django


@override_settings(
    TRIAJE_DJANGO_ACTIVO=True, TRIAJE_N8N_ACTIVO=True, TRIAJE_ASIGNACION_AUTOMATICA=True,
    TRIAJE_MAX_CASOS_ACTIVOS_VETERINARIO=1, TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=True,
    TRIAJE_GEMINI_ENVIAR_FOTOS=True, TRIAJE_GEMINI_MODELO='gemini-test',
    DUPLICADOS_DETECCION_AUTOMATICA_ACTIVA=False,
)
class TriajeWorkerTests(_BaseTriajeSqliteTestCase):
    def setUp(self):
        super().setUp()
        clave = patch('triaje_ia.gemini.obtener_gemini_api_key', return_value='clave-simulada')
        clave.start()
        self.addCleanup(clave.stop)
        http = patch('triaje_ia.gemini.requests.post')
        self.http = http.start()
        self.addCleanup(http.stop)
        foto = patch('triaje_ia.worker._descargar_foto_real_sanitizada', return_value=b'jpeg simulado')
        self.foto = foto.start()
        self.addCleanup(foto.stop)
        duplicados = patch('triaje_ia.worker.ejecutar_deteccion_duplicados_triaje',
                           return_value={'posibles_duplicados': [], 'parametros': {'texto_activo': True}})
        self.duplicados = duplicados.start()
        self.addCleanup(duplicados.stop)
        self.respuesta_ia('MEDIA')

    def respuesta_ia(self, prioridad):
        salida = {
            'prioridad_sugerida': prioridad,
            'justificacion': 'Se evalúa la afectación reportada.',
            'resumen_texto': 'Animal con movilidad reducida.',
            'signos_reportados': ['movilidad reducida'],
            'resumen_vision': 'Un animal acostado.',
            'signos_fotografia': ['animal acostado'],
            'advertencias_contradiccion': [],
            'contradiccion_foto_descripcion': False,
        }
        self.http.return_value = Mock(status_code=200, json=Mock(return_value={'candidates': [{
            'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(salida)}]},
        }]}))

    def encolar(self, **kwargs):
        peticion = self._crear_peticion(**kwargs)
        encolar_triaje_django(peticion)
        return peticion

    def test_prioridades_y_foto_opcional(self):
        for descripcion, prioridad, con_foto in (
            ('Animal inconsciente tras impacto reciente.', 'URGENTE', True),
            ('Animal con sangrado activo en una pata.', 'URGENTE', False),
            ('Animal con una lesión seria.', 'ALTA', False),
            ('Animal con movilidad reducida.', 'MEDIA', True),
            ('Solicitud de control preventivo.', 'BAJA', False),
        ):
            with self.subTest(prioridad=prioridad, foto=con_foto):
                self.respuesta_ia(prioridad)
                self.foto.return_value = b'jpeg simulado' if con_foto else None
                peticion = self.encolar(descripcion=descripcion, con_evidencia=con_foto)
                procesar_ciclo_django()
                triaje = TriajePeticion.objects.get(peticion=peticion)
                self.assertEqual(triaje.prioridad_sugerida, prioridad)
                self.assertTrue(triaje.justificacion)
                partes = self.http.call_args.kwargs['json']['contents'][0]['parts']
                self.assertEqual(any('inlineData' in parte for parte in partes), con_foto)
                self.assertEqual(bool(triaje.signos_fotografia), con_foto)

    def test_fotografias_permitidas_en_una_sola_llamada(self):
        peticion = self.encolar()
        EvidenciaPeticiones.objects.create(
            id_peticion=peticion, ruta_archivo='https://res.cloudinary.com/demo/image/upload/otra.jpg',
            descripcion='Segunda evidencia simulada',
        )
        procesar_ciclo_django()
        self.http.assert_called_once()
        partes = self.http.call_args.kwargs['json']['contents'][0]['parts']
        self.assertEqual(sum('inlineData' in parte for parte in partes), 2)

    @override_settings(TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False)
    def test_demo_autorizada_envia_imagen_sintetica_con_gemini_gratuito(self):
        peticion = self.encolar(descripcion=ESCENARIOS_DEMO['urgente'], con_evidencia=False)
        self.respuesta_ia('URGENTE')
        call_command('preparar_prueba_webhook_triaje', id_peticion=peticion.pk, escenario='urgente',
                     stdout=StringIO())
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion=peticion)
        self.assertTrue(triaje.resultado_raw['imagen_sintetica_demo'])
        self.assertEqual(triaje.prioridad_sugerida, 'URGENTE')
        self.assertIn('inlineData', self.http.call_args.kwargs['json']['contents'][0]['parts'][1])
        self.foto.assert_not_called()

    @override_settings(TRIAJE_GEMINI_DEMOS_AUTOMATICAS=True, TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False,
                       TRIAJE_GEMINI_IDS_PRUEBA_PERMITIDOS=())
    def test_demo_automatica_preserva_signos_criticos_y_no_acepta_adjuntos_sin_autorizar(self):
        critica = self.encolar(descripcion=ESCENARIOS_DEMO['critica'], con_evidencia=False)
        ajena = self.encolar(descripcion=ESCENARIOS_DEMO['urgente'], con_evidencia=True)
        self.respuesta_ia('URGENTE')
        respuesta = self.http.return_value.json.return_value
        parte = respuesta['candidates'][0]['content']['parts'][0]
        datos = json.loads(parte['text'])
        datos.update(justificacion='Inconsciencia y dificultad respiratoria inmediatas.',
                     signos_reportados=['inconsciencia', 'dificultad respiratoria'])
        parte['text'] = json.dumps(datos)

        procesar_ciclo_django()

        triaje = TriajePeticion.objects.get(peticion=critica)
        self.assertEqual(triaje.prioridad_sugerida, 'URGENTE')
        self.assertIn('dificultad respiratoria', triaje.justificacion)
        self.assertIn('inconsciencia', triaje.signos_reportados)
        self.assertEqual(len(self.http.call_args.kwargs['json']['contents'][0]['parts']), 1)
        self.http.assert_called_once()
        self.foto.assert_not_called()
        self.assertEqual(TriajePeticion.objects.get(peticion=ajena).modelo_texto_usado, 'reglas_locales')

    @override_settings(TRIAJE_GEMINI_PERMITIR_DENUNCIAS_REALES=False)
    def test_registro_android_persiste_pendiente_y_notifica_despues(self):
        cliente = APIClient()
        cliente.force_authenticate(user=self.ciudadano)
        respuesta = cliente.post('/api/peticiones/iniciar/', {
            'id_tipo': self.tipo.pk, 'descripcion': 'Reporte simulado de bienestar animal.',
        }, format='json')
        self.assertEqual(respuesta.status_code, 201, respuesta.data)
        self.assertEqual(set(respuesta.data), CLAVES_RESPUESTA_INICIAR)
        pk = respuesta.data['id_peticion']
        self.assertEqual(TriajePeticion.objects.get(peticion_id=pk).estado_analisis, 'PENDIENTE')
        self.http.assert_not_called()
        procesar_ciclo_django()
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion_id=pk)
        self.assertIsNotNone(triaje.peticion.asignado_a_id)
        self.assertEqual(triaje.peticion.id_estado.nombre, 'Asignada')
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion_id=pk, tipo='ASIGNACION').count(), 1)
        self.assertEqual(HistorialAsignacionPeticion.objects.filter(id_peticion_id=pk).count(), 1)
        self.http.assert_not_called()
        cliente.force_authenticate(user=self.juridico)
        respuesta = cliente.get(f'/api/triaje-ia/peticiones/{pk}/')
        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        self.assertTrue(respuesta.data['automatizacion_activa'])
        self.assertEqual(respuesta.data['veterinario_asignado_decision_id'], triaje.peticion.asignado_a_id)

    def test_duplicado_bloquea_asignacion(self):
        candidato = self._crear_peticion()
        peticion = self.encolar()
        PeticionPosibleDuplicado.objects.create(peticion_menor=candidato, peticion_mayor=peticion)
        self.duplicados.return_value['posibles_duplicados'] = [{'id_peticion': candidato.pk}]
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion=peticion)
        self.assertIsNone(triaje.peticion.asignado_a_id)
        self.assertIn('duplicados', triaje.justificacion_recomendacion)

    def test_asignacion_manual_previa_prevalece(self):
        peticion = self.encolar()
        cliente = APIClient()
        cliente.force_authenticate(user=self.juridico)
        respuesta = cliente.patch(f'/api/peticiones/{peticion.pk}/asignar/', {
            'asignado_a': self.vet_2.pk, 'motivo': 'Asignación manual simulada',
        }, format='json')
        self.assertEqual(respuesta.status_code, 200, respuesta.data)
        procesar_ciclo_django()
        peticion.refresh_from_db()
        self.assertEqual(peticion.asignado_a_id, self.vet_2.pk)
        self.assertEqual(NotificacionPeticion.objects.filter(id_peticion=peticion, tipo='ASIGNACION').count(), 1)
        self.assertIn('conserva', peticion.triaje_ia.justificacion_recomendacion)

    def test_liberar_cupo_no_repite_gemini(self):
        ocupada = self._crear_peticion(asignado_a=self.vet_1)
        self._crear_peticion(asignado_a=self.vet_2)
        peticion = self.encolar()
        procesar_ciclo_django()
        peticion.refresh_from_db()
        self.assertIsNone(peticion.asignado_a_id)
        self.assertIn('cupo', peticion.triaje_ia.justificacion_recomendacion)
        ocupada.id_estado = self.estado_fin
        ocupada.save(update_fields=['id_estado'])
        procesar_ciclo_django()
        peticion.refresh_from_db()
        self.assertEqual(peticion.asignado_a_id, self.vet_1.pk)
        self.http.assert_called_once()

    def test_fallo_definitivo_de_gemini_requiere_revision(self):
        self.http.return_value = Mock(status_code=403)
        peticion = self.encolar()
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion=peticion)
        self.assertEqual(triaje.estado_analisis, 'PARCIAL')
        self.assertIsNone(triaje.nivel_confianza)
        self.assertIsNone(triaje.peticion.asignado_a_id)
        self.assertIn('HTTP 403', triaje.justificacion)
        self.assertIn('HTTP 403', triaje.ultimo_error_envio)
        self.assertEqual(triaje.ultimo_codigo_http, 403)

    def test_cuota_reintenta_con_espera_y_termina_en_revision(self):
        self.http.return_value = Mock(status_code=429, headers={'Retry-After': '120'})
        peticion = self.encolar()
        TriajePeticion.objects.filter(peticion=peticion).update(max_intentos=2)
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion=peticion)
        self.assertEqual(triaje.ultimo_codigo_http, 429)
        self.assertGreater(triaje.proximo_reintento_en, timezone.now() + timedelta(seconds=110))
        otra = self.encolar()
        encolar_triaje_django(peticion, reintentar=True)
        procesar_ciclo_django()
        self.http.assert_called_once()
        diferida = TriajePeticion.objects.get(peticion=otra)
        self.assertEqual(diferida.intentos_envio, 0)
        self.assertEqual(diferida.proximo_reintento_en, triaje.proximo_reintento_en)
        TriajePeticion.objects.filter(pk=triaje.pk).update(proximo_reintento_en=timezone.now())
        procesar_ciclo_django()
        triaje.refresh_from_db()
        self.assertEqual(triaje.estado_analisis, 'PARCIAL')
        self.assertIsNone(triaje.peticion.asignado_a_id)
        self.assertIn('Cuota', triaje.justificacion)
        self.assertIn('Cuota', triaje.ultimo_error_envio)
        self.assertEqual(triaje.ultimo_codigo_http, 429)

    def test_fallos_controlados_de_gemini_conservan_causa(self):
        for error, causa, codigo in (
            (requests.Timeout('detalle privado'), 'tiempo de espera', None),
            (requests.ConnectionError('detalle privado'), 'Error de red', None),
            (None, 'JSON inválido', 200),
        ):
            with self.subTest(causa=causa):
                self.http.side_effect = error
                self.http.return_value = Mock(status_code=200, json=Mock(side_effect=ValueError('detalle privado')))
                peticion = self.encolar()
                TriajePeticion.objects.filter(peticion=peticion).update(max_intentos=1)
                procesar_ciclo_django()
                triaje = TriajePeticion.objects.get(peticion=peticion)
                self.assertEqual(triaje.estado_analisis, 'PARCIAL')
                self.assertIn(causa, triaje.ultimo_error_envio)
                self.assertNotIn('detalle privado', triaje.ultimo_error_envio)
                self.assertEqual(triaje.ultimo_codigo_http, codigo)
                self.assertIsNone(triaje.peticion.asignado_a_id)

    def test_dinov2_degradado_reintenta_sin_gemini_y_termina_en_revision(self):
        peticion = self.encolar()
        TriajePeticion.objects.filter(peticion=peticion).update(max_intentos=2)
        self.duplicados.return_value = {
            'posibles_duplicados': [], 'parametros': {'metodo_imagen': 'dhash_fallback'},
        }
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion=peticion)
        self.assertEqual(triaje.estado_envio, 'FALLO_TEMPORAL')
        self.assertGreater(triaje.proximo_reintento_en, timezone.now())
        TriajePeticion.objects.filter(pk=triaje.pk).update(proximo_reintento_en=timezone.now())
        procesar_ciclo_django()
        triaje.refresh_from_db()
        self.assertEqual(triaje.estado_analisis, 'PARCIAL')
        self.assertIn('DINOv2', triaje.ultimo_error_envio)
        self.assertIsNone(triaje.peticion.asignado_a_id)
        self.assertFalse(NotificacionPeticion.objects.filter(id_peticion=peticion, tipo='ASIGNACION').exists())
        self.http.assert_called_once()

    def test_cupo_invalido_se_recupera_sin_repetir_gemini(self):
        for cupo in (None, 'inválido', 0, -1):
            with self.subTest(cupo=cupo), override_settings(TRIAJE_MAX_CASOS_ACTIVOS_VETERINARIO=cupo):
                peticion = self.encolar()
                procesar_ciclo_django()
                triaje = TriajePeticion.objects.get(peticion=peticion)
                self.assertIn('máximo válido', triaje.justificacion_recomendacion)
                self.assertTrue(triaje.resultado_raw['asignacion_espera_cupo'])
                self.assertIsNone(triaje.peticion.asignado_a_id)
        procesar_ciclo_django()
        self.assertEqual(TriajePeticion.objects.filter(peticion__asignado_a__isnull=False).count(), 2)
        self.assertEqual(self.http.call_count, 4)

    def test_carga_usa_estados_exactos_y_excluye_terminales(self):
        for nombre in ('En revisión', 'Asignada', 'En tratamiento', 'En observación',
                       'Atendida', 'Finalizada', 'En revisión finalizada'):
            estado, _ = type(self.estado_fin).objects.get_or_create(nombre=nombre, defaults={'activo': True})
            peticion = self._crear_peticion(estado=estado, asignado_a=self.vet_1, prioridad='urgente')
            self.assertEqual(peticion.id_estado, estado)
        veterinarios = calcular_carga_veterinarios()['veterinarios']
        vet = next(vet for vet in veterinarios if vet['id_veterinario'] == self.vet_1.pk)
        self.assertEqual((vet['pendientes'], vet['en_proceso'], vet['carga_activa']), (2, 2, 4))

    def test_reinicio_reclama_lease_y_rechaza_resultados_obsoletos(self):
        peticion = self.encolar()
        antiguo, _ = _reclamar_siguiente(obtener_config_triaje())
        self.assertIsNone(_reclamar_siguiente(obtener_config_triaje()))
        TriajePeticion.objects.filter(pk=antiguo.pk).update(lease_expira_en=timezone.now())
        with self.assertRaises(StaleTriajeCallbackError):
            registrar_resultado_triaje(peticion.pk, {'despacho_token': antiguo.despacho_token}, desde_django=True)
        procesar_ciclo_django()
        with self.assertRaises(StaleTriajeCallbackError):
            registrar_resultado_triaje(peticion.pk, {})
        self.assertEqual(TriajePeticion.objects.get(pk=antiguo.pk).intentos_envio, 2)
        self.http.assert_called_once()

    def test_reintentar_detector_reutiliza_resultado_guardado(self):
        peticion = self.encolar()
        self.duplicados.side_effect = RuntimeError('Fallo simulado')
        procesar_ciclo_django()
        triaje = TriajePeticion.objects.get(peticion=peticion)
        self.assertEqual(triaje.estado_envio, 'FALLO_TEMPORAL')
        self.assertIsNone(triaje.peticion.asignado_a_id)
        TriajePeticion.objects.filter(pk=triaje.pk).update(proximo_reintento_en=timezone.now())
        self.duplicados.side_effect = None
        procesar_ciclo_django()
        triaje.refresh_from_db()
        self.assertEqual(triaje.estado_analisis, 'COMPLETADO')
        self.http.assert_called_once()


class DiagnosticoWorkerTests(SimpleTestCase):
    @override_settings(TRIAJE_DJANGO_ACTIVO=True)
    def test_ciclo_recupera_tras_fallo_y_reporta_diagnostico_sin_detalles_privados(self):
        with patch.object(recovery, '_STARTED_PID', os.getpid()), patch.object(
            recovery, '_ULTIMO_CICLO', (None, None),
        ), patch.object(recovery.connections, 'close_all'), patch(
            'triaje_ia.services.recuperar_trabajos_interrumpidos', side_effect=(ValueError('detalle privado'), {}),
        ):
            with self.assertLogs('triaje_ia.recovery', level='ERROR') as logs:
                recovery._ejecutar_ciclo_recuperacion()
            self.assertNotIn('detalle privado', ''.join(logs.output))
            anterior = recovery.diagnostico_recuperador()
            self.assertEqual(anterior['resultado'], 'error')
            recovery._ejecutar_ciclo_recuperacion()
            nuevo = recovery.diagnostico_recuperador()
            self.assertEqual(nuevo['resultado'], 'ok')
            self.assertGreaterEqual(nuevo['ultimo_ciclo'], anterior['ultimo_ciclo'])


@skipUnless(os.getenv('TRIAJE_PRUEBA_GEMINI_REAL') == '1', 'Prueba externa de Gemini activada explícitamente')
class GeminiSinteticoRealTests(SimpleTestCase):
    def test_gemini_real_analiza_texto_e_ilustracion(self):
        modelo = settings.TRIAJE_GEMINI_MODELO or 'gemini-3.1-flash-lite'
        relato = sanitizar_texto_pii_para_ia(ESCENARIOS_DEMO['urgente'])
        foto = _reemplazar_imagen_sin_metadatos_jpeg(dibujar_imagen_demo())
        with override_settings(TRIAJE_GEMINI_MODELO=modelo):
            try:
                resultado = analizar_con_gemini(relato, [foto])
            except GeminiError as exc:
                self.fail(str(exc))
        self.assertEqual(resultado['prioridad_sugerida'], 'URGENTE')
        self.assertTrue(resultado['justificacion'])
        self.assertTrue(resultado['resumen_texto'] or resultado['signos_reportados'])
        self.assertTrue(resultado['resumen_vision'] or resultado['signos_fotografia'])
        self.assertEqual(resultado['modelo_vision_usado'], modelo)
