from datetime import date, datetime, timezone as dt_timezone
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import resolve, reverse
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from dashboard.api.views import (
    AnaliticaDatabricksResumenView,
    AnaliticaDatabricksSincronizarView,
)
from dashboard.services.databricks_service import (
    DatabricksConfigError,
    DatabricksQueryError,
    DatabricksWarehouseStartingError,
    _sql_str,
    ejecutar_sql_databricks,
    obtener_analitica_databricks,
    sincronizar_hacia_databricks,
)


class _DummyUser:
    def __init__(self, id_usuario: int, rol_id: int, activo: bool = True):
        self.id_usuario = id_usuario
        self.id_rol_id = rol_id
        self.activo = activo
        self.is_authenticated = True


def _resumen_supabase_mock():
    return {
        'snapshot_ejecutivo': {
            'total_peticiones': 18,
            'peticiones_duplicadas': 1,
            'peticiones_vigentes': 17,
            'casos_atendidos': 10,
            'peticiones_pendientes': 7,
            'alertas_duplicados_pendientes': 12,
            'total_atenciones': 8,
            'total_consultas_clinicas': 12,
            'total_animales_activos': 24,
            'total_esterilizados': 15,
            'publicaciones_adopcion_activas': 3,
            'solicitudes_adopcion_pendientes': 2,
            'sedes_activas': 1,
            'lotes_vencidos': 1,
            'lotes_proximos_vencer': 2,
            'stock_total_unidades': 120,
            'fecha_corte_utc': datetime(2026, 12, 5, 20, 0, 0, tzinfo=dt_timezone.utc),
        },
        'peticiones_diario': [
            {
                'fecha': date(2026, 12, 4),
                'estado': 'Pendiente',
                'tipo': 'Animal Herido',
                'prioridad': 'Alta',
                'total': 8,
            },
            {
                'fecha': date(2026, 12, 5),
                'estado': 'Atendida',
                'tipo': 'Maltrato animal',
                'prioridad': 'Media',
                'total': 10,
            },
        ],
        'peticiones_tiempos_resolucion': [
            {
                'fecha': date(2026, 12, 4),
                'tipo': 'Animal Herido',
                'estado': 'Pendiente',
                'prioridad': 'Alta',
                'es_atendida': False,
                'es_duplicada': False,
                'horas_hasta_asignacion': 5.5,
                'horas_hasta_visita': None,
            },
            {
                'fecha': date(2026, 12, 5),
                'tipo': 'Maltrato animal',
                'estado': 'Atendida',
                'prioridad': 'Media',
                'es_atendida': True,
                'es_duplicada': False,
                'horas_hasta_asignacion': 2.0,
                'horas_hasta_visita': 6.0,
            },
        ],
        'peticiones_territorio': [
            {
                'fecha': date(2026, 12, 5),
                'zona_barrio': 'La Paz',
                'sede': 'Popayán',
                'tipo': 'Maltrato animal',
                'total_peticiones': 10,
                'casos_atendidos': 10,
                'horas_respuesta_promedio': 6.0,
            },
        ],
        'atenciones_diario': [{
            'fecha': date(2026, 12, 5),
            'estado': 'FINALIZADA',
            'sede': 'Popayán',
            'total_atenciones': 8,
            'animales_unicos': 6,
        }],
        'consultas_diario': [{
            'fecha': date(2026, 12, 5),
            'especie': 'Canino',
            'ingresa_cba': False,
            'total_consultas': 12,
            'animales_unicos': 9,
        }],
        'adopciones_resumen': [{
            'estado': 'Publicada',
            'total_publicaciones': 3,
            'total_solicitudes': 2,
        }],
        'animales_especie': [{
            'especie': 'Canino',
            'total_activos': 24,
            'esterilizados': 15,
            'disponibles_adopcion': 3,
        }],
        'inventario_resumen': [{
            'estado_vencimiento': 'vigente',
            'total_lotes': 5,
            'unidades_totales': 80,
        }],
        'inventario_medicamentos_stock': [{
            'id_medicamento': 1,
            'nombre_medicamento': 'AGUA OXIGENADA OSA',
            'tipo': 'Otros',
            'stock_bodega': 90,
            'stock_kit': 30,
            'stock_total': 120,
            'lotes_vencidos': 0,
            'lotes_proximos_vencer': 0,
            'dias_min_vencimiento': None,
        }],
        'inventario_consumo_diario': [{
            'fecha': date(2026, 12, 5),
            'id_medicamento': 1,
            'nombre_medicamento': 'AGUA OXIGENADA OSA',
            'unidades_consumidas_clinica': 60,
            'unidades_retiradas_gestor': 90,
            'unidades_asignadas_kit': 20,
            'unidades_compradas': 0,
        }],
    }


class DatabricksServiceUnitTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_sql_str_escapa_comillas_y_control(self):
        self.assertEqual(_sql_str("O'Brien\n\r\x00\\test"), "'O''Brien  \\\\test'")
        self.assertEqual(_sql_str(None, default='Sin dato'), "'Sin dato'")

    @override_settings(DATABRICKS_ACTIVO=False)
    @patch('dashboard.services.databricks_service.extraer_resumen_operativo_supabase')
    def test_obtener_analitica_usa_respaldo_supabase_y_calcula_proyecciones(self, mock_extraer):
        mock_extraer.return_value = _resumen_supabase_mock()
        res = obtener_analitica_databricks(dias=30, horizonte=15)
        self.assertEqual(res['fuente'], 'supabase_fallback')
        self.assertIn('Supabase', res['origen_consulta'])
        self.assertFalse(res['databricks_activo'])
        self.assertFalse(res['sincronizado'])
        self.assertEqual(res['kpis']['total_peticiones'], 18)
        self.assertEqual(res['kpis']['casos_atendidos'], 10)
        self.assertEqual(res['kpis']['alertas_duplicados_pendientes'], 12)
        self.assertEqual(res['proyecciones']['demanda_peticiones']['horizonte_dias'], 15)
        self.assertGreater(len(res['proyecciones']['demanda_peticiones']['serie']), 15)
        self.assertEqual(res['proyecciones']['inventario_cobertura'][0]['nombre_medicamento'], 'AGUA OXIGENADA OSA')
        self.assertEqual(res['proyecciones']['inventario_cobertura'][0]['dias_cobertura_restantes'], 24.0)
        self.assertEqual(res['proyecciones']['analisis_territorial'][0]['zona_barrio'], 'La Paz')
        mock_extraer.assert_called_once()

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='http://inseguro.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    def test_rechaza_host_no_https(self):
        with self.assertRaises(DatabricksConfigError):
            ejecutar_sql_databricks('SELECT 1')

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
        DATABRICKS_TIMEOUT_SEGUNDOS=10.0,
    )
    @patch('dashboard.services.databricks_service.time.sleep')
    @patch('dashboard.services.databricks_service.requests.request')
    def test_ejecutar_sql_hace_polling_y_tipa_resultados(self, mock_req, _mock_sleep):
        resp_pending = MagicMock(status_code=200)
        resp_pending.json.return_value = {
            'statement_id': 'stmt-123',
            'status': {'state': 'PENDING'},
        }
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {
            'statement_id': 'stmt-123',
            'status': {'state': 'SUCCEEDED'},
            'manifest': {
                'schema': {
                    'columns': [
                        {'name': 'estado', 'type_name': 'STRING'},
                        {'name': 'total', 'type_name': 'LONG'},
                    ]
                }
            },
            'result': {'data_array': [['Pendiente', '14']]},
        }
        mock_req.side_effect = [resp_pending, resp_ok]

        filas = ejecutar_sql_databricks('SELECT estado, total FROM demo')
        self.assertEqual(filas, [{'estado': 'Pendiente', 'total': 14}])
        self.assertEqual(mock_req.call_count, 2)

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
        DATABRICKS_CATALOG='workspace',
        DATABRICKS_SCHEMA='vetericano',
    )
    @patch('dashboard.services.databricks_service._ejecutar_consultas_databricks_paralelo')
    @patch('dashboard.services.databricks_service.ejecutar_sql_databricks')
    def test_obtener_analitica_databricks_usa_cache_y_devuelve_proyecciones(self, mock_snap, mock_paralelo):
        mock_snap.return_value = [{
            'total_peticiones': 139,
            'peticiones_duplicadas': 2,
            'peticiones_vigentes': 137,
            'casos_atendidos': 29,
            'peticiones_pendientes': 108,
            'alertas_duplicados_pendientes': 439,
            'total_atenciones': 8,
            'total_consultas_clinicas': 47,
            'total_animales_activos': 42,
            'total_esterilizados': 6,
            'publicaciones_adopcion_activas': 0,
            'solicitudes_adopcion_pendientes': 0,
            'sedes_activas': 0,
            'lotes_vencidos': 0,
            'lotes_proximos_vencer': 0,
            'stock_total_unidades': 5011,
            'fecha_corte_utc': '2026-12-06T04:04:25.000Z',
        }]
        mock_paralelo.return_value = {
            'peticiones_por_estado': [{'estado': 'En revisión', 'total': 84}],
            'peticiones_por_tipo': [{'tipo': 'Animal Herido', 'total': 47}],
            'peticiones_tendencia': [{'fecha': '2026-12-04', 'total': 5}],
            'tipos_catalogo': [{'tipo': 'Animal Herido'}],
            'atenciones_por_sede': [{'sede': 'CBA Popayán', 'total_atenciones': 8, 'animales_unicos': 6}],
            'atenciones_tendencia': [{'fecha': '2026-12-05', 'total_atenciones': 3}],
            'adopciones_resumen': [{'estado': 'Cancelada', 'total_publicaciones': 4, 'total_solicitudes': 0}],
            'animales_por_especie': [{'especie': 'Canino', 'total_activos': 34, 'esterilizados': 5, 'disponibles_adopcion': 5}],
            'especies_catalogo': [{'especie': 'Canino'}],
            'inventario_por_estado': [{'estado_vencimiento': 'sin_fecha', 'total_lotes': 23, 'unidades_totales': 4477}],
            'demanda_serie': [
                {
                    'fecha': '2026-12-04',
                    'real': 5,
                    'media_movil_7d': 4.0,
                    'proyectado': None,
                    'banda_superior': None,
                    'banda_inferior': None,
                    'es_proyeccion': False,
                    'pendiente_diaria': 0.12,
                },
                {
                    'fecha': '2026-12-05',
                    'real': None,
                    'media_movil_7d': None,
                    'proyectado': 5.12,
                    'banda_superior': 7.0,
                    'banda_inferior': 3.24,
                    'es_proyeccion': True,
                    'pendiente_diaria': 0.12,
                },
            ],
            'demanda_por_tipo': [{
                'tipo': 'Animal Herido',
                'total_periodo': 47,
                'promedio_diario': 1.68,
                'tendencia_diaria': 0.03,
                'variacion_semanal_pct': -10.0,
                'proyectado_periodo': 34,
            }],
            'tiempos_clinica': [{
                'total_registros': 100,
                'vigentes': 98,
                'atendidas': 12,
                'horas_promedio_asignacion': 40.0,
                'horas_mediana_asignacion': 6.5,
                'horas_promedio_visita': 35.0,
                'horas_mediana_visita': 1.4,
            }],
            'consultas_tendencia': [{'fecha': '2026-12-05', 'total_consultas': 2}],
            'inventario_cobertura': [{
                'id_medicamento': 12,
                'nombre_medicamento': 'AGUA OXIGENADA OSA',
                'tipo': 'Otros',
                'stock_bodega': 88,
                'stock_kit': 9,
                'stock_total': 97,
                'consumo_periodo': 163,
                'rotacion_kit_periodo': 0,
                'consumo_diario_promedio': 5.43,
                'dias_cobertura_restantes': 17.9,
                'dias_min_vencimiento': None,
                'riesgo_stock': 'ALERTA',
            }],
            'analisis_territorial': [{
                'zona_barrio': 'Sector Norte (Popayán)',
                'sede': 'CBA Popayán (Sede Única)',
                'total_peticiones': 49,
                'casos_criticos': 33,
                'casos_atendidos': 1,
                'tasa_resolucion_pct': 2.0,
                'horas_respuesta_promedio': None,
            }],
        }

        primera = obtener_analitica_databricks()
        self.assertEqual(primera['fuente'], 'databricks')
        self.assertIn('workspace.vetericano', primera['origen_consulta'])
        self.assertTrue(primera['sincronizado'])
        self.assertFalse(primera['desde_cache'])
        self.assertFalse(primera['warehouse_iniciando'])
        self.assertEqual(primera['kpis']['total_peticiones'], 139)
        self.assertEqual(primera['kpis']['stock_bodega_unidades'], 88)
        self.assertEqual(primera['kpis']['stock_kit_unidades'], 9)
        self.assertEqual(primera['kpis']['peticiones_ventana'], 84)
        self.assertEqual(primera['proyecciones']['demanda_peticiones']['total_proyectado_periodo'], 5)
        self.assertEqual(primera['proyecciones']['inventario_cobertura'][0]['riesgo_stock'], 'ALERTA')

        segunda = obtener_analitica_databricks()
        self.assertTrue(segunda['desde_cache'])
        self.assertEqual(mock_snap.call_count, 1)

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    @patch('dashboard.services.databricks_service.requests.request')
    def test_ejecutar_sql_detecta_warehouse_despertando(self, mock_req):
        resp_503 = MagicMock(status_code=503)
        resp_503.json.return_value = {'message': 'Warehouse is starting, temporarily unavailable'}
        resp_wh = MagicMock(status_code=200)
        resp_wh.json.return_value = {'state': 'STARTING', 'name': 'Serverless Starter Warehouse'}
        mock_req.side_effect = [resp_503, resp_wh]

        with self.assertRaises(DatabricksWarehouseStartingError) as ctx:
            ejecutar_sql_databricks('SELECT 1')
        self.assertIn('despertando', str(ctx.exception))

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    @patch('dashboard.services.databricks_service.extraer_resumen_operativo_supabase')
    @patch('dashboard.services.databricks_service.ejecutar_sql_databricks')
    def test_obtener_analitica_warehouse_despertando_usa_respaldo_amigable(self, mock_sql, mock_extraer):
        mock_sql.side_effect = DatabricksWarehouseStartingError('Warehouse iniciando')
        mock_extraer.return_value = _resumen_supabase_mock()
        res = obtener_analitica_databricks()
        self.assertEqual(res['fuente'], 'supabase_fallback')
        self.assertTrue(res['warehouse_iniciando'])
        self.assertIn('despertando', res['mensaje'])
        self.assertEqual(res['catalogos_filtro']['tipos_peticion'], ['Animal Herido', 'Maltrato animal'])
        self.assertEqual(res['catalogos_filtro']['especies'], ['Canino'])
        self.assertEqual(res['kpis']['stock_bodega_unidades'], 90)
        self.assertEqual(res['kpis']['stock_kit_unidades'], 30)

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    @patch('dashboard.services.databricks_service.requests.request')
    def test_ejecutar_sql_http_400_warehouse_informa_causa_clara(self, mock_req):
        resp_400 = MagicMock(status_code=400)
        resp_400.json.return_value = {
            'error_code': 'BAD_REQUEST',
            'message': 'The request could not be processed by the warehouse.',
        }
        mock_req.return_value = resp_400

        with self.assertRaises(DatabricksQueryError) as ctx:
            ejecutar_sql_databricks('SELECT 1')
        self.assertIn('HTTP 400', str(ctx.exception))
        self.assertIn('SQL Warehouse', str(ctx.exception))

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    @patch('dashboard.services.databricks_service.extraer_resumen_operativo_supabase')
    @patch('dashboard.services.databricks_service.ejecutar_sql_databricks')
    def test_obtener_analitica_tabla_no_encontrada_usa_respaldo_supabase(self, mock_sql, mock_extraer):
        mock_sql.side_effect = DatabricksQueryError('TABLE_OR_VIEW_NOT_FOUND')
        mock_extraer.return_value = _resumen_supabase_mock()
        res = obtener_analitica_databricks()
        self.assertEqual(res['fuente'], 'supabase_fallback')
        self.assertTrue(res['databricks_activo'])
        self.assertTrue(res['configurado'])
        self.assertFalse(res['sincronizado'])
        self.assertEqual(res['kpis']['total_peticiones'], 18)
        self.assertIn('Supabase', res['mensaje'])

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    @patch('dashboard.services.databricks_service.extraer_resumen_operativo_supabase')
    @patch('dashboard.services.databricks_service.ejecutar_sql_databricks')
    def test_obtener_analitica_fallo_warehouse_usa_respaldo_supabase(self, mock_sql, mock_extraer):
        mock_sql.side_effect = DatabricksQueryError('Timeout conectando con warehouse')
        mock_extraer.return_value = _resumen_supabase_mock()
        res = obtener_analitica_databricks()
        self.assertEqual(res['fuente'], 'supabase_fallback')
        self.assertTrue(res['databricks_activo'])
        self.assertEqual(res['kpis']['total_atenciones'], 8)
        self.assertIn('proyecciones', res)

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
        DATABRICKS_CATALOG='workspace',
        DATABRICKS_SCHEMA='vetericano',
    )
    @patch('dashboard.services.databricks_service.ejecutar_sql_databricks', return_value=[])
    @patch('dashboard.services.databricks_service.extraer_resumen_operativo_supabase')
    def test_sincronizar_hacia_databricks_ejecuta_ddl_e_inserts_de_11_tablas(self, mock_extraer, mock_sql):
        mock_extraer.return_value = _resumen_supabase_mock()

        res = sincronizar_hacia_databricks()
        self.assertTrue(res['sincronizado'])
        self.assertEqual(len(res['tablas']), 11)
        self.assertEqual(res['tablas']['peticiones_diario'], 2)
        self.assertEqual(res['tablas']['inventario_consumo_diario'], 1)
        self.assertGreaterEqual(mock_sql.call_count, 20)


class AnaliticaDatabricksApiTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()
        self.resumen_view = AnaliticaDatabricksResumenView.as_view()
        self.sync_view = AnaliticaDatabricksSincronizarView.as_view()

    def tearDown(self):
        cache.clear()

    def test_rutas_registradas(self):
        url_res = reverse('dashboard-analitica-resumen')
        url_sync = reverse('dashboard-analitica-sincronizar')
        self.assertEqual(url_res, '/api/dashboard/analitica/resumen/')
        self.assertEqual(url_sync, '/api/dashboard/analitica/sincronizar/')
        self.assertEqual(resolve(url_res).func.view_class, AnaliticaDatabricksResumenView)
        self.assertEqual(resolve(url_sync).func.view_class, AnaliticaDatabricksSincronizarView)

    def test_permisos_requieren_admin_o_super_admin(self):
        req_anon = self.factory.get('/api/dashboard/analitica/resumen/')
        self.assertEqual(self.resumen_view(req_anon).status_code, status.HTTP_401_UNAUTHORIZED)

        for rol_prohibido in (2, 3, 4):
            req = self.factory.get('/api/dashboard/analitica/resumen/')
            force_authenticate(req, user=_DummyUser(100 + rol_prohibido, rol_prohibido))
            self.assertEqual(self.resumen_view(req).status_code, status.HTTP_403_FORBIDDEN)

            req_sync = self.factory.post('/api/dashboard/analitica/sincronizar/', {}, format='json')
            force_authenticate(req_sync, user=_DummyUser(200 + rol_prohibido, rol_prohibido))
            self.assertEqual(self.sync_view(req_sync).status_code, status.HTTP_403_FORBIDDEN)

    @patch(
        'dashboard.api.views.obtener_analitica_databricks',
        return_value={'fuente': 'databricks', 'databricks_activo': True, 'sincronizado': True, 'kpis': {'total_peticiones': 9}},
    )
    def test_admin_y_super_admin_pueden_consultar_resumen_con_filtros(self, mock_obtener):
        for rol_ok in (1, 5):
            req = self.factory.get('/api/dashboard/analitica/resumen/?refresh=1&dias=7&horizonte=30&tipo=Animal%20Herido&especie=Canino')
            force_authenticate(req, user=_DummyUser(rol_ok, rol_ok))
            resp = self.resumen_view(req)
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertEqual(resp.data['kpis']['total_peticiones'], 9)
        mock_obtener.assert_called_with(
            forzar_refresco=True,
            dias='7',
            horizonte='30',
            tipo='Animal Herido',
            especie='Canino',
        )

    @override_settings(DATABRICKS_ACTIVO=False, DATABRICKS_HOST='', DATABRICKS_WAREHOUSE_ID='', DATABRICKS_TOKEN='')
    @patch('dashboard.services.databricks_service.extraer_resumen_operativo_supabase')
    def test_despliegue_sin_databricks_resumen_200_y_sincronizar_fail_closed_503(self, mock_extraer):
        mock_extraer.return_value = _resumen_supabase_mock()

        req_res = self.factory.get('/api/dashboard/analitica/resumen/')
        force_authenticate(req_res, user=_DummyUser(1, 1))
        resp_res = self.resumen_view(req_res)
        self.assertEqual(resp_res.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_res.data['fuente'], 'supabase_fallback')
        self.assertFalse(resp_res.data['databricks_activo'])
        self.assertEqual(resp_res.data['kpis']['total_peticiones'], 18)

        req_sync = self.factory.post('/api/dashboard/analitica/sincronizar/', {}, format='json')
        force_authenticate(req_sync, user=_DummyUser(1, 1))
        resp_sync = self.sync_view(req_sync)
        self.assertEqual(resp_sync.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertFalse(resp_sync.data['sincronizado'])
        self.assertFalse(resp_sync.data['databricks_activo'])
        self.assertIn('desactivada', resp_sync.data['detail'])

    @patch('dashboard.api.views.obtener_analitica_databricks', return_value={'fuente': 'databricks', 'sincronizado': True})
    @patch('dashboard.api.views.sincronizar_hacia_databricks', return_value={'sincronizado': True, 'tablas': {'snapshot_ejecutivo': 1}})
    def test_admin_puede_sincronizar(self, mock_sync, mock_obtener):
        req = self.factory.post('/api/dashboard/analitica/sincronizar/', {}, format='json')
        force_authenticate(req, user=_DummyUser(1, 1))
        resp = self.sync_view(req)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['sincronizacion']['sincronizado'])
        mock_sync.assert_called_once()
        mock_obtener.assert_called_once_with(forzar_refresco=True)

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
    )
    @patch(
        'dashboard.api.views.sincronizar_hacia_databricks',
        side_effect=DatabricksWarehouseStartingError('El SQL Warehouse de Databricks está despertando.'),
    )
    def test_sincronizar_devuelve_503_amigable_si_warehouse_despertando(self, _mock_sync):
        req = self.factory.post('/api/dashboard/analitica/sincronizar/', {}, format='json')
        force_authenticate(req, user=_DummyUser(1, 1))
        resp = self.sync_view(req)
        self.assertEqual(resp.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertTrue(resp.data['warehouse_iniciando'])
        self.assertEqual(resp.data['reintentar_en_segundos'], 20)
        self.assertFalse(resp.data['sincronizado'])
