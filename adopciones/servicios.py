"""Reglas de negocio del módulo de adopciones."""

import base64
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from PIL import Image

from adopciones import integracion_n8n
from adopciones.models import PublicacionAdopcion, SolicitudAdopcion
from animales.models import Animal
from peticiones import utils as peticiones_utils
from realtime import notificar
from users.api.permissions import es_juridico, es_veterinario
from users.models import Usuarios

MAX_FOTOS = 2
MAX_BYTES_FOTO = 5 * 1024 * 1024
FORMATOS_FOTO = {'JPEG', 'PNG', 'WEBP'}
BLOQUEO_TRAS_RECHAZO = timedelta(hours=3)
MAX_PENDIENTES_POR_USUARIO = 7
MAX_SOLICITUDES_POR_HORA = 4
ROLES_GESTION = (1, 2)  # Administrador y Jurídico

_MIME_POR_FORMATO = {
    'JPEG': 'image/jpeg',
    'PNG': 'image/png',
    'WEBP': 'image/webp',
}


class ErrorAdopcion(Exception):
    """Error controlado de negocio con código, mensaje, estado HTTP y datos extra."""

    def __init__(self, codigo, mensaje, status=400, extra=None):
        super().__init__(mensaje)
        self.codigo = codigo
        self.mensaje = mensaje
        self.status = status
        self.extra = dict(extra) if extra else {}


def edad_texto(fecha_nacimiento) -> str:
    """Convierte la fecha de nacimiento en un texto simple de edad."""
    if not fecha_nacimiento:
        return ''
    hoy = timezone.now().date()
    if fecha_nacimiento > hoy:
        return 'Menos de 1 mes'
    total_meses = (hoy.year - fecha_nacimiento.year) * 12 + (hoy.month - fecha_nacimiento.month)
    if hoy.day < fecha_nacimiento.day:
        total_meses -= 1
    if total_meses < 0:
        total_meses = 0
    anios = total_meses // 12
    if anios >= 1:
        return '1 año' if anios == 1 else f'{anios} años'
    if total_meses >= 1:
        return '1 mes' if total_meses == 1 else f'{total_meses} meses'
    return 'Menos de 1 mes'


def publicacion_activa(animal_id):
    """Retorna la publicación activa (Publicada) del animal o None."""
    return (
        PublicacionAdopcion.objects
        .select_related('animal')
        .filter(animal_id=animal_id, estado=PublicacionAdopcion.PUBLICADA)
        .first()
    )


def validar_fotos(archivos):
    """Valida cantidad, tamaño y formato real (Pillow) de las fotos cargadas."""
    if not archivos or len(archivos) > MAX_FOTOS:
        raise ErrorAdopcion('fotos_invalidas', 'Sube 1 o 2 fotos.')
    for archivo in archivos:
        if getattr(archivo, 'size', 0) > MAX_BYTES_FOTO:
            raise ErrorAdopcion('fotos_invalidas', 'Cada foto debe pesar máximo 5 MB.')
        try:
            archivo.seek(0)
            img = Image.open(archivo)
            formato = (img.format or '').upper()
            img.verify()
            archivo.seek(0)
        except Exception:
            raise ErrorAdopcion('fotos_invalidas', 'Las fotos deben ser JPG, PNG o WEBP.')
        if formato not in FORMATOS_FOTO:
            raise ErrorAdopcion('fotos_invalidas', 'Las fotos deben ser JPG, PNG o WEBP.')


def subir_foto(archivo) -> str:
    """Convierte la foto validada a data URI y la sube a Cloudinary."""
    try:
        archivo.seek(0)
        img = Image.open(archivo)
        formato = (img.format or '').upper()
    except Exception:
        raise ErrorAdopcion('fotos_invalidas', 'Las fotos deben ser JPG, PNG o WEBP.')

    mime = _MIME_POR_FORMATO.get(formato)
    if not mime:
        raise ErrorAdopcion('fotos_invalidas', 'Las fotos deben ser JPG, PNG o WEBP.')

    archivo.seek(0)
    contenido = archivo.read()
    archivo.seek(0)
    codificado = base64.b64encode(contenido).decode('ascii')
    data_uri = f'data:{mime};base64,{codificado}'
    url = peticiones_utils.subir_o_asegurar_cloudinary(data_uri)
    if not isinstance(url, str) or not url.startswith('https://'):
        raise ErrorAdopcion(
            'error_fotos',
            'No se pudieron subir las fotos. Intenta de nuevo.',
            status=502,
        )
    return url


