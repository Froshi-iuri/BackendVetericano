import re
from rest_framework import serializers
from animales.models import Animal
from adopciones.models import SolicitudAdopcion
from especies.models import Raza
from datetime import date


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


def _calcular_edad(fecha_nacimiento):
    if not fecha_nacimiento:
        return ""
    hoy = date.today()
    meses = (hoy.year - fecha_nacimiento.year) * 12 + (hoy.month - fecha_nacimiento.month)
    if hoy.day < fecha_nacimiento.day:
        meses -= 1
    if meses <= 0:
        return "Menos de 1 mes"
    if meses < 12:
        return "1 mes" if meses == 1 else f"{meses} meses"
    anios = meses // 12
    return "1 año" if anios == 1 else f"{anios} años"


def _resolver_edad(instance):
    edad = _calcular_edad(instance.fecha_nacimiento)
    if edad:
        return edad
    coincidencia = _PATRON_EDAD.search(instance.caracteristicas or "")
    if not coincidencia:
        return ""
    cantidad = int(coincidencia.group(1))
    unidad = coincidencia.group(2).lower()
    if unidad.startswith("mes"):
        return "1 mes" if cantidad == 1 else f"{cantidad} meses"
    return "1 año" if cantidad == 1 else f"{cantidad} años"


def _es_vacunado(instance):
    try:
        historia = getattr(instance, 'historiaclinica', None)
        vacunas = (getattr(historia, 'vacunas', None) or "").strip().lower()
        return vacunas not in _VALORES_VACUNA_VACIOS
    except Exception:
        return False


def _estado_reproductivo(instance):
    try:
        historia = getattr(instance, 'historiaclinica', None)
        return (getattr(historia, 'estado_reproductivo', None) or "").strip()
    except Exception:
        return ""


def _es_esterilizado(instance):
    if bool(instance.esterilizado):
        return True
    estado_rep = _estado_reproductivo(instance).lower()
    return any(token in estado_rep for token in _TOKENS_ESTERILIZADO)


class AdopcionAnimalSerializer(serializers.ModelSerializer):
    # Definimos los campos exactamente como los envía y espera el frontend
    id = serializers.IntegerField(source='id_animal', read_only=True)
    raza = serializers.CharField(required=False, allow_blank=True)
    descripcion = serializers.CharField(required=False, allow_blank=True)
    imagen = serializers.CharField(source='foto_url', required=False, allow_blank=True)
    estado = serializers.CharField(required=False, allow_blank=True)
    fecha = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = Animal
        fields = ['id', 'nombre', 'raza', 'descripcion', 'imagen', 'estado', 'fecha']

    def _ya_solicitado(self, instance):
        solicitados_ids = self.context.get('solicitados_ids')
        if solicitados_ids is not None:
            return instance.id_animal in solicitados_ids
        request = self.context.get('request')
        usuario = getattr(request, 'user', None)
        email = (getattr(usuario, 'email', None) or "").strip() if getattr(usuario, 'is_authenticated', False) else ""
        if not email:
            return False
        try:
            return SolicitudAdopcion.objects.filter(
                animal_id=instance.id_animal,
                correo_adoptante__iexact=email,
            ).exists()
        except Exception:
            return False

    def to_representation(self, instance):
        """Al enviar al frontend, formateamos exactamente al formato que esperan"""
        fecha_str = ""
        if instance.fecha_ingreso:
            # Formato similar a "Oct 6, 2026" o YYYY-MM-DD
            fecha_str = instance.fecha_ingreso.strftime("%Y-%m-%d")

        # La descripción es la del catálogo de adopción, que create/update guardan en
        # 'caracteristicas'. Nunca se devuelven 'observaciones' (notas veterinarias): si el
        # Administrador las recibiera, al reenviar el formulario en un PUT quedarían publicadas.
        descripcion = instance.caracteristicas or ""
        especie_nombre = ""
        if instance.id_raza and getattr(instance.id_raza, 'id_especie', None):
            especie_nombre = instance.id_raza.id_especie.nombre or ""
        sexo_limpio = (instance.sexo or "").strip()
        edad_str = _resolver_edad(instance)
        esterilizado_val = _es_esterilizado(instance)
        vacunado_val = _es_vacunado(instance)
        estado_rep = _estado_reproductivo(instance)

        return {
            'id': instance.id_animal,
            'nombre': instance.nombre,
            'raza': instance.id_raza.nombre if instance.id_raza else "Desconocida",
            'descripcion': descripcion,
            'imagen': instance.foto_url or "",
            'estado': "Disponible" if instance.disponible_adopcion else "No Disponible",
            'fecha': fecha_str,
            'sede': "Popayán - CBA",
            'especie': especie_nombre,
            'sexo': sexo_limpio,
            'edad': edad_str,
            'esterilizado': esterilizado_val,
            'vacunado': vacunado_val,
            'ya_solicitado': self._ya_solicitado(instance),
            'historia_clinica': {
                'especie': especie_nombre,
                'sexo': sexo_limpio,
                'edad': edad_str,
                'vacunado': vacunado_val,
                'esterilizado': esterilizado_val,
                'estado_reproductivo': estado_rep,
            },
        }

    def create(self, validated_data):
        raza_nombre = validated_data.pop('raza', 'Mestizo')
        descripcion = validated_data.pop('descripcion', '')
        estado = validated_data.pop('estado', 'Disponible')
        # Ignoramos la fecha del frontend por ser texto localizado complejo y ponemos la actual
        validated_data.pop('fecha', None)

        # Buscar raza o usar la primera que exista como fallback (ya que id_raza no es null)
        raza_obj = Raza.objects.filter(nombre__icontains=raza_nombre).first()
        if not raza_obj:
            raza_obj = Raza.objects.first()

        disponible = (estado.lower() == 'disponible')

        animal = Animal.objects.create(
            id_raza=raza_obj,
            caracteristicas=descripcion,
            disponible_adopcion=disponible,
            fecha_ingreso=date.today(),
            **validated_data
        )
        return animal

    def update(self, instance, validated_data):
        raza_nombre = validated_data.pop('raza', None)
        if raza_nombre:
            raza_obj = Raza.objects.filter(nombre__icontains=raza_nombre).first()
            if raza_obj:
                instance.id_raza = raza_obj

        if 'descripcion' in validated_data:
            instance.caracteristicas = validated_data.pop('descripcion')

        if 'estado' in validated_data:
            estado = validated_data.pop('estado')
            instance.disponible_adopcion = (estado.lower() == 'disponible')

        validated_data.pop('fecha', None) # Ignoramos fecha

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        return instance
