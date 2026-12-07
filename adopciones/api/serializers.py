"""Serializadores de salida del módulo de adopciones."""

import re

from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from adopciones.models import PublicacionAdopcion, SolicitudAdopcion
from adopciones.servicios import BLOQUEO_TRAS_RECHAZO, edad_texto
from users.api.permissions import es_admin_o_juridico, es_juridico, es_veterinario

_VALORES_VACUNA_VACIOS = {
    "",
    "no",
    "ninguna",
    "ninguno",
    "n/a",
    "na",
    "sin vacunas",
    "sin registro",
    "-",
}

_TOKENS_ESTERILIZADO = ("esteril", "castrad", "ovariohisterect", "orquiect")
_PATRON_EDAD = re.compile(r"\b(\d{1,2})\s*(años?|anos?|mes(?:es)?)\b", re.IGNORECASE)

_MENSAJES_ESTADO = {
    SolicitudAdopcion.PENDIENTE: 'En revisión',
    SolicitudAdopcion.RECHAZADA: 'No fue aceptada',
    SolicitudAdopcion.CERRADA: 'Este animal ya no se encuentra en adopción',
}


def _resolver_edad(animal):
    edad = edad_texto(animal.fecha_nacimiento)
    if edad:
        return edad
    coincidencia = _PATRON_EDAD.search(animal.caracteristicas or "")
    if not coincidencia:
        return ""
    cantidad = int(coincidencia.group(1))
    unidad = coincidencia.group(2).lower()
    if unidad.startswith("mes"):
        return "1 mes" if cantidad == 1 else f"{cantidad} meses"
    return "1 año" if cantidad == 1 else f"{cantidad} años"


def _es_vacunado(animal):
    try:
        historia = getattr(animal, 'historiaclinica', None)
        vacunas = (getattr(historia, 'vacunas', None) or "").strip().lower()
        return vacunas not in _VALORES_VACUNA_VACIOS
    except Exception:
        return False


def _estado_reproductivo(animal):
    try:
        historia = getattr(animal, 'historiaclinica', None)
        return (getattr(historia, 'estado_reproductivo', None) or "").strip()
    except Exception:
        return ""


def _es_esterilizado(animal):
    if bool(animal.esterilizado):
        return True
    estado_rep = _estado_reproductivo(animal).lower()
    return any(token in estado_rep for token in _TOKENS_ESTERILIZADO)


def _nombre_completo(usuario):
    if not usuario:
        return ''
    return f"{usuario.nombre or ''} {usuario.apellido or ''}".strip() or (usuario.nombre or '')


def _usuario_resumen(usuario):
    if not usuario:
        return None
    return {'id': usuario.id_usuario, 'nombre': _nombre_completo(usuario)}


def _datos_animal(animal):
    raza_obj = getattr(animal, 'id_raza', None)
    especie_obj = getattr(raza_obj, 'id_especie', None) if raza_obj else None
    return {
        'id': animal.id_animal,
        'nombre': animal.nombre,
        'raza': raza_obj.nombre if raza_obj else 'Desconocida',
        'especie': especie_obj.nombre if especie_obj else '',
        'sexo': (animal.sexo or '').strip(),
        'edad': _resolver_edad(animal),
    }


def _imagenes_publicacion(publicacion):
    if not publicacion:
        return []
    return [url for url in (publicacion.foto_1_url, publicacion.foto_2_url) if url]


class AdopcionCatalogoSerializer(serializers.Serializer):
    """Representación de un animal publicado en el catálogo de adopciones."""

    def _ya_solicitado(self, animal):
        solicitados_ids = self.context.get('solicitados_ids')
        if solicitados_ids is not None:
            return animal.id_animal in solicitados_ids
        request = self.context.get('request')
        usuario = getattr(request, 'user', None)
        if not getattr(usuario, 'is_authenticated', False):
            return False
        email = (getattr(usuario, 'email', None) or "").strip()
        filtro = Q(usuario=usuario)
        if email:
            filtro |= Q(correo_adoptante__iexact=email)
        try:
            return SolicitudAdopcion.objects.filter(
                filtro,
                animal_id=animal.id_animal,
                estado=SolicitudAdopcion.PENDIENTE,
            ).exists()
        except Exception:
            return False

    def to_representation(self, animal):
        lista_pub = getattr(animal, 'publicacion_activa_lista', None)
        if lista_pub is None:
            publicacion = (
                animal.publicaciones_adopcion
                .filter(estado=PublicacionAdopcion.PUBLICADA)
                .first()
            )
        else:
            publicacion = lista_pub[0] if lista_pub else None

        imagenes = _imagenes_publicacion(publicacion)
        fecha_str = ''
        if publicacion and publicacion.fecha_publicacion:
            fecha_str = publicacion.fecha_publicacion.strftime('%Y-%m-%d')

        request = self.context.get('request')
        usuario = getattr(request, 'user', None) if request else None
        puede_retirar = bool(
            publicacion is not None and (
                es_juridico(usuario)
                or (es_veterinario(usuario) and publicacion.publicado_por_id == usuario.id_usuario)
            )
        )

        datos = _datos_animal(animal)
        esterilizado_val = _es_esterilizado(animal)
        vacunado_val = _es_vacunado(animal)
        estado_rep = _estado_reproductivo(animal)

        datos.update({
            'descripcion': publicacion.descripcion if publicacion else '',
            'imagen': imagenes[0] if imagenes else '',
            'imagenes': imagenes,
            'estado': 'Disponible',
            'fecha': fecha_str,
            'sede': 'Popayán - CBA',
            'esterilizado': esterilizado_val,
            'vacunado': vacunado_val,
            'ya_solicitado': self._ya_solicitado(animal),
            'historia_clinica': {
                'especie': datos['especie'],
                'sexo': datos['sexo'],
                'edad': datos['edad'],
                'vacunado': vacunado_val,
                'esterilizado': esterilizado_val,
                'estado_reproductivo': estado_rep,
            },
            'publicacion_id': publicacion.pk if publicacion else None,
            'puede_retirar': puede_retirar,
        })

        if es_admin_o_juridico(usuario):
            pendientes = getattr(publicacion, 'pendientes', None) if publicacion else 0
            if pendientes is None and publicacion is not None:
                pendientes = publicacion.solicitudes.filter(
                    estado=SolicitudAdopcion.PENDIENTE,
                ).count()
            datos['solicitudes_pendientes'] = int(pendientes or 0)

        return datos


