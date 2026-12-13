from django.conf import settings
from rest_framework import generics, status
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from dashboard.services.databricks_service import (
    DatabricksConfigError,
    DatabricksQueryError,
    DatabricksWarehouseStartingError,
    obtener_analitica_databricks,
    sincronizar_hacia_databricks,
)
from users.api.permissions import es_administrador, es_super_administrador
from .serializers import DashboardSerializer


class EsAdminOSuperAdmin(BasePermission):
    """Permite acceso únicamente a Administrador (Rol 1) y Super Administrador (Rol 5)."""

    message = 'No cuenta con permisos para consultar o sincronizar la analítica de Databricks.'

    def has_permission(self, request, view):
        return es_administrador(request.user) or es_super_administrador(request.user)


class DashboardView(generics.RetrieveAPIView):

    permission_classes = [IsAuthenticated]
    serializer_class = DashboardSerializer

    def get_object(self):
        return self.request.user


def _extraer_filtros_analitica(request) -> dict:
    """Extrae parámetros opcionales de filtrado desde query_params o cuerpo."""
    params = request.query_params
    datos = request.data if isinstance(getattr(request, 'data', None), dict) else {}
    kwargs = {}
    dias = params.get('dias') or datos.get('dias')
    horizonte = params.get('horizonte') or datos.get('horizonte')
    tipo = params.get('tipo') if 'tipo' in params else datos.get('tipo')
    especie = params.get('especie') if 'especie' in params else datos.get('especie')
    if dias is not None:
        kwargs['dias'] = dias
    if horizonte is not None:
        kwargs['horizonte'] = horizonte
    if tipo is not None:
        kwargs['tipo'] = tipo
    if especie is not None:
        kwargs['especie'] = especie
    return kwargs


class AnaliticaDatabricksResumenView(APIView):
    """
    Consulta las métricas consolidadas y proyecciones SQL en Databricks SQL Warehouse
    (con caché y filtros por ventana temporal, horizonte, tipo de petición y especie),
    utilizando respaldo operativo de Supabase si Databricks no está activo/disponible.
    """

    permission_classes = [IsAuthenticated, EsAdminOSuperAdmin]

    def get(self, request):
        forzar = str(request.query_params.get('refresh', '')).strip().lower() in ('1', 'true', 'si', 'yes')
        filtros_kwargs = _extraer_filtros_analitica(request)
        try:
            datos = obtener_analitica_databricks(forzar_refresco=forzar, **filtros_kwargs)
        except DatabricksConfigError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except DatabricksWarehouseStartingError as exc:
            return Response(
                {
                    'detail': str(exc),
                    'sincronizado': False,
                    'warehouse_iniciando': True,
                    'reintentar_en_segundos': 20,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except DatabricksQueryError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(datos, status=status.HTTP_200_OK)


class AnaliticaDatabricksSincronizarView(APIView):
    """
    Extrae agregados y hechos operativos sin PII desde Supabase y los sincroniza
    hacia Databricks. Mantiene comportamiento fail-closed si Databricks no está activo.
    """

    permission_classes = [IsAuthenticated, EsAdminOSuperAdmin]

    def post(self, request):
        databricks_activo = bool(getattr(settings, 'DATABRICKS_ACTIVO', False))
        configurado = bool(
            str(getattr(settings, 'DATABRICKS_HOST', '') or '').strip()
            and (
                str(getattr(settings, 'DATABRICKS_WAREHOUSE_ID', '') or '').strip()
                or str(getattr(settings, 'DATABRICKS_HTTP_PATH', '') or '').strip()
            )
            and str(getattr(settings, 'DATABRICKS_TOKEN', '') or '').strip()
        )
        filtros_kwargs = _extraer_filtros_analitica(request)
        try:
            sincronizacion = sincronizar_hacia_databricks()
            analitica = obtener_analitica_databricks(forzar_refresco=True, **filtros_kwargs)
        except DatabricksConfigError as exc:
            return Response(
                {
                    'detail': str(exc),
                    'sincronizado': False,
                    'databricks_activo': databricks_activo,
                    'configurado': configurado,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except DatabricksWarehouseStartingError as exc:
            return Response(
                {
                    'detail': str(exc),
                    'sincronizado': False,
                    'warehouse_iniciando': True,
                    'reintentar_en_segundos': 20,
                    'databricks_activo': databricks_activo,
                    'configurado': configurado,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except DatabricksQueryError as exc:
            return Response(
                {
                    'detail': str(exc),
                    'sincronizado': False,
                    'databricks_activo': databricks_activo,
                    'configurado': configurado,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(
            {
                'sincronizacion': sincronizacion,
                'analitica': analitica,
            },
            status=status.HTTP_200_OK,
        )
