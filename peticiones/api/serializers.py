from rest_framework import serializers
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from peticiones.models import (
    TipoPeticion, Peticiones, Ubicaciones,
    SeguimientoPeticionesVisita, VisitaAnimal,
    SeguimientoVisitaFuncionarios, EvidenciaPeticiones,
    EvidenciaSeguimientoVisita,
)
from peticiones.utils import (
    subir_o_asegurar_cloudinary,
    obtener_fotos_acta_con_fallback,
    obtener_videos_acta,
    obtener_multimedia_acta,
    detectar_tipo_archivo,
)
from peticiones.services.foto_autorizada_service import (
    habilitar_fotos_por_politica_sistema,
    registrar_fotos_autorizadas,
)

_CAMPO_NO_ENVIADO = object()
from animales.models import Animal, Responsables
from inventario.api.kit_serializers import CampoPassthroughJSONField



class TiposPeticionSerializer(serializers.ModelSerializer):
    class Meta:
        model = TipoPeticion
        fields = ['id_tipo', 'nombre', 'descripcion']


class IniciarPeticionSerializer(serializers.ModelSerializer):
    # Campos de ubicación que vienen en el mismo POST
    direccion = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)
    latitud = serializers.DecimalField(max_digits=10, decimal_places=7, required=False, allow_null=True)
    longitud = serializers.DecimalField(max_digits=10, decimal_places=7, required=False, allow_null=True)
    foto = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    fotos = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        write_only=True
    )
    fotos_autorizadas_duplicados = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        allow_null=True,
        write_only=True,
    )

    class Meta:
        model = Peticiones
        fields = [
            'id_peticion',
            'numero_radicado',
            'id_tipo',
            'descripcion',
            'prioridad',
            'foto',
            'fotos',
            'fotos_autorizadas_duplicados',
            'direccion',
            'latitud',
            'longitud',
        ]
        read_only_fields = ['id_peticion', 'numero_radicado']

    @transaction.atomic
    def create(self, validated_data):
        # Hook opcional (lo pasa IniciarPeticionView): historial y notificaciones persistentes en ESTA
        # misma transacción (todo o nada, contrato de notificaciones v1). No forma parte del modelo.
        tras_crear_en_transaccion = validated_data.pop('_tras_crear_en_transaccion', None)
        direccion = validated_data.pop('direccion', None)
        latitud = validated_data.pop('latitud', None)
        longitud = validated_data.pop('longitud', None)
        fotos_input = validated_data.pop('fotos', [])
        fotos_autorizadas_input = validated_data.pop('fotos_autorizadas_duplicados', _CAMPO_NO_ENVIADO)
        foto_input = validated_data.get('foto', None)

        # 1. Si viene algún dato de mapa/dirección, creamos el registro en Ubicaciones
        ubicacion = None
        if direccion or latitud is not None or longitud is not None:
            ubicacion = Ubicaciones.objects.create(
                direccion=direccion,
                latitud=latitud,
                longitud=longitud
            )

        # Consolidar lista de fotos a procesar
        lista_fotos = []
        if fotos_input:
            lista_fotos.extend(fotos_input)
        if foto_input and foto_input not in lista_fotos:
            lista_fotos.insert(0, foto_input)

        # Procesar y subir a Cloudinary si es necesario
        urls_procesadas = []
        for f in lista_fotos:
            url_cloud = subir_o_asegurar_cloudinary(f)
            if url_cloud and url_cloud not in urls_procesadas:
                urls_procesadas.append(url_cloud)

        if urls_procesadas:
            validated_data['foto'] = urls_procesadas[0]
        elif foto_input:
            url_simple = subir_o_asegurar_cloudinary(foto_input)
            if url_simple:
                validated_data['foto'] = url_simple

        # 2. Creamos la petición enlazando la ubicación creada
        peticion = Peticiones.objects.create(
            id_ubicacion=ubicacion,
            **validated_data
        )
        
        # 3. Generar radicado único basado en el ID recién creado
        # Se rellena con ceros a la izquierda (ej. PET-2026-00055)
        anio_actual = timezone.localdate().year if getattr(settings, 'USE_TZ', False) else timezone.now().year
        peticion.numero_radicado = f"PET-{anio_actual}-{str(peticion.id_peticion).zfill(5)}"
        peticion.save(update_fields=['numero_radicado'])

        # 4. Registrar todas las fotos en EvidenciaPeticiones
        for idx, url in enumerate(urls_procesadas, start=1):
            EvidenciaPeticiones.objects.create(
                id_peticion=peticion,
                ruta_archivo=url,
                descripcion=f"Evidencia #{idx} de la petición"
            )

        # 5. Habilitación de fotos para detector ciudadano (no bloqueante)
        # - Si el cliente envió `fotos_autorizadas_duplicados` (lista, [] o null), respeta el opt-in/opt-out explícito.
        # - Si omitió el campo (app sin casilla), solo habilita si DUPLICADOS_AUTO_HABILITAR_FOTOS_PETICIONARIO=True.
        if fotos_autorizadas_input is _CAMPO_NO_ENVIADO:
            habilitar_fotos_por_politica_sistema(
                peticion=peticion,
                autorizado_por=peticion.responsable,
                urls_procesadas=urls_procesadas,
            )
        else:
            registrar_fotos_autorizadas(
                peticion=peticion,
                autorizado_por=peticion.responsable,
                urls_autorizadas=fotos_autorizadas_input,
                urls_procesadas=urls_procesadas,
            )

        if tras_crear_en_transaccion is not None:
            tras_crear_en_transaccion(peticion)

        return peticion


class ListarPeticionesSerializer(serializers.ModelSerializer):
    tipo = serializers.CharField(source='id_tipo.nombre', read_only=True)
    estado = serializers.CharField(source='id_estado.nombre', read_only=True)
    asignado_a_nombre = serializers.CharField(source='asignado_a.nombre', read_only=True)
    asignado_a_apellido = serializers.CharField(source='asignado_a.apellido', read_only=True)
    ubicacion_direccion = serializers.CharField(source='id_ubicacion.direccion', read_only=True)
    ubicacion_latitud = serializers.DecimalField(source='id_ubicacion.latitud', max_digits=10, decimal_places=7, read_only=True)
    ubicacion_longitud = serializers.DecimalField(source='id_ubicacion.longitud', max_digits=10, decimal_places=7, read_only=True)
    fotos = serializers.SerializerMethodField()
    total_fotos = serializers.SerializerMethodField()

    class Meta:
        model = Peticiones
        fields = [
            'id_peticion',
            'numero_radicado',
            'tipo',
            'estado',
            'descripcion',
            'prioridad',
            'fecha',
            'fecha_asignacion',
            'asignado_a_nombre',
            'asignado_a_apellido',
            'ubicacion_direccion',
            'ubicacion_latitud',
            'ubicacion_longitud',
            'foto',
            'fotos',
            'total_fotos',
        ]

    def _get_fotos_list(self, obj):
        if hasattr(obj, '_fotos_cache'):
            return obj._fotos_cache
        evidencias_cache = getattr(obj, '_prefetched_objects_cache', {}).get('evidenciapeticiones_set')
        if evidencias_cache is not None:
            urls = [e.ruta_archivo for e in evidencias_cache if e.ruta_archivo]
        else:
            urls = list(
                EvidenciaPeticiones.objects.filter(id_peticion=obj)
                .exclude(ruta_archivo__isnull=True)
                .exclude(ruta_archivo='')
                .values_list('ruta_archivo', flat=True)
            )
        if not urls and obj.foto:
            urls = [obj.foto]
        obj._fotos_cache = urls
        return urls

    def get_fotos(self, obj):
        return self._get_fotos_list(obj)

    def get_total_fotos(self, obj):
        return len(self._get_fotos_list(obj))

class AsignarPeticionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Peticiones
        fields = ['asignado_a', 'asignado_por', 'fecha_asignacion', 'id_estado']
        read_only_fields = ['asignado_por', 'fecha_asignacion']


class DetallePeticionSerializer(serializers.ModelSerializer):
    codigo = serializers.SerializerMethodField()
    estado = serializers.CharField(source='id_estado.nombre', default='Pendiente')
    tipoEstado = serializers.CharField(source='id_estado.nombre', default='Pendiente')
    solicitanteNombre = serializers.SerializerMethodField()
    solicitanteTelefono = serializers.CharField(source='responsable.telefono', default='')
    solicitanteDireccion = serializers.CharField(source='id_ubicacion.direccion', default='')
    solicitanteComuna = serializers.SerializerMethodField()
    especie = serializers.CharField(source='id_tipo.nombre', default='')
    motivo = serializers.CharField(source='descripcion', default='')
    fechaAsignada = serializers.SerializerMethodField()
    observaciones = serializers.CharField(source='descripcion', default='')
    fotos = serializers.SerializerMethodField()
    total_fotos = serializers.SerializerMethodField()

    # Compatibilidad snake_case con PeticionListResponse y clientes móviles
    numero_radicado = serializers.CharField(read_only=True)
    tipo = serializers.CharField(source='id_tipo.nombre', default='', read_only=True)
    asignado_a_nombre = serializers.CharField(source='asignado_a.nombre', default='', read_only=True)
    asignado_a_apellido = serializers.CharField(source='asignado_a.apellido', default='', read_only=True)
    ubicacion_direccion = serializers.CharField(source='id_ubicacion.direccion', default='', read_only=True)
    ubicacion_latitud = serializers.DecimalField(source='id_ubicacion.latitud', max_digits=10, decimal_places=7, read_only=True, allow_null=True)
    ubicacion_longitud = serializers.DecimalField(source='id_ubicacion.longitud', max_digits=10, decimal_places=7, read_only=True, allow_null=True)

    class Meta:
        model = Peticiones
        fields = [
            'id_peticion',
            'codigo',
            'numero_radicado',
            'estado',
            'tipoEstado',
            'tipo',
            'especie',
            'motivo',
            'descripcion',
            'prioridad',
            'fecha',
            'fecha_asignacion',
            'fechaAsignada',
            'solicitanteNombre',
            'solicitanteTelefono',
            'solicitanteDireccion',
            'solicitanteComuna',
            'asignado_a_nombre',
            'asignado_a_apellido',
            'ubicacion_direccion',
            'ubicacion_latitud',
            'ubicacion_longitud',
            'observaciones',
            'foto',
            'fotos',
            'total_fotos',
        ]

    def _get_fotos_list(self, obj):
        if hasattr(obj, '_fotos_cache'):
            return obj._fotos_cache
        evidencias_cache = getattr(obj, '_prefetched_objects_cache', {}).get('evidenciapeticiones_set')
        if evidencias_cache is not None:
            urls = [e.ruta_archivo for e in evidencias_cache if e.ruta_archivo]
        else:
            urls = list(
                EvidenciaPeticiones.objects.filter(id_peticion=obj)
                .exclude(ruta_archivo__isnull=True)
                .exclude(ruta_archivo='')
                .values_list('ruta_archivo', flat=True)
            )
        if not urls and obj.foto:
            urls = [obj.foto]
        obj._fotos_cache = urls
        return urls

    def get_fotos(self, obj):
        return self._get_fotos_list(obj)

    def get_total_fotos(self, obj):
        return len(self._get_fotos_list(obj))

    def get_codigo(self, obj):
        return obj.numero_radicado or f"#INC-2026-{obj.id_peticion:06d}"

    def get_solicitanteNombre(self, obj):
        if obj.responsable:
            return f"{obj.responsable.nombre or ''} {obj.responsable.apellido or ''}".strip() or "Anónimo"
        return "Anónimo"

    def get_solicitanteComuna(self, obj):
        return ""

    def get_fechaAsignada(self, obj):
        fecha = obj.fecha_asignacion or obj.fecha
        if fecha:
            return fecha.strftime("%d %b %Y, %H:%M")
        return ""