class PublicacionResumenSerializer(serializers.ModelSerializer):
    """Resumen de publicación de adopción para gestión administrativa y jurídica."""

    animal = serializers.SerializerMethodField()
    imagenes = serializers.SerializerMethodField()
    publicado_por = serializers.SerializerMethodField()
    cerrada_por = serializers.SerializerMethodField()
    total_solicitudes = serializers.SerializerMethodField()
    solicitudes_pendientes = serializers.SerializerMethodField()

    class Meta:
        model = PublicacionAdopcion
        fields = [
            'id',
            'animal',
            'imagenes',
            'descripcion',
            'estado',
            'publicado_por',
            'fecha_publicacion',
            'cerrada_por',
            'fecha_cierre',
            'motivo_cierre',
            'total_solicitudes',
            'solicitudes_pendientes',
        ]
        read_only_fields = fields

    def get_animal(self, obj):
        return _datos_animal(obj.animal)

    def get_imagenes(self, obj):
        return _imagenes_publicacion(obj)

    def get_publicado_por(self, obj):
        return _usuario_resumen(obj.publicado_por)

    def get_cerrada_por(self, obj):
        return _usuario_resumen(obj.cerrada_por)

    def get_total_solicitudes(self, obj):
        valor = getattr(obj, 'total_solicitudes', None)
        if valor is not None:
            return int(valor)
        return obj.solicitudes.count()

    def get_solicitudes_pendientes(self, obj):
        valor = getattr(obj, 'solicitudes_pendientes', None)
        if valor is not None:
            return int(valor)
        return obj.solicitudes.filter(estado=SolicitudAdopcion.PENDIENTE).count()


class SolicitanteSerializer(serializers.ModelSerializer):
    """Datos de una solicitud de adopción visibles para Administrador y Jurídico."""

    nombre = serializers.CharField(source='nombre_adoptante', read_only=True)
    correo = serializers.EmailField(source='correo_adoptante', read_only=True)
    respondida_por = serializers.SerializerMethodField()

    class Meta:
        model = SolicitudAdopcion
        fields = [
            'id',
            'nombre',
            'cedula',
            'telefono',
            'correo',
            'mensaje',
            'fecha_solicitud',
            'estado',
            'fecha_respuesta',
            'respondida_por',
        ]
        read_only_fields = fields

    def get_respondida_por(self, obj):
        if not obj.respondida_por:
            return None
        return _nombre_completo(obj.respondida_por)


class PublicacionDetalleSerializer(PublicacionResumenSerializer):
    """Detalle de publicación con la lista de solicitantes (pendientes primero)."""

    solicitudes = serializers.SerializerMethodField()

    class Meta(PublicacionResumenSerializer.Meta):
        fields = PublicacionResumenSerializer.Meta.fields + ['solicitudes']
        read_only_fields = fields

    def get_solicitudes(self, obj):
        # El orden (pendientes primero, luego las más recientes) lo da el Prefetch de la vista.
        return SolicitanteSerializer(obj.solicitudes.all(), many=True).data


class MiSolicitudSerializer(serializers.ModelSerializer):
    """Vista de las solicitudes propias del ciudadano sin datos de terceros."""

    mensaje_estado = serializers.SerializerMethodField()
    disponible_desde = serializers.SerializerMethodField()
    animal = serializers.SerializerMethodField()

    class Meta:
        model = SolicitudAdopcion
        fields = [
            'id',
            'estado',
            'mensaje_estado',
            'fecha_solicitud',
            'fecha_respuesta',
            'disponible_desde',
            'animal',
        ]
        read_only_fields = fields

    def get_mensaje_estado(self, obj):
        return _MENSAJES_ESTADO.get(obj.estado, obj.estado)

    def get_disponible_desde(self, obj):
        if obj.estado != SolicitudAdopcion.RECHAZADA or not obj.fecha_respuesta:
            return None
        desbloqueo = obj.fecha_respuesta + BLOQUEO_TRAS_RECHAZO
        if desbloqueo > timezone.now():
            return desbloqueo.isoformat()
        return None

    def get_animal(self, obj):
        imagen = ''
        if obj.publicacion and obj.publicacion.foto_1_url:
            imagen = obj.publicacion.foto_1_url
        elif obj.animal and obj.animal.foto_url:
            imagen = obj.animal.foto_url
        return {
            'id': obj.animal_id,
            'nombre': obj.animal.nombre if obj.animal else '',
            'imagen': imagen,
        }
