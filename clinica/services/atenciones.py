"""
Servicio de atenciones clínicas por veterinario.

Regla de negocio (vigente desde 2026-11-29):
- Una atención clínica se registra ÚNICAMENTE cuando se crea y guarda correctamente una consulta
  clínica nueva, dentro de la MISMA transacción que la consulta. Si el guardado falla, la
  transacción se revierte y no queda ninguna atención.
- Abrir una historia, abrir un formulario, consultar antecedentes, recargar o abandonar el
  formulario no escribe nada en ``atencion_clinica``.
- El cliente puede enviar ``clave_atencion`` (clave de idempotencia generada y conservada en el
  frontend mientras se diligencia la consulta). Un reintento con la misma clave devuelve la
  consulta ya guardada sin crear otra consulta ni otra atención.
- Sin clave (Android, clientes antiguos) se registra una atención 1:1 con la consulta creada.
- Editar una consulta existente nunca registra atenciones.
- El veterinario se toma siempre de ``request.user``; nunca de datos enviados por el cliente.
"""

from __future__ import annotations

from django.db import connection
from django.db.models import Count
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from clinica.models import AtencionClinica

LONGITUD_MAXIMA_CLAVE = 100
PREFIJO_CLAVE_IMPLICITA = 'implicita-consulta-'


class AtencionConflictoError(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'La atención clínica no es compatible con la operación solicitada.'
    default_code = 'ATENCION_CONFLICTO'


def normalizar_clave_atencion(valor) -> str | None:
    """Devuelve la clave normalizada, o ``None`` si el cliente no envió clave."""
    if valor is None:
        return None
    clave = str(valor).strip()
    if not clave:
        return None
    if len(clave) > LONGITUD_MAXIMA_CLAVE:
        raise ValidationError({
            'clave_atencion': f'La clave de la atención no puede superar {LONGITUD_MAXIMA_CLAVE} caracteres.'
        })
    if clave.startswith(PREFIJO_CLAVE_IMPLICITA):
        raise ValidationError({'clave_atencion': 'El prefijo de la clave de la atención está reservado.'})
    return clave


def _bloquear_clave(veterinario, clave: str) -> None:
    """
    Serializa los guardados concurrentes con la misma (veterinario, clave) mediante un bloqueo
    consultivo de transacción de PostgreSQL. Se libera solo al terminar la transacción, por lo
    que es compatible con poolers en modo transacción. La restricción UNIQUE
    (id_veterinario, clave_idempotencia) sigue siendo la garantía final.
    """
    if connection.vendor != 'postgresql':
        return
    if not connection.in_atomic_block:
        raise RuntimeError('El bloqueo de la atención clínica requiere una transacción activa.')
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
            [f'atencion_clinica:{veterinario.pk}:{clave}'],
        )


def buscar_atencion_guardada(*, veterinario, clave_atencion, id_animal=None):
    """
    Debe llamarse dentro de ``transaction.atomic()`` ANTES de crear la consulta.
    Normaliza la clave, bloquea (veterinario, clave) y devuelve ``(clave, atencion_existente)``.
    ``atencion_existente`` no es ``None`` cuando el mismo guardado ya se completó (reintento).
    Sin clave devuelve ``(None, None)``.
    """
    clave = normalizar_clave_atencion(clave_atencion)
    if clave is None:
        return None, None
    _bloquear_clave(veterinario, clave)
    existente = (
        AtencionClinica.objects.select_related('consulta', 'historia', 'animal')
        .filter(veterinario=veterinario, clave_idempotencia=clave)
        .first()
    )
    if existente is not None and id_animal not in (None, '') and str(existente.animal_id) != str(id_animal):
        raise AtencionConflictoError(
            f'La clave de atención ya se usó para guardar una consulta del animal #{existente.animal_id}; '
            f'no puede reutilizarse para el animal #{id_animal}.'
        )
    return clave, existente


def registrar_atencion_de_consulta(*, veterinario, consulta, historia, animal, clave=None) -> AtencionClinica:
    """
    Registra la atención de una consulta NUEVA recién creada. Debe ejecutarse en la misma
    transacción que creó la consulta: si algo falla después, ambas se revierten.
    Las restricciones UNIQUE (id_consulta) y (id_veterinario, clave_idempotencia) impiden duplicados.
    """
    ahora = timezone.now()
    return AtencionClinica.objects.create(
        veterinario=veterinario,
        animal=animal,
        historia=historia,
        consulta=consulta,
        clave_idempotencia=clave or f'{PREFIJO_CLAVE_IMPLICITA}{consulta.pk}',
        estado=AtencionClinica.ESTADO_FINALIZADA,
        fecha_inicio=ahora,
        fecha_fin=ahora,
    )


def queryset_atenciones_validas():
    """Atenciones que cuentan: consultas nuevas guardadas (excluye anuladas)."""
    return AtencionClinica.objects.filter(estado=AtencionClinica.ESTADO_FINALIZADA)


def agregados_atenciones():
    """Expresiones de agregación reutilizables (una sola consulta SQL)."""
    return {
        'total_atenciones_clinicas': Count('id_atencion'),
        'total_animales_unicos_atendidos': Count('animal', distinct=True),
    }


def estadisticas_veterinario(veterinario_id, queryset=None) -> dict:
    qs = queryset if queryset is not None else queryset_atenciones_validas()
    return qs.filter(veterinario_id=veterinario_id).aggregate(**agregados_atenciones())


def estadisticas_por_veterinario(queryset=None) -> dict:
    """Mapa ``id_veterinario -> agregados`` calculado con un único GROUP BY."""
    qs = queryset if queryset is not None else queryset_atenciones_validas()
    filas = qs.values('veterinario_id').annotate(**agregados_atenciones()).order_by()
    return {fila.pop('veterinario_id'): fila for fila in filas}