# ============================================================
# SERIALIZERS DEL ACTA DE VISITA (seguimiento_peticiones_visita)
# ============================================================

class UbicacionEditableSerializer(serializers.ModelSerializer):
    """
    Permite crear o actualizar una ubicación del lugar de atención.
    Se usa dentro del acta de visita (puede diferir del lugar reportado por el ciudadano).
    """
    class Meta:
        model = Ubicaciones
        fields = ['id_ubicacion', 'direccion', 'latitud', 'longitud']
        read_only_fields = ['id_ubicacion']


class SeguimientoVisitaFuncionariosSerializer(serializers.ModelSerializer):
    """
    Funcionario que participó en la visita.
    - Si es usuario del sistema: id_usuario + nombre/cargo opcionales (se completan del user).
    - Si es externo/pasante: es_externo=True + nombre + cargo + institucion + documento_identidad.
    """
    class Meta:
        model = SeguimientoVisitaFuncionarios
        fields = [
            'id', 'id_usuario', 'nombre', 'cargo',
            'es_externo', 'es_principal',
            'institucion', 'documento_identidad',
        ]
        read_only_fields = ['id']

    def validate(self, data):
        es_externo = data.get('es_externo', False)
        id_usuario = data.get('id_usuario', None)
        nombre = data.get('nombre', '').strip()
        if not es_externo and not id_usuario and not nombre:
            raise serializers.ValidationError(
                "Debe proveer id_usuario (usuario del sistema) o nombre (si es externo/pasante)."
            )
        return data


class AnimalRapidoSerializer(serializers.Serializer):
    """
    Datos para registrar un animal desde el acta de visita.
    Permite id_raza directo, o nombre de especie y raza para asociar/crear la raza adecuada.
    """
    id_animal = serializers.IntegerField(required=False, allow_null=True,
                                         help_text="ID de animal ya existente en el sistema.")
    nombre = serializers.CharField(max_length=100, required=False, default='Sin nombre')
    id_raza = serializers.IntegerField(required=False, allow_null=True)
    especie = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)
    raza = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)
    sexo = serializers.CharField(max_length=10, required=False, allow_blank=True, allow_null=True)
    color = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True)
    peso = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    esterilizado = serializers.BooleanField(required=False, default=False)
    caracteristicas = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    fecha_nacimiento = serializers.DateField(required=False, allow_null=True)

    def get_or_create_animal(self, data):
        """
        Retorna un Animal existente (si se envió id_animal)
        o crea uno nuevo con los datos provistos resolviendo especie y raza.
        """
        from especies.models import Especie, Raza
        from datetime import date

        if data.get('id_animal'):
            try:
                return Animal.objects.get(pk=data['id_animal'])
            except Animal.DoesNotExist:
                raise serializers.ValidationError(
                    f"No existe un animal con id_animal={data['id_animal']}."
                )

        # 1. Determinar raza por id_raza si fue enviado
        raza_obj = None
        id_raza = data.get('id_raza')
        if id_raza:
            try:
                raza_obj = Raza.objects.select_related('id_especie').get(pk=id_raza)
            except Raza.DoesNotExist:
                raza_obj = None

        # 2. Si no hay id_raza, resolver a través de especie y raza (patrón ExpedienteCompletoSerializer)
        if not raza_obj:
            especie_nombre = (data.get('especie') or '').strip()
            raza_nombre = (data.get('raza') or '').strip() or 'Mestizo'

            especie_obj = None
            if especie_nombre:
                especie_obj = (
                    Especie.objects.filter(nombre__iexact=especie_nombre).first()
                    or Especie.objects.filter(nombre__icontains=especie_nombre).first()
                )
                if not especie_obj:
                    try:
                        especie_obj = Especie.objects.create(nombre=especie_nombre, activo=True)
                    except Exception:
                        especie_obj = Especie.objects.filter(activo=True).first()

            if especie_obj:
                raza_obj = (
                    Raza.objects.filter(nombre__iexact=raza_nombre, id_especie=especie_obj).first()
                    or Raza.objects.filter(nombre__icontains=raza_nombre, id_especie=especie_obj).first()
                )
                if not raza_obj:
                    try:
                        raza_obj = Raza.objects.create(nombre=raza_nombre, id_especie=especie_obj, activo=True)
                    except Exception:
                        raza_obj = Raza.objects.filter(id_especie=especie_obj).first()

        # 3. Fallback seguro si no se encontró raza específica
        if not raza_obj:
            raza_obj = (
                Raza.objects.filter(nombre__icontains='mestizo').first()
                or Raza.objects.filter(nombre__icontains='desconocido').first()
                or Raza.objects.filter(activo=True).first()
                or Raza.objects.first()
            )
            if not raza_obj:
                raise serializers.ValidationError(
                    "No hay razas configuradas en el sistema. Contacta al administrador."
                )

        animal = Animal.objects.create(
            id_raza=raza_obj,
            nombre=data.get('nombre') or 'Sin nombre',
            sexo=data.get('sexo'),
            color=data.get('color'),
            peso=data.get('peso'),
            esterilizado=data.get('esterilizado', False),
            caracteristicas=data.get('caracteristicas'),
            fecha_nacimiento=data.get('fecha_nacimiento'),
            fecha_ingreso=date.today(),
            activo=True,
        )
        return animal


class EvidenciaSeguimientoVisitaSerializer(serializers.ModelSerializer):
    """
    Serializer para evidencias multimedia (fotos y videos) del acta de visita de campo.
    """
    class Meta:
        model = EvidenciaSeguimientoVisita
        fields = ['id_evidencia', 'id_seguimiento', 'ruta_archivo', 'tipo_archivo', 'descripcion', 'fecha']
        read_only_fields = ['id_evidencia', 'fecha']


def _guardar_evidencias_seguimiento(seguimiento, fotos_input=None, foto_input=None,
                                    videos_input=None, video_input=None,
                                    multimedia_input=None):
    """
    Procesa y almacena fotos y videos del acta en la tabla dedicada EvidenciaSeguimientoVisita.
    """
    conteo_previo = EvidenciaSeguimientoVisita.objects.filter(id_seguimiento=seguimiento).count()

    # 1. Fotos
    lista_fotos = []
    if fotos_input:
        lista_fotos.extend(fotos_input)
    if foto_input and foto_input not in lista_fotos:
        lista_fotos.insert(0, foto_input)

    for idx, f_item in enumerate(lista_fotos, start=conteo_previo + 1):
        url_cloud = subir_o_asegurar_cloudinary(f_item)
        if url_cloud:
            tipo = detectar_tipo_archivo(url_cloud)
            EvidenciaSeguimientoVisita.objects.create(
                id_seguimiento=seguimiento,
                ruta_archivo=url_cloud,
                tipo_archivo=tipo,
                descripcion=f"Acta de visita #{seguimiento.id_seguimiento} - Foto #{idx}"
            )

    # 2. Videos
    lista_videos = []
    if videos_input:
        lista_videos.extend(videos_input)
    if video_input and video_input not in lista_videos:
        lista_videos.insert(0, video_input)

    conteo_videos_prev = EvidenciaSeguimientoVisita.objects.filter(
        id_seguimiento=seguimiento, tipo_archivo='video'
    ).count()

    for idx, v_item in enumerate(lista_videos, start=conteo_videos_prev + 1):
        url_cloud = subir_o_asegurar_cloudinary(v_item)
        if url_cloud:
            EvidenciaSeguimientoVisita.objects.create(
                id_seguimiento=seguimiento,
                ruta_archivo=url_cloud,
                tipo_archivo='video',
                descripcion=f"Acta de visita #{seguimiento.id_seguimiento} - Video #{idx}"
            )

    # 3. Multimedia genérica (dict o str)
    if multimedia_input:
        for idx, m_item in enumerate(multimedia_input, start=1):
            if isinstance(m_item, dict):
                ruta = m_item.get('ruta_archivo') or m_item.get('url') or m_item.get('file')
                tipo = m_item.get('tipo_archivo') or m_item.get('tipo') or detectar_tipo_archivo(ruta)
                desc = m_item.get('descripcion') or f"Acta de visita #{seguimiento.id_seguimiento} - {tipo.capitalize()} #{idx}"
            else:
                ruta = m_item
                tipo = detectar_tipo_archivo(ruta)
                desc = f"Acta de visita #{seguimiento.id_seguimiento} - {tipo.capitalize()} #{idx}"

            url_cloud = subir_o_asegurar_cloudinary(ruta)
            if url_cloud:
                EvidenciaSeguimientoVisita.objects.create(
                    id_seguimiento=seguimiento,
                    ruta_archivo=url_cloud,
                    tipo_archivo=tipo,
                    descripcion=desc
                )


# A-03: campos que identifican el acta y no pueden cambiar al editarla.
CAMPOS_ACTA_INMUTABLES = ('id_peticion', 'id_veterinario', 'numero_radicado', 'id_animal', 'id_ubicacion_visita')
# Lo único que admite un acta confirmada: AÑADIR evidencias (_guardar_evidencias_seguimiento solo agrega).
CAMPOS_EVIDENCIA_ACTA = frozenset({'foto', 'fotos', 'video', 'videos', 'multimedia'})
PREFIJO_REGISTRO_CAMBIO_ESTADO = "Cambio de estado a '"


