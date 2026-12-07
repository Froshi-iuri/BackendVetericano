from django.urls import path
from .views import (
    AnaliticaDatabricksResumenView,
    AnaliticaDatabricksSincronizarView,
    DashboardView,
)

urlpatterns = [
    path('', DashboardView.as_view(), name='dashboard'),
    path('analitica/resumen/', AnaliticaDatabricksResumenView.as_view(), name='dashboard-analitica-resumen'),
    path('analitica/sincronizar/', AnaliticaDatabricksSincronizarView.as_view(), name='dashboard-analitica-sincronizar'),
]