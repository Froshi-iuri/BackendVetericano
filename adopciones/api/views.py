from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import F
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from users.api.permissions import PermisoAdopciones, es_administrador
from animales.models import Animal
from adopciones.models import SolicitudAdopcion
from .serializers import AdopcionAnimalSerializer
from realtime import notificar
from vetericano.paginacion import PaginacionOpcional

# ADO-01: los cambios del catálogo de adopciones refrescan las vistas autorizadas (rol 1).
ROLES_ADOPCIONES_AS = (1,)


class AdopcionAnimalViewSet(viewsets.ModelViewSet):
    # Disponibles para adopción primero; luego los ingresos más recientes.
    queryset = Animal.objects.filter(activo=True).select_related(
        'id_raza__id_especie', 'historiaclinica',
    ).order_by(
        '-disponible_adopcion', F('fecha_ingreso').desc(nulls_last=True), '-id_animal',
    )
    serializer_class = AdopcionAnimalSerializer
    permission_classes = [PermisoAdopciones]
    pagination_class = PaginacionOpcional

    def get_queryset(self):
        # El Administrador gestiona el catálogo completo (incluye los "No Disponible").
        # Para el público, ciudadanos y demás roles solo existen los animales disponibles
        # para adopción: los pacientes clínicos no aparecen en la lista y su detalle da 404.
        queryset = super().get_queryset()
        if es_administrador(getattr(self.request, 'user', None)):
            return queryset
        return queryset.filter(disponible_adopcion=True)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        usuario = getattr(self.request, 'user', None)
        email = (getattr(usuario, 'email', None) or "").strip() if getattr(usuario, 'is_authenticated', False) else ""
        solicitados_ids = set()
        if email:
            try:
                solicitados_ids = set(
                    SolicitudAdopcion.objects.filter(
                        correo_adoptante__iexact=email
                    ).values_list('animal_id', flat=True)
                )
            except Exception:
                solicitados_ids = set()
        context['solicitados_ids'] = solicitados_ids
        return context

    @action(detail=True, methods=['post'], url_path='solicitar', permission_classes=[PermisoAdopciones])
    def solicitar(self, request, pk=None):
        """
        Registra una solicitud de adopción en un solo toque desde la app móvil
        con los datos de la cuenta autenticada.
        """
        animal = self.get_object()
        if not animal.disponible_adopcion:
            return Response(
                {"mensaje": "Este animal no está disponible para adopción."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        usuario = request.user
        email = (getattr(usuario, 'email', None) or "").strip()
        if not email:
            return Response(
                {"mensaje": "Tu cuenta no tiene un correo registrado para enviar la solicitud."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        identificacion = (getattr(usuario, 'identificacion', None) or "").strip()
        ya_solicitado = SolicitudAdopcion.objects.filter(
            animal=animal, correo_adoptante__iexact=email
        ).exists()
        if not ya_solicitado and identificacion:
            ya_solicitado = SolicitudAdopcion.objects.filter(
                animal=animal, cedula=identificacion[:20]
            ).exists()

        if ya_solicitado:
            return Response(
                {
                    "mensaje": "Ya enviaste una solicitud de adopción para este animal.",
                    "ya_solicitado": True,
                    "animal": animal.id_animal,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        nombre_completo = f"{getattr(usuario, 'nombre', '')} {getattr(usuario, 'apellido', '')}".strip()
        nombre_adoptante = (nombre_completo or email)[:150]
        cedula = (str(request.data.get('cedula') or identificacion or 'Sin registrar').strip() or 'Sin registrar')[:20]
        telefono = (str(request.data.get('telefono') or getattr(usuario, 'telefono', None) or 'Sin registrar').strip() or 'Sin registrar')[:20]
        mensaje = str(
            request.data.get('mensaje') or 'Solicitud enviada desde la aplicación móvil Vetericano.'
        ).strip()

        with transaction.atomic():
            solicitud = SolicitudAdopcion.objects.create(
                animal=animal,
                nombre_adoptante=nombre_adoptante,
                cedula=cedula,
                correo_adoptante=email,
                telefono=telefono,
                mensaje=mensaje,
            )

        try:
            raza_nombre = animal.id_raza.nombre if animal.id_raza else 'Mestizo'
            asunto = f"Nueva solicitud de adopción para: {animal.nombre}"
            cuerpo = (
                f"Se ha registrado una nueva solicitud de adopción:\n\n"
                f"Mascota: {animal.nombre} ({raza_nombre})\n"
                f"Adoptante: {nombre_adoptante}\n"
                f"Cédula: {cedula}\n"
                f"Correo: {email}\n"
                f"Teléfono: {telefono}\n"
                f"Mensaje: {mensaje}\n"
            )
            send_mail(asunto, cuerpo, settings.DEFAULT_FROM_EMAIL, ['juridico@vetericano.com'], fail_silently=True)
        except Exception:
            pass

        return Response(
            {
                "mensaje": "Solicitud enviada al CBA",
                "id_solicitud": solicitud.id,
                "animal": animal.id_animal,
                "ya_solicitado": True,
            },
            status=status.HTTP_201_CREATED,
        )

    def _avisar_catalogo(self, accion, instancia):
        notificar.actualizacion_silenciosa(
            'adopcion.catalogo_actualizado', accion=accion, roles=ROLES_ADOPCIONES_AS,
            referencia={'id_animal': getattr(instancia, 'pk', None)},
        )

    def perform_create(self, serializer):
        super().perform_create(serializer)
        self._avisar_catalogo('creado', serializer.instance)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        self._avisar_catalogo('actualizado', serializer.instance)

    def perform_destroy(self, instance):
        pk = instance.pk
        super().perform_destroy(instance)
        notificar.actualizacion_silenciosa(
            'adopcion.catalogo_actualizado', accion='eliminado', roles=ROLES_ADOPCIONES_AS,
            referencia={'id_animal': pk},
        )