def motivo_bloqueo_edicion_acta(acta):
    """
    Devuelve (codigo, campos_permitidos) si el acta no admite edición libre, o None si es editable.
    - ACTA_CONFIRMADA: tiene radicado o alguna firma (criterio de servidor; Android siempre envía
      radicado RAD-VIS-… y la firma del veterinario). Solo se pueden añadir evidencias.
    - REGISTRO_CAMBIO_ESTADO: fila automática del historial creada al cambiar el estado de la
      petición (ActualizarEstadoPeticionView). Es historial: no se modifica.
    """
    def _texto(valor):
        return valor.strip() if isinstance(valor, str) else ''

    if _texto(acta.numero_radicado) or _texto(acta.firma_notificador) or _texto(acta.firma_notificado):
        return 'ACTA_CONFIRMADA', CAMPOS_EVIDENCIA_ACTA
    if _texto(acta.observacion).startswith(PREFIJO_REGISTRO_CAMBIO_ESTADO):
        return 'REGISTRO_CAMBIO_ESTADO', frozenset()
    return None


class SeguimientoPeticionesVisitaSerializer(serializers.ModelSerializer):
    """
    Serializer principal del acta de visita de campo.

    Soporta 3 modos de animales:
    A) Un animal existente o nuevo (campos directos: nombre_paciente, paciente_especie, etc.)
    B) Varios animales detallados: campo 'animales' → lista de AnimalRapidoSerializer
    C) Registro rápido en lote: solo nro_animales_atendidos + descripcion_paciente (sin lista)

    Funcionarios:
    - 'funcionarios': lista de SeguimientoVisitaFuncionariosSerializer
      Incluye usuarios del sistema (id_usuario) y/o externos (es_externo=True + datos).

    Lugar de atención:
    - 'lugar_atencion': objeto con direccion/latitud/longitud → crea/actualiza una Ubicacion.
    """
    # Lugar de atención editable
    lugar_atencion = UbicacionEditableSerializer(required=False, allow_null=True, write_only=True)
    lugar_atencion_detalle = UbicacionEditableSerializer(
        source='id_ubicacion_visita', read_only=True
    )

    # Funcionarios (varios)
    funcionarios = SeguimientoVisitaFuncionariosSerializer(many=True, required=False, allow_null=True, write_only=True)
    funcionarios_detalle = SeguimientoVisitaFuncionariosSerializer(
        many=True, read_only=True, source='funcionarios'
    )

    # Animales (modo B: varios detallados)
    animales = AnimalRapidoSerializer(many=True, required=False, allow_null=True, write_only=True)

    # Multimedia del acta de visita (fotos y videos, subidas o URLs de Cloudinary)
    foto = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    fotos = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        allow_null=True,
        write_only=True
    )
    video = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    videos = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        allow_null=True,
        write_only=True
    )
    multimedia = serializers.ListField(
        required=False,
        allow_empty=True,
        allow_null=True,
        write_only=True
    )
    evidencias_detalle = EvidenciaSeguimientoVisitaSerializer(
        many=True, read_only=True, source='evidencias'
    )
    medicamentos_usados = CampoPassthroughJSONField(required=False, allow_null=True, write_only=True)
    sincronizacion_offline = CampoPassthroughJSONField(required=False, allow_null=True, write_only=True)

    class Meta:
        model = SeguimientoPeticionesVisita
        fields = [
            # Identificadores
            'id_seguimiento', 'id_peticion', 'id_veterinario',
            'numero_radicado', 'fecha_atencion',
            # Propietario / tutor / responsable
            'propietario_nombre', 'propietario_cedula',
            'propietario_telefono', 'propietario_email',
            'propietario_barrio', 'propietario_direccion',
            # Quien reporta
            'quien_reporta', 'quien_reporta_otro',
            'solicitud_atencion_por',
            # Lugar de atención
            'lugar_atencion', 'lugar_atencion_detalle', 'id_ubicacion_visita',
            # Datos del paciente (modo A: un animal / modo C: lote rápido)
            'id_animal',
            'nro_animales_atendidos',
            'nombre_paciente', 'paciente_especie', 'paciente_sexo',
            'paciente_color', 'paciente_raza', 'paciente_edad',
            'peso_paciente', 'esterilizacion_paciente',
            'descripcion_paciente', 'desparasitacion',
            # Modo B: varios animales detallados
            'animales',
            # Anamnesis
            'anamnesis_descripcion_queja',
            # Atención / tratamiento
            'tratamiento_realizado',
            # Pruebas complementarias
            'pruebas_complementarias', 'resultado_pruebas',
            'test_distemper', 'test_parvovirus',
            'test_coronavirus', 'test_sida', 'test_leucemia',
            # Compromisos y fundamento legal
            'compromisos', 'fundamento_legal', 'plazo_dias_cumplimiento',
            # Funcionarios (write y read)
            'nombre_funcionario', 'funcionario_cargo',
            'funcionarios', 'funcionarios_detalle',
            # Notificación
            'notificado_nombre', 'notificaciones_identificacion',
            'fecha_notificacion',
            # Notificador
            'notificador_nombre', 'notificador_identificacion', 'notificador_cargo',
            # Firmas
            'firma_notificador', 'firma_notificado',
            # Multimedia del acta (fotos, videos y estructura completa)
            'foto', 'fotos', 'video', 'videos', 'multimedia', 'evidencias_detalle',
            # Observaciones generales
            'observacion',
            # Consumo del kit del veterinario (opcionales, write_only)
            'medicamentos_usados', 'sincronizacion_offline',
            # Fecha de registro automática
            'fecha',
        ]
        read_only_fields = ['id_seguimiento', 'fecha', 'lugar_atencion_detalle', 'funcionarios_detalle', 'evidencias_detalle']

    def validate(self, attrs):
        raw_data = self.initial_data if hasattr(self.initial_data, 'get') else attrs
        raw_meds = raw_data.get('medicamentos_usados')

        if self.instance is None:
            from inventario.api.kit_serializers import validar_payload_consumo_kit

            request = self.context.get('request')
            content_type = (getattr(request, 'content_type', '') or '').lower()
            es_multipart = 'multipart/form-data' in content_type or hasattr(self.initial_data, 'getlist')

            raw_offline = raw_data.get('sincronizacion_offline', False)
            id_vet = getattr(getattr(request, 'user', None), 'id_usuario', None)

            consumos_kit, es_offline = validar_payload_consumo_kit(
                raw_meds=raw_meds,
                raw_offline=raw_offline,
                id_veterinario=id_vet,
                permitir_multipart=es_multipart,
            )
            attrs['_consumos_kit_normalizados'] = consumos_kit
            attrs['_es_offline_kit'] = es_offline
            attrs['_id_veterinario_kit'] = id_vet
            return attrs
        else:
            # En edición no se admite consumo del kit. No debe validarse veterinario ni sincronizacion_offline.
            es_vacio = raw_meds in (None, '', [])
            if not es_vacio and isinstance(raw_meds, str):
                s = raw_meds.strip()
                if not s or s in ('[]', 'null'):
                    es_vacio = True
                else:
                    try:
                        import json
                        parsed = json.loads(s)
                        if parsed in (None, '', []):
                            es_vacio = True
                    except Exception:
                        es_vacio = False
            if not es_vacio:
                raise serializers.ValidationError({
                    "medicamentos_usados": "No se admite consumo del kit al editar un acta."
                })
            # A-03: la identidad del acta no cambia tras registrarla (petición, veterinario responsable,
            # radicado, animal y ubicación). El kardex y el antiduplicados offline dependen de ellos.
            # Mismo valor: se ignora (compatibilidad); valor distinto: 400. No depende de Android.
            errores_inmutables = {}
            for campo in CAMPOS_ACTA_INMUTABLES:
                if campo not in attrs:
                    continue
                nuevo = attrs[campo]
                if campo == 'numero_radicado':
                    actual = (self.instance.numero_radicado or '').strip()
                    igual = (nuevo or '').strip() == actual
                else:
                    igual = getattr(nuevo, 'pk', nuevo) == getattr(self.instance, f'{campo}_id', None)
                if igual:
                    attrs.pop(campo)
                else:
                    errores_inmutables[campo] = 'No se puede modificar después de registrar el acta.'
            if errores_inmutables:
                raise serializers.ValidationError(errores_inmutables)
            # El prefijo de los registros automáticos de cambio de estado lo pone solo el servidor.
            observacion = attrs.get('observacion')
            if isinstance(observacion, str) and observacion.strip().startswith(PREFIJO_REGISTRO_CAMBIO_ESTADO):
                raise serializers.ValidationError({
                    'observacion': 'Ese formato está reservado para el historial automático de cambios de estado.'
                })
            return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Fallback de descripcion_paciente si está vacío pero el animal tiene características
        if not data.get('descripcion_paciente'):
            animal = getattr(instance, 'id_animal', None)
            if animal and getattr(animal, 'caracteristicas', None):
                data['descripcion_paciente'] = animal.caracteristicas

        # Incluir lista de animales atendidos para modo B y detalle completo
        if 'animales' not in data or not data['animales']:
            from peticiones.models import VisitaAnimal
            visitas = (
                VisitaAnimal.objects
                .filter(id_seguimiento_id=instance.pk)
                .select_related('id_animal')
                .order_by('id_visita')
            )
            data['animales'] = VisitaAnimalListSerializer(visitas, many=True).data

        mm_data = obtener_multimedia_acta(instance)
        data['fotos'] = mm_data['fotos']
        data['foto'] = mm_data['foto']
        data['total_fotos'] = mm_data['total_fotos']
        data['videos'] = mm_data['videos']
        data['total_videos'] = mm_data['total_videos']
        data['multimedia'] = mm_data['multimedia']
        return data

    @transaction.atomic
    def create(self, validated_data):
        from inventario.constants import CONSUMO_ORIGEN_ACTA
        from inventario.services.consumo_service import descontar_consumo_kit
        from inventario.services.exceptions import ConflictoIdempotenciaConsumoError
        from inventario.api.kit_serializers import (
            verificar_idempotencia_consumo_clinico,
            extraer_alertas_farmacia,
        )

        validated_data.pop('medicamentos_usados', None)
        validated_data.pop('sincronizacion_offline', None)
        consumos_kit = validated_data.pop('_consumos_kit_normalizados', None) or []
        es_offline_kit = bool(validated_data.pop('_es_offline_kit', False))
        id_vet_kit = validated_data.pop('_id_veterinario_kit', None)

        if consumos_kit:
            id_seguimiento_previo = verificar_idempotencia_consumo_clinico(
                consumos=consumos_kit,
                id_veterinario=id_vet_kit,
                origen_tipo=CONSUMO_ORIGEN_ACTA,
                id_origen_esperado=None,
                post_descuento=False,
            )
            if id_seguimiento_previo is not None:
                seguimiento_prev = SeguimientoPeticionesVisita.objects.filter(
                    pk=id_seguimiento_previo
                ).first()
                if not seguimiento_prev:
                    raise ConflictoIdempotenciaConsumoError(
                        f"El acta de visita original #{id_seguimiento_previo} asociada a los client_uuid ya no existe."
                    )
                resultado_kit = descontar_consumo_kit(
                    id_veterinario=id_vet_kit,
                    consumos=consumos_kit,
                    origen_tipo=CONSUMO_ORIGEN_ACTA,
                    origen_ids={'id_seguimiento_visita': seguimiento_prev.id_seguimiento},
                    es_offline=es_offline_kit,
                )
                verificar_idempotencia_consumo_clinico(
                    consumos=consumos_kit,
                    id_veterinario=id_vet_kit,
                    origen_tipo=CONSUMO_ORIGEN_ACTA,
                    id_origen_esperado=seguimiento_prev.id_seguimiento,
                    post_descuento=True,
                )
                seguimiento_prev._alertas_farmacia = extraer_alertas_farmacia(resultado_kit)
                return seguimiento_prev

        lugar_atencion_data = validated_data.pop('lugar_atencion', None)
        funcionarios_data = validated_data.pop('funcionarios', []) or []
        animales_data = validated_data.pop('animales', []) or []
        fotos_input = validated_data.pop('fotos', []) or []
        foto_input = validated_data.pop('foto', None)
        videos_input = validated_data.pop('videos', []) or []
        video_input = validated_data.pop('video', None)
        multimedia_input = validated_data.pop('multimedia', []) or []

        # 1. Crear/actualizar ubicación del lugar de atención
        if lugar_atencion_data:
            ubicacion_visita = Ubicaciones.objects.create(**lugar_atencion_data)
            validated_data['id_ubicacion_visita'] = ubicacion_visita

        # --- LOGICA DE ANIMALES (3 Escenarios) ---
        nro_animales_atendidos_input = validated_data.get('nro_animales_atendidos')
        if nro_animales_atendidos_input is None:
            nro_animales_atendidos_input = 1

        animal_principal = None
        lista_animales_creados = []
        animal_serializer = AnimalRapidoSerializer()
        from datetime import date
        from especies.models import Raza

        def obtener_raza_generica():
            return (
                Raza.objects.filter(nombre__icontains='mestizo').first()
                or Raza.objects.filter(nombre__icontains='desconocido').first()
                or Raza.objects.filter(activo=True).first()
                or Raza.objects.first()
            )

        if animales_data:
            # Modo B y C combinados
            if len(animales_data) == 1 and nro_animales_atendidos_input > 1:
                # Escenario 3: Lote/Camada
                animal_data = animales_data[0]
                nombre_sug = animal_data.get('nombre', 'Sin nombre')
                if "camada" not in nombre_sug.lower() and "lote" not in nombre_sug.lower():
                    animal_data['nombre'] = f"Camada/Lote ({nro_animales_atendidos_input} animales) - {nombre_sug}"
                
                animal_principal = animal_serializer.get_or_create_animal(animal_data)
                lista_animales_creados.append(animal_principal)
            else:
                # Escenario 2: Varios animales (o 1 solo detallado en lista)
                for i, animal_data in enumerate(animales_data):
                    animal = animal_serializer.get_or_create_animal(animal_data)
                    if i == 0:
                        animal_principal = animal
                    lista_animales_creados.append(animal)
                
                nro_animales_atendidos_input = len(animales_data)
        else:
            # Escenario 1: Sin lista, datos planos en el formulario
            id_animal_directo = validated_data.get('id_animal')
            if id_animal_directo:
                animal_principal = id_animal_directo
                lista_animales_creados.append(animal_principal)
            else:
                nombre_plano = validated_data.get('nombre_paciente')
                if nombre_plano:
                    if nro_animales_atendidos_input > 1:
                        # Escenario 3 desde texto plano
                        if "camada" not in nombre_plano.lower() and "lote" not in nombre_plano.lower():
                            nombre_plano = f"Camada/Lote ({nro_animales_atendidos_input} animales) - {nombre_plano}"
                    
                    # Resolver raza adecuada según paciente_especie y paciente_raza
                    from especies.models import Especie, Raza
                    esp_nombre = (validated_data.get('paciente_especie') or '').strip()
                    rz_nombre = (validated_data.get('paciente_raza') or '').strip() or 'Mestizo'

                    raza = None
                    if esp_nombre:
                        esp_obj = (
                            Especie.objects.filter(nombre__iexact=esp_nombre).first()
                            or Especie.objects.filter(nombre__icontains=esp_nombre).first()
                        )
                        if esp_obj:
                            raza = (
                                Raza.objects.filter(nombre__iexact=rz_nombre, id_especie=esp_obj).first()
                                or Raza.objects.filter(nombre__icontains=rz_nombre, id_especie=esp_obj).first()
                            )

                    if not raza:
                        raza = obtener_raza_generica()

                    animal_principal = Animal.objects.create(
                        id_raza=raza,
                        nombre=nombre_plano,
                        sexo=validated_data.get('paciente_sexo'),
                        color=validated_data.get('paciente_color'),
                        peso=validated_data.get('peso_paciente'),
                        esterilizado=validated_data.get('esterilizacion_paciente', False),
                        caracteristicas=validated_data.get('descripcion_paciente'),
                        fecha_ingreso=date.today(),
                        activo=True,
                    )
                    lista_animales_creados.append(animal_principal)

        # Copiar datos del animal principal a las columnas del acta
        if animal_principal:
            validated_data['id_animal'] = animal_principal
            validated_data['nombre_paciente'] = animal_principal.nombre
            validated_data['paciente_sexo'] = animal_principal.sexo
            validated_data['paciente_color'] = animal_principal.color
            validated_data['peso_paciente'] = animal_principal.peso
            validated_data['esterilizacion_paciente'] = animal_principal.esterilizado
            validated_data['descripcion_paciente'] = animal_principal.caracteristicas
            
            # Intentar obtener raza/especie de manera segura respetando lo enviado por el usuario
            try:
                if animal_principal.id_raza:
                    if not validated_data.get('paciente_raza'):
                        validated_data['paciente_raza'] = animal_principal.id_raza.nombre
                    if animal_principal.id_raza.id_especie:
                        esp_db = animal_principal.id_raza.id_especie.nombre
                        esp_actual = validated_data.get('paciente_especie')
                        if not esp_actual or esp_actual.lower() in ('desconocida', 'desconocido'):
                            validated_data['paciente_especie'] = esp_db
            except Exception:
                pass

        validated_data['nro_animales_atendidos'] = nro_animales_atendidos_input

        # 2. Crear el registro principal de seguimiento
        seguimiento = SeguimientoPeticionesVisita.objects.create(**validated_data)

        # 3. Vincular los animales creados a la tabla VisitaAnimal
        for animal in lista_animales_creados:
            VisitaAnimal.objects.create(
                id_animal=animal,
                id_seguimiento=seguimiento,
            )
            
        if not lista_animales_creados and seguimiento.id_animal_id:
            VisitaAnimal.objects.create(
                id_animal_id=seguimiento.id_animal_id,
                id_seguimiento=seguimiento,
            )

        # 4. Crear los funcionarios de la visita
        for func_data in funcionarios_data:
            id_usuario_obj = func_data.pop('id_usuario', None)
            nombre = func_data.get('nombre', '')
            cargo = func_data.get('cargo', '')

            if id_usuario_obj and not nombre:
                func_data['nombre'] = f"{id_usuario_obj.nombre} {id_usuario_obj.apellido}".strip()
            if id_usuario_obj and not cargo:
                func_data['cargo'] = id_usuario_obj.id_rol.nombre_rol if id_usuario_obj.id_rol else ''

            SeguimientoVisitaFuncionarios.objects.create(
                id_seguimiento=seguimiento,
                id_usuario=id_usuario_obj,
                **func_data,
            )

        # 5. Guardar evidencias multimedia (fotos y videos) en EvidenciaSeguimientoVisita
        _guardar_evidencias_seguimiento(
            seguimiento,
            fotos_input=fotos_input,
            foto_input=foto_input,
            videos_input=videos_input,
            video_input=video_input,
            multimedia_input=multimedia_input,
        )

        # 6. Descuento del kit del veterinario y post-check de idempotencia (al final para no sostener locks durante subidas multimedia)
        seguimiento._alertas_farmacia = None
        if consumos_kit:
            resultado_kit = descontar_consumo_kit(
                id_veterinario=id_vet_kit,
                consumos=consumos_kit,
                origen_tipo=CONSUMO_ORIGEN_ACTA,
                origen_ids={'id_seguimiento_visita': seguimiento.id_seguimiento},
                es_offline=es_offline_kit,
            )
            verificar_idempotencia_consumo_clinico(
                consumos=consumos_kit,
                id_veterinario=id_vet_kit,
                origen_tipo=CONSUMO_ORIGEN_ACTA,
                id_origen_esperado=seguimiento.id_seguimiento,
                post_descuento=True,
            )
            seguimiento._alertas_farmacia = extraer_alertas_farmacia(resultado_kit)

        return seguimiento

    @transaction.atomic
    def update(self, instance, validated_data):
        lugar_atencion_data = validated_data.pop('lugar_atencion', None)
        funcionarios_data = validated_data.pop('funcionarios', None)
        fotos_input = validated_data.pop('fotos', None)
        foto_input = validated_data.pop('foto', None)
        videos_input = validated_data.pop('videos', None)
        video_input = validated_data.pop('video', None)
        multimedia_input = validated_data.pop('multimedia', None)
        validated_data.pop('animales', None)  # No se reemplaza la lista de animales por PATCH
        validated_data.pop('medicamentos_usados', None)
        validated_data.pop('sincronizacion_offline', None)
        validated_data.pop('_consumos_kit_normalizados', None)
        validated_data.pop('_es_offline_kit', None)
        validated_data.pop('_id_veterinario_kit', None)

        # Actualizar o crear ubicación de la visita
        if lugar_atencion_data:
            ubicacion_actual = instance.id_ubicacion_visita
            # A-03: solo se edita en sitio si la ubicación es exclusiva de esta acta. Si la comparte
            # una petición u otra acta, se crea una nueva para no alterar registros ajenos.
            compartida = ubicacion_actual is not None and (
                Peticiones.objects.filter(id_ubicacion=ubicacion_actual).exists()
                or SeguimientoPeticionesVisita.objects.filter(id_ubicacion_visita=ubicacion_actual)
                .exclude(pk=instance.pk).exists()
            )
            if ubicacion_actual and not compartida:
                for attr, value in lugar_atencion_data.items():
                    setattr(ubicacion_actual, attr, value)
                ubicacion_actual.save()
            else:
                ubicacion_visita = Ubicaciones.objects.create(**lugar_atencion_data)
                instance.id_ubicacion_visita = ubicacion_visita

        # Actualizar campos directos del seguimiento
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Reemplazar funcionarios solo si se envían explícitamente
        if funcionarios_data is not None:
            instance.funcionarios.all().delete()
            for func_data in funcionarios_data:
                id_usuario_obj = func_data.pop('id_usuario', None)
                nombre = func_data.get('nombre', '')
                cargo = func_data.get('cargo', '')
                if id_usuario_obj and not nombre:
                    func_data['nombre'] = f"{id_usuario_obj.nombre} {id_usuario_obj.apellido}".strip()
                if id_usuario_obj and not cargo:
                    func_data['cargo'] = id_usuario_obj.id_rol.nombre_rol if id_usuario_obj.id_rol else ''
                SeguimientoVisitaFuncionarios.objects.create(
                    id_seguimiento=instance,
                    id_usuario=id_usuario_obj,
                    **func_data,
                )

        # Registrar evidencias multimedia adicionales si se envían
        if any(x is not None for x in (fotos_input, foto_input, videos_input, video_input, multimedia_input)):
            _guardar_evidencias_seguimiento(
                instance,
                fotos_input=fotos_input,
                foto_input=foto_input,
                videos_input=videos_input,
                video_input=video_input,
                multimedia_input=multimedia_input,
            )

        return instance