def publicar(animal, usuario, descripcion, archivos) -> PublicacionAdopcion:
    """Publica un animal en adopción (solo Veterinario)."""
    if not es_veterinario(usuario):
        raise ErrorAdopcion(
            'sin_permiso',
            'Solo el Veterinario puede publicar en adopción.',
            status=403,
        )
    descripcion_limpia = (descripcion or '').strip()
    if not descripcion_limpia:
        raise ErrorAdopcion('descripcion_requerida', 'Escribe una descripción.')
    if len(descripcion_limpia) > 2000:
        raise ErrorAdopcion(
            'descripcion_larga',
            'La descripción admite máximo 2000 caracteres.',
        )
    if publicacion_activa(animal.id_animal) is not None:
        raise ErrorAdopcion('ya_publicado', 'Este animal ya está publicado en adopción.')

    validar_fotos(archivos)
    urls = [subir_foto(archivo) for archivo in archivos]
    foto_1_url = urls[0]
    foto_2_url = urls[1] if len(urls) > 1 else None

    try:
        with transaction.atomic():
            publicacion = PublicacionAdopcion.objects.create(
                animal=animal,
                descripcion=descripcion_limpia,
                foto_1_url=foto_1_url,
                foto_2_url=foto_2_url,
                publicado_por=usuario,
            )
            Animal.objects.filter(pk=animal.pk).update(
                disponible_adopcion=True,
                caracteristicas=descripcion_limpia,
            )
            notificar.actualizacion_silenciosa(
                'adopcion.catalogo_actualizado',
                accion='creado',
                roles=(1, 2, 3),
                referencia={'id_animal': animal.pk},
            )
            integracion_n8n.programar_notificacion_publicacion(publicacion)
    except IntegrityError:
        raise ErrorAdopcion('ya_publicado', 'Este animal ya está publicado en adopción.')

    return publicacion


def _cerrar_publicacion(publicacion, usuario, estado, motivo):
    """Cierra una publicación activa, oculta el animal y cierra solicitudes pendientes."""
    pub = (
        PublicacionAdopcion.objects
        .select_for_update()
        .select_related('animal')
        .filter(pk=publicacion.pk)
        .first()
    )
    if pub is None or pub.estado != PublicacionAdopcion.PUBLICADA:
        raise ErrorAdopcion(
            'sin_publicacion',
            'Este animal no tiene una publicación activa.',
            status=404,
        )

    ahora = timezone.now()
    pub.estado = estado
    pub.cerrada_por = usuario
    pub.fecha_cierre = ahora
    pub.motivo_cierre = motivo
    pub.save(update_fields=['estado', 'cerrada_por', 'fecha_cierre', 'motivo_cierre'])

    Animal.objects.filter(pk=pub.animal_id).update(disponible_adopcion=False)

    pendientes = SolicitudAdopcion.objects.filter(
        publicacion=pub,
        estado=SolicitudAdopcion.PENDIENTE,
    )
    solicitante_ids = [
        uid for uid in pendientes.select_for_update().values_list('usuario_id', flat=True)
        if uid is not None
    ]
    pendientes.update(
        estado=SolicitudAdopcion.CERRADA,
        fecha_respuesta=ahora,
        respondida_por=usuario,
    )

    if solicitante_ids:
        notificar.notificar_usuarios(
            'adopcion.publicacion_cerrada',
            solicitante_ids,
            'Adopción no disponible',
            f'{pub.animal.nombre} ya no se encuentra en adopción.',
            referencia={'id_animal': pub.animal_id, 'id_publicacion': pub.pk},
        )
    notificar.actualizacion_silenciosa(
        'adopcion.catalogo_actualizado',
        accion='actualizado',
        roles=(1, 2, 3),
        referencia={'id_animal': pub.animal_id},
    )


def retirar(animal, usuario, motivo):
    """Retira (cancela) una publicación activa por Jurídico o por el veterinario autor."""
    publicacion = publicacion_activa(animal.id_animal)
    if publicacion is None:
        raise ErrorAdopcion(
            'sin_publicacion',
            'Este animal no tiene una publicación activa.',
            status=404,
        )
    puede_retirar = es_juridico(usuario) or (
        es_veterinario(usuario) and publicacion.publicado_por_id == usuario.id_usuario
    )
    if not puede_retirar:
        raise ErrorAdopcion(
            'sin_permiso',
            'Solo el Jurídico o el veterinario que la publicó pueden retirarla.',
            status=403,
        )
    motivo_limpio = (motivo or '').strip()[:500]
    if len(motivo_limpio) < 5:
        raise ErrorAdopcion(
            'motivo_requerido',
            'Escribe el motivo (mínimo 5 caracteres).',
        )
    with transaction.atomic():
        _cerrar_publicacion(publicacion, usuario, PublicacionAdopcion.CANCELADA, motivo_limpio)


