from rest_framework import serializers
from peticiones import utils as peticiones_utils

MENSAJE_ERROR_FOTO = 'No se pudo subir la foto del paciente. Intenta con otra imagen o guarda sin foto.'


def normalizar_foto_animal(valor):
    """Devuelve una URL lista para guardar en animal.foto_url (o '' / None si no hay foto).
    - None o vacío -> se devuelve tal cual ('' o None).
    - URL http(s) -> se conserva (máx. 255).
    - data URI / base64 -> se sube a Cloudinary; si no se obtiene una URL https, ValidationError.
    """
    if valor is None:
        return None

    texto = valor.strip() if isinstance(valor, str) else str(valor).strip()
    if not texto:
        return ''

    if texto.startswith('http://') or texto.startswith('https://'):
        if len(texto) <= 255:
            return texto
        raise serializers.ValidationError({'foto_url': MENSAJE_ERROR_FOTO})

    # Se llama siempre mediante el módulo para respetar parches en pruebas.
    url_subida = peticiones_utils.subir_o_asegurar_cloudinary(texto)
    if isinstance(url_subida, str) and url_subida.startswith('https://') and len(url_subida) <= 255:
        return url_subida

    raise serializers.ValidationError({'foto_url': MENSAJE_ERROR_FOTO})