# ============================================================
# SERIALIZER LIVIANO DE SOLO LECTURA PARA LISTAR SEGUIMIENTOS
# ============================================================

class VisitaAnimalListSerializer(serializers.ModelSerializer):
    """Representación compacta de cada animal atendido en una visita."""
    id_animal = serializers.IntegerField(source='id_animal.id_animal', read_only=True)
    nombre = serializers.CharField(source='id_animal.nombre', read_only=True, default='', allow_null=True)
    especie = serializers.CharField(source='id_animal.id_raza.id_especie.nombre', read_only=True, default='', allow_null=True)
    raza = serializers.CharField(source='id_animal.id_raza.nombre', read_only=True, default='', allow_null=True)
    sexo = serializers.CharField(source='id_animal.sexo', read_only=True, default='', allow_null=True)
    color = serializers.CharField(source='id_animal.color', read_only=True, default='', allow_null=True)
    peso = serializers.DecimalField(
        source='id_animal.peso', max_digits=5, decimal_places=2,
        read_only=True, allow_null=True,
    )
    caracteristicas = serializers.CharField(
        source='id_animal.caracteristicas', read_only=True, default='', allow_null=True
    )
    descripcion_paciente = serializers.CharField(
        source='id_animal.caracteristicas', read_only=True, default='', allow_null=True
    )

    class Meta:
        model = VisitaAnimal
        fields = [
            'id_visita',
            'id_animal', 'nombre', 'especie', 'raza', 'sexo', 'color', 'peso',
            'caracteristicas', 'descripcion_paciente',
            'fecha', 'nro_radicado_atencion',
            'quien_reporta', 'lugar_atencion_direccion',
            'nombre_notificado', 'documento_notificado', 'fecha_notificacion',
        ]


