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
            'casos_atendidos': 10,
            'peticiones_pendientes': 8,
            'total_atenciones': 12,
            'total_animales_activos': 24,
            'publicaciones_adopcion_activas': 3,
            'solicitudes_adopcion_pendientes': 2,
            'sedes_activas': 1,
            'lotes_vencidos': 1,
            'lotes_proximos_vencer': 2,
            'fecha_corte_utc': datetime(2026, 12, 5, 20, 0, 0, tzinfo=dt_timezone.utc),
        },
        'peticiones_diario': [
            {
                'fecha': date(2026, 12, 4),
                'estado': 'Pendiente',
                'tipo': 'Rescate',
                'prioridad': 'Alta',
                'total': 8,
            },
            {
                'fecha': date(2026, 12, 5),
                'estado': 'Atendida',
                'tipo': 'Maltrato',
                'prioridad': 'Media',
                'total': 10,
            },
        ],
        'atenciones_diario': [{
            'fecha': date(2026, 12, 5),
            'estado': 'FINALIZADA',
            'sede': 'Popayán',
            'total_atenciones': 12,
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
    def test_obtener_analitica_usa_respaldo_supabase_si_databricks_desactivado(self, mock_extraer):
        mock_extraer.return_value = _resumen_supabase_mock()
        res = obtener_analitica_databricks()
        self.assertEqual(res['fuente'], 'supabase_fallback')
        self.assertFalse(res['databricks_activo'])
        self.assertFalse(res['activo'])
        self.assertFalse(res['sincronizado'])
        self.assertEqual(res['kpis']['total_peticiones'], 18)
        self.assertEqual(res['kpis']['casos_atendidos'], 10)
        self.assertEqual(len(res['peticiones_por_estado']), 2)
        self.assertEqual(len(res['peticiones_tendencia_diaria']), 2)
        self.assertEqual(res['atenciones_por_sede'][0]['sede'], 'Popayán')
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
        self.assertEqual(res['kpis']['total_atenciones'], 12)

    @override_settings(
        DATABRICKS_ACTIVO=True,
        DATABRICKS_HOST='https://dbc-demo.cloud.databricks.com',
        DATABRICKS_WAREHOUSE_ID='9a8bee4fea313631',
        DATABRICKS_TOKEN='tok-demo',
        DATABRICKS_CATALOG='workspace',
        DATABRICKS_SCHEMA='vetericano',
    )
    @patch('dashboard.services.databricks_service.ejecutar_sql_databricks')
    def test_obtener_analitica_usa_cache_y_refresh_fuerza_recarga(self, mock_sql):
        mock_sql.side_effect = [
            [{
                'total_peticiones': 25,
                'casos_atendidos': 15,
                'peticiones_pendientes': 10,
                'total_atenciones': 18,
                'total_animales_activos': 40,
                'publicaciones_adopcion_activas': 5,
                'solicitudes_adopcion_pendientes': 3,
                'sedes_activas': 2,
                'lotes_vencidos': 1,
                'lotes_proximos_vencer': 2,
                'fecha_corte_utc': '2026-12-05 20:00:00',
            }],
            [{'estado': 'Pendiente', 'total': 10}],
            [{'tipo': 'Rescate', 'total': 25}],
            [{'fecha': '2026-12-05', 'total': 25}],
            [{'sede': 'Popayán', 'total_atenciones': 18, 'animales_unicos': 12}],
            [{'fecha': '2026-12-05', 'total_atenciones': 18}],
            [{'estado': 'Publicada', 'total_publicaciones': 5, 'total_solicitudes': 3}],
            [{'especie': 'Canino', 'total_activos': 30, 'esterilizados': 20, 'disponibles_adopcion': 5}],
            [{'estado_vencimiento': 'vigente', 'total_lotes': 8, 'unidades_totales': 120}],
        ]

        primera = obtener_analitica_databricks()
        self.assertEqual(primera['fuente'], 'databricks')
        self.assertTrue(primera['databricks_activo'])
        self.assertTrue(primera['sincronizado'])
        self.assertFalse(primera['desde_cache'])
        self.assertEqual(primera['kpis']['total_peticiones'], 25)
        llamadas_iniciales = mock_sql.call_count

        segunda = obtener_analitica_databricks()
        self.assertTrue(segunda['desde_cache'])
        self.assertEqual(mock_sql.call_count, llamadas_iniciales)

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
    def test_sincronizar_hacia_databricks_ejecuta_ddl_e_inserts_sin_pii(self, mock_extraer, mock_sql):
        mock_extraer.return_value = _resumen_supabase_mock()

        res = sincronizar_hacia_databricks()
        self.assertTrue(res['sincronizado'])
        self.assertEqual(res['tablas']['peticiones_diario'], 2)
        self.assertGreaterEqual(mock_sql.call_count, 13)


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
    def test_admin_y_super_admin_pueden_consultar_resumen(self, mock_obtener):
        for rol_ok in (1, 5):
            req = self.factory.get('/api/dashboard/analitica/resumen/?refresh=1')
            force_authenticate(req, user=_DummyUser(rol_ok, rol_ok))
            resp = self.resumen_view(req)
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertEqual(resp.data['kpis']['total_peticiones'], 9)
        mock_obtener.assert_called_with(forzar_refresco=True)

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
