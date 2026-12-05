from django.db import models
from django.db.models import Q


class PublicacionAdopcion(models.Model):
    """Publicación de un animal en adopción hecha por un Veterinario desde la historia clínica."""
    PUBLICADA = 'Publicada'
    CANCELADA = 'Cancelada'
    ADOPTADA = 'Adoptada'
    ESTADOS = [(PUBLICADA, 'Publicada'), (CANCELADA, 'Cancelada'), (ADOPTADA, 'Adoptada')]

    animal = models.ForeignKey('animales.Animal', on_delete=models.PROTECT, related_name='publicaciones_adopcion')
    descripcion = models.TextField()
    foto_1_url = models.CharField(max_length=500)
    foto_2_url = models.CharField(max_length=500, blank=True, null=True)
    estado = models.CharField(max_length=20, choices=ESTADOS, default=PUBLICADA)
    publicado_por = models.ForeignKey('users.Usuarios', on_delete=models.PROTECT, related_name='adopciones_publicadas')
    fecha_publicacion = models.DateTimeField(auto_now_add=True)
    cerrada_por = models.ForeignKey(
        'users.Usuarios', on_delete=models.PROTECT, null=True, blank=True, related_name='adopciones_cerradas',
    )
    fecha_cierre = models.DateTimeField(null=True, blank=True)
    motivo_cierre = models.TextField(blank=True, null=True)

    class Meta:
        db_table = 'adopciones_publicacion'
        ordering = ['-fecha_publicacion']
        constraints = [
            models.UniqueConstraint(
                fields=['animal'], condition=Q(estado='Publicada'), name='adopcion_una_publicacion_activa',
            ),
        ]

    def __str__(self):
        return f"Publicación {self.pk} de {self.animal_id} ({self.estado})"


class SolicitudAdopcion(models.Model):
    PENDIENTE = 'Pendiente'
    RECHAZADA = 'Rechazada'
    CERRADA = 'Cerrada'
    ESTADOS = [(PENDIENTE, 'Pendiente'), (RECHAZADA, 'Rechazada'), (CERRADA, 'Cerrada')]

    animal = models.ForeignKey('animales.Animal', on_delete=models.CASCADE, related_name='solicitudes_adopcion')
    nombre_adoptante = models.CharField(max_length=150)
    cedula = models.CharField(max_length=20)
    correo_adoptante = models.EmailField()
    telefono = models.CharField(max_length=20)
    mensaje = models.TextField(blank=True, null=True)
    fecha_solicitud = models.DateTimeField(auto_now_add=True)
    publicacion = models.ForeignKey(
        PublicacionAdopcion, on_delete=models.PROTECT, null=True, blank=True, related_name='solicitudes',
    )
    usuario = models.ForeignKey(
        'users.Usuarios', on_delete=models.SET_NULL, null=True, blank=True, related_name='solicitudes_adopcion',
    )
    estado = models.CharField(max_length=20, choices=ESTADOS, default=PENDIENTE)
    fecha_respuesta = models.DateTimeField(null=True, blank=True)
    respondida_por = models.ForeignKey(
        'users.Usuarios', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='solicitudes_adopcion_respondidas',
    )

    class Meta:
        ordering = ['-fecha_solicitud']
        constraints = [
            models.UniqueConstraint(
                fields=['publicacion', 'usuario'], condition=Q(estado='Pendiente'),
                name='adopcion_una_solicitud_pendiente',
            ),
        ]

    def __str__(self):
        return f"Solicitud de {self.nombre_adoptante} para {self.animal.nombre}"