class ListarSeguimientoPeticionesVisitaSerializer(serializers.ModelSerializer):
    """
    Serializer de solo lectura para LISTAR actas de visita.
    Liviano: no acepta nested writes, solo expone contadores y
    resúmenes para tablas/pantallas de consulta.
    """
    peticion_numero_radicado = serializers.CharField(
        source='id_peticion.numero_radicado', read_only=True, default=''
    )
    peticion_estado = serializers.CharField(
        source='id_peticion.id_estado.nombre', read_only=True, default=''
    )
    veterinario_nombre = serializers.SerializerMethodField()
    veterinario_email = serializers.CharField(
        source='id_veterinario.email', read_only=True, default=''
    )
    lugar_atencion = serializers.SerializerMethodField()
    funcionarios = SeguimientoVisitaFuncionariosSerializer(many=True, read_only=True)
    total_funcionarios = serializers.SerializerMethodField()
    animales = serializers.SerializerMethodField()
    total_animales = serializers.SerializerMethodField()
    descripcion_paciente = serializers.SerializerMethodField()
    foto = serializers.SerializerMethodField()
    fotos = serializers.SerializerMethodField()
    total_fotos = serializers.SerializerMethodField()
    videos = serializers.SerializerMethodField()
    total_videos = serializers.SerializerMethodField()
    multimedia = serializers.SerializerMethodField()

    class Meta:
        model = SeguimientoPeticionesVisita
        fields = [
            'id_seguimiento',
            'numero_radicado',
            'fecha', 'fecha_atencion',
            'id_peticion', 'peticion_numero_radicado', 'peticion_estado',
            'id_veterinario', 'veterinario_nombre', 'veterinario_email',
            'propietario_nombre', 'propietario_cedula',
            'propietario_telefono', 'propietario_email',
            'propietario_barrio', 'propietario_direccion',
            'quien_reporta',
            'nro_animales_atendidos', 'total_animales', 'animales',
            'nombre_paciente', 'paciente_especie', 'paciente_sexo',
            'paciente_raza', 'paciente_color', 'paciente_edad', 'peso_paciente',
            'descripcion_paciente', 'esterilizacion_paciente', 'desparasitacion',
            'anamnesis_descripcion_queja', 'tratamiento_realizado',
            'test_distemper', 'test_parvovirus',
            'test_coronavirus', 'test_sida', 'test_leucemia',
            'compromisos', 'plazo_dias_cumplimiento',
            'lugar_atencion',
            'nombre_funcionario', 'funcionario_cargo',
            'funcionarios', 'total_funcionarios',
            'notificado_nombre', 'notificaciones_identificacion', 'fecha_notificacion',
            'notificador_nombre', 'notificador_cargo',
            'foto', 'fotos', 'total_fotos',
            'videos', 'total_videos', 'multimedia',
            'observacion',
        ]
        read_only_fields = fields

    def get_descripcion_paciente(self, obj):
        if obj.descripcion_paciente:
            return obj.descripcion_paciente
        animal = getattr(obj, 'id_animal', None)
        if animal and getattr(animal, 'caracteristicas', None):
            return animal.caracteristicas
        return ''

    def _get_fotos_list(self, obj):
        if not hasattr(obj, '_fotos_cache'):
            obj._fotos_cache = obtener_fotos_acta_con_fallback(obj)
        return obj._fotos_cache

    def get_fotos(self, obj):
        return self._get_fotos_list(obj)

    def get_foto(self, obj):
        fotos = self._get_fotos_list(obj)
        return fotos[0] if fotos else None

    def get_total_fotos(self, obj):
        return len(self._get_fotos_list(obj))

    def _get_videos_list(self, obj):
        if not hasattr(obj, '_videos_cache'):
            obj._videos_cache = obtener_videos_acta(obj)
        return obj._videos_cache

    def get_videos(self, obj):
        return self._get_videos_list(obj)

    def get_total_videos(self, obj):
        return len(self._get_videos_list(obj))

    def get_multimedia(self, obj):
        fotos = self._get_fotos_list(obj)
        videos = self._get_videos_list(obj)
        mm = []
        for f in fotos:
            mm.append({'url': f, 'tipo': 'imagen'})
        for v in videos:
            mm.append({'url': v, 'tipo': 'video'})
        return mm

    def get_veterinario_nombre(self, obj):
        vet = getattr(obj, 'id_veterinario', None)
        if not vet:
            return ''
        return f"{getattr(vet, 'nombre', '') or ''} {getattr(vet, 'apellido', '') or ''}".strip()

    def get_lugar_atencion(self, obj):
        ubi = getattr(obj, 'id_ubicacion_visita', None)
        if not ubi:
            return None
        return {
            'id_ubicacion': ubi.id_ubicacion,
            'direccion': ubi.direccion,
            'latitud': ubi.latitud,
            'longitud': ubi.longitud,
        }

    def get_total_funcionarios(self, obj):
        # Usa el prefetch cuando existe para no generar N+1
        funcionarios = getattr(obj, 'funcionarios', None)
        try:
            if funcionarios is not None and hasattr(funcionarios, 'all'):
                prefetched = getattr(obj, '_prefetched_objects_cache', {}).get('funcionarios')
                if prefetched is not None:
                    return len(prefetched)
                return funcionarios.count()
        except Exception:
            pass
        return 0

    def _visitas_qs(self, obj):
        # VisitaAnimal no define related_name; se consulta por FK directa.
        # Se limita a 50 filas por acta para que el listado siga liviano.
        return (
            VisitaAnimal.objects
            .filter(id_seguimiento_id=obj.pk)
            .select_related('id_animal')
            .order_by('id_visita')[:50]
        )

    def get_animales(self, obj):
        return VisitaAnimalListSerializer(self._visitas_qs(obj), many=True).data

    def get_total_animales(self, obj):
        if obj.nro_animales_atendidos:
            try:
                return int(obj.nro_animales_atendidos)
            except (TypeError, ValueError):
                pass
        try:
            count = VisitaAnimal.objects.filter(id_seguimiento_id=obj.pk).count()
        except Exception:
            count = 0
        if count:
            return count
        # Actas viejas de trazabilidad (ej. cambio de estado) o modo A con animal único
        if getattr(obj, 'id_animal_id', None):
            return 1
        return 0



from peticiones.models import HistorialAsignacionPeticion, NotificacionJuridico


class HistorialAsignacionPeticionSerializer(serializers.ModelSerializer):
    veterinario_anterior_nombre = serializers.SerializerMethodField()
    veterinario_nuevo_nombre = serializers.SerializerMethodField()
    asignado_por_nombre = serializers.SerializerMethodField()
    numero_radicado = serializers.CharField(source='id_peticion.numero_radicado', read_only=True)

    class Meta:
        model = HistorialAsignacionPeticion
        fields = [
            'id_historial',
            'id_peticion',
            'numero_radicado',
            'veterinario_anterior',
            'veterinario_anterior_nombre',
            'veterinario_nuevo',
            'veterinario_nuevo_nombre',
            'motivo',
            'asignado_por',
            'asignado_por_nombre',
            'fecha',
        ]

    def get_veterinario_anterior_nombre(self, obj):
        if obj.veterinario_anterior:
            return f"{obj.veterinario_anterior.nombre} {obj.veterinario_anterior.apellido}".strip()
        return None

    def get_veterinario_nuevo_nombre(self, obj):
        if obj.veterinario_nuevo:
            return f"{obj.veterinario_nuevo.nombre} {obj.veterinario_nuevo.apellido}".strip()
        return None

    def get_asignado_por_nombre(self, obj):
        if obj.asignado_por:
            return f"{obj.asignado_por.nombre} {obj.asignado_por.apellido}".strip()
        return None


class NotificacionJuridicoSerializer(serializers.ModelSerializer):
    numero_radicado = serializers.CharField(source='id_peticion.numero_radicado', read_only=True)

    class Meta:
        model = NotificacionJuridico
        fields = [
            'id_notificacion',
            'id_peticion',
            'numero_radicado',
            'tipo',
            'mensaje',
            'leida',
            'fecha_creacion',
        ]



