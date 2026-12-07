from rest_framework import serializers
from users.models import Usuarios


class DashboardSerializer(serializers.ModelSerializer):

    nombre_rol = serializers.CharField(
        source='id_rol.nombre_rol',
        read_only=True
    )

    # Atenciones clínicas reales del usuario autenticado (tabla atencion_clinica).
    total_atenciones_clinicas = serializers.SerializerMethodField()
    total_animales_unicos_atendidos = serializers.SerializerMethodField()

    class Meta:
        model = Usuarios
        fields = (
            'id_usuario',
            'nombre',
            'apellido',
            'email',
            'telefono',
            'foto_perfil',
            'nombre_rol',
            'total_atenciones_clinicas',
            'total_animales_unicos_atendidos',
        )

    def _estadisticas_atenciones(self, obj):
        # Un único aggregate por respuesta, compartido por ambos campos.
        if getattr(self, '_cache_atenciones', None) is None:
            from clinica.services.atenciones import estadisticas_veterinario
            self._cache_atenciones = estadisticas_veterinario(obj.pk)
        return self._cache_atenciones

    def get_total_atenciones_clinicas(self, obj):
        return self._estadisticas_atenciones(obj)['total_atenciones_clinicas']

    def get_total_animales_unicos_atendidos(self, obj):
        return self._estadisticas_atenciones(obj)['total_animales_unicos_atendidos']