def marcar_adoptado(animal, usuario, motivo):
    """Marca un animal publicado como adoptado (solo Jurídico)."""
    if not es_juridico(usuario):
        raise ErrorAdopcion(
            'sin_permiso',
            'Solo el Jurídico puede marcar un animal como adoptado.',
            status=403,
        )
    motivo_limpio = (motivo or '').strip()[:500] or None
    publicacion = publicacion_activa(animal.id_animal)
    if publicacion is None:
        raise ErrorAdopcion(
            'sin_publicacion',
            'Este animal no tiene una publicación activa.',
            status=404,
        )
    with transaction.atomic():
        _cerrar_publicacion(publicacion, usuario, PublicacionAdopcion.ADOPTADA, motivo_limpio)


def solicitar(animal_id, usuario, mensaje) -> SolicitudAdopcion:
    """Registra una solicitud de adopción verificando perfil, bloqueos y límites."""
    publicacion = publicacion_activa(animal_id)
    if publicacion is None:
        raise ErrorAdopcion('no_disponible', 'Este animal ya no se encuentra en adopción.')

    nombre = (getattr(usuario, 'nombre', None) or '').strip()
    apellido = (getattr(usuario, 'apellido', None) or '').strip()
    cedula = (getattr(usuario, 'identificacion', None) or '').strip()
    telefono = (getattr(usuario, 'telefono', None) or '').strip()

    faltantes = []
    if not nombre:
        faltantes.append('nombre')
    if not cedula:
        faltantes.append('cedula')
    if not telefono:
        faltantes.append('telefono')
    if faltantes:
        raise ErrorAdopcion(
            'faltan_datos',
            'Completa tu perfil (cédula y teléfono) para solicitar una adopción.',
            extra={'faltantes': faltantes},
        )

    mensaje_limpio = (mensaje or '').strip()[:1000] or None

    with transaction.atomic():
        usuario_bloqueado = Usuarios.objects.select_for_update().get(pk=usuario.pk)
        ahora = timezone.now()

        ya_pendiente = SolicitudAdopcion.objects.filter(
            publicacion=publicacion,
            usuario=usuario_bloqueado,
            estado=SolicitudAdopcion.PENDIENTE,
        ).exists()
        if ya_pendiente:
            raise ErrorAdopcion('ya_solicitado', 'Ya enviaste una solicitud para este animal.')

        ultima_rechazada = (
            SolicitudAdopcion.objects
            .filter(
                animal_id=animal_id,
                usuario=usuario_bloqueado,
                estado=SolicitudAdopcion.RECHAZADA,
                fecha_respuesta__isnull=False,
                fecha_respuesta__gte=ahora - BLOQUEO_TRAS_RECHAZO,
            )
            .order_by('-fecha_respuesta', '-id')
            .first()
        )
        if ultima_rechazada is not None:
            disponible_desde = ultima_rechazada.fecha_respuesta + BLOQUEO_TRAS_RECHAZO
            raise ErrorAdopcion(
                'bloqueado_temporalmente',
                'Tu solicitud anterior para este animal no fue aceptada. Podrás intentarlo de nuevo más tarde.',
                extra={'disponible_desde': disponible_desde.isoformat()},
            )

        pendientes_usuario = SolicitudAdopcion.objects.filter(
            usuario=usuario_bloqueado,
            estado=SolicitudAdopcion.PENDIENTE,
        ).count()
        if pendientes_usuario >= MAX_PENDIENTES_POR_USUARIO:
            raise ErrorAdopcion(
                'limite_pendientes',
                'Tienes 7 solicitudes pendientes. Espera respuesta antes de enviar más.',
            )

        recientes_usuario = SolicitudAdopcion.objects.filter(
            usuario=usuario_bloqueado,
            fecha_solicitud__gte=ahora - timedelta(hours=1),
        ).count()
        if recientes_usuario >= MAX_SOLICITUDES_POR_HORA:
            raise ErrorAdopcion(
                'limite_por_hora',
                'Enviaste muchas solicitudes en poco tiempo. Intenta de nuevo en una hora.',
                status=429,
            )

        nombre_adoptante = f'{nombre} {apellido}'.strip()[:150]
        correo = (getattr(usuario_bloqueado, 'email', None) or '').strip()

        try:
            with transaction.atomic():
                solicitud = SolicitudAdopcion.objects.create(
                    animal_id=animal_id,
                    publicacion=publicacion,
                    usuario=usuario_bloqueado,
                    nombre_adoptante=nombre_adoptante,
                    cedula=cedula[:20],
                    telefono=telefono[:20],
                    correo_adoptante=correo,
                    mensaje=mensaje_limpio,
                    estado=SolicitudAdopcion.PENDIENTE,
                )
        except IntegrityError:
            raise ErrorAdopcion('ya_solicitado', 'Ya enviaste una solicitud para este animal.')

        notificar.notificar_usuarios(
            'adopcion.solicitud_recibida',
            notificar.usuarios_activos_por_rol(ROLES_GESTION),
            'Nueva solicitud de adopción',
            f'{nombre_adoptante} quiere adoptar a {publicacion.animal.nombre}.',
            referencia={
                'id_animal': animal_id,
                'id_publicacion': publicacion.pk,
                'id_solicitud': solicitud.pk,
            },
        )
        notificar.actualizacion_silenciosa(
            'adopcion.catalogo_actualizado',
            accion='actualizado',
            roles=ROLES_GESTION,
            referencia={'id_animal': animal_id},
        )

    return solicitud