# ==============================================================================
# SERIALIZERS Y EXTENSIONES PARA EL MÓDULO DE JURÍDICO
# ==============================================================================

from peticiones.models import EstadoPeticiones, HistorialPeticiones, NotificacionPeticion
from peticiones.utils import calcular_tiempos_peticion


class EstadoPeticionesSerializer(serializers.ModelSerializer):
    class Meta:
        model = EstadoPeticiones
        fields = ['id_estado', 'nombre', 'descripcion', 'orden', 'activo']


class HistorialPeticionesSerializer(serializers.ModelSerializer):
    estado_anterior = serializers.CharField(source='id_estado_anterior.nombre', read_only=True, default=None)
    estado_nuevo = serializers.CharField(source='id_estado_nuevo.nombre', read_only=True, default=None)
    veterinario_anterior_nombre = serializers.SerializerMethodField()
    veterinario_nuevo_nombre = serializers.SerializerMethodField()
    usuario_accion_nombre = serializers.SerializerMethodField()
    usuario_accion_rol = serializers.CharField(source='id_usuario_accion.id_rol.nombre_rol', read_only=True, default=None)

    class Meta:
        model = HistorialPeticiones
        fields = [
            'id_historial',
            'id_peticion',
            'tipo_cambio',
            'id_estado_anterior',
            'estado_anterior',
            'id_estado_nuevo',
            'estado_nuevo',
            'id_veterinario_anterior',
            'veterinario_anterior_nombre',
            'id_veterinario_nuevo',
            'veterinario_nuevo_nombre',
            'id_usuario_accion',
            'usuario_accion_nombre',
            'usuario_accion_rol',
            'observacion',
            'fecha',
        ]

    def _nombre_usuario(self, user_obj):
        if not user_obj:
            return None
        return f"{getattr(user_obj, 'nombre', '') or ''} {getattr(user_obj, 'apellido', '') or ''}".strip() or getattr(user_obj, 'email', None)

    def get_veterinario_anterior_nombre(self, obj):
        return self._nombre_usuario(getattr(obj, 'id_veterinario_anterior', None))

    def get_veterinario_nuevo_nombre(self, obj):
        return self._nombre_usuario(getattr(obj, 'id_veterinario_nuevo', None))

    def get_usuario_accion_nombre(self, obj):
        return self._nombre_usuario(getattr(obj, 'id_usuario_accion', None))


class NotificacionPeticionSerializer(serializers.ModelSerializer):
    numero_radicado = serializers.CharField(source='id_peticion.numero_radicado', read_only=True, default='')
    prioridad = serializers.CharField(source='id_peticion.prioridad', read_only=True, default='')
    estado_peticion = serializers.CharField(source='id_peticion.id_estado.nombre', read_only=True, default='')
    tipo_peticion = serializers.CharField(source='id_peticion.id_tipo.nombre', read_only=True, default='')
    tiempo_transcurrido = serializers.SerializerMethodField()

    class Meta:
        model = NotificacionPeticion
        fields = [
            'id_notificacion',
            'id_peticion',
            'numero_radicado',
            'tipo_peticion',
            'prioridad',
            'estado_peticion',
            'id_usuario_destino',
            'tipo',
            'titulo',
            'mensaje',
            'leida',
            'fecha_creacion',
            'fecha_lectura',
            'tiempo_transcurrido',
        ]
        read_only_fields = fields

    def get_tiempo_transcurrido(self, obj):
        from peticiones.utils import formatear_duracion_humana
        return formatear_duracion_humana(getattr(obj, 'fecha_creacion', None))


def construir_historial_peticion_lista(peticion) -> list:
    """
    Obtiene el historial de cambios de estado y asignaciones de una petición.
    Si es una petición previa que aún no tenía registros en historial_peticiones,
    reconstruye los eventos base de creación y asignación para mantener compatibilidad.
    """
    if not peticion or not getattr(peticion, 'pk', None):
        return []

    prefetched = getattr(peticion, '_prefetched_objects_cache', {}).get('historial_cambios')
    if prefetched is not None:
        registros = list(prefetched)
    else:
        registros = list(
            HistorialPeticiones.objects
            .filter(id_peticion_id=peticion.pk)
            .select_related(
                'id_estado_anterior',
                'id_estado_nuevo',
                'id_veterinario_anterior',
                'id_veterinario_nuevo',
                'id_usuario_accion',
                'id_usuario_accion__id_rol',
            )
            .order_by('-fecha', '-id_historial')
        )

    data = list(HistorialPeticionesSerializer(registros, many=True).data)

    # Si no existe ningún registro en la tabla para una petición antigua, reconstruir base
    if not data:
        if getattr(peticion, 'asignado_a', None):
            vet = peticion.asignado_a
            vet_nombre = f"{getattr(vet, 'nombre', '') or ''} {getattr(vet, 'apellido', '') or ''}".strip()
            asig_por = getattr(peticion, 'asignado_por', None)
            asig_por_nombre = (
                f"{getattr(asig_por, 'nombre', '') or ''} {getattr(asig_por, 'apellido', '') or ''}".strip()
                if asig_por else None
            )
            data.append({
                'id_historial': None,
                'id_peticion': peticion.id_peticion,
                'tipo_cambio': 'ASIGNACION',
                'id_estado_anterior': None,
                'estado_anterior': None,
                'id_estado_nuevo': peticion.id_estado_id,
                'estado_nuevo': getattr(getattr(peticion, 'id_estado', None), 'nombre', None),
                'id_veterinario_anterior': None,
                'veterinario_anterior_nombre': None,
                'id_veterinario_nuevo': peticion.asignado_a_id,
                'veterinario_nuevo_nombre': vet_nombre,
                'id_usuario_accion': peticion.asignado_por_id,
                'usuario_accion_nombre': asig_por_nombre,
                'usuario_accion_rol': None,
                'observacion': f"Asignada al veterinario {vet_nombre}",
                'fecha': peticion.fecha_asignacion or peticion.fecha,
            })

        resp = getattr(peticion, 'responsable', None)
        resp_nombre = (
            f"{getattr(resp, 'nombre', '') or ''} {getattr(resp, 'apellido', '') or ''}".strip()
            if resp else "Ciudadano"
        )
        data.append({
            'id_historial': None,
            'id_peticion': peticion.id_peticion,
            'tipo_cambio': 'CREACION',
            'id_estado_anterior': None,
            'estado_anterior': None,
            'id_estado_nuevo': peticion.id_estado_id,
            'estado_nuevo': getattr(getattr(peticion, 'id_estado', None), 'nombre', None),
            'id_veterinario_anterior': None,
            'veterinario_anterior_nombre': None,
            'id_veterinario_nuevo': None,
            'veterinario_nuevo_nombre': None,
            'id_usuario_accion': getattr(peticion, 'responsable_id', None),
            'usuario_accion_nombre': resp_nombre,
            'usuario_accion_rol': None,
            'observacion': "Registro inicial de la petición",
            'fecha': peticion.fecha,
        })

    return data


def _enriquecer_datos_juridico_peticion(
    instance,
    data: dict,
    incluir_historial: bool = False,
    request=None,
) -> dict:
    """
    Agrega de forma aditiva los campos requeridos por Jurídico (veterinario responsable,
    tiempo transcurrido, días sin avanzar, indicador de reasignación e historial)
    conservando intactos todos los campos originales del serializer.
    """
    vet = getattr(instance, 'asignado_a', None)
    vet_nombre_completo = (
        f"{getattr(vet, 'nombre', '') or ''} {getattr(vet, 'apellido', '') or ''}".strip()
        if vet else None
    )
    asig_por = getattr(instance, 'asignado_por', None)
    asig_por_nombre = (
        f"{getattr(asig_por, 'nombre', '') or ''} {getattr(asig_por, 'apellido', '') or ''}".strip()
        if asig_por else None
    )

    tiempos = calcular_tiempos_peticion(instance)
    estado_obj = getattr(instance, 'id_estado', None)
    nombre_estado_raw = getattr(estado_obj, 'nombre', None)
    nombre_estado_norm = (
        nombre_estado_raw.strip().lower()
        if isinstance(nombre_estado_raw, str)
        else ''
    )
    flag_duplicada_anotada = getattr(instance, '_es_duplicada_confirmada', None)
    duplicado_de_id = getattr(instance, '_duplicado_de_id', None)
    if not isinstance(duplicado_de_id, int) or isinstance(duplicado_de_id, bool):
        duplicado_de_id = None

    if (
        duplicado_de_id is None
        and incluir_historial
        and getattr(getattr(instance, '_state', None), 'db', None)
        and getattr(instance, 'pk', None)
    ):
        from peticiones.services.alertas_duplicados_service import obtener_peticion_original_de_duplicada
        duplicado_de_id = obtener_peticion_original_de_duplicada(instance.pk)

    es_duplicada = bool(
        (isinstance(flag_duplicada_anotada, bool) and flag_duplicada_anotada)
        or nombre_estado_norm in ('duplicada', 'duplicado')
        or duplicado_de_id is not None
    )

    data['id_estado'] = getattr(instance, 'id_estado_id', None)
    data['asignado_a'] = getattr(instance, 'asignado_a_id', None)
    data['veterinario_responsable'] = vet_nombre_completo or "Sin asignar"
    data['asignado_por'] = getattr(instance, 'asignado_por_id', None)
    data['asignado_por_nombre'] = asig_por_nombre
    data['tiempo_transcurrido'] = tiempos['tiempo_transcurrido']
    data['tiempo_desde_asignacion'] = tiempos['tiempo_desde_asignacion']
    data['dias_transcurridos'] = tiempos['dias_transcurridos']
    data['dias_sin_avanzar'] = tiempos['dias_sin_avanzar']
    data['puede_reasignar'] = tiempos['puede_reasignar'] and not es_duplicada
    data['es_duplicada'] = es_duplicada
    data['duplicado_de_id'] = duplicado_de_id

    if incluir_historial:
        data['historial'] = construir_historial_peticion_lista(instance)

    rol_id = getattr(getattr(request, 'user', None), 'id_rol_id', None) if request else None
    if rol_id in (1, 2):
        from triaje_ia.models import TriajePeticion
        from triaje_ia.serializers import construir_resumen_triaje_tarjeta, tabla_triaje_disponible

        fields_cache = getattr(getattr(instance, '_state', None), 'fields_cache', None)
        if isinstance(fields_cache, dict) and 'triaje_ia' in fields_cache:
            triaje_obj = fields_cache['triaje_ia']
        elif (
            incluir_historial
            and getattr(getattr(instance, '_state', None), 'db', None)
            and getattr(instance, 'pk', None)
            and tabla_triaje_disponible()
        ):
            triaje_obj = (
                TriajePeticion.objects.select_related(
                    'veterinario_recomendado',
                    'veterinario_recomendado__id_sede',
                )
                .filter(peticion_id=instance.pk)
                .first()
            )
        else:
            triaje_obj = None
        data['triaje_resumen'] = construir_resumen_triaje_tarjeta(triaje_obj)

    return data


