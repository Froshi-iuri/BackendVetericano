from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    AdopcionAnimalViewSet,
    PublicacionAdopcionViewSet,
    SolicitudAdopcionViewSet,
)

router = DefaultRouter()
router.register(r'adopciones/publicaciones', PublicacionAdopcionViewSet, basename='adopcion-publicacion')
router.register(r'adopciones/solicitudes', SolicitudAdopcionViewSet, basename='adopcion-solicitud')
router.register(r'adopciones', AdopcionAnimalViewSet, basename='adopcion')

urlpatterns = [
    path('', include(router.urls)),
]
