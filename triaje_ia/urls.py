from django.urls import path

from triaje_ia.views import (
    TriajeDecisionPeticionView,
    TriajeDetallePeticionView,
    TriajeDiagnosticoView,
    TriajeInternoCargaVeterinariosView,
    TriajeInternoContextoPeticionView,
    TriajeInternoDuplicadosView,
    TriajeInternoFotoSeguraView,
    TriajeInternoGuardarResultadoView,
    TriajeInternoReintentarPendientesView,
    TriajeReintentarPeticionView,
)

urlpatterns = [
    # Endpoints internos exclusivos para el orquestador n8n (token de servicio)
    path(
        'interno/peticiones/<int:id_peticion>/',
        TriajeInternoContextoPeticionView.as_view(),
        name='triaje-interno-contexto-peticion',
    ),
    path(
        'interno/peticiones/<int:id_peticion>/foto-segura/',
        TriajeInternoFotoSeguraView.as_view(),
        name='triaje-interno-foto-segura',
    ),
    path(
        'interno/peticiones/<int:id_peticion>/duplicados/',
        TriajeInternoDuplicadosView.as_view(),
        name='triaje-interno-duplicados',
    ),
    path(
        'interno/peticiones/<int:id_peticion>/resultado/',
        TriajeInternoGuardarResultadoView.as_view(),
        name='triaje-interno-guardar-resultado',
    ),
    path(
        'interno/veterinarios/carga/',
        TriajeInternoCargaVeterinariosView.as_view(),
        name='triaje-interno-carga-veterinarios',
    ),
    path(
        'interno/reintentar-pendientes/',
        TriajeInternoReintentarPendientesView.as_view(),
        name='triaje-interno-reintentar-pendientes',
    ),
    # Endpoints de consulta/operación para roles Jurídico y Administrador (JWT)
    path('diagnostico/', TriajeDiagnosticoView.as_view(), name='triaje-diagnostico'),
    path(
        'peticiones/<int:id_peticion>/',
        TriajeDetallePeticionView.as_view(),
        name='triaje-detalle-peticion',
    ),
    path(
        'peticiones/<int:id_peticion>/reintentar/',
        TriajeReintentarPeticionView.as_view(),
        name='triaje-reintentar-peticion',
    ),
    path(
        'peticiones/<int:id_peticion>/decision/',
        TriajeDecisionPeticionView.as_view(),
        name='triaje-decision-peticion',
    ),
]