_orig_listar_peticiones_to_rep = ListarPeticionesSerializer.to_representation


def _listar_peticiones_to_representation(self, instance):
    data = _orig_listar_peticiones_to_rep(self, instance)
    return _enriquecer_datos_juridico_peticion(
        instance,
        data,
        incluir_historial=False,
        request=self.context.get('request'),
    )


ListarPeticionesSerializer.to_representation = _listar_peticiones_to_representation


_orig_detalle_peticion_to_rep = DetallePeticionSerializer.to_representation


def _detalle_peticion_to_representation(self, instance):
    data = _orig_detalle_peticion_to_rep(self, instance)
    return _enriquecer_datos_juridico_peticion(
        instance,
        data,
        incluir_historial=True,
        request=self.context.get('request'),
    )


DetallePeticionSerializer.to_representation = _detalle_peticion_to_representation


class _CoordenadaOpcionalField(serializers.FloatField):
    """
    Campo de coordenada GPS tolerante para detección de duplicados:
    permite que valores nulos, vacíos o no numéricos sean ignorados sin bloquear
    la comparación textual.
    """
    def to_internal_value(self, data):
        if data is None or isinstance(data, bool):
            return None
        if isinstance(data, str) and not data.strip():
            return None
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            return None


class DetectarDuplicadosRequestSerializer(serializers.Serializer):
    """
    Serializer de entrada para POST /api/peticiones/detectar-duplicados/ (Fases 1, 2 y 3).
    Acepta descripción, coordenadas GPS (latitud/longitud), fotografías Cloudinary
    (`foto` / `fotos`) y/o un `id_peticion` existente.
    """
    descripcion = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=10000,
        trim_whitespace=False,
    )
    latitud = _CoordenadaOpcionalField(required=False, allow_null=True)
    longitud = _CoordenadaOpcionalField(required=False, allow_null=True)
    foto = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=2048,
        trim_whitespace=True,
    )
    fotos = serializers.ListField(
        child=serializers.CharField(allow_blank=True, max_length=2048, trim_whitespace=True),
        required=False,
        allow_null=True,
        allow_empty=True,
        max_length=10,
    )
    id_peticion = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
    )
    excluir_id_peticion = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
    )
    umbral = serializers.FloatField(
        required=False,
        min_value=0.01,
        max_value=1.0,
    )
    radio_metros = serializers.FloatField(
        required=False,
        min_value=1.0,
        max_value=50000.0,
    )
    umbral_hamming = serializers.IntegerField(
        required=False,
        min_value=0,
        max_value=64,
    )
    umbral_dinov2 = serializers.FloatField(
        required=False,
        min_value=0.01,
        max_value=1.0,
    )
    usar_dinov2 = serializers.BooleanField(
        required=False,
    )
    dias = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=3650,
    )
    limite = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=50,
    )

    def validate(self, attrs):
        tiene_descripcion = 'descripcion' in attrs
        tiene_id = (
            attrs.get('id_peticion') is not None
            or attrs.get('excluir_id_peticion') is not None
        )
        tiene_coordenadas = 'latitud' in attrs or 'longitud' in attrs
        tiene_fotos = 'foto' in attrs or 'fotos' in attrs
        if not tiene_descripcion and not tiene_id and not tiene_coordenadas and not tiene_fotos:
            raise serializers.ValidationError(
                "Debe enviar 'descripcion', coordenadas GPS ('latitud'/'longitud'), fotografías o 'id_peticion'."
            )
        return attrs


# ==============================================================================
# FASE 4C: SERIALIZERS DE ALERTAS DE POSIBLES DUPLICADOS PARA JURÍDICO / ADMIN
# ==============================================================================

from peticiones.models import PeticionPosibleDuplicado


def _formatear_fecha_alerta(valor):
    if valor is None:
        return None
    if hasattr(valor, 'isoformat'):
        return serializers.DateTimeField().to_representation(valor)
    return valor


def _serializar_usuario_alerta(usuario, *, incluir_matricula=False):
    if not usuario:
        return None
    id_usuario = getattr(usuario, 'id_usuario', None) or getattr(usuario, 'pk', None)
    nombre = (getattr(usuario, 'nombre', '') or '').strip()
    apellido = (getattr(usuario, 'apellido', '') or '').strip()
    data = {
        'id_usuario': id_usuario,
        'nombre': nombre,
        'apellido': apellido,
        'nombre_completo': f"{nombre} {apellido}".strip() or None,
        'email': getattr(usuario, 'email', None),
    }
    if incluir_matricula:
        data['matricula_profesional'] = getattr(usuario, 'matricula_profesional', None)
    return data


def _serializar_ubicacion_alerta(ubicacion):
    if not ubicacion:
        return None
    lat = getattr(ubicacion, 'latitud', None)
    lon = getattr(ubicacion, 'longitud', None)
    return {
        'id_ubicacion': getattr(ubicacion, 'id_ubicacion', None),
        'direccion': getattr(ubicacion, 'direccion', None),
        'latitud': float(lat) if lat is not None else None,
        'longitud': float(lon) if lon is not None else None,
    }


def _serializar_estado_alerta(estado, *, detallado=False):
    if not estado:
        return None
    data = {
        'id_estado': getattr(estado, 'id_estado', None),
        'nombre': getattr(estado, 'nombre', None),
    }
    if detallado:
        data['descripcion'] = getattr(estado, 'descripcion', None)
        data['orden'] = getattr(estado, 'orden', None)
    return data


def _serializar_asignacion_alerta(peticion, *, detallado=False):
    asignado_a = getattr(peticion, 'asignado_a', None)
    asignado_por = getattr(peticion, 'asignado_por', None)
    fecha_asignacion = getattr(peticion, 'fecha_asignacion', None)
    asignada = bool(getattr(peticion, 'asignado_a_id', None) or asignado_a is not None)
    return {
        'asignada': asignada,
        'asignado_a': _serializar_usuario_alerta(asignado_a, incluir_matricula=detallado),
        'asignado_por': _serializar_usuario_alerta(asignado_por),
        'fecha_asignacion': _formatear_fecha_alerta(fecha_asignacion),
    }


def _serializar_peticion_alerta(peticion, *, detallado=False, id_origen=None, id_principal=None):
    if not peticion:
        return None
    from peticiones.services.duplicados_service import extraer_fotografias_peticion

    foto_principal, fotos_urls = extraer_fotografias_peticion(peticion)
    id_peticion = getattr(peticion, 'id_peticion', None)
    numero_radicado = getattr(peticion, 'numero_radicado', None)
    tipo_obj = getattr(peticion, 'id_tipo', None)
    estado_obj = getattr(peticion, 'id_estado', None)
    ubicacion_obj = getattr(peticion, 'id_ubicacion', None)

    data = {
        'id_peticion': id_peticion,
        'numero_radicado': numero_radicado,
        'codigo': numero_radicado or (f"#INC-2026-{int(id_peticion):06d}" if id_peticion is not None else None),
        'tipo': (
            {
                'id_tipo': getattr(tipo_obj, 'id_tipo', None),
                'nombre': getattr(tipo_obj, 'nombre', None),
            }
            if tipo_obj
            else None
        ),
        'estado': _serializar_estado_alerta(estado_obj, detallado=detallado),
        'ubicacion': _serializar_ubicacion_alerta(ubicacion_obj),
        'descripcion': getattr(peticion, 'descripcion', None),
        'prioridad': getattr(peticion, 'prioridad', None),
        'fecha': _formatear_fecha_alerta(getattr(peticion, 'fecha', None)),
        'foto': foto_principal,
        'fotos': fotos_urls,
        'total_fotos': len(fotos_urls),
        'asignacion': _serializar_asignacion_alerta(peticion, detallado=detallado),
    }

    if detallado:
        prefetched = getattr(peticion, '_prefetched_objects_cache', None)
        ev_cache = prefetched.get('evidenciapeticiones_set') if isinstance(prefetched, dict) else None
        if ev_cache is None:
            ev_cache = list(
                EvidenciaPeticiones.objects
                .filter(id_peticion=peticion)
                .order_by('id_evidencia')
            )
        data['evidencias'] = [
            {
                'id_evidencia': getattr(ev, 'id_evidencia', None),
                'ruta_archivo': getattr(ev, 'ruta_archivo', None),
                'descripcion': getattr(ev, 'descripcion', None),
            }
            for ev in ev_cache
        ]
        data['es_peticion_origen'] = bool(id_origen is not None and id_peticion == id_origen)
        data['es_peticion_principal'] = bool(id_principal is not None and id_peticion == id_principal)

    return data


def _extraer_peticion_duplicada_id(obj) -> int | None:
    raw_dup = getattr(obj, 'peticion_duplicada_id', None)
    if isinstance(raw_dup, int) and not isinstance(raw_dup, bool) and raw_dup > 0:
        return raw_dup
    estado = getattr(obj, 'estado_revision', None)
    raw_princ = getattr(obj, 'peticion_principal_id', None)
    menor = getattr(obj, 'peticion_menor_id', None)
    mayor = getattr(obj, 'peticion_mayor_id', None)
    if (
        estado == PeticionPosibleDuplicado.ESTADO_CONFIRMADO
        and isinstance(raw_princ, int)
        and not isinstance(raw_princ, bool)
        and isinstance(menor, int)
        and isinstance(mayor, int)
    ):
        if raw_princ == menor:
            return mayor
        if raw_princ == mayor:
            return menor
    return None


