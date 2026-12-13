"""Integración aislada del módulo de adopciones con el webhook de n8n."""

import logging
import threading

import requests
from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)


def _configuracion_activa() -> tuple[bool, str, float]:
    activo = bool(getattr(settings, 'ADOPCIONES_N8N_ACTIVO', False))
    webhook_url = str(getattr(settings, 'ADOPCIONES_N8N_WEBHOOK_URL', '') or '').strip()
    try:
        timeout = float(getattr(settings, 'ADOPCIONES_N8N_TIMEOUT_SEGUNDOS', 5))
    except (TypeError, ValueError):
        timeout = 5.0
    return activo, webhook_url, timeout


def _formatear_ubicacion(usuario) -> str:
    """Obtiene la ubicación desde la sede del usuario que publica, sin inventar datos."""
    sede = getattr(usuario, 'id_sede', None) if usuario else None
    if not sede:
        return ''
    partes = [
        str(valor).strip()
        for valor in (
            getattr(sede, 'nombre', None),
            getattr(sede, 'direccion', None),
            getattr(sede, 'ciudad', None),
        )
        if valor and str(valor).strip()
    ]
    return ', '.join(partes)


def construir_payload_adopcion(publicacion) -> dict:
    """Construye el payload JSON esperado por n8n a partir de PublicacionAdopcion y Animal."""
    from adopciones.servicios import edad_texto

    animal = publicacion.animal
    raza_obj = getattr(animal, 'id_raza', None)
    especie_obj = getattr(raza_obj, 'id_especie', None) if raza_obj else None

    return {
        'publicacion_id': publicacion.pk,
        'id_animal': animal.id_animal,
        'nombre': (animal.nombre or '').strip(),
        'especie': (especie_obj.nombre or '').strip() if especie_obj else '',
        'raza': (raza_obj.nombre or '').strip() if raza_obj else '',
        'edad': edad_texto(animal.fecha_nacimiento),
        'sexo': (animal.sexo or '').strip(),
        'descripcion': (publicacion.descripcion or '').strip(),
        'ubicacion': _formatear_ubicacion(getattr(publicacion, 'publicado_por', None)),
        'estado': 'ADOPTABLE',
        'imagen': (publicacion.foto_1_url or '').strip(),
        'foto_2_url': (publicacion.foto_2_url or '').strip(),
    }


def enviar_a_n8n(payload: dict, publicacion_id=None) -> bool:
    """Envía el payload al webhook de n8n sin reintentos ni propagación de errores."""
    activo, webhook_url, timeout = _configuracion_activa()
    if not activo:
        return False
    if not webhook_url.startswith(('http://', 'https://')):
        logger.warning(
            'Integración adopciones-n8n activa pero ADOPCIONES_N8N_WEBHOOK_URL no es válida (publicacion_id=%s).',
            publicacion_id,
        )
        return False

    pub_id = publicacion_id if publicacion_id is not None else payload.get('publicacion_id')
    headers = {}
    if pub_id is not None:
        headers['X-Idempotency-Key'] = str(pub_id)

    try:
        respuesta = requests.post(
            webhook_url,
            json=payload,
            headers=headers,
            timeout=timeout,
        )
        if 200 <= respuesta.status_code < 300:
            logger.info(
                'Notificación a n8n enviada correctamente (publicacion_id=%s, status=%s).',
                pub_id,
                respuesta.status_code,
            )
            return True
        logger.warning(
            'n8n respondió con estado no exitoso al publicar adopción (publicacion_id=%s, status=%s).',
            pub_id,
            respuesta.status_code,
        )
        return False
    except requests.RequestException as exc:
        logger.error(
            'Error de conexión al enviar adopción a n8n (publicacion_id=%s): %s',
            pub_id,
            exc,
        )
        return False
    except Exception as exc:
        logger.exception(
            'Error inesperado al enviar adopción a n8n (publicacion_id=%s): %s',
            pub_id,
            exc,
        )
        return False


def _lanzar_envio_async(payload: dict, publicacion_id) -> None:
    try:
        hilo = threading.Thread(
            target=enviar_a_n8n,
            args=(payload,),
            kwargs={'publicacion_id': publicacion_id},
            name=f'adopciones-n8n-{publicacion_id}',
            daemon=True,
        )
        hilo.start()
    except Exception as exc:
        logger.error(
            'No se pudo iniciar hilo de notificación a n8n (publicacion_id=%s): %s',
            publicacion_id,
            exc,
        )


def programar_notificacion_publicacion(publicacion) -> None:
    """Prepara el payload y programa el envío a n8n tras confirmar la transacción."""
    activo, webhook_url, _ = _configuracion_activa()
    if not activo or not webhook_url:
        return

    try:
        payload = construir_payload_adopcion(publicacion)
        pub_id = publicacion.pk
    except Exception as exc:
        logger.exception(
            'Error al construir payload de adopción para n8n (publicacion_id=%s): %s',
            getattr(publicacion, 'pk', None),
            exc,
        )
        return

    transaction.on_commit(lambda: _lanzar_envio_async(payload, pub_id))