def rechazar_solicitud(solicitud_id, usuario):
    """Rechaza una solicitud pendiente individual (solo Jurídico)."""
    if not es_juridico(usuario):
        raise ErrorAdopcion(
            'sin_permiso',
            'Solo el Jurídico puede rechazar solicitudes.',
            status=403,
        )
    with transaction.atomic():
        solicitud = (
            SolicitudAdopcion.objects
            .select_for_update()
            .select_related('animal')
            .filter(pk=solicitud_id)
            .first()
        )
        if solicitud is None:
            raise ErrorAdopcion('no_encontrada', 'Solicitud no encontrada.', status=404)
        if solicitud.estado != SolicitudAdopcion.PENDIENTE:
            raise ErrorAdopcion('no_pendiente', 'Esta solicitud ya fue respondida.')

        solicitud.estado = SolicitudAdopcion.RECHAZADA
        solicitud.fecha_respuesta = timezone.now()
        solicitud.respondida_por = usuario
        solicitud.save(update_fields=['estado', 'fecha_respuesta', 'respondida_por'])

        if solicitud.usuario_id:
            notificar.notificar_usuarios(
                'adopcion.solicitud_rechazada',
                [solicitud.usuario_id],
                'Solicitud de adopción',
                f'Tu solicitud para adoptar a {solicitud.animal.nombre} no fue aceptada.',
                referencia={
                    'id_animal': solicitud.animal_id,
                    'id_publicacion': solicitud.publicacion_id,
                    'id_solicitud': solicitud.pk,
                },
            )
        notificar.actualizacion_silenciosa(
            'adopcion.catalogo_actualizado',
            accion='actualizado',
            roles=ROLES_GESTION,
            referencia={'id_animal': solicitud.animal_id},
        )


def rechazar_todas(publicacion_id, usuario) -> int:
    """Rechaza todas las solicitudes pendientes de una publicación (solo Jurídico)."""
    if not es_juridico(usuario):
        raise ErrorAdopcion(
            'sin_permiso',
            'Solo el Jurídico puede rechazar solicitudes.',
            status=403,
        )
    with transaction.atomic():
        publicacion = (
            PublicacionAdopcion.objects
            .select_related('animal')
            .filter(pk=publicacion_id)
            .first()
        )
        if publicacion is None:
            raise ErrorAdopcion('no_encontrada', 'Publicación no encontrada.', status=404)

        pendientes = list(
            SolicitudAdopcion.objects
            .select_for_update()
            .filter(publicacion=publicacion, estado=SolicitudAdopcion.PENDIENTE)
        )
        if not pendientes:
            return 0

        ahora = timezone.now()
        ids_solicitudes = [s.pk for s in pendientes]
        solicitante_ids = [s.usuario_id for s in pendientes if s.usuario_id is not None]

        SolicitudAdopcion.objects.filter(pk__in=ids_solicitudes).update(
            estado=SolicitudAdopcion.RECHAZADA,
            fecha_respuesta=ahora,
            respondida_por=usuario,
        )

        if solicitante_ids:
            notificar.notificar_usuarios(
                'adopcion.solicitud_rechazada',
                solicitante_ids,
                'Solicitud de adopción',
                f'Tu solicitud para adoptar a {publicacion.animal.nombre} no fue aceptada.',
                referencia={
                    'id_animal': publicacion.animal_id,
                    'id_publicacion': publicacion.pk,
                },
            )
        notificar.actualizacion_silenciosa(
            'adopcion.catalogo_actualizado',
            accion='actualizado',
            roles=ROLES_GESTION,
            referencia={'id_animal': publicacion.animal_id},
        )
        return len(pendientes)