def _construir_metricas_alerta_dict(obj) -> dict:
    from peticiones.services.alertas_duplicados_service import (
        calcular_porcentaje_proximidad_gps,
        obtener_radio_gps_referencia,
        resolver_estado_metrica_visual,
    )

    def _float_o_none(val):
        if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        num = float(val)
        import math
        return num if math.isfinite(num) else None

    def _int_o_none(val):
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, int):
            return int(val)
        return None

    sim_texto = _float_o_none(getattr(obj, 'similitud_texto', None))
    pct_texto = (
        round(max(0.0, min(1.0, sim_texto)) * 100.0, 2)
        if sim_texto is not None
        else None
    )

    distancia_metros = _float_o_none(getattr(obj, 'distancia_metros', None))
    radio_gps = obtener_radio_gps_referencia(_float_o_none(getattr(obj, 'radio_gps_metros', None)))
    pct_gps = _float_o_none(getattr(obj, 'porcentaje_proximidad_gps', None))
    if pct_gps is None and distancia_metros is not None:
        pct_gps = calcular_porcentaje_proximidad_gps(distancia_metros, radio_gps)

    info_visual = resolver_estado_metrica_visual(obj)

    score_raw = _float_o_none(getattr(obj, 'score_combinado', None))
    score_val = score_raw if score_raw is not None else 0.0
    pct_score = round(max(0.0, min(1.0, score_val)) * 100.0, 2)

    criterios = list(getattr(obj, 'criterios_coincidencia', None) or [])

    return {
        'similitud_texto': sim_texto,
        'porcentaje_similitud_texto': pct_texto,
        'coincidencia_texto': bool(getattr(obj, 'coincidencia_texto', False)),
        'distancia_metros': round(distancia_metros, 2) if distancia_metros is not None else None,
        'radio_gps_metros': round(radio_gps, 2),
        'porcentaje_proximidad_gps': pct_gps,
        'coincidencia_gps': bool(getattr(obj, 'coincidencia_gps', False)),
        'distancia_hamming': _int_o_none(getattr(obj, 'distancia_hamming', None)),
        'similitud_imagen': _float_o_none(getattr(obj, 'similitud_imagen', None)),
        'coincidencia_imagen': bool(getattr(obj, 'coincidencia_imagen', False)),
        'metodo_imagen': info_visual['metodo_imagen'],
        'dinov2_calculada': info_visual['dinov2_calculada'],
        'visual_calculada': info_visual['visual_calculada'],
        'similitud_visual_coseno': info_visual['similitud_visual_coseno'],
        'similitud_visual_dinov2': info_visual['similitud_visual_dinov2'],
        'porcentaje_similitud_visual': info_visual['porcentaje_similitud_visual'],
        'estado_comparacion_visual': info_visual['estado_comparacion_visual'],
        'score_combinado': round(score_val, 4),
        'porcentaje_score_combinado': pct_score,
        'criterios_coincidencia': criterios,
    }


class PeticionPosibleDuplicadoListSerializer(serializers.ModelSerializer):
    """Representación resumida de una alerta de posible duplicado para listados."""

    peticion_menor_id = serializers.IntegerField(read_only=True)
    peticion_mayor_id = serializers.IntegerField(read_only=True)
    peticion_origen_id = serializers.IntegerField(read_only=True, allow_null=True)
    peticion_principal_id = serializers.IntegerField(read_only=True, allow_null=True)
    peticion_duplicada_id = serializers.SerializerMethodField()
    radio_gps_metros = serializers.SerializerMethodField()
    porcentaje_proximidad_gps = serializers.SerializerMethodField()
    metodo_imagen = serializers.SerializerMethodField()
    similitud_visual_coseno = serializers.SerializerMethodField()
    porcentaje_similitud_visual = serializers.SerializerMethodField()
    revisado_por = serializers.SerializerMethodField()
    peticion_menor = serializers.SerializerMethodField()
    peticion_mayor = serializers.SerializerMethodField()

    class Meta:
        model = PeticionPosibleDuplicado
        fields = [
            'id_alerta',
            'estado_revision',
            'peticion_menor_id',
            'peticion_mayor_id',
            'peticion_origen_id',
            'peticion_principal_id',
            'peticion_duplicada_id',
            'similitud_texto',
            'coincidencia_texto',
            'distancia_metros',
            'radio_gps_metros',
            'porcentaje_proximidad_gps',
            'coincidencia_gps',
            'distancia_hamming',
            'similitud_imagen',
            'similitud_visual_coseno',
            'porcentaje_similitud_visual',
            'metodo_imagen',
            'coincidencia_imagen',
            'score_combinado',
            'criterios_coincidencia',
            'origen_deteccion',
            'observacion_revision',
            'revisado_por',
            'fecha_revision',
            'fecha_creacion',
            'fecha_actualizacion',
            'peticion_menor',
            'peticion_mayor',
        ]
        read_only_fields = fields

    def get_peticion_duplicada_id(self, obj):
        return _extraer_peticion_duplicada_id(obj)

    def get_radio_gps_metros(self, obj):
        return _construir_metricas_alerta_dict(obj)['radio_gps_metros']

    def get_porcentaje_proximidad_gps(self, obj):
        return _construir_metricas_alerta_dict(obj)['porcentaje_proximidad_gps']

    def get_metodo_imagen(self, obj):
        return _construir_metricas_alerta_dict(obj)['metodo_imagen']

    def get_similitud_visual_coseno(self, obj):
        return _construir_metricas_alerta_dict(obj)['similitud_visual_coseno']

    def get_porcentaje_similitud_visual(self, obj):
        return _construir_metricas_alerta_dict(obj)['porcentaje_similitud_visual']

    def get_revisado_por(self, obj):
        return _serializar_usuario_alerta(getattr(obj, 'revisado_por', None))

    def get_peticion_menor(self, obj):
        return _serializar_peticion_alerta(getattr(obj, 'peticion_menor', None), detallado=False)

    def get_peticion_mayor(self, obj):
        return _serializar_peticion_alerta(getattr(obj, 'peticion_mayor', None), detallado=False)


class PeticionPosibleDuplicadoDetailSerializer(PeticionPosibleDuplicadoListSerializer):
    """Comparación detallada lado a lado de las dos peticiones asociadas a una alerta."""

    comparacion = serializers.SerializerMethodField()

    class Meta(PeticionPosibleDuplicadoListSerializer.Meta):
        fields = PeticionPosibleDuplicadoListSerializer.Meta.fields + ['comparacion']
        read_only_fields = fields

    def get_peticion_menor(self, obj):
        return _serializar_peticion_alerta(
            getattr(obj, 'peticion_menor', None),
            detallado=True,
            id_origen=getattr(obj, 'peticion_origen_id', None),
            id_principal=getattr(obj, 'peticion_principal_id', None),
        )

    def get_peticion_mayor(self, obj):
        return _serializar_peticion_alerta(
            getattr(obj, 'peticion_mayor', None),
            detallado=True,
            id_origen=getattr(obj, 'peticion_origen_id', None),
            id_principal=getattr(obj, 'peticion_principal_id', None),
        )

    def get_comparacion(self, obj):
        menor = getattr(obj, 'peticion_menor', None)
        mayor = getattr(obj, 'peticion_mayor', None)

        tipo_menor = getattr(menor, 'id_tipo_id', None) if menor else None
        tipo_mayor = getattr(mayor, 'id_tipo_id', None) if mayor else None
        estado_menor = getattr(menor, 'id_estado_id', None) if menor else None
        estado_mayor = getattr(mayor, 'id_estado_id', None) if mayor else None
        asig_menor = getattr(menor, 'asignado_a_id', None) if menor else None
        asig_mayor = getattr(mayor, 'asignado_a_id', None) if mayor else None

        fecha_menor = getattr(menor, 'fecha', None) if menor else None
        fecha_mayor = getattr(mayor, 'fecha', None) if mayor else None
        diferencia_horas = None
        if fecha_menor is not None and fecha_mayor is not None:
            try:
                diferencia_horas = round(abs((fecha_mayor - fecha_menor).total_seconds()) / 3600.0, 2)
            except TypeError:
                diferencia_horas = None

        metricas = _construir_metricas_alerta_dict(obj)
        id_principal = getattr(obj, 'peticion_principal_id', None)
        if not isinstance(id_principal, int) or isinstance(id_principal, bool):
            id_principal = None

        return {
            'peticion_menor_id': getattr(obj, 'peticion_menor_id', None),
            'peticion_mayor_id': getattr(obj, 'peticion_mayor_id', None),
            'peticion_principal_id': id_principal,
            'peticion_duplicada_id': _extraer_peticion_duplicada_id(obj),
            'mismo_tipo': bool(tipo_menor and tipo_menor == tipo_mayor),
            'mismo_estado': bool(estado_menor and estado_menor == estado_mayor),
            'ambas_asignadas': bool(asig_menor and asig_mayor),
            'mismo_veterinario_asignado': bool(asig_menor and asig_menor == asig_mayor),
            'diferencia_tiempo_horas': diferencia_horas,
            'metricas': metricas,
        }


class ResolverAlertaDuplicadoSerializer(serializers.Serializer):
    """Valida la decisión manual (CONFIRMADO / DESCARTADO) sobre una alerta de duplicado."""

    estado_revision = serializers.ChoiceField(
        choices=(
            (PeticionPosibleDuplicado.ESTADO_CONFIRMADO, 'Duplicado confirmado'),
            (PeticionPosibleDuplicado.ESTADO_DESCARTADO, 'Duplicado descartado'),
        ),
        required=True,
    )
    peticion_principal = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
    )
    observacion = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=2000,
    )

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            normalizado = data.copy()
        elif isinstance(data, dict):
            normalizado = dict(data)
        else:
            return super().to_internal_value(data)

        estado = normalizado.get('estado_revision')
        if isinstance(estado, str):
            normalizado['estado_revision'] = estado.strip().upper()
        return super().to_internal_value(normalizado)

    def validate(self, attrs):
        estado = attrs.get('estado_revision')
        peticion_principal = attrs.get('peticion_principal')

        if estado == PeticionPosibleDuplicado.ESTADO_CONFIRMADO:
            if peticion_principal is None:
                raise serializers.ValidationError({
                    'peticion_principal': (
                        "Debe indicar una 'peticion_principal' válida perteneciente al par "
                        "para confirmar la alerta como duplicado."
                    )
                })
        elif estado == PeticionPosibleDuplicado.ESTADO_DESCARTADO:
            if peticion_principal is not None:
                raise serializers.ValidationError({
                    'peticion_principal': (
                        "No debe especificar 'peticion_principal' cuando la decisión es DESCARTADO."
                    )
                })

        observacion = attrs.get('observacion')
        if observacion is not None:
            observacion_limpia = observacion.strip()
            attrs['observacion'] = observacion_limpia or None
        return attrs


class ModerarFotoDuplicadoSerializer(serializers.Serializer):
    """Valida solicitudes administrativas de ocultar o habilitar miniaturas de una petición."""

    accion = serializers.ChoiceField(
        choices=(('ocultar', 'Ocultar'), ('habilitar', 'Habilitar')),
        required=True,
    )
    ruta_archivo = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=500,
        trim_whitespace=True,
    )
    motivo = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=500,
        trim_whitespace=True,
    )

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            normalizado = data.copy()
        elif isinstance(data, dict):
            normalizado = dict(data)
        else:
            return super().to_internal_value(data)

        accion = normalizado.get('accion')
        if isinstance(accion, str):
            normalizado['accion'] = accion.strip().lower()
        return super().to_internal_value(normalizado)


class RevocarFotoDuplicadoSerializer(serializers.Serializer):
    """Valida la revocación ciudadana de una o todas las miniaturas de su propia petición."""

    ruta_archivo = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=500,
        trim_whitespace=True,
    )
    motivo = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=500,
        trim_whitespace=True,
    )



