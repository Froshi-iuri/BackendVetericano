from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    HistoriaClinicaViewSet,
    ConsultaViewSet,
    HospitalizacionSeresSintientesViewSet,
    TratamientosViewSet,
    DiagnosticoViewSet,
    SeguimientosClinicosViewSet,
    DiagnosticoPatologiaViewSet,
    SeguimientoHospitalarioViewSet,
    ExpedienteCompletoAPIView,
    ExpedientePorAnimalAPIView,
    AtencionEstadisticasAPIView,
)

router = DefaultRouter()
router.register(r'historias', HistoriaClinicaViewSet, basename='historia-clinica')
router.register(r'consultas', ConsultaViewSet, basename='consulta')
router.register(r'hospitalizaciones', HospitalizacionSeresSintientesViewSet, basename='hospitalizacion')
router.register(r'tratamientos', TratamientosViewSet, basename='tratamiento')
router.register(r'diagnosticos', DiagnosticoViewSet, basename='diagnostico')
router.register(r'seguimientos', SeguimientosClinicosViewSet, basename='seguimiento-clinico')
router.register(r'diagnostico-patologias', DiagnosticoPatologiaViewSet, basename='diagnostico-patologia')
router.register(r'seguimientos-hospitalarios', SeguimientoHospitalarioViewSet, basename='seguimiento-hospitalario')

urlpatterns = [
    path('expediente-completo/', ExpedienteCompletoAPIView.as_view(), name='expediente-completo-post'),
    path('expediente-completo/<int:id_consulta>/', ExpedienteCompletoAPIView.as_view(), name='expediente-completo-get'),
    path('expediente-por-animal/<int:id_animal>/', ExpedientePorAnimalAPIView.as_view(), name='expediente-por-animal'),
    path('atenciones/estadisticas/', AtencionEstadisticasAPIView.as_view(), name='atencion-estadisticas'),
    path('', include(router.urls)),
]
