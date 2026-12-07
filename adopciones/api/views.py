"""Vistas REST del módulo de adopciones."""

from django.db.models import Case, Count, F, IntegerField, Prefetch, Q, When
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from adopciones import servicios
from adopciones.models import PublicacionAdopcion, SolicitudAdopcion
from animales.models import Animal
from users.api.permissions import EsJuridicoOAdmin, PermisoAdopciones, resolver_usuario_activo_y_rol
from vetericano.paginacion import PaginacionOpcional

from .serializers import (
    AdopcionCatalogoSerializer,
    MiSolicitudSerializer,
    PublicacionDetalleSerializer,
    PublicacionResumenSerializer,
)


class AdopcionSolicitudThrottle(UserRateThrottle):
    """Límite por ráfaga para el envío de solicitudes de adopción."""

    scope = 'adopcion_solicitud'


def _respuesta_error(exc: servicios.ErrorAdopcion) -> Response:
    return Response({'codigo': exc.codigo, 'mensaje': exc.mensaje, **exc.extra}, status=exc.status)


def _verificar_usuario_activo(request):
    es_activo, _ = resolver_usuario_activo_y_rol(request.user)
    if not es_activo:
        return Response(
            {'codigo': 'sin_permiso', 'mensaje': 'Tu cuenta no está activa.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _obtener_animal_o_404(pk):
    animal = Animal.objects.filter(pk=pk, activo=True).first()
    if animal is None:
        return None, Response(
            {'codigo': 'no_encontrado', 'mensaje': 'Animal no encontrado.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    return animal, None


class AdopcionAnimalViewSet(viewsets.ReadOnlyModelViewSet):
    """Catálogo público de adopciones y acciones sobre animales en adopción."""

    queryset = Animal.objects.filter(activo=True).order_by(
        '-disponible_adopcion', F('fecha_ingreso').desc(nulls_last=True), '-id_animal',
    )
    serializer_class = AdopcionCatalogoSerializer
    permission_classes = [PermisoAdopciones]
    pagination_class = PaginacionOpcional
    lookup_value_regex = r'\d+'

    def get_queryset(self):
        return (
            super().get_queryset()
            .filter(
                disponible_adopcion=True,
                publicaciones_adopcion__estado=PublicacionAdopcion.PUBLICADA,
            )
            .select_related('id_raza__id_especie', 'historiaclinica')
            .prefetch_related(
                Prefetch(
                    'publicaciones_adopcion',
                    queryset=PublicacionAdopcion.objects.filter(
                        estado=PublicacionAdopcion.PUBLICADA,
                    ).annotate(
                        pendientes=Count(
                            'solicitudes',
                            filter=Q(solicitudes__estado=SolicitudAdopcion.PENDIENTE),
                        ),
                    ),
                    to_attr='publicacion_activa_lista',
                )
            )
        )

    @action(
        detail=True,
        methods=['post'],
        parser_classes=[MultiPartParser, FormParser],
        permission_classes=[IsAuthenticated],
    )
    def publicar(self, request, pk=None):
        bloqueo = _verificar_usuario_activo(request)
        if bloqueo is not None:
            return bloqueo
        animal, error_404 = _obtener_animal_o_404(pk)
        if error_404 is not None:
            return error_404
        try:
            servicios.publicar(
                animal,
                request.user,
                request.data.get('descripcion'),
                request.FILES.getlist('fotos'),
            )
        except servicios.ErrorAdopcion as exc:
            return _respuesta_error(exc)
        publicado = self.get_queryset().get(pk=animal.pk)
        serializer = self.get_serializer(publicado)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=['post'],
        url_path='retirar',
        permission_classes=[IsAuthenticated],
    )
    def retirar(self, request, pk=None):
        bloqueo = _verificar_usuario_activo(request)
        if bloqueo is not None:
            return bloqueo
        animal, error_404 = _obtener_animal_o_404(pk)
        if error_404 is not None:
            return error_404
        try:
            servicios.retirar(animal, request.user, request.data.get('motivo'))
        except servicios.ErrorAdopcion as exc:
            return _respuesta_error(exc)
        return Response(
            {'codigo': 'retirada', 'mensaje': 'La publicación fue retirada.'},
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True,
        methods=['post'],
        url_path='marcar-adoptado',
        permission_classes=[IsAuthenticated],
    )
    def marcar_adoptado(self, request, pk=None):
        bloqueo = _verificar_usuario_activo(request)
        if bloqueo is not None:
            return bloqueo
        animal, error_404 = _obtener_animal_o_404(pk)
        if error_404 is not None:
            return error_404
        try:
            servicios.marcar_adoptado(animal, request.user, request.data.get('motivo'))
        except servicios.ErrorAdopcion as exc:
            return _respuesta_error(exc)
        return Response(
            {'codigo': 'adoptado', 'mensaje': 'El animal quedó marcado como adoptado.'},
            status=status.HTTP_200_OK,
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        usuario = getattr(self.request, 'user', None)
        solicitados_ids = set()
        if getattr(usuario, 'is_authenticated', False):
            email = (getattr(usuario, 'email', None) or "").strip()
            filtro = Q(usuario=usuario)
            if email:
                filtro |= Q(correo_adoptante__iexact=email)
            try:
                solicitados_ids = set(
                    SolicitudAdopcion.objects.filter(
                        filtro,
                        estado=SolicitudAdopcion.PENDIENTE,
                    ).values_list('animal_id', flat=True)
                )
            except Exception:
                solicitados_ids = set()
        context['solicitados_ids'] = solicitados_ids
        return context

    @action(
        detail=True,
        methods=['post'],
        permission_classes=[IsAuthenticated],
        throttle_classes=[AdopcionSolicitudThrottle],
    )
    def solicitar(self, request, pk=None):
        bloqueo = _verificar_usuario_activo(request)
        if bloqueo is not None:
            return bloqueo
        try:
            solicitud = servicios.solicitar(int(pk), request.user, request.data.get('mensaje'))
        except servicios.ErrorAdopcion as exc:
            if exc.codigo == 'ya_solicitado':
                exc.extra['ya_solicitado'] = True
            return _respuesta_error(exc)
        return Response(
            {
                'codigo': 'enviada',
                'mensaje': 'Solicitud enviada',
                'id': solicitud.id,
                'animal': int(pk),
                'ya_solicitado': True,
            },
            status=status.HTTP_201_CREATED,
        )


class PublicacionAdopcionViewSet(viewsets.ReadOnlyModelViewSet):
    """Consulta y gestión de publicaciones de adopción para Administrador y Jurídico."""

    queryset = (
        PublicacionAdopcion.objects
        .select_related('animal__id_raza__id_especie', 'publicado_por', 'cerrada_por')
        .annotate(
            total_solicitudes=Count('solicitudes', distinct=True),
            solicitudes_pendientes=Count(
                'solicitudes',
                filter=Q(solicitudes__estado=SolicitudAdopcion.PENDIENTE),
                distinct=True,
            ),
        )
        .order_by('-fecha_publicacion')
    )
    permission_classes = [EsJuridicoOAdmin]
    pagination_class = PaginacionOpcional
    lookup_value_regex = r'\d+'

    def get_queryset(self):
        queryset = super().get_queryset()
        estado = (self.request.query_params.get('estado') or '').strip()
        if estado:
            queryset = queryset.filter(estado=estado)
        animal_id = (self.request.query_params.get('animal') or '').strip()
        if animal_id:
            if animal_id.isdigit():
                queryset = queryset.filter(animal_id=int(animal_id))
            else:
                queryset = queryset.none()
        if self.action == 'retrieve':
            queryset = queryset.prefetch_related(
                Prefetch(
                    'solicitudes',
                    queryset=SolicitudAdopcion.objects.select_related('respondida_por').order_by(
                        Case(
                            When(estado=SolicitudAdopcion.PENDIENTE, then=0),
                            default=1,
                            output_field=IntegerField(),
                        ),
                        '-fecha_solicitud',
                        '-id',
                    ),
                )
            )
        return queryset

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return PublicacionDetalleSerializer
        return PublicacionResumenSerializer

    @action(detail=True, methods=['post'], url_path='rechazar-todas')
    def rechazar_todas(self, request, pk=None):
        try:
            rechazadas = servicios.rechazar_todas(int(pk), request.user)
        except servicios.ErrorAdopcion as exc:
            return _respuesta_error(exc)
        return Response(
            {
                'codigo': 'rechazadas',
                'rechazadas': rechazadas,
                'mensaje': f'Se rechazaron {rechazadas} solicitudes pendientes.',
            },
            status=status.HTTP_200_OK,
        )


class SolicitudAdopcionViewSet(viewsets.GenericViewSet):
    """Consulta de solicitudes propias y rechazo individual de solicitudes."""

    permission_classes = [IsAuthenticated]
    lookup_value_regex = r'\d+'
    # Solo para la documentación de la API: cada acción arma su propia consulta.
    queryset = SolicitudAdopcion.objects.none()
    serializer_class = MiSolicitudSerializer

    @action(detail=False, methods=['get'])
    def mias(self, request):
        bloqueo = _verificar_usuario_activo(request)
        if bloqueo is not None:
            return bloqueo
        solicitudes = (
            SolicitudAdopcion.objects
            .filter(usuario=request.user)
            .select_related('animal', 'publicacion')
            .order_by('-fecha_solicitud', '-id')
        )
        serializer = MiSolicitudSerializer(solicitudes, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    def rechazar(self, request, pk=None):
        bloqueo = _verificar_usuario_activo(request)
        if bloqueo is not None:
            return bloqueo
        try:
            servicios.rechazar_solicitud(int(pk), request.user)
        except servicios.ErrorAdopcion as exc:
            return _respuesta_error(exc)
        return Response(
            {'codigo': 'rechazada', 'mensaje': 'Solicitud rechazada.'},
            status=status.HTTP_200_OK,
        )
