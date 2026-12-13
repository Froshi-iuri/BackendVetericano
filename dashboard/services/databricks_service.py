"""
Servicio aislado de analítica institucional y predictiva con Databricks SQL Warehouse.

Flujo compatible con Databricks Free Edition:
1. Lectura agregada y sin PII desde Supabase (Django ORM en modo lectura).
2. Sincronización hacia tablas Delta en Databricks mediante SQL Statement Execution API
   (evita conexiones salientes bloqueadas desde Databricks hacia Supabase).
3. Consultas analíticas SQL en Serverless SQL Warehouse (regresión lineal, medias móviles,
   percentiles de respuesta, cobertura de inventario en días y análisis territorial) con
   caché en Django y respaldo operativo automático desde Supabase.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone as dt_timezone
import hashlib
import logging
import math
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate

logger = logging.getLogger(__name__)

_PATRON_IDENTIFICADOR_SQL = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_PATRON_HTTP_PATH = re.compile(r'^/sql/1\.0/warehouses/([A-Za-z0-9_-]+)$')
_PATRON_WAREHOUSE_ID = re.compile(r'^[A-Za-z0-9_-]{6,64}$')
_CACHE_KEY_RESUMEN = 'databricks:analitica:resumen:v2'
_CACHE_KEY_VERSION = 'databricks:analitica:version'
_BATCH_INSERT_SIZE = 200
_POLL_INTERVAL_SEGUNDOS = 0.6
_MAX_WORKERS_DATABRICKS = 5
_DIAS_PERMITIDOS = (7, 30, 90)
_HORIZONTES_PERMITIDOS = (15, 30)
_META_ESTERILIZACION_PCT = 80.0


class DatabricksConfigError(RuntimeError):
    """Error de configuración faltante o insegura para Databricks."""


class DatabricksQueryError(RuntimeError):
    """Error al ejecutar o consultar sentencias SQL en Databricks."""


class DatabricksWarehouseStartingError(DatabricksQueryError):
    """El SQL Warehouse de Databricks está despertando o iniciando (cold start)."""


@dataclass(frozen=True)
class DatabricksConfig:
    activo: bool
    host: str
    warehouse_id: str
    http_path: str
    token: str
    catalog: str
    schema: str
    cache_ttl: int
    timeout: float
    embed_url: str


def _validar_identificador_sql(valor: str, nombre_campo: str) -> str:
    limpio = (valor or '').strip()
    if not _PATRON_IDENTIFICADOR_SQL.match(limpio):
        raise DatabricksConfigError(
            f"El identificador '{nombre_campo}' contiene caracteres no permitidos para SQL."
        )
    return limpio


def _normalizar_host_https(host_raw: str) -> str:
    host = (host_raw or '').strip().rstrip('/')
    if not host:
        return ''
    parsed = urlparse(host)
    if parsed.scheme.lower() != 'https' or not parsed.netloc:
        raise DatabricksConfigError(
            'DATABRICKS_HOST debe ser una URL HTTPS válida (ej. https://dbc-xxx.cloud.databricks.com).'
        )
    return f"{parsed.scheme.lower()}://{parsed.netloc}"


def _resolver_warehouse_id(warehouse_id_raw: str, http_path_raw: str) -> str:
    wid = (warehouse_id_raw or '').strip()
    if wid:
        if not _PATRON_WAREHOUSE_ID.match(wid):
            raise DatabricksConfigError('DATABRICKS_WAREHOUSE_ID tiene un formato inválido.')
        return wid
    path = (http_path_raw or '').strip()
    match = _PATRON_HTTP_PATH.match(path)
    if match:
        return match.group(1)
    return ''


def obtener_config_databricks(*, exigir_activo: bool = True) -> DatabricksConfig:
    """Lee y valida la configuración de Databricks desde Django settings."""
    activo = bool(getattr(settings, 'DATABRICKS_ACTIVO', False))
    host = _normalizar_host_https(getattr(settings, 'DATABRICKS_HOST', ''))
    http_path = str(getattr(settings, 'DATABRICKS_HTTP_PATH', '') or '').strip()
    warehouse_id = _resolver_warehouse_id(
        getattr(settings, 'DATABRICKS_WAREHOUSE_ID', ''),
        http_path,
    )
    token = str(getattr(settings, 'DATABRICKS_TOKEN', '') or '').strip()
    catalog = _validar_identificador_sql(
        str(getattr(settings, 'DATABRICKS_CATALOG', 'workspace') or 'workspace'),
        'DATABRICKS_CATALOG',
    )
    schema = _validar_identificador_sql(
        str(getattr(settings, 'DATABRICKS_SCHEMA', 'vetericano') or 'vetericano'),
        'DATABRICKS_SCHEMA',
    )
    cache_ttl = max(30, min(3600, int(getattr(settings, 'DATABRICKS_CACHE_TTL_SEGUNDOS', 300))))
    timeout = max(5.0, min(120.0, float(getattr(settings, 'DATABRICKS_TIMEOUT_SEGUNDOS', 30.0))))
    embed_url_raw = str(getattr(settings, 'DATABRICKS_EMBED_URL', '') or '').strip()
    embed_url = embed_url_raw if embed_url_raw.lower().startswith('https://') else ''

    if exigir_activo:
        if not activo:
            raise DatabricksConfigError(
                'La integración con Databricks está desactivada (DATABRICKS_ACTIVO=False).'
            )
        if not host or not warehouse_id or not token:
            raise DatabricksConfigError(
                'Faltan credenciales requeridas de Databricks (DATABRICKS_HOST, '
                'DATABRICKS_WAREHOUSE_ID y DATABRICKS_TOKEN).'
            )

    return DatabricksConfig(
        activo=activo,
        host=host,
        warehouse_id=warehouse_id,
        http_path=http_path or (f"/sql/1.0/warehouses/{warehouse_id}" if warehouse_id else ''),
        token=token,
        catalog=catalog,
        schema=schema,
        cache_ttl=cache_ttl,
        timeout=timeout,
        embed_url=embed_url,
    )


def _limpiar_texto_sql(valor: Any, *, max_len: int = 160, default: str = 'Sin especificar') -> str:
    if valor is None:
        return default
    texto = str(valor).replace('\x00', '').replace('\r', ' ').replace('\n', ' ')
    texto = re.sub(r'\s+', ' ', texto).strip()
    if not texto:
        return default
    return texto[:max_len]


def _sql_str(valor: Any, *, max_len: int = 160, default: str = 'Sin especificar') -> str:
    if valor is None:
        texto = default
    else:
        texto = str(valor).replace('\x00', '').replace('\r', ' ').replace('\n', ' ').strip()
        if not texto:
            texto = default
        texto = texto[:max_len]
    escapado = texto.replace('\\', '\\\\').replace("'", "''")
    return f"'{escapado}'"


def _sql_int(valor: Any, default: int = 0) -> str:
    try:
        return str(int(valor if valor is not None else default))
    except (TypeError, ValueError):
        return str(default)


def _sql_float_nullable(valor: Any) -> str:
    if valor is None:
        return 'NULL'
    try:
        num = float(valor)
        if math.isnan(num) or math.isinf(num):
            return 'NULL'
        return f"{round(num, 2)}"
    except (TypeError, ValueError):
        return 'NULL'


def _sql_int_nullable(valor: Any) -> str:
    if valor is None:
        return 'NULL'
    try:
        return str(int(valor))
    except (TypeError, ValueError):
        return 'NULL'


def _sql_bool(valor: Any) -> str:
    return 'TRUE' if bool(valor) else 'FALSE'


def _sql_date(valor: Any) -> str:
    if isinstance(valor, datetime):
        return f"DATE '{valor.date().isoformat()}'"
    if isinstance(valor, date):
        return f"DATE '{valor.isoformat()}'"
    texto = str(valor or '').strip()[:10]
    if re.match(r'^\d{4}-\d{2}-\d{2}$', texto):
        return f"DATE '{texto}'"
    return "DATE '1970-01-01'"


def _sql_timestamp(valor: datetime) -> str:
    utc_dt = valor.astimezone(dt_timezone.utc) if valor.tzinfo else valor.replace(tzinfo=dt_timezone.utc)
    return f"TIMESTAMP '{utc_dt.strftime('%Y-%m-%d %H:%M:%S')}'"


def _convertir_celda(valor: Any, tipo_col: str) -> Any:
    if valor is None:
        return None
    tipo = (tipo_col or '').upper()
    if tipo in ('INT', 'INTEGER', 'BIGINT', 'LONG', 'SMALLINT', 'TINYINT'):
        try:
            return int(valor)
        except (TypeError, ValueError):
            return 0
    if tipo in ('DOUBLE', 'FLOAT', 'DECIMAL', 'NUMERIC'):
        try:
            return round(float(valor), 2)
        except (TypeError, ValueError):
            return 0.0
    if tipo == 'BOOLEAN':
        if isinstance(valor, bool):
            return valor
        return str(valor).strip().lower() in ('true', '1', 'yes')
    return valor


def _parsear_resultado_statement(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    manifest = payload.get('manifest') or {}
    schema_cols = (manifest.get('schema') or {}).get('columns') or []
    result = payload.get('result') or {}
    data_array = result.get('data_array') or []

    if not schema_cols or not data_array:
        return []

    columnas = [
        (str(col.get('name') or f'col_{idx}'), str(col.get('type_name') or 'STRING'))
        for idx, col in enumerate(schema_cols)
    ]

    filas: List[Dict[str, Any]] = []
    for raw_row in data_array:
        fila: Dict[str, Any] = {}
        for idx, (nombre, tipo) in enumerate(columnas):
            celda = raw_row[idx] if idx < len(raw_row) else None
            fila[nombre] = _convertir_celda(celda, tipo)
        filas.append(fila)
    return filas


def _mensaje_es_warehouse_iniciando(texto: str) -> bool:
    low = (texto or '').lower()
    indicadores = (
        'starting',
        'warehouse is not running',
        'temporarily unavailable',
        'could not be processed by the warehouse',
        'resource_exhausted',
        'queued',
    )
    return any(tok in low for tok in indicadores)


def obtener_estado_warehouse_databricks(cfg: DatabricksConfig) -> Dict[str, Any]:
    """Consulta de forma segura el estado actual del SQL Warehouse (RUNNING, STARTING, STOPPED, etc.)."""
    if not cfg.host or not cfg.warehouse_id or not cfg.token:
        return {}
    headers = {'Authorization': f'Bearer {cfg.token}'}
    try:
        resp = requests.request(
            'GET',
            f'{cfg.host}/api/2.0/sql/warehouses/{cfg.warehouse_id}',
            headers=headers,
            timeout=min(8.0, cfg.timeout),
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and 'state' in data:
                return {
                    'state': str(data.get('state') or '').upper(),
                    'name': str(data.get('name') or ''),
                    'health': data.get('health') or {},
                }
    except (requests.RequestException, ValueError):
        pass
    return {}


def _solicitar_arranque_warehouse(cfg: DatabricksConfig) -> None:
    """Solicita el encendido del SQL Warehouse si está detenido (best-effort)."""
    if not cfg.host or not cfg.warehouse_id or not cfg.token:
        return
    try:
        requests.request(
            'POST',
            f'{cfg.host}/api/2.0/sql/warehouses/{cfg.warehouse_id}/start',
            headers={'Authorization': f'Bearer {cfg.token}'},
            timeout=min(8.0, cfg.timeout),
        )
    except requests.RequestException:
        pass


def ejecutar_sql_databricks(
    statement: str,
    *,
    config: Optional[DatabricksConfig] = None,
    timeout_override: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Ejecuta una sentencia SQL en Databricks SQL Warehouse mediante la
    SQL Statement Execution API (/api/2.0/sql/statements) sin exponer credenciales.
    Maneja de forma amigable el arranque en frío (cold start) del SQL Warehouse.
    """
    cfg = config or obtener_config_databricks(exigir_activo=True)
    timeout_efectivo = max(5.0, min(120.0, float(timeout_override or cfg.timeout)))
    headers = {
        'Authorization': f'Bearer {cfg.token}',
        'Content-Type': 'application/json',
    }
    url_base = f'{cfg.host}/api/2.0/sql/statements'
    wait_sec = max(5, min(50, int(timeout_efectivo)))
    cuerpo = {
        'warehouse_id': cfg.warehouse_id,
        'statement': statement,
        'wait_timeout': f'{wait_sec}s',
        'on_wait_timeout': 'CONTINUE',
        'disposition': 'INLINE',
        'format': 'JSON_ARRAY',
    }

    inicio = time.monotonic()
    try:
        resp = requests.request(
            'POST',
            url_base,
            json=cuerpo,
            headers=headers,
            timeout=timeout_efectivo + 5.0,
        )
    except requests.RequestException as exc:
        raise DatabricksQueryError(
            f'No fue posible conectarse al SQL Warehouse de Databricks: {exc.__class__.__name__}'
        ) from exc

    if resp.status_code >= 400:
        detalle = ''
        try:
            err_json = resp.json()
            detalle = str(err_json.get('message') or err_json.get('error_code') or '')
        except ValueError:
            detalle = f'HTTP {resp.status_code}'

        if resp.status_code in (400, 429, 503) and _mensaje_es_warehouse_iniciando(detalle):
            info_wh = obtener_estado_warehouse_databricks(cfg)
            estado_wh = info_wh.get('state', '')
            if estado_wh == 'STOPPED':
                _solicitar_arranque_warehouse(cfg)
                estado_wh = 'STARTING'
            if estado_wh in ('STARTING', 'STOPPED') or resp.status_code in (429, 503):
                raise DatabricksWarehouseStartingError(
                    f'El SQL Warehouse de Databricks está despertando (HTTP {resp.status_code}; '
                    f'estado: {estado_wh or "STARTING"}). Intenta nuevamente en ~20 segundos.'
                )
            nota = (
                ' (El SQL Warehouse de Databricks está detenido, inactivo o con cómputo '
                'bloqueado en el workspace; verifica su estado en Databricks).'
            )
            raise DatabricksQueryError(
                f'Databricks rechazó la consulta (HTTP {resp.status_code}): {detalle[:240]}{nota}'
            )

        raise DatabricksQueryError(
            f'Databricks rechazó la consulta (HTTP {resp.status_code}): {detalle[:240]}'
        )

    data = resp.json()
    statement_id = data.get('statement_id')
    estado = ((data.get('status') or {}).get('state') or '').upper()

    while estado in ('PENDING', 'RUNNING'):
        if not statement_id:
            raise DatabricksQueryError('Databricks no devolvió statement_id para seguimiento.')
        if (time.monotonic() - inicio) > timeout_efectivo:
            info_wh = obtener_estado_warehouse_databricks(cfg)
            estado_wh = info_wh.get('state', '')
            if estado_wh in ('STARTING', 'STOPPED') or estado == 'PENDING':
                raise DatabricksWarehouseStartingError(
                    'El SQL Warehouse de Databricks está despertando y aún inicia cómputo '
                    f'(estado: {estado_wh or estado}). Intenta nuevamente en unos segundos.'
                )
            raise DatabricksQueryError(
                'La consulta en Databricks excedió el tiempo máximo de espera configurado.'
            )
        time.sleep(_POLL_INTERVAL_SEGUNDOS)
        try:
            poll = requests.request(
                'GET',
                f'{url_base}/{statement_id}',
                headers=headers,
                timeout=timeout_efectivo,
            )
        except requests.RequestException as exc:
            raise DatabricksQueryError(
                f'Error consultando estado de sentencia Databricks: {exc.__class__.__name__}'
            ) from exc
        if poll.status_code >= 400:
            raise DatabricksQueryError(
                f'Error al consultar estado en Databricks (HTTP {poll.status_code}).'
            )
        data = poll.json()
        estado = ((data.get('status') or {}).get('state') or '').upper()

    if estado != 'SUCCEEDED':
        err_info = (data.get('status') or {}).get('error') or {}
        err_msg = str(err_info.get('message') or estado or 'UNKNOWN_ERROR')
        if _mensaje_es_warehouse_iniciando(err_msg):
            raise DatabricksWarehouseStartingError(
                f'El SQL Warehouse de Databricks está despertando ({estado}). Reintenta en unos segundos.'
            )
        raise DatabricksQueryError(f'Sentencia Databricks en estado {estado}: {err_msg[:260]}')

    return _parsear_resultado_statement(data)


def _es_error_tabla_no_encontrada(exc: Exception) -> bool:
    texto = str(exc).upper()
    return (
        'TABLE_OR_VIEW_NOT_FOUND' in texto
        or 'SCHEMA_NOT_FOUND' in texto
        or 'CANNOT BE FOUND' in texto
        or 'DOES NOT EXIST' in texto
        or 'UNRESOLVED_COLUMN' in texto
    )


def _filtro_peticiones_atendidas() -> Q:
    return (
        Q(id_estado__nombre__icontains='atendid')
        | Q(id_estado__nombre__icontains='resuelt')
        | Q(id_estado__nombre__icontains='finaliz')
        | Q(id_estado__nombre__icontains='alta')
        | Q(id_estado__nombre__icontains='tratam')
        | Q(id_estado__nombre__icontains='observac')
        | Q(id_estado__nombre__icontains='fallecid')
        | Q(id_estado__nombre__icontains='transferid')
        | Q(seguimientopeticionesvisita__isnull=False)
    )


def _es_estado_atendida_texto(estado: str, tiene_visita: bool) -> bool:
    if tiene_visita:
        return True
    est = (estado or '').lower()
    return any(
        tok in est
        for tok in ('atendid', 'resuelt', 'finaliz', 'alta', 'tratam', 'observac', 'fallecid', 'transferid')
    )


def _normalizar_zona_barrio(barrio_visita: Optional[str], lat: Any, lon: Any) -> str:
    """
    Agrupa territorialmente sin exponer direcciones exactas ni PII ciudadana.
    Prioriza el barrio registrado en visitas de campo; si no existe, asigna sector cardinal
    según coordenadas del municipio de Popayán.
    """
    limpio = _limpiar_texto_sql(barrio_visita, max_len=80, default='')
    if limpio and len(limpio) >= 3:
        palabras = limpio.split(' ')
        conectores = {'de', 'del', 'la', 'las', 'el', 'los', 'y'}
        normalizadas = [
            p.lower() if idx > 0 and p.lower() in conectores else p[:1].upper() + p[1:].lower()
            for idx, p in enumerate(palabras)
        ]
        return ' '.join(normalizadas)

    if lat is not None and lon is not None:
        try:
            lat_f = float(lat)
            lon_f = float(lon)
            if 2.2 <= lat_f <= 2.7 and -76.9 <= lon_f <= -76.3:
                if lat_f >= 2.460:
                    return 'Sector Norte (Popayán)'
                if lat_f <= 2.430:
                    return 'Sector Sur (Popayán)'
                if lon_f >= -76.595:
                    return 'Sector Oriente (Popayán)'
                if lon_f <= -76.625:
                    return 'Sector Occidente (Popayán)'
                return 'Sector Centro (Popayán)'
            return 'Zona Georreferenciada Externa'
        except (TypeError, ValueError):
            pass

    return 'Sin zona registrada'


def _horas_entre(inicio: Optional[datetime], fin: Optional[datetime]) -> Optional[float]:
    if not inicio or not fin:
        return None
    i_naive = inicio.replace(tzinfo=None) if inicio.tzinfo else inicio
    f_naive = fin.replace(tzinfo=None) if fin.tzinfo else fin
    diff = (f_naive - i_naive).total_seconds() / 3600.0
    if diff < 0:
        return None
    return round(diff, 2)


def _fecha_iso(valor: Any) -> str:
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    texto = str(valor or '').strip()[:10]
    return texto or '1970-01-01'


def _normalizar_filtros(
    *,
    dias: Any = 30,
    horizonte: Any = 15,
    tipo: Any = '',
    especie: Any = '',
) -> Dict[str, Any]:
    try:
        dias_int = int(dias)
    except (TypeError, ValueError):
        dias_int = 30
    if dias_int not in _DIAS_PERMITIDOS:
        dias_int = 30

    try:
        horizonte_int = int(horizonte)
    except (TypeError, ValueError):
        horizonte_int = 15
    if horizonte_int not in _HORIZONTES_PERMITIDOS:
        horizonte_int = 15

    tipo_limpio = _limpiar_texto_sql(tipo, max_len=80, default='') if tipo else ''
    if tipo_limpio.lower() in ('todos', 'todas', 'all'):
        tipo_limpio = ''

    especie_limpia = _limpiar_texto_sql(especie, max_len=80, default='') if especie else ''
    if especie_limpia.lower() in ('todos', 'todas', 'all'):
        especie_limpia = ''

    return {
        'dias': dias_int,
        'horizonte': horizonte_int,
        'tipo': tipo_limpio,
        'especie': especie_limpia,
    }


def extraer_resumen_operativo_supabase() -> Dict[str, Any]:
    """
    Lee únicamente agregados estadísticos y hechos operativos sin PII desde Supabase
    (sin nombres, correos, teléfonos, documentos ni direcciones exactas).
    """
    from adopciones.models import PublicacionAdopcion, SolicitudAdopcion
    from animales.models import Animal
    from clinica.models import AtencionClinica, Consulta
    from inventario.models import (
        InventarioConsumosRegistro,
        InventarioKardex,
        Inventarios,
        KitVeterinarioLotes,
        VInventarioGeneralLotes,
    )
    from medicamentos.models import Medicamentos
    from peticiones.models import (
        PeticionPosibleDuplicado,
        Peticiones,
        SeguimientoPeticionesVisita,
    )
    from users.models import Sede

    ahora_utc = datetime.now(dt_timezone.utc)
    hoy_date = ahora_utc.date()

    # 1. Peticiones, visitas, tiempos de respuesta y territorio (sin PII)
    peticiones_qs = Peticiones.objects.all()
    total_peticiones = peticiones_qs.count()
    peticiones_duplicadas = peticiones_qs.filter(id_estado__nombre__icontains='duplicad').count()
    peticiones_vigentes = max(0, total_peticiones - peticiones_duplicadas)
    casos_atendidos = peticiones_qs.filter(_filtro_peticiones_atendidas()).distinct().count()
    peticiones_pendientes = max(0, peticiones_vigentes - casos_atendidos)
    alertas_duplicados_pendientes = PeticionPosibleDuplicado.objects.filter(
        estado_revision=PeticionPosibleDuplicado.ESTADO_PENDIENTE
    ).count()

    visitas_por_peticion: Dict[int, Dict[str, Any]] = {}
    for v in (
        SeguimientoPeticionesVisita.objects
        .select_related('id_veterinario__id_sede')
        .values(
            'id_peticion_id',
            'fecha',
            'propietario_barrio',
            'id_veterinario__id_sede__nombre',
        )
        .order_by('fecha')
    ):
        pid = v['id_peticion_id']
        actual = visitas_por_peticion.get(pid)
        if actual is None:
            visitas_por_peticion[pid] = v

    peticiones_diario_map: Dict[Tuple[Any, str, str, str], int] = {}
    peticiones_tiempos: List[Dict[str, Any]] = []
    territorio_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    for p in (
        peticiones_qs
        .select_related('id_estado', 'id_tipo', 'id_ubicacion', 'asignado_a__id_sede')
        .values(
            'id_peticion',
            'fecha',
            'fecha_asignacion',
            'prioridad',
            'id_estado__nombre',
            'id_tipo__nombre',
            'id_ubicacion__latitud',
            'id_ubicacion__longitud',
            'asignado_a__id_sede__nombre',
        )
        .order_by('fecha')
    ):
        fecha_crea = p['fecha']
        fecha_dia = fecha_crea.date() if isinstance(fecha_crea, datetime) else fecha_crea
        estado = _limpiar_texto_sql(p['id_estado__nombre'], default='Sin estado')
        tipo = _limpiar_texto_sql(p['id_tipo__nombre'], default='Sin tipo')
        prioridad = _limpiar_texto_sql(p['prioridad'], default='Sin prioridad')
        es_duplicada = 'duplicad' in estado.lower()

        visita = visitas_por_peticion.get(p['id_peticion'])
        tiene_visita = visita is not None
        es_atendida = _es_estado_atendida_texto(estado, tiene_visita)
        horas_asig = _horas_entre(fecha_crea, p['fecha_asignacion'])
        horas_visita = _horas_entre(fecha_crea, visita['fecha'] if visita else None)

        clave_diario = (fecha_dia, estado, tipo, prioridad)
        peticiones_diario_map[clave_diario] = peticiones_diario_map.get(clave_diario, 0) + 1

        peticiones_tiempos.append({
            'fecha': fecha_dia,
            'tipo': tipo,
            'estado': estado,
            'prioridad': prioridad,
            'es_atendida': es_atendida,
            'es_duplicada': es_duplicada,
            'horas_hasta_asignacion': horas_asig,
            'horas_hasta_visita': horas_visita,
        })

        zona = _normalizar_zona_barrio(
            visita['propietario_barrio'] if visita else None,
            p['id_ubicacion__latitud'],
            p['id_ubicacion__longitud'],
        )
        sede = _limpiar_texto_sql(
            p['asignado_a__id_sede__nombre']
            or (visita['id_veterinario__id_sede__nombre'] if visita else None),
            default='CBA Popayán (Sede Única)',
        )
        fecha_terr = fecha_dia or date(1970, 1, 1)
        clave_terr = (fecha_terr.isoformat(), zona, sede, tipo)
        acc = territorio_map.setdefault(
            clave_terr,
            {
                'fecha': fecha_terr,
                'zona_barrio': zona,
                'sede': sede,
                'tipo': tipo,
                'total_peticiones': 0,
                'casos_atendidos': 0,
                'suma_horas': 0.0,
                'conteo_horas': 0,
            },
        )
        acc['total_peticiones'] += 1
        if es_atendida:
            acc['casos_atendidos'] += 1
        if horas_visita is not None:
            acc['suma_horas'] += horas_visita
            acc['conteo_horas'] += 1

    peticiones_diario = [
        {
            'fecha': k[0],
            'estado': k[1],
            'tipo': k[2],
            'prioridad': k[3],
            'total': total,
        }
        for k, total in sorted(peticiones_diario_map.items(), key=lambda par: (par[0][0] or date(1970, 1, 1), par[0][1]))
    ]

    peticiones_territorio = [
        {
            'fecha': v['fecha'],
            'zona_barrio': v['zona_barrio'],
            'sede': v['sede'],
            'tipo': v['tipo'],
            'total_peticiones': v['total_peticiones'],
            'casos_atendidos': v['casos_atendidos'],
            'horas_respuesta_promedio': round(v['suma_horas'] / v['conteo_horas'], 2) if v['conteo_horas'] > 0 else None,
        }
        for v in territorio_map.values()
    ]

    # 2. Atenciones clínicas formales y Consultas clínicas reales (47+ registros)
    atenciones_qs = AtencionClinica.objects.all()
    total_atenciones = atenciones_qs.filter(estado=AtencionClinica.ESTADO_FINALIZADA).count()
    atenciones_diario = [
        {
            'fecha': fila['fecha_dia'],
            'estado': _limpiar_texto_sql(fila['estado'], default='FINALIZADA'),
            'sede': _limpiar_texto_sql(fila['veterinario__id_sede__nombre'], default='CBA Popayán (Sede Única)'),
            'total_atenciones': int(fila['total_atenciones'] or 0),
            'animales_unicos': int(fila['animales_unicos'] or 0),
        }
        for fila in atenciones_qs.annotate(fecha_dia=TruncDate('fecha_inicio'))
        .values('fecha_dia', 'estado', 'veterinario__id_sede__nombre')
        .annotate(
            total_atenciones=Count('id_atencion'),
            animales_unicos=Count('animal_id', distinct=True),
        )
        .order_by('fecha_dia')
    ]

    consultas_diario = [
        {
            'fecha': fila['fecha_dia'],
            'especie': _limpiar_texto_sql(fila['id_historia__id_animal__id_raza__id_especie__nombre'], default='Sin especie'),
            'ingresa_cba': bool(fila['ingresa_cba']),
            'total_consultas': int(fila['total_consultas'] or 0),
            'animales_unicos': int(fila['animales_unicos'] or 0),
        }
        for fila in Consulta.objects.annotate(fecha_dia=TruncDate('fecha_hora'))
        .values('fecha_dia', 'id_historia__id_animal__id_raza__id_especie__nombre', 'ingresa_cba')
        .annotate(
            total_consultas=Count('id_consulta'),
            animales_unicos=Count('id_historia__id_animal_id', distinct=True),
        )
        .order_by('fecha_dia')
    ]
    total_consultas_clinicas = sum(c['total_consultas'] for c in consultas_diario)

    # 3. Adopciones (publicaciones y solicitudes agregadas por estado)
    publicaciones_por_estado = {
        (fila['estado'] or 'Sin estado'): int(fila['total'] or 0)
        for fila in PublicacionAdopcion.objects.values('estado').annotate(total=Count('id'))
    }
    solicitudes_por_estado = {
        (fila['estado'] or 'Sin estado'): int(fila['total'] or 0)
        for fila in SolicitudAdopcion.objects.values('estado').annotate(total=Count('id'))
    }
    estados_adop = sorted(set(publicaciones_por_estado.keys()) | set(solicitudes_por_estado.keys()))
    adopciones_resumen = [
        {
            'estado': _limpiar_texto_sql(est, default='Sin estado'),
            'total_publicaciones': publicaciones_por_estado.get(est, 0),
            'total_solicitudes': solicitudes_por_estado.get(est, 0),
        }
        for est in estados_adop
    ]

    # 4. Animales activos y esterilizaciones por especie (con ritmo de ingreso real)
    animales_activos_qs = Animal.objects.filter(activo=True)
    total_animales_activos = animales_activos_qs.count()
    total_esterilizados = animales_activos_qs.filter(esterilizado=True).count()
    animales_especie = []
    for fila in (
        animales_activos_qs.values('id_raza__id_especie__nombre')
        .annotate(
            total_activos=Count('id_animal'),
            esterilizados=Count('id_animal', filter=Q(esterilizado=True)),
            disponibles_adopcion=Count('id_animal', filter=Q(disponible_adopcion=True)),
        )
        .order_by('-total_activos')
    ):
        esp = _limpiar_texto_sql(fila['id_raza__id_especie__nombre'], default='Sin especie')
        total_act = int(fila['total_activos'] or 0)
        ester = int(fila['esterilizados'] or 0)
        disp = int(fila['disponibles_adopcion'] or 0)
        animales_especie.append({
            'especie': esp,
            'total_activos': total_act,
            'esterilizados': ester,
            'disponibles_adopcion': disp,
        })

    # 5. Inventario general (bodega + kits veterinarios) y consumo histórico real (Kardex)
    try:
        lotes_bodega = list(
            VInventarioGeneralLotes.objects.values(
                'id_inventario',
                'id_medicamento_id',
                'nombre_medicamento',
                'presentacion',
                'tipo',
                'cantidad_actual',
                'fecha_vencimiento',
                'estado_vencimiento',
            )
        )
        inventario_resumen = [
            {
                'estado_vencimiento': _limpiar_texto_sql(fila['estado_vencimiento'], default='sin_fecha'),
                'total_lotes': int(fila['total_lotes'] or 0),
                'unidades_totales': int(fila['unidades_totales'] or 0),
            }
            for fila in VInventarioGeneralLotes.objects.values('estado_vencimiento')
            .annotate(
                total_lotes=Count('id_inventario'),
                unidades_totales=Sum('cantidad_actual'),
            )
            .order_by('estado_vencimiento')
        ]
    except DatabaseError:
        lotes_bodega = []
        inventario_resumen = [
            {
                'estado_vencimiento': _limpiar_texto_sql(fila['estado'], default='activo'),
                'total_lotes': int(fila['total_lotes'] or 0),
                'unidades_totales': int(fila['unidades_totales'] or 0),
            }
            for fila in Inventarios.objects.values('estado')
            .annotate(
                total_lotes=Count('id_inventario'),
                unidades_totales=Sum('cantidad_actual'),
            )
            .order_by('estado')
        ]

    medicamentos_catalogo = {
        m['id_medicamento']: m
        for m in Medicamentos.objects.values(
            'id_medicamento', 'nombre', 'presentacion', 'concentracion', 'tipo', 'activo'
        )
    }
    stock_med_map: Dict[int, Dict[str, Any]] = {}

    def _asegurar_med(med_id: int, nombre_fb: str = '', presentacion_fb: str = '', tipo_fb: str = '') -> Dict[str, Any]:
        if med_id not in stock_med_map:
            cat = medicamentos_catalogo.get(med_id) or {}
            nombre_base = _limpiar_texto_sql(cat.get('nombre') or nombre_fb, default=f'Medicamento #{med_id}')
            pres = _limpiar_texto_sql(cat.get('presentacion') or presentacion_fb, default='')
            etiqueta = f"{nombre_base} ({pres})" if pres else nombre_base
            stock_med_map[med_id] = {
                'id_medicamento': med_id,
                'nombre_medicamento': etiqueta[:150],
                'tipo': _limpiar_texto_sql(cat.get('tipo') or tipo_fb, default='Insumo'),
                'stock_bodega': 0,
                'stock_kit': 0,
                'stock_total': 0,
                'lotes_vencidos': 0,
                'lotes_proximos_vencer': 0,
                'dias_min_vencimiento': None,
            }
        return stock_med_map[med_id]

    for lote in lotes_bodega:
        med_id = int(lote.get('id_medicamento_id') or 0)
        if not med_id:
            continue
        item = _asegurar_med(
            med_id,
            lote.get('nombre_medicamento') or '',
            lote.get('presentacion') or '',
            lote.get('tipo') or '',
        )
        cant = int(lote.get('cantidad_actual') or 0)
        item['stock_bodega'] += cant
        est_venc = str(lote.get('estado_vencimiento') or 'sin_fecha')
        if est_venc == 'vencido':
            item['lotes_vencidos'] += 1
        elif est_venc == 'proximo_a_vencer':
            item['lotes_proximos_vencer'] += 1
        fv = lote.get('fecha_vencimiento')
        if fv is not None and cant > 0:
            dias_fv = (fv - hoy_date).days
            if item['dias_min_vencimiento'] is None or dias_fv < item['dias_min_vencimiento']:
                item['dias_min_vencimiento'] = dias_fv

    try:
        for kl in KitVeterinarioLotes.objects.values('id_medicamento_id', 'cantidad_actual', 'fecha_vencimiento'):
            med_id = int(kl.get('id_medicamento_id') or 0)
            if not med_id:
                continue
            item = _asegurar_med(med_id)
            cant = int(kl.get('cantidad_actual') or 0)
            item['stock_kit'] += cant
            fv = kl.get('fecha_vencimiento')
            if fv is not None and cant > 0:
                dias_fv = (fv - hoy_date).days
                if item['dias_min_vencimiento'] is None or dias_fv < item['dias_min_vencimiento']:
                    item['dias_min_vencimiento'] = dias_fv
    except DatabaseError:
        pass

    for med_id, cat in medicamentos_catalogo.items():
        if cat.get('activo'):
            _asegurar_med(med_id)

    for item in stock_med_map.values():
        item['stock_total'] = item['stock_bodega'] + item['stock_kit']

    inventario_medicamentos_stock = sorted(
        stock_med_map.values(),
        key=lambda r: (r['stock_total'], r['nombre_medicamento']),
    )

    consumo_diario_map: Dict[Tuple[date, int], Dict[str, Any]] = {}
    try:
        for mov in (
            InventarioKardex.objects
            .annotate(fecha_dia=TruncDate('fecha_hora'))
            .values('fecha_dia', 'id_medicamento_id', 'tipo_movimiento')
            .annotate(unidades=Sum('cantidad'))
        ):
            med_id = int(mov['id_medicamento_id'] or 0)
            f_dia = mov['fecha_dia']
            if not med_id or f_dia is None:
                continue
            item_med = _asegurar_med(med_id)
            acc = consumo_diario_map.setdefault(
                (f_dia, med_id),
                {
                    'fecha': f_dia,
                    'id_medicamento': med_id,
                    'nombre_medicamento': item_med['nombre_medicamento'],
                    'unidades_consumidas_clinica': 0,
                    'unidades_retiradas_gestor': 0,
                    'unidades_asignadas_kit': 0,
                    'unidades_compradas': 0,
                },
            )
            tipo_mov = str(mov['tipo_movimiento'] or '')
            uds = int(mov['unidades'] or 0)
            if tipo_mov == 'CONSUMO_ACTA':
                acc['unidades_consumidas_clinica'] += uds
            elif tipo_mov == 'RETIRO_GESTOR':
                acc['unidades_retiradas_gestor'] += uds
            elif tipo_mov == 'ASIGNACION_KIT':
                acc['unidades_asignadas_kit'] += uds
            elif tipo_mov == 'ENTRADA_COMPRA':
                acc['unidades_compradas'] += uds
    except DatabaseError:
        pass

    if not consumo_diario_map:
        try:
            for reg in (
                InventarioConsumosRegistro.objects
                .filter(estado='APLICADO')
                .annotate(fecha_dia=TruncDate('fecha_consumo'))
                .values('fecha_dia', 'id_medicamento_id')
                .annotate(unidades=Sum('cantidad_descontada'))
            ):
                med_id = int(reg['id_medicamento_id'] or 0)
                f_dia = reg['fecha_dia']
                if not med_id or f_dia is None:
                    continue
                item_med = _asegurar_med(med_id)
                consumo_diario_map[(f_dia, med_id)] = {
                    'fecha': f_dia,
                    'id_medicamento': med_id,
                    'nombre_medicamento': item_med['nombre_medicamento'],
                    'unidades_consumidas_clinica': int(reg['unidades'] or 0),
                    'unidades_retiradas_gestor': 0,
                    'unidades_asignadas_kit': 0,
                    'unidades_compradas': 0,
                }
        except DatabaseError:
            pass

    inventario_consumo_diario = sorted(
        consumo_diario_map.values(),
        key=lambda r: (r['fecha'], r['id_medicamento']),
    )

    lotes_vencidos = sum(
        item['total_lotes'] for item in inventario_resumen if item['estado_vencimiento'] == 'vencido'
    )
    lotes_proximos_vencer = sum(
        item['total_lotes'] for item in inventario_resumen if item['estado_vencimiento'] == 'proximo_a_vencer'
    )
    stock_total_unidades = sum(item['stock_total'] for item in inventario_medicamentos_stock)

    sedes_activas = Sede.objects.filter(activo=True).count()
    publicaciones_adopcion_activas = publicaciones_por_estado.get(PublicacionAdopcion.PUBLICADA, 0)
    solicitudes_adopcion_pendientes = solicitudes_por_estado.get(SolicitudAdopcion.PENDIENTE, 0)

    snapshot_ejecutivo = {
        'total_peticiones': total_peticiones,
        'peticiones_duplicadas': peticiones_duplicadas,
        'peticiones_vigentes': peticiones_vigentes,
        'casos_atendidos': casos_atendidos,
        'peticiones_pendientes': peticiones_pendientes,
        'alertas_duplicados_pendientes': alertas_duplicados_pendientes,
        'total_atenciones': total_atenciones,
        'total_consultas_clinicas': total_consultas_clinicas,
        'total_animales_activos': total_animales_activos,
        'total_esterilizados': total_esterilizados,
        'publicaciones_adopcion_activas': publicaciones_adopcion_activas,
        'solicitudes_adopcion_pendientes': solicitudes_adopcion_pendientes,
        'sedes_activas': sedes_activas,
        'lotes_vencidos': lotes_vencidos,
        'lotes_proximos_vencer': lotes_proximos_vencer,
        'stock_total_unidades': stock_total_unidades,
        'fecha_corte_utc': ahora_utc,
    }

    return {
        'snapshot_ejecutivo': snapshot_ejecutivo,
        'peticiones_diario': peticiones_diario,
        'peticiones_tiempos_resolucion': peticiones_tiempos,
        'peticiones_territorio': peticiones_territorio,
        'atenciones_diario': atenciones_diario,
        'consultas_diario': consultas_diario,
        'adopciones_resumen': adopciones_resumen,
        'animales_especie': animales_especie,
        'inventario_resumen': inventario_resumen,
        'inventario_medicamentos_stock': inventario_medicamentos_stock,
        'inventario_consumo_diario': inventario_consumo_diario,
    }


def _insertar_en_lotes(
    tabla_fqn: str,
    columnas: Sequence[str],
    filas_sql: Iterable[str],
    *,
    config: DatabricksConfig,
) -> int:
    lista = list(filas_sql)
    if not lista:
        return 0
    cols_sql = ', '.join(columnas)
    total = 0
    for idx in range(0, len(lista), _BATCH_INSERT_SIZE):
        lote = lista[idx:idx + _BATCH_INSERT_SIZE]
        values_sql = ',\n'.join(lote)
        ejecutar_sql_databricks(
            f"INSERT INTO {tabla_fqn} ({cols_sql}) VALUES\n{values_sql}",
            config=config,
        )
        total += len(lote)
    return total


def _recrear_e_insertar_tabla(
    tabla_fqn: str,
    ddl_sql: str,
    columnas: Sequence[str],
    filas_sql: Sequence[str],
    *,
    config: DatabricksConfig,
) -> int:
    ejecutar_sql_databricks(ddl_sql.strip(), config=config)
    return _insertar_en_lotes(tabla_fqn, columnas, filas_sql, config=config)


def sincronizar_hacia_databricks() -> Dict[str, Any]:
    """
    Extrae agregados y hechos operativos sin PII desde Supabase y los sincroniza
    hacia tablas Delta en Databricks SQL Warehouse (`<catalog>.<schema>.*`).
    """
    t0 = time.monotonic()
    cfg = obtener_config_databricks(exigir_activo=True)
    datos = extraer_resumen_operativo_supabase()
    ns = f"{cfg.catalog}.{cfg.schema}"

    ejecutar_sql_databricks(
        f"CREATE SCHEMA IF NOT EXISTS {ns}",
        config=cfg,
        timeout_override=max(cfg.timeout, 75.0),
    )

    snap = datos['snapshot_ejecutivo']
    especificaciones: List[Tuple[str, str, str, Tuple[str, ...], List[str]]] = [
        (
            'snapshot_ejecutivo',
            f"{ns}.snapshot_ejecutivo",
            f"""
            CREATE OR REPLACE TABLE {ns}.snapshot_ejecutivo (
                total_peticiones BIGINT,
                peticiones_duplicadas BIGINT,
                peticiones_vigentes BIGINT,
                casos_atendidos BIGINT,
                peticiones_pendientes BIGINT,
                alertas_duplicados_pendientes BIGINT,
                total_atenciones BIGINT,
                total_consultas_clinicas BIGINT,
                total_animales_activos BIGINT,
                total_esterilizados BIGINT,
                publicaciones_adopcion_activas BIGINT,
                solicitudes_adopcion_pendientes BIGINT,
                sedes_activas BIGINT,
                lotes_vencidos BIGINT,
                lotes_proximos_vencer BIGINT,
                stock_total_unidades BIGINT,
                fecha_corte_utc TIMESTAMP
            )
            """,
            (
                'total_peticiones',
                'peticiones_duplicadas',
                'peticiones_vigentes',
                'casos_atendidos',
                'peticiones_pendientes',
                'alertas_duplicados_pendientes',
                'total_atenciones',
                'total_consultas_clinicas',
                'total_animales_activos',
                'total_esterilizados',
                'publicaciones_adopcion_activas',
                'solicitudes_adopcion_pendientes',
                'sedes_activas',
                'lotes_vencidos',
                'lotes_proximos_vencer',
                'stock_total_unidades',
                'fecha_corte_utc',
            ),
            [
                f"({_sql_int(snap['total_peticiones'])}, {_sql_int(snap['peticiones_duplicadas'])}, "
                f"{_sql_int(snap['peticiones_vigentes'])}, {_sql_int(snap['casos_atendidos'])}, "
                f"{_sql_int(snap['peticiones_pendientes'])}, {_sql_int(snap['alertas_duplicados_pendientes'])}, "
                f"{_sql_int(snap['total_atenciones'])}, {_sql_int(snap['total_consultas_clinicas'])}, "
                f"{_sql_int(snap['total_animales_activos'])}, {_sql_int(snap['total_esterilizados'])}, "
                f"{_sql_int(snap['publicaciones_adopcion_activas'])}, {_sql_int(snap['solicitudes_adopcion_pendientes'])}, "
                f"{_sql_int(snap['sedes_activas'])}, {_sql_int(snap['lotes_vencidos'])}, "
                f"{_sql_int(snap['lotes_proximos_vencer'])}, {_sql_int(snap['stock_total_unidades'])}, "
                f"{_sql_timestamp(snap['fecha_corte_utc'])})"
            ],
        ),
        (
            'peticiones_diario',
            f"{ns}.peticiones_diario",
            f"""
            CREATE OR REPLACE TABLE {ns}.peticiones_diario (
                fecha DATE,
                estado STRING,
                tipo STRING,
                prioridad STRING,
                total BIGINT
            )
            """,
            ('fecha', 'estado', 'tipo', 'prioridad', 'total'),
            [
                f"({_sql_date(r['fecha'])}, {_sql_str(r['estado'])}, {_sql_str(r['tipo'])}, "
                f"{_sql_str(r['prioridad'])}, {_sql_int(r['total'])})"
                for r in datos['peticiones_diario']
            ],
        ),
        (
            'peticiones_tiempos_resolucion',
            f"{ns}.peticiones_tiempos_resolucion",
            f"""
            CREATE OR REPLACE TABLE {ns}.peticiones_tiempos_resolucion (
                fecha DATE,
                tipo STRING,
                estado STRING,
                prioridad STRING,
                es_atendida BOOLEAN,
                es_duplicada BOOLEAN,
                horas_hasta_asignacion DOUBLE,
                horas_hasta_visita DOUBLE
            )
            """,
            (
                'fecha',
                'tipo',
                'estado',
                'prioridad',
                'es_atendida',
                'es_duplicada',
                'horas_hasta_asignacion',
                'horas_hasta_visita',
            ),
            [
                f"({_sql_date(r['fecha'])}, {_sql_str(r['tipo'])}, {_sql_str(r['estado'])}, "
                f"{_sql_str(r['prioridad'])}, {_sql_bool(r['es_atendida'])}, {_sql_bool(r['es_duplicada'])}, "
                f"{_sql_float_nullable(r['horas_hasta_asignacion'])}, {_sql_float_nullable(r['horas_hasta_visita'])})"
                for r in datos['peticiones_tiempos_resolucion']
            ],
        ),
        (
            'peticiones_territorio',
            f"{ns}.peticiones_territorio",
            f"""
            CREATE OR REPLACE TABLE {ns}.peticiones_territorio (
                fecha DATE,
                zona_barrio STRING,
                sede STRING,
                tipo STRING,
                total_peticiones BIGINT,
                casos_atendidos BIGINT,
                horas_respuesta_promedio DOUBLE
            )
            """,
            (
                'fecha',
                'zona_barrio',
                'sede',
                'tipo',
                'total_peticiones',
                'casos_atendidos',
                'horas_respuesta_promedio',
            ),
            [
                f"({_sql_date(r['fecha'])}, {_sql_str(r['zona_barrio'])}, {_sql_str(r['sede'])}, "
                f"{_sql_str(r['tipo'])}, {_sql_int(r['total_peticiones'])}, {_sql_int(r['casos_atendidos'])}, "
                f"{_sql_float_nullable(r['horas_respuesta_promedio'])})"
                for r in datos['peticiones_territorio']
            ],
        ),
        (
            'atenciones_diario',
            f"{ns}.atenciones_diario",
            f"""
            CREATE OR REPLACE TABLE {ns}.atenciones_diario (
                fecha DATE,
                estado STRING,
                sede STRING,
                total_atenciones BIGINT,
                animales_unicos BIGINT
            )
            """,
            ('fecha', 'estado', 'sede', 'total_atenciones', 'animales_unicos'),
            [
                f"({_sql_date(r['fecha'])}, {_sql_str(r['estado'])}, {_sql_str(r['sede'])}, "
                f"{_sql_int(r['total_atenciones'])}, {_sql_int(r['animales_unicos'])})"
                for r in datos['atenciones_diario']
            ],
        ),
        (
            'consultas_diario',
            f"{ns}.consultas_diario",
            f"""
            CREATE OR REPLACE TABLE {ns}.consultas_diario (
                fecha DATE,
                especie STRING,
                ingresa_cba BOOLEAN,
                total_consultas BIGINT,
                animales_unicos BIGINT
            )
            """,
            ('fecha', 'especie', 'ingresa_cba', 'total_consultas', 'animales_unicos'),
            [
                f"({_sql_date(r['fecha'])}, {_sql_str(r['especie'])}, {_sql_bool(r['ingresa_cba'])}, "
                f"{_sql_int(r['total_consultas'])}, {_sql_int(r['animales_unicos'])})"
                for r in datos['consultas_diario']
            ],
        ),
        (
            'adopciones_resumen',
            f"{ns}.adopciones_resumen",
            f"""
            CREATE OR REPLACE TABLE {ns}.adopciones_resumen (
                estado STRING,
                total_publicaciones BIGINT,
                total_solicitudes BIGINT
            )
            """,
            ('estado', 'total_publicaciones', 'total_solicitudes'),
            [
                f"({_sql_str(r['estado'])}, {_sql_int(r['total_publicaciones'])}, {_sql_int(r['total_solicitudes'])})"
                for r in datos['adopciones_resumen']
            ],
        ),
        (
            'animales_especie',
            f"{ns}.animales_especie",
            f"""
            CREATE OR REPLACE TABLE {ns}.animales_especie (
                especie STRING,
                total_activos BIGINT,
                esterilizados BIGINT,
                disponibles_adopcion BIGINT
            )
            """,
            ('especie', 'total_activos', 'esterilizados', 'disponibles_adopcion'),
            [
                f"({_sql_str(r['especie'])}, {_sql_int(r['total_activos'])}, "
                f"{_sql_int(r['esterilizados'])}, {_sql_int(r['disponibles_adopcion'])})"
                for r in datos['animales_especie']
            ],
        ),
        (
            'inventario_resumen',
            f"{ns}.inventario_resumen",
            f"""
            CREATE OR REPLACE TABLE {ns}.inventario_resumen (
                estado_vencimiento STRING,
                total_lotes BIGINT,
                unidades_totales BIGINT
            )
            """,
            ('estado_vencimiento', 'total_lotes', 'unidades_totales'),
            [
                f"({_sql_str(r['estado_vencimiento'])}, {_sql_int(r['total_lotes'])}, {_sql_int(r['unidades_totales'])})"
                for r in datos['inventario_resumen']
            ],
        ),
        (
            'inventario_medicamentos_stock',
            f"{ns}.inventario_medicamentos_stock",
            f"""
            CREATE OR REPLACE TABLE {ns}.inventario_medicamentos_stock (
                id_medicamento BIGINT,
                nombre_medicamento STRING,
                tipo STRING,
                stock_bodega BIGINT,
                stock_kit BIGINT,
                stock_total BIGINT,
                lotes_vencidos BIGINT,
                lotes_proximos_vencer BIGINT,
                dias_min_vencimiento BIGINT
            )
            """,
            (
                'id_medicamento',
                'nombre_medicamento',
                'tipo',
                'stock_bodega',
                'stock_kit',
                'stock_total',
                'lotes_vencidos',
                'lotes_proximos_vencer',
                'dias_min_vencimiento',
            ),
            [
                f"({_sql_int(r['id_medicamento'])}, {_sql_str(r['nombre_medicamento'])}, {_sql_str(r['tipo'])}, "
                f"{_sql_int(r['stock_bodega'])}, {_sql_int(r['stock_kit'])}, {_sql_int(r['stock_total'])}, "
                f"{_sql_int(r['lotes_vencidos'])}, {_sql_int(r['lotes_proximos_vencer'])}, "
                f"{_sql_int_nullable(r['dias_min_vencimiento'])})"
                for r in datos['inventario_medicamentos_stock']
            ],
        ),
        (
            'inventario_consumo_diario',
            f"{ns}.inventario_consumo_diario",
            f"""
            CREATE OR REPLACE TABLE {ns}.inventario_consumo_diario (
                fecha DATE,
                id_medicamento BIGINT,
                nombre_medicamento STRING,
                unidades_consumidas_clinica BIGINT,
                unidades_retiradas_gestor BIGINT,
                unidades_asignadas_kit BIGINT,
                unidades_compradas BIGINT
            )
            """,
            (
                'fecha',
                'id_medicamento',
                'nombre_medicamento',
                'unidades_consumidas_clinica',
                'unidades_retiradas_gestor',
                'unidades_asignadas_kit',
                'unidades_compradas',
            ),
            [
                f"({_sql_date(r['fecha'])}, {_sql_int(r['id_medicamento'])}, {_sql_str(r['nombre_medicamento'])}, "
                f"{_sql_int(r['unidades_consumidas_clinica'])}, {_sql_int(r['unidades_retiradas_gestor'])}, "
                f"{_sql_int(r['unidades_asignadas_kit'])}, {_sql_int(r['unidades_compradas'])})"
                for r in datos['inventario_consumo_diario']
            ],
        ),
    ]

    tablas_conteo: Dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        futuros = {
            executor.submit(
                _recrear_e_insertar_tabla,
                fqn,
                ddl,
                cols,
                filas,
                config=cfg,
            ): nombre
            for nombre, fqn, ddl, cols, filas in especificaciones
        }
        for futuro in as_completed(futuros):
            nombre_tabla = futuros[futuro]
            tablas_conteo[nombre_tabla] = futuro.result()

    # Invalidación de caché versionada (segura ante filtros y múltiples workers)
    nueva_version = int(time.time() * 1000)
    cache.set(_CACHE_KEY_VERSION, nueva_version, timeout=86400)
    cache.delete(_CACHE_KEY_RESUMEN)

    duracion_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        'Sincronización Databricks completada en %s (%d ms): %s',
        ns,
        duracion_ms,
        tablas_conteo,
    )

    return {
        'sincronizado': True,
        'catalog': cfg.catalog,
        'schema': cfg.schema,
        'warehouse_id': cfg.warehouse_id,
        'fecha_corte_utc': snap['fecha_corte_utc'].isoformat(),
        'duracion_ms': duracion_ms,
        'tablas': tablas_conteo,
    }


def _cache_key_con_filtros(filtros: Dict[str, Any]) -> str:
    ver = cache.get(_CACHE_KEY_VERSION) or 1
    if filtros['dias'] == 30 and filtros['horizonte'] == 15 and not filtros['tipo'] and not filtros['especie'] and ver == 1:
        return _CACHE_KEY_RESUMEN
    firma = hashlib.sha256(f"{filtros['tipo']}|{filtros['especie']}".encode('utf-8')).hexdigest()[:12]
    return f"{_CACHE_KEY_RESUMEN}:v{ver}:d{filtros['dias']}:h{filtros['horizonte']}:f{firma}"


def _respuesta_vacia_databricks(
    cfg: Optional[DatabricksConfig],
    *,
    mensaje: str,
    filtros: Dict[str, Any],
    fuente: str = 'supabase_fallback',
    latencia_ms: int = 0,
    warehouse_iniciando: bool = False,
) -> Dict[str, Any]:
    activo = bool(cfg.activo) if cfg is not None else bool(getattr(settings, 'DATABRICKS_ACTIVO', False))
    configurado = bool(cfg and cfg.host and cfg.warehouse_id and cfg.token)
    catalog = cfg.catalog if cfg else str(getattr(settings, 'DATABRICKS_CATALOG', 'workspace') or 'workspace')
    schema = cfg.schema if cfg else str(getattr(settings, 'DATABRICKS_SCHEMA', 'vetericano') or 'vetericano')
    return {
        'fuente': fuente,
        'origen_consulta': f"Respaldo directo PostgreSQL/Supabase ({catalog}.{schema} no disponible)",
        'databricks_activo': activo,
        'configurado': configurado,
        'activo': activo,
        'sincronizado': False,
        'desde_cache': False,
        'warehouse_iniciando': warehouse_iniciando,
        'latencia_ms': latencia_ms,
        'mensaje': mensaje,
        'warehouse_id': cfg.warehouse_id if cfg else '',
        'catalog': catalog,
        'schema': schema,
        'embed_url': cfg.embed_url if cfg else '',
        'ultima_sincronizacion': None,
        'ultima_sincronizacion_utc': None,
        'filtros_aplicados': filtros,
        'catalogos_filtro': {'tipos_peticion': [], 'especies': []},
        'kpis': {
            'total_peticiones': 0,
            'peticiones_duplicadas': 0,
            'peticiones_vigentes': 0,
            'casos_atendidos': 0,
            'peticiones_pendientes': 0,
            'alertas_duplicados_pendientes': 0,
            'tasa_resolucion_pct': 0.0,
            'peticiones_ventana': 0,
            'peticiones_vigentes_ventana': 0,
            'casos_atendidos_ventana': 0,
            'peticiones_pendientes_ventana': 0,
            'total_atenciones': 0,
            'total_consultas_clinicas': 0,
            'total_animales_activos': 0,
            'total_esterilizados': 0,
            'animales_filtrados': 0,
            'esterilizados_filtrados': 0,
            'disponibles_adopcion_filtrados': 0,
            'publicaciones_adopcion_activas': 0,
            'solicitudes_adopcion_pendientes': 0,
            'sedes_activas': 0,
            'lotes_vencidos': 0,
            'lotes_proximos_vencer': 0,
            'stock_total_unidades': 0,
            'stock_bodega_unidades': 0,
            'stock_kit_unidades': 0,
            'total_insumos_monitoreados': 0,
            'insumos_agotados': 0,
            'insumos_en_alerta': 0,
            'consumo_total_periodo': 0,
            'rotacion_kit_periodo': 0,
        },
        'peticiones_por_estado': [],
        'peticiones_por_tipo': [],
        'peticiones_tendencia_diaria': [],
        'atenciones_por_sede': [],
        'atenciones_tendencia_diaria': [],
        'adopciones_resumen': [],
        'animales_por_especie': [],
        'inventario_por_estado': [],
        'proyecciones': {
            'demanda_peticiones': {
                'horizonte_dias': filtros['horizonte'],
                'pendiente_diaria': 0.0,
                'promedio_diario_reciente': 0.0,
                'variacion_semanal_pct': 0.0,
                'total_proyectado_periodo': 0,
                'serie': [],
                'por_tipo': [],
            },
            'capacidad_clinica': {
                'tasa_resolucion_vigente_pct': 0.0,
                'horas_promedio_asignacion': None,
                'horas_mediana_asignacion': None,
                'horas_promedio_visita': None,
                'horas_mediana_visita': None,
                'consultas_periodo': 0,
                'promedio_consultas_semanal': 0.0,
                'esterilizacion_global_pct': 0.0,
                'meta_esterilizacion_pct': _META_ESTERILIZACION_PCT,
                'esterilizacion_por_especie': [],
                'tendencia_consultas': [],
                'consultas_por_especie': [],
            },
            'inventario_cobertura': [],
            'inventario_movimientos': {
                'consumo_clinica': 0,
                'retiro_gestor': 0,
                'asignado_kit': 0,
                'comprado': 0,
            },
            'analisis_territorial': [],
        },
    }


def _calcular_proyeccion_lineal_python(
    serie_diaria: List[Tuple[date, int]],
    *,
    horizonte: int,
) -> Tuple[List[Dict[str, Any]], float, float, float, int]:
    """Calcula media móvil de 7d, regresión lineal y proyección en respaldo Supabase."""
    if not serie_diaria:
        return [], 0.0, 0.0, 0.0, 0

    mapa = {f: int(v) for f, v in serie_diaria}
    f_min = min(mapa.keys())
    f_max = max(mapa.keys())
    num_dias = max(1, (f_max - f_min).days + 1)
    calendario = [f_min + timedelta(days=i) for i in range(num_dias)]
    valores = [mapa.get(d, 0) for d in calendario]

    n = len(valores)
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(valores) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    slope = (sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, valores)) / denom) if denom > 0 else 0.0
    intercept = mean_y - slope * mean_x
    varianza = sum((y - mean_y) ** 2 for y in valores) / n
    desv = math.sqrt(varianza)

    ult_7 = sum(valores[-7:]) if n >= 7 else sum(valores)
    prev_7 = sum(valores[-14:-7]) if n >= 14 else 0
    var_sem_pct = round(((ult_7 - prev_7) / prev_7) * 100.0, 1) if prev_7 > 0 else 0.0
    prom_reciente = round(sum(valores[-7:]) / min(7, n), 2)

    serie: List[Dict[str, Any]] = []
    for idx, fecha_d in enumerate(calendario):
        ventana = valores[max(0, idx - 6):idx + 1]
        mm7 = round(sum(ventana) / len(ventana), 2)
        serie.append({
            'fecha': fecha_d.isoformat(),
            'real': valores[idx],
            'media_movil_7d': mm7,
            'proyectado': None,
            'banda_superior': None,
            'banda_inferior': None,
            'es_proyeccion': False,
        })

    total_proy = 0
    for step in range(1, horizonte + 1):
        step_damped = (1.0 - (0.90 ** step)) / 0.10
        idx_f = (n - 1) + step_damped
        pred = max(0.0, round(intercept + slope * idx_f, 2))
        total_proy += int(round(pred))
        f_fut = f_max + timedelta(days=step)
        serie.append({
            'fecha': f_fut.isoformat(),
            'real': None,
            'media_movil_7d': None,
            'proyectado': pred,
            'banda_superior': round(pred + desv, 2),
            'banda_inferior': max(0.0, round(pred - desv, 2)),
            'es_proyeccion': True,
        })

    return serie, round(slope, 3), prom_reciente, var_sem_pct, total_proy


def _formatear_respaldo_supabase(
    cfg: Optional[DatabricksConfig],
    *,
    mensaje: str,
    filtros: Dict[str, Any],
    t0: Optional[float] = None,
    warehouse_iniciando: bool = False,
) -> Dict[str, Any]:
    """
    Construye la respuesta analítica completa usando los agregados directos de Supabase
    con exactamente el mismo contrato JSON que devuelve Databricks SQL Warehouse.
    """
    inicio = t0 if t0 is not None else time.monotonic()
    try:
        datos = extraer_resumen_operativo_supabase()
    except Exception as exc:
        logger.warning('No fue posible generar respaldo analítico desde Supabase: %s', exc)
        return _respuesta_vacia_databricks(
            cfg,
            mensaje=mensaje,
            filtros=filtros,
            fuente='supabase_fallback',
            latencia_ms=int((time.monotonic() - inicio) * 1000),
            warehouse_iniciando=warehouse_iniciando,
        )

    snap = datos['snapshot_ejecutivo']
    fecha_corte = snap['fecha_corte_utc']
    hoy = fecha_corte.date() if isinstance(fecha_corte, datetime) else datetime.now(dt_timezone.utc).date()
    fecha_limite = hoy - timedelta(days=filtros['dias'] - 1)

    tipos_disponibles = sorted({str(r['tipo']) for r in datos['peticiones_diario'] if r.get('tipo')})
    especies_disponibles = sorted(
        {str(r['especie']) for r in datos['animales_especie'] if r.get('especie')}
        | {str(r['especie']) for r in datos['consultas_diario'] if r.get('especie')}
    )

    peticiones_filtradas = [
        r for r in datos['peticiones_diario']
        if r.get('fecha') is not None
        and (r['fecha'] >= fecha_limite)
        and (not filtros['tipo'] or str(r['tipo']).lower() == filtros['tipo'].lower())
    ]

    por_estado: Dict[str, int] = {}
    por_tipo: Dict[str, int] = {}
    tendencia_pet_map: Dict[date, int] = {}
    por_tipo_fecha: Dict[str, Dict[date, int]] = {}
    for row in peticiones_filtradas:
        total = int(row.get('total') or 0)
        estado = str(row.get('estado') or 'Sin estado')
        tipo = str(row.get('tipo') or 'Sin tipo')
        f_date = row['fecha'] if isinstance(row['fecha'], date) else date.fromisoformat(_fecha_iso(row['fecha']))
        por_estado[estado] = por_estado.get(estado, 0) + total
        por_tipo[tipo] = por_tipo.get(tipo, 0) + total
        tendencia_pet_map[f_date] = tendencia_pet_map.get(f_date, 0) + total
        por_tipo_fecha.setdefault(tipo, {})[f_date] = por_tipo_fecha.get(tipo, {}).get(f_date, 0) + total

    peticiones_por_estado = [
        {'estado': k, 'total': v}
        for k, v in sorted(por_estado.items(), key=lambda par: (-par[1], par[0]))
    ]
    peticiones_por_tipo = [
        {'tipo': k, 'total': v}
        for k, v in sorted(por_tipo.items(), key=lambda par: (-par[1], par[0]))[:10]
    ]
    peticiones_tendencia = [
        {'fecha': k.isoformat(), 'total': tendencia_pet_map[k]}
        for k in sorted(tendencia_pet_map.keys())[-30:]
    ]

    serie_demanda, slope, prom_reciente, var_sem_pct, total_proy = _calcular_proyeccion_lineal_python(
        sorted(tendencia_pet_map.items()),
        horizonte=filtros['horizonte'],
    )

    demanda_por_tipo: List[Dict[str, Any]] = []
    for tipo_nom, f_map in sorted(por_tipo_fecha.items(), key=lambda par: -sum(par[1].values())):
        _, s_t, prom_t, var_t, proy_t = _calcular_proyeccion_lineal_python(
            sorted(f_map.items()),
            horizonte=filtros['horizonte'],
        )
        demanda_por_tipo.append({
            'tipo': tipo_nom,
            'total_periodo': sum(f_map.values()),
            'promedio_diario': prom_t,
            'tendencia_diaria': s_t,
            'variacion_semanal_pct': var_t,
            'proyectado_periodo': proy_t,
        })

    # Tiempos de resolución reales
    tiempos_filtrados = [
        r for r in datos['peticiones_tiempos_resolucion']
        if r['fecha'] >= fecha_limite
        and (not filtros['tipo'] or r['tipo'].lower() == filtros['tipo'].lower())
    ]
    horas_asig_vals = sorted([r['horas_hasta_asignacion'] for r in tiempos_filtrados if r['horas_hasta_asignacion'] is not None])
    horas_vis_vals = sorted([r['horas_hasta_visita'] for r in tiempos_filtrados if r['horas_hasta_visita'] is not None])
    vigentes_fil = sum(1 for r in tiempos_filtrados if not r['es_duplicada'])
    atendidas_fil = sum(1 for r in tiempos_filtrados if r['es_atendida'])

    def _media(vals: List[float]) -> Optional[float]:
        return round(sum(vals) / len(vals), 2) if vals else None

    def _mediana(vals: List[float]) -> Optional[float]:
        if not vals:
            return None
        mid = len(vals) // 2
        if len(vals) % 2 == 1:
            return round(vals[mid], 2)
        return round((vals[mid - 1] + vals[mid]) / 2.0, 2)

    # Consultas clínicas y atenciones por sede
    consultas_filtradas = [
        r for r in datos['consultas_diario']
        if r['fecha'] >= fecha_limite
        and (not filtros['especie'] or r['especie'].lower() == filtros['especie'].lower())
    ]
    consultas_por_dia: Dict[date, int] = {}
    consultas_esp_map: Dict[str, Dict[str, int]] = {}
    for r in consultas_filtradas:
        tot_c = int(r['total_consultas'] or 0)
        esp_c = str(r.get('especie') or 'Sin especie')
        consultas_por_dia[r['fecha']] = consultas_por_dia.get(r['fecha'], 0) + tot_c
        acc_c = consultas_esp_map.setdefault(
            esp_c,
            {'especie': esp_c, 'total_consultas': 0, 'ingresos_cba': 0, 'animales_unicos': 0},
        )
        acc_c['total_consultas'] += tot_c
        if r.get('ingresa_cba'):
            acc_c['ingresos_cba'] += tot_c
        acc_c['animales_unicos'] += int(r.get('animales_unicos') or 0)
    consultas_por_especie = sorted(
        consultas_esp_map.values(),
        key=lambda x: (-x['total_consultas'], x['especie']),
    )
    tendencia_consultas = [
        {'fecha': k.isoformat(), 'total_consultas': consultas_por_dia[k]}
        for k in sorted(consultas_por_dia.keys())
    ]
    total_consultas_periodo = sum(consultas_por_dia.values())
    semanas_ventana = max(1.0, filtros['dias'] / 7.0)

    por_sede: Dict[str, Dict[str, int]] = {}
    tendencia_ate_map: Dict[str, int] = {}
    for row in datos['atenciones_diario']:
        sede = str(row.get('sede') or 'CBA Popayán (Sede Única)')
        total_ate = int(row.get('total_atenciones') or 0)
        unicos = int(row.get('animales_unicos') or 0)
        fecha = _fecha_iso(row.get('fecha'))
        actual = por_sede.setdefault(sede, {'total_atenciones': 0, 'animales_unicos': 0})
        actual['total_atenciones'] += total_ate
        actual['animales_unicos'] += unicos
        tendencia_ate_map[fecha] = tendencia_ate_map.get(fecha, 0) + total_ate

    atenciones_por_sede = [
        {
            'sede': k,
            'total_atenciones': v['total_atenciones'],
            'animales_unicos': v['animales_unicos'],
        }
        for k, v in sorted(por_sede.items(), key=lambda par: (-par[1]['total_atenciones'], par[0]))
    ]
    atenciones_tendencia = [
        {'fecha': k, 'total_atenciones': tendencia_ate_map[k]}
        for k in sorted(tendencia_ate_map.keys())[-30:]
    ]

    animales_especie_fil = [
        r for r in datos['animales_especie']
        if not filtros['especie'] or str(r['especie']).lower() == filtros['especie'].lower()
    ]
    ester_por_especie = []
    tot_anim_fil = sum(int(r['total_activos'] or 0) for r in animales_especie_fil)
    tot_ester_fil = sum(int(r['esterilizados'] or 0) for r in animales_especie_fil)
    for r in animales_especie_fil:
        act = int(r['total_activos'] or 0)
        est = int(r['esterilizados'] or 0)
        pct = round((est / act) * 100.0, 1) if act > 0 else 0.0
        faltan_meta = max(0, math.ceil((act * (_META_ESTERILIZACION_PCT / 100.0)) - est))
        ester_por_especie.append({
            'especie': r['especie'],
            'total_activos': act,
            'esterilizados': est,
            'porcentaje_actual': pct,
            'faltantes_para_meta': faltan_meta,
            'disponibles_adopcion': int(r['disponibles_adopcion'] or 0),
        })

    # Inventario y cobertura farmacéutica
    consumo_por_med: Dict[int, Dict[str, int]] = {}
    inv_mov_resumen = {'consumo_clinica': 0, 'retiro_gestor': 0, 'asignado_kit': 0, 'comprado': 0}
    for c in datos['inventario_consumo_diario']:
        if c['fecha'] < fecha_limite:
            continue
        cons_cli = int(c.get('unidades_consumidas_clinica') or 0)
        ret_gest = int(c.get('unidades_retiradas_gestor') or 0)
        asig_kit = int(c.get('unidades_asignadas_kit') or 0)
        comp = int(c.get('unidades_compradas') or 0)
        inv_mov_resumen['consumo_clinica'] += cons_cli
        inv_mov_resumen['retiro_gestor'] += ret_gest
        inv_mov_resumen['asignado_kit'] += asig_kit
        inv_mov_resumen['comprado'] += comp
        acc = consumo_por_med.setdefault(c['id_medicamento'], {'consumo_neto': 0, 'asignado_kit': 0})
        acc['consumo_neto'] += cons_cli + ret_gest
        acc['asignado_kit'] += asig_kit

    inventario_cobertura = []
    for st in datos['inventario_medicamentos_stock']:
        med_id = st['id_medicamento']
        cons = consumo_por_med.get(med_id, {'consumo_neto': 0, 'asignado_kit': 0})
        consumo_neto = cons['consumo_neto']
        consumo_diario = round(consumo_neto / float(filtros['dias']), 2) if consumo_neto > 0 else 0.0
        stock_tot = int(st['stock_total'] or 0)
        dias_cob = round(stock_tot / consumo_diario, 1) if consumo_diario > 0 else None
        dias_venc = st.get('dias_min_vencimiento')

        if stock_tot == 0:
            riesgo = 'AGOTADO'
        elif st['lotes_vencidos'] > 0 or (dias_venc is not None and dias_venc <= 0):
            riesgo = 'VENCIDO'
        elif dias_cob is not None and dias_cob <= 15:
            riesgo = 'CRITICO'
        elif (dias_venc is not None and dias_venc <= 30) or (dias_cob is not None and dias_cob <= 30):
            riesgo = 'ALERTA'
        elif consumo_diario == 0:
            riesgo = 'SIN_CONSUMO_RECIENTE'
        else:
            riesgo = 'ESTABLE'

        inventario_cobertura.append({
            'id_medicamento': med_id,
            'nombre_medicamento': st['nombre_medicamento'],
            'tipo': st['tipo'],
            'stock_bodega': int(st['stock_bodega'] or 0),
            'stock_kit': int(st['stock_kit'] or 0),
            'stock_total': stock_tot,
            'consumo_periodo': consumo_neto,
            'rotacion_kit_periodo': cons['asignado_kit'],
            'consumo_diario_promedio': consumo_diario,
            'dias_cobertura_restantes': dias_cob,
            'dias_min_vencimiento': dias_venc,
            'riesgo_stock': riesgo,
        })

    orden_riesgo = {'AGOTADO': 0, 'VENCIDO': 1, 'CRITICO': 2, 'ALERTA': 3, 'ESTABLE': 4, 'SIN_CONSUMO_RECIENTE': 5}
    inventario_cobertura.sort(
        key=lambda x: (
            orden_riesgo.get(x['riesgo_stock'], 9),
            x['dias_cobertura_restantes'] if x['dias_cobertura_restantes'] is not None else 999999,
            x['nombre_medicamento'],
        )
    )

    # Análisis territorial
    terr_agrupado: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for t in datos['peticiones_territorio']:
        if t['fecha'] < fecha_limite:
            continue
        if filtros['tipo'] and t['tipo'].lower() != filtros['tipo'].lower():
            continue
        key = (t['zona_barrio'], t['sede'])
        acc = terr_agrupado.setdefault(
            key,
            {
                'zona_barrio': t['zona_barrio'],
                'sede': t['sede'],
                'total_peticiones': 0,
                'casos_criticos': 0,
                'casos_atendidos': 0,
                'horas_sum': 0.0,
                'horas_cnt': 0,
            },
        )
        tot = int(t['total_peticiones'] or 0)
        acc['total_peticiones'] += tot
        acc['casos_atendidos'] += int(t['casos_atendidos'] or 0)
        tipo_low = t['tipo'].lower()
        if 'herido' in tipo_low or 'maltrato' in tipo_low:
            acc['casos_criticos'] += tot
        if t['horas_respuesta_promedio'] is not None:
            acc['horas_sum'] += float(t['horas_respuesta_promedio'])
            acc['horas_cnt'] += 1

    analisis_territorial = sorted(
        [
            {
                'zona_barrio': v['zona_barrio'],
                'sede': v['sede'],
                'total_peticiones': v['total_peticiones'],
                'casos_criticos': v['casos_criticos'],
                'casos_atendidos': v['casos_atendidos'],
                'tasa_resolucion_pct': round((v['casos_atendidos'] / v['total_peticiones']) * 100.0, 1) if v['total_peticiones'] > 0 else 0.0,
                'horas_respuesta_promedio': round(v['horas_sum'] / v['horas_cnt'], 2) if v['horas_cnt'] > 0 else None,
            }
            for v in terr_agrupado.values()
        ],
        key=lambda x: (-x['total_peticiones'], x['zona_barrio']),
    )[:15]

    activo = bool(cfg.activo) if cfg is not None else bool(getattr(settings, 'DATABRICKS_ACTIVO', False))
    configurado = bool(cfg and cfg.host and cfg.warehouse_id and cfg.token)
    fecha_str = (
        fecha_corte.astimezone(dt_timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        if isinstance(fecha_corte, datetime)
        else str(fecha_corte)
    )
    fecha_iso_utc = (
        fecha_corte.astimezone(dt_timezone.utc).isoformat()
        if isinstance(fecha_corte, datetime)
        else str(fecha_corte)
    )

    tasa_global_pct = (
        round((int(snap['casos_atendidos']) / int(snap['peticiones_vigentes'])) * 100.0, 1)
        if int(snap.get('peticiones_vigentes') or 0) > 0
        else 0.0
    )
    tasa_ventana_pct = round((atendidas_fil / vigentes_fil) * 100.0, 1) if vigentes_fil > 0 else tasa_global_pct
    peticiones_ventana = sum(int(r.get('total') or 0) for r in peticiones_filtradas)
    peticiones_pendientes_ventana = max(0, vigentes_fil - atendidas_fil)
    disponibles_adopcion_fil = sum(int(r.get('disponibles_adopcion') or 0) for r in animales_especie_fil)
    stock_bodega_tot = sum(int(i.get('stock_bodega') or 0) for i in inventario_cobertura)
    stock_kit_tot = sum(int(i.get('stock_kit') or 0) for i in inventario_cobertura)
    stock_tot_calc = sum(int(i.get('stock_total') or 0) for i in inventario_cobertura)
    insumos_agotados = sum(1 for i in inventario_cobertura if i.get('riesgo_stock') == 'AGOTADO')
    insumos_en_alerta = sum(
        1 for i in inventario_cobertura
        if i.get('riesgo_stock') in ('AGOTADO', 'VENCIDO', 'CRITICO', 'ALERTA')
    )
    consumo_tot_periodo = sum(int(i.get('consumo_periodo') or 0) for i in inventario_cobertura)
    rotacion_kit_tot = sum(int(i.get('rotacion_kit_periodo') or 0) for i in inventario_cobertura)

    resultado = {
        'fuente': 'supabase_fallback',
        'origen_consulta': 'Respaldo operativo directo PostgreSQL/Supabase (ORM en vivo)',
        'databricks_activo': activo,
        'configurado': configurado,
        'activo': activo,
        'sincronizado': False,
        'desde_cache': False,
        'warehouse_iniciando': warehouse_iniciando,
        'latencia_ms': int((time.monotonic() - inicio) * 1000),
        'mensaje': mensaje,
        'warehouse_id': cfg.warehouse_id if cfg else '',
        'catalog': cfg.catalog if cfg else str(getattr(settings, 'DATABRICKS_CATALOG', 'workspace') or 'workspace'),
        'schema': cfg.schema if cfg else str(getattr(settings, 'DATABRICKS_SCHEMA', 'vetericano') or 'vetericano'),
        'embed_url': cfg.embed_url if cfg else '',
        'ultima_sincronizacion': fecha_str,
        'ultima_sincronizacion_utc': fecha_iso_utc,
        'filtros_aplicados': filtros,
        'catalogos_filtro': {
            'tipos_peticion': tipos_disponibles,
            'especies': especies_disponibles,
        },
        'kpis': {
            'total_peticiones': int(snap.get('total_peticiones') or 0),
            'peticiones_duplicadas': int(snap.get('peticiones_duplicadas') or 0),
            'peticiones_vigentes': int(snap.get('peticiones_vigentes') or 0),
            'casos_atendidos': int(snap.get('casos_atendidos') or 0),
            'peticiones_pendientes': int(snap.get('peticiones_pendientes') or 0),
            'alertas_duplicados_pendientes': int(snap.get('alertas_duplicados_pendientes') or 0),
            'tasa_resolucion_pct': tasa_global_pct,
            'peticiones_ventana': peticiones_ventana,
            'peticiones_vigentes_ventana': vigentes_fil,
            'casos_atendidos_ventana': atendidas_fil,
            'peticiones_pendientes_ventana': peticiones_pendientes_ventana,
            'total_atenciones': int(snap.get('total_atenciones') or 0),
            'total_consultas_clinicas': int(snap.get('total_consultas_clinicas') or 0),
            'total_animales_activos': int(snap.get('total_animales_activos') or 0),
            'total_esterilizados': int(snap.get('total_esterilizados') or 0),
            'animales_filtrados': tot_anim_fil,
            'esterilizados_filtrados': tot_ester_fil,
            'disponibles_adopcion_filtrados': disponibles_adopcion_fil,
            'publicaciones_adopcion_activas': int(snap.get('publicaciones_adopcion_activas') or 0),
            'solicitudes_adopcion_pendientes': int(snap.get('solicitudes_adopcion_pendientes') or 0),
            'sedes_activas': int(snap.get('sedes_activas') or 0),
            'lotes_vencidos': int(snap.get('lotes_vencidos') or 0),
            'lotes_proximos_vencer': int(snap.get('lotes_proximos_vencer') or 0),
            'stock_total_unidades': int(snap.get('stock_total_unidades') or stock_tot_calc),
            'stock_bodega_unidades': stock_bodega_tot,
            'stock_kit_unidades': stock_kit_tot,
            'total_insumos_monitoreados': len(inventario_cobertura),
            'insumos_agotados': insumos_agotados,
            'insumos_en_alerta': insumos_en_alerta,
            'consumo_total_periodo': consumo_tot_periodo,
            'rotacion_kit_periodo': rotacion_kit_tot,
        },
        'peticiones_por_estado': peticiones_por_estado,
        'peticiones_por_tipo': peticiones_por_tipo,
        'peticiones_tendencia_diaria': peticiones_tendencia,
        'atenciones_por_sede': atenciones_por_sede,
        'atenciones_tendencia_diaria': atenciones_tendencia,
        'adopciones_resumen': list(datos['adopciones_resumen']),
        'animales_por_especie': animales_especie_fil,
        'inventario_por_estado': list(datos['inventario_resumen']),
        'proyecciones': {
            'demanda_peticiones': {
                'horizonte_dias': filtros['horizonte'],
                'pendiente_diaria': slope,
                'promedio_diario_reciente': prom_reciente,
                'variacion_semanal_pct': var_sem_pct,
                'total_proyectado_periodo': total_proy,
                'serie': serie_demanda,
                'por_tipo': demanda_por_tipo,
            },
            'capacidad_clinica': {
                'tasa_resolucion_vigente_pct': tasa_ventana_pct,
                'horas_promedio_asignacion': _media(horas_asig_vals),
                'horas_mediana_asignacion': _mediana(horas_asig_vals),
                'horas_promedio_visita': _media(horas_vis_vals),
                'horas_mediana_visita': _mediana(horas_vis_vals),
                'consultas_periodo': total_consultas_periodo,
                'promedio_consultas_semanal': round(total_consultas_periodo / semanas_ventana, 1),
                'esterilizacion_global_pct': round((tot_ester_fil / tot_anim_fil) * 100.0, 1) if tot_anim_fil > 0 else 0.0,
                'meta_esterilizacion_pct': _META_ESTERILIZACION_PCT,
                'esterilizacion_por_especie': ester_por_especie,
                'tendencia_consultas': tendencia_consultas,
                'consultas_por_especie': consultas_por_especie,
            },
            'inventario_cobertura': inventario_cobertura,
            'inventario_movimientos': inv_mov_resumen,
            'analisis_territorial': analisis_territorial,
        },
    }
    ttl_respaldo = min(cfg.cache_ttl, 120) if cfg else 120
    cache.set(_cache_key_con_filtros(filtros), resultado, timeout=ttl_respaldo)
    return resultado


def _ejecutar_consultas_databricks_paralelo(
    consultas: Dict[str, str],
    *,
    config: DatabricksConfig,
) -> Dict[str, List[Dict[str, Any]]]:
    resultados: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS_DATABRICKS, max(1, len(consultas)))) as executor:
        futuros = {
            executor.submit(ejecutar_sql_databricks, sql, config=config): nombre
            for nombre, sql in consultas.items()
        }
        for futuro in as_completed(futuros):
            nombre = futuros[futuro]
            resultados[nombre] = futuro.result()
    return resultados


def obtener_analitica_databricks(
    *,
    forzar_refresco: bool = False,
    dias: Any = 30,
    horizonte: Any = 15,
    tipo: Any = '',
    especie: Any = '',
) -> Dict[str, Any]:
    """
    Consulta las métricas consolidadas y proyecciones SQL desde Databricks SQL Warehouse.
    Si Databricks está desactivado, sin configurar, sin tablas sincronizadas o
    falla en el despliegue, responde automáticamente con respaldo operativo desde Supabase.
    """
    t0 = time.monotonic()
    filtros = _normalizar_filtros(dias=dias, horizonte=horizonte, tipo=tipo, especie=especie)
    cache_key = _cache_key_con_filtros(filtros)

    try:
        cfg: Optional[DatabricksConfig] = obtener_config_databricks(exigir_activo=False)
    except DatabricksConfigError as exc:
        logger.warning('Configuración Databricks inválida en lectura; usando respaldo Supabase: %s', exc)
        if not forzar_refresco:
            en_cache = cache.get(cache_key)
            if isinstance(en_cache, dict):
                return {**en_cache, 'desde_cache': True}
        return _formatear_respaldo_supabase(
            None,
            mensaje='Configuración de Databricks incompleta o inválida en este entorno. Mostrando respaldo operativo desde Supabase.',
            filtros=filtros,
            t0=t0,
        )

    if not forzar_refresco:
        en_cache = cache.get(cache_key)
        if isinstance(en_cache, dict):
            return {**en_cache, 'desde_cache': True}

    if not cfg.activo:
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='Databricks está desactivado en este entorno (DATABRICKS_ACTIVO=False). Mostrando respaldo operativo desde Supabase.',
            filtros=filtros,
            t0=t0,
        )

    if not cfg.host or not cfg.warehouse_id or not cfg.token:
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='Faltan credenciales de Databricks en este entorno. Mostrando respaldo operativo desde Supabase.',
            filtros=filtros,
            t0=t0,
        )

    ns = f"{cfg.catalog}.{cfg.schema}"
    dias_n = filtros['dias']
    horizonte_n = filtros['horizonte']
    filtro_fecha_sql = f"fecha >= DATE_SUB(CURRENT_DATE(), {dias_n - 1})"
    tipo_sql_lit = _sql_str(filtros['tipo']) if filtros['tipo'] else ''
    filtro_tipo_sql = f" AND LOWER(tipo) = LOWER({tipo_sql_lit})" if filtros['tipo'] else ''
    filtro_tipo_p_sql = f" AND LOWER(p.tipo) = LOWER({tipo_sql_lit})" if filtros['tipo'] else ''
    filtro_esp_sql = f" AND LOWER(especie) = LOWER({_sql_str(filtros['especie'])})" if filtros['especie'] else ''
    where_pet = f"{filtro_fecha_sql}{filtro_tipo_sql}"

    try:
        filas_snap = ejecutar_sql_databricks(
            f"SELECT * FROM {ns}.snapshot_ejecutivo LIMIT 1",
            config=cfg,
        )
        if not filas_snap:
            return _formatear_respaldo_supabase(
                cfg,
                mensaje='El esquema en Databricks aún está vacío. Mostrando respaldo operativo desde Supabase.',
                filtros=filtros,
                t0=t0,
            )

        snap = filas_snap[0]

        # Consultas analíticas SQL ejecutadas en paralelo sobre Databricks SQL Warehouse
        sql_demanda_serie = f"""
        WITH rango AS (
            SELECT
                COALESCE(MIN(fecha), DATE_SUB(CURRENT_DATE(), {dias_n - 1})) AS f_min,
                COALESCE(MAX(fecha), CURRENT_DATE()) AS f_max
            FROM {ns}.peticiones_diario
            WHERE {where_pet}
        ),
        calendario AS (
            SELECT cal_t.fecha, LEAST(r.f_min, r.f_max) AS f_min, GREATEST(r.f_min, r.f_max) AS f_max
            FROM rango r
            LATERAL VIEW EXPLODE(
                SEQUENCE(LEAST(r.f_min, r.f_max), GREATEST(r.f_min, r.f_max), INTERVAL 1 DAY)
            ) cal_t AS fecha
        ),
        diario AS (
            SELECT
                c.fecha,
                c.f_min,
                c.f_max,
                DATEDIFF(c.fecha, c.f_min) AS dia_idx,
                COALESCE(SUM(p.total), 0) AS real
            FROM calendario c
            LEFT JOIN {ns}.peticiones_diario p
                ON p.fecha = c.fecha{filtro_tipo_p_sql}
            GROUP BY c.fecha, c.f_min, c.f_max
        ),
        con_ventanas AS (
            SELECT
                fecha,
                dia_idx,
                f_max,
                real,
                ROUND(AVG(CAST(real AS DOUBLE)) OVER (ORDER BY fecha ROWS BETWEEN 6 PRECEDING AND CURRENT ROW), 2) AS media_movil_7d
            FROM diario
        ),
        regresion AS (
            SELECT
                COALESCE(REGR_SLOPE(CAST(real AS DOUBLE), CAST(dia_idx AS DOUBLE)), 0.0) AS slope,
                COALESCE(REGR_INTERCEPT(CAST(real AS DOUBLE), CAST(dia_idx AS DOUBLE)), AVG(CAST(real AS DOUBLE))) AS intercept,
                COALESCE(STDDEV_POP(CAST(real AS DOUBLE)), 0.0) AS desv,
                MAX(dia_idx) AS max_idx,
                MAX(f_max) AS max_fecha
            FROM diario
        ),
        futuro AS (
            SELECT
                DATE_ADD(r.max_fecha, s.step) AS fecha,
                GREATEST(0.0, ROUND(r.intercept + r.slope * (r.max_idx + ((1.0 - POWER(0.90, s.step)) / 0.10)), 2)) AS proyectado,
                r.desv,
                r.slope
            FROM regresion r
            LATERAL VIEW EXPLODE(SEQUENCE(1, {horizonte_n})) s AS step
        )
        SELECT
            CAST(w.fecha AS STRING) AS fecha,
            CAST(w.real AS BIGINT) AS real,
            w.media_movil_7d,
            CAST(NULL AS DOUBLE) AS proyectado,
            CAST(NULL AS DOUBLE) AS banda_superior,
            CAST(NULL AS DOUBLE) AS banda_inferior,
            FALSE AS es_proyeccion,
            ROUND(reg.slope, 3) AS pendiente_diaria
        FROM con_ventanas w
        CROSS JOIN regresion reg
        UNION ALL
        SELECT
            CAST(fecha AS STRING) AS fecha,
            CAST(NULL AS BIGINT) AS real,
            CAST(NULL AS DOUBLE) AS media_movil_7d,
            proyectado,
            ROUND(proyectado + desv, 2) AS banda_superior,
            GREATEST(0.0, ROUND(proyectado - desv, 2)) AS banda_inferior,
            TRUE AS es_proyeccion,
            ROUND(slope, 3) AS pendiente_diaria
        FROM futuro
        ORDER BY fecha ASC
        """

        sql_demanda_por_tipo = f"""
        WITH base AS (
            SELECT tipo, fecha, SUM(total) AS total
            FROM {ns}.peticiones_diario
            WHERE {where_pet}
            GROUP BY tipo, fecha
        ),
        limites AS (
            SELECT COALESCE(MIN(fecha), DATE_SUB(CURRENT_DATE(), {dias_n - 1})) AS f_min,
                   COALESCE(MAX(fecha), CURRENT_DATE()) AS f_max
            FROM base
        ),
        tipos AS (
            SELECT DISTINCT tipo FROM base
        ),
        cal AS (
            SELECT t.tipo, d AS fecha, LEAST(l.f_min, l.f_max) AS f_min, GREATEST(l.f_min, l.f_max) AS f_max
            FROM tipos t
            CROSS JOIN limites l
            LATERAL VIEW EXPLODE(
                SEQUENCE(LEAST(l.f_min, l.f_max), GREATEST(l.f_min, l.f_max), INTERVAL 1 DAY)
            ) cal_t AS d
        ),
        serie AS (
            SELECT
                c.tipo,
                c.fecha,
                c.f_max,
                DATEDIFF(c.fecha, c.f_min) AS dia_idx,
                DATEDIFF(c.f_max, c.f_min) AS max_idx,
                COALESCE(b.total, 0) AS total
            FROM cal c
            LEFT JOIN base b ON b.tipo = c.tipo AND b.fecha = c.fecha
        ),
        reg AS (
            SELECT
                tipo,
                SUM(total) AS total_periodo,
                ROUND(AVG(CAST(total AS DOUBLE)), 2) AS promedio_diario,
                COALESCE(REGR_SLOPE(CAST(total AS DOUBLE), CAST(dia_idx AS DOUBLE)), 0.0) AS slope,
                COALESCE(REGR_INTERCEPT(CAST(total AS DOUBLE), CAST(dia_idx AS DOUBLE)), AVG(CAST(total AS DOUBLE))) AS intercept,
                MAX(max_idx) AS max_idx,
                SUM(CASE WHEN fecha >= DATE_SUB(f_max, 6) THEN total ELSE 0 END) AS ult_7,
                SUM(CASE WHEN fecha BETWEEN DATE_SUB(f_max, 13) AND DATE_SUB(f_max, 7) THEN total ELSE 0 END) AS prev_7
            FROM serie
            GROUP BY tipo
        ),
        pasos AS (
            SELECT EXPLODE(SEQUENCE(1, {horizonte_n})) AS step
        ),
        proy_tipo AS (
            SELECT
                r.tipo,
                CAST(ROUND(SUM(GREATEST(0.0, r.intercept + r.slope * (r.max_idx + ((1.0 - POWER(0.90, p.step)) / 0.10)))), 0) AS BIGINT) AS proyectado_periodo
            FROM reg r
            CROSS JOIN pasos p
            GROUP BY r.tipo
        )
        SELECT
            r.tipo,
            r.total_periodo,
            r.promedio_diario,
            ROUND(r.slope, 3) AS tendencia_diaria,
            CASE WHEN r.prev_7 > 0 THEN ROUND(((r.ult_7 - r.prev_7) * 100.0) / r.prev_7, 1) ELSE 0.0 END AS variacion_semanal_pct,
            COALESCE(pt.proyectado_periodo, 0) AS proyectado_periodo
        FROM reg r
        LEFT JOIN proy_tipo pt ON pt.tipo = r.tipo
        ORDER BY r.total_periodo DESC
        """

        sql_tiempos_clinica = f"""
        SELECT
            COUNT(*) AS total_registros,
            SUM(CASE WHEN NOT es_duplicada THEN 1 ELSE 0 END) AS vigentes,
            SUM(CASE WHEN es_atendida THEN 1 ELSE 0 END) AS atendidas,
            ROUND(AVG(horas_hasta_asignacion), 2) AS horas_promedio_asignacion,
            ROUND(PERCENTILE_APPROX(horas_hasta_asignacion, 0.5), 2) AS horas_mediana_asignacion,
            ROUND(AVG(horas_hasta_visita), 2) AS horas_promedio_visita,
            ROUND(PERCENTILE_APPROX(horas_hasta_visita, 0.5), 2) AS horas_mediana_visita
        FROM {ns}.peticiones_tiempos_resolucion
        WHERE {where_pet}
        """

        sql_consultas_tendencia = f"""
        SELECT CAST(fecha AS STRING) AS fecha, SUM(total_consultas) AS total_consultas
        FROM {ns}.consultas_diario
        WHERE {filtro_fecha_sql}{filtro_esp_sql}
        GROUP BY fecha
        ORDER BY fecha ASC
        """

        sql_inventario_cobertura = f"""
        WITH consumo_ventana AS (
            SELECT
                id_medicamento,
                SUM(unidades_consumidas_clinica + unidades_retiradas_gestor) AS consumo_periodo,
                SUM(unidades_asignadas_kit) AS rotacion_kit_periodo
            FROM {ns}.inventario_consumo_diario
            WHERE {filtro_fecha_sql}
            GROUP BY id_medicamento
        ),
        calc AS (
            SELECT
                s.id_medicamento,
                s.nombre_medicamento,
                s.tipo,
                s.stock_bodega,
                s.stock_kit,
                s.stock_total,
                COALESCE(c.consumo_periodo, 0) AS consumo_periodo,
                COALESCE(c.rotacion_kit_periodo, 0) AS rotacion_kit_periodo,
                ROUND(COALESCE(c.consumo_periodo, 0) / CAST({dias_n} AS DOUBLE), 2) AS consumo_diario_promedio,
                CASE
                    WHEN COALESCE(c.consumo_periodo, 0) > 0
                    THEN ROUND(s.stock_total / (COALESCE(c.consumo_periodo, 0) / CAST({dias_n} AS DOUBLE)), 1)
                    ELSE CAST(NULL AS DOUBLE)
                END AS dias_cobertura_restantes,
                s.dias_min_vencimiento,
                s.lotes_vencidos
            FROM {ns}.inventario_medicamentos_stock s
            LEFT JOIN consumo_ventana c ON c.id_medicamento = s.id_medicamento
        )
        SELECT
            id_medicamento,
            nombre_medicamento,
            tipo,
            stock_bodega,
            stock_kit,
            stock_total,
            consumo_periodo,
            rotacion_kit_periodo,
            consumo_diario_promedio,
            dias_cobertura_restantes,
            dias_min_vencimiento,
            CASE
                WHEN stock_total = 0 THEN 'AGOTADO'
                WHEN lotes_vencidos > 0 OR (dias_min_vencimiento IS NOT NULL AND dias_min_vencimiento <= 0) THEN 'VENCIDO'
                WHEN dias_cobertura_restantes IS NOT NULL AND dias_cobertura_restantes <= 15 THEN 'CRITICO'
                WHEN (dias_min_vencimiento IS NOT NULL AND dias_min_vencimiento <= 30)
                     OR (dias_cobertura_restantes IS NOT NULL AND dias_cobertura_restantes <= 30) THEN 'ALERTA'
                WHEN consumo_diario_promedio = 0 THEN 'SIN_CONSUMO_RECIENTE'
                ELSE 'ESTABLE'
            END AS riesgo_stock
        FROM calc
        ORDER BY
            CASE
                WHEN stock_total = 0 THEN 0
                WHEN lotes_vencidos > 0 OR (dias_min_vencimiento IS NOT NULL AND dias_min_vencimiento <= 0) THEN 1
                WHEN dias_cobertura_restantes IS NOT NULL AND dias_cobertura_restantes <= 15 THEN 2
                WHEN (dias_min_vencimiento IS NOT NULL AND dias_min_vencimiento <= 30)
                     OR (dias_cobertura_restantes IS NOT NULL AND dias_cobertura_restantes <= 30) THEN 3
                WHEN consumo_diario_promedio = 0 THEN 5
                ELSE 4
            END ASC,
            COALESCE(dias_cobertura_restantes, 999999.0) ASC,
            nombre_medicamento ASC
        """

        sql_territorial = f"""
        SELECT
            zona_barrio,
            sede,
            SUM(total_peticiones) AS total_peticiones,
            SUM(CASE WHEN LOWER(tipo) LIKE '%herido%' OR LOWER(tipo) LIKE '%maltrato%' THEN total_peticiones ELSE 0 END) AS casos_criticos,
            SUM(casos_atendidos) AS casos_atendidos,
            CASE WHEN SUM(total_peticiones) > 0
                 THEN ROUND((SUM(casos_atendidos) * 100.0) / SUM(total_peticiones), 1)
                 ELSE 0.0 END AS tasa_resolucion_pct,
            ROUND(AVG(horas_respuesta_promedio), 2) AS horas_respuesta_promedio
        FROM {ns}.peticiones_territorio
        WHERE {where_pet}
        GROUP BY zona_barrio, sede
        ORDER BY total_peticiones DESC, zona_barrio ASC
        LIMIT 15
        """

        lote_consultas = {
            'peticiones_por_estado': (
                f"SELECT estado, SUM(total) AS total FROM {ns}.peticiones_diario "
                f"WHERE {where_pet} GROUP BY estado ORDER BY total DESC"
            ),
            'peticiones_por_tipo': (
                f"SELECT tipo, SUM(total) AS total FROM {ns}.peticiones_diario "
                f"WHERE {where_pet} GROUP BY tipo ORDER BY total DESC LIMIT 10"
            ),
            'peticiones_tendencia': (
                f"SELECT CAST(fecha AS STRING) AS fecha, SUM(total) AS total FROM {ns}.peticiones_diario "
                f"WHERE {where_pet} GROUP BY fecha ORDER BY fecha DESC LIMIT 30"
            ),
            'tipos_catalogo': (
                f"SELECT DISTINCT tipo FROM {ns}.peticiones_diario "
                f"WHERE tipo IS NOT NULL AND TRIM(tipo) <> '' ORDER BY tipo ASC"
            ),
            'atenciones_por_sede': (
                f"SELECT sede, SUM(total_atenciones) AS total_atenciones, SUM(animales_unicos) AS animales_unicos "
                f"FROM {ns}.atenciones_diario GROUP BY sede ORDER BY total_atenciones DESC"
            ),
            'atenciones_tendencia': (
                f"SELECT CAST(fecha AS STRING) AS fecha, SUM(total_atenciones) AS total_atenciones "
                f"FROM {ns}.atenciones_diario GROUP BY fecha ORDER BY fecha DESC LIMIT 30"
            ),
            'adopciones_resumen': (
                f"SELECT estado, total_publicaciones, total_solicitudes "
                f"FROM {ns}.adopciones_resumen ORDER BY estado"
            ),
            'animales_por_especie': (
                f"SELECT especie, total_activos, esterilizados, disponibles_adopcion "
                f"FROM {ns}.animales_especie WHERE 1=1{filtro_esp_sql} ORDER BY total_activos DESC"
            ),
            'especies_catalogo': (
                f"SELECT DISTINCT especie FROM ("
                f"SELECT especie FROM {ns}.animales_especie "
                f"UNION SELECT especie FROM {ns}.consultas_diario"
                f") t WHERE especie IS NOT NULL AND TRIM(especie) <> '' ORDER BY especie ASC"
            ),
            'inventario_por_estado': (
                f"SELECT estado_vencimiento, total_lotes, unidades_totales "
                f"FROM {ns}.inventario_resumen ORDER BY estado_vencimiento"
            ),
            'consultas_por_especie': (
                f"SELECT especie, SUM(total_consultas) AS total_consultas, "
                f"SUM(CASE WHEN ingresa_cba THEN total_consultas ELSE 0 END) AS ingresos_cba, "
                f"SUM(animales_unicos) AS animales_unicos "
                f"FROM {ns}.consultas_diario "
                f"WHERE {filtro_fecha_sql}{filtro_esp_sql} "
                f"GROUP BY especie ORDER BY total_consultas DESC"
            ),
            'inventario_movimientos': (
                f"SELECT "
                f"COALESCE(SUM(unidades_consumidas_clinica), 0) AS consumo_clinica, "
                f"COALESCE(SUM(unidades_retiradas_gestor), 0) AS retiro_gestor, "
                f"COALESCE(SUM(unidades_asignadas_kit), 0) AS asignado_kit, "
                f"COALESCE(SUM(unidades_compradas), 0) AS comprado "
                f"FROM {ns}.inventario_consumo_diario "
                f"WHERE {filtro_fecha_sql}"
            ),
            'demanda_serie': sql_demanda_serie,
            'demanda_por_tipo': sql_demanda_por_tipo,
            'tiempos_clinica': sql_tiempos_clinica,
            'consultas_tendencia': sql_consultas_tendencia,
            'inventario_cobertura': sql_inventario_cobertura,
            'analisis_territorial': sql_territorial,
        }

        res_sql = _ejecutar_consultas_databricks_paralelo(lote_consultas, config=cfg)

        peticiones_tendencia = list(res_sql['peticiones_tendencia'])
        peticiones_tendencia.reverse()
        atenciones_tendencia = list(res_sql['atenciones_tendencia'])
        atenciones_tendencia.reverse()

        demanda_serie_raw = res_sql['demanda_serie']
        pendiente_diaria = float(demanda_serie_raw[0].get('pendiente_diaria') or 0.0) if demanda_serie_raw else 0.0
        reales_vals = [int(r.get('real') or 0) for r in demanda_serie_raw if not r.get('es_proyeccion')]
        proy_vals = [float(r.get('proyectado') or 0.0) for r in demanda_serie_raw if r.get('es_proyeccion')]
        ult_7 = sum(reales_vals[-7:]) if len(reales_vals) >= 7 else sum(reales_vals)
        prev_7 = sum(reales_vals[-14:-7]) if len(reales_vals) >= 14 else 0
        var_semanal_pct = round(((ult_7 - prev_7) / prev_7) * 100.0, 1) if prev_7 > 0 else 0.0
        prom_reciente = round(sum(reales_vals[-7:]) / min(7, max(1, len(reales_vals))), 2) if reales_vals else 0.0
        total_proyectado_periodo = int(round(sum(proy_vals)))

        serie_demanda = [
            {
                'fecha': r.get('fecha'),
                'real': r.get('real'),
                'media_movil_7d': r.get('media_movil_7d'),
                'proyectado': r.get('proyectado'),
                'banda_superior': r.get('banda_superior'),
                'banda_inferior': r.get('banda_inferior'),
                'es_proyeccion': bool(r.get('es_proyeccion')),
            }
            for r in demanda_serie_raw
        ]

        tiempos_row = res_sql['tiempos_clinica'][0] if res_sql['tiempos_clinica'] else {}
        vigentes_ven = int(tiempos_row.get('vigentes') or 0)
        atendidas_ven = int(tiempos_row.get('atendidas') or 0)
        total_pet_snap = int(snap.get('total_peticiones') or 0)
        pet_dup_snap = int(snap.get('peticiones_duplicadas') or 0)
        pet_vig_snap = int(snap.get('peticiones_vigentes') or max(0, total_pet_snap - pet_dup_snap))
        casos_at_snap = int(snap.get('casos_atendidos') or 0)
        tasa_global_pct = round((casos_at_snap / pet_vig_snap) * 100.0, 1) if pet_vig_snap > 0 else 0.0
        tasa_ventana_pct = round((atendidas_ven / vigentes_ven) * 100.0, 1) if vigentes_ven > 0 else tasa_global_pct

        consultas_tendencia = res_sql['consultas_tendencia']
        consultas_periodo = sum(int(c.get('total_consultas') or 0) for c in consultas_tendencia)
        consultas_por_especie = res_sql.get('consultas_por_especie') or []
        semanas_ventana = max(1.0, dias_n / 7.0)

        animales_por_especie = res_sql['animales_por_especie']
        ester_por_especie = []
        tot_anim_fil = sum(int(a.get('total_activos') or 0) for a in animales_por_especie)
        tot_ester_fil = sum(int(a.get('esterilizados') or 0) for a in animales_por_especie)
        disponibles_adopcion_fil = sum(int(a.get('disponibles_adopcion') or 0) for a in animales_por_especie)
        for a in animales_por_especie:
            act = int(a.get('total_activos') or 0)
            est = int(a.get('esterilizados') or 0)
            pct = round((est / act) * 100.0, 1) if act > 0 else 0.0
            faltan = max(0, math.ceil((act * (_META_ESTERILIZACION_PCT / 100.0)) - est))
            ester_por_especie.append({
                'especie': a.get('especie'),
                'total_activos': act,
                'esterilizados': est,
                'porcentaje_actual': pct,
                'faltantes_para_meta': faltan,
                'disponibles_adopcion': int(a.get('disponibles_adopcion') or 0),
            })

        inventario_cobertura = res_sql['inventario_cobertura']
        stock_bodega_tot = sum(int(i.get('stock_bodega') or 0) for i in inventario_cobertura)
        stock_kit_tot = sum(int(i.get('stock_kit') or 0) for i in inventario_cobertura)
        stock_tot_calc = sum(int(i.get('stock_total') or 0) for i in inventario_cobertura)
        insumos_agotados = sum(1 for i in inventario_cobertura if i.get('riesgo_stock') == 'AGOTADO')
        insumos_en_alerta = sum(
            1 for i in inventario_cobertura
            if i.get('riesgo_stock') in ('AGOTADO', 'VENCIDO', 'CRITICO', 'ALERTA')
        )
        consumo_tot_periodo = sum(int(i.get('consumo_periodo') or 0) for i in inventario_cobertura)
        rotacion_kit_tot = sum(int(i.get('rotacion_kit_periodo') or 0) for i in inventario_cobertura)
        inv_mov_rows = res_sql.get('inventario_movimientos') or []
        inv_mov_row = inv_mov_rows[0] if inv_mov_rows else {}
        inv_mov_resumen = {
            'consumo_clinica': int(inv_mov_row.get('consumo_clinica') or 0),
            'retiro_gestor': int(inv_mov_row.get('retiro_gestor') or 0),
            'asignado_kit': int(inv_mov_row.get('asignado_kit') or rotacion_kit_tot),
            'comprado': int(inv_mov_row.get('comprado') or 0),
        }
        peticiones_ventana = sum(int(e.get('total') or 0) for e in res_sql['peticiones_por_estado'])
        peticiones_pendientes_ventana = max(0, vigentes_ven - atendidas_ven)

    except DatabricksWarehouseStartingError as exc:
        logger.info('Databricks SQL Warehouse iniciando en consulta; usando respaldo Supabase: %s', exc)
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='El SQL Warehouse de Databricks está despertando (inicio en frío). Mientras termina de iniciar, mostramos datos reales en vivo desde Supabase; pulsa Actualizar en unos segundos.',
            filtros=filtros,
            t0=t0,
            warehouse_iniciando=True,
        )
    except DatabricksQueryError as exc:
        if _es_error_tabla_no_encontrada(exc):
            return _formatear_respaldo_supabase(
                cfg,
                mensaje='Las tablas analíticas de Databricks requieren sincronización inicial o actualización de esquema. Mostrando respaldo operativo desde Supabase.',
                filtros=filtros,
                t0=t0,
            )
        logger.warning('Fallo consultando Databricks SQL Warehouse; usando respaldo Supabase: %s', exc)
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='No fue posible consultar Databricks en este momento; mostrando respaldo operativo desde Supabase.',
            filtros=filtros,
            t0=t0,
        )

    fecha_corte_str = snap.get('fecha_corte_utc')
    resultado = {
        'fuente': 'databricks',
        'origen_consulta': f"Databricks SQL Warehouse ({ns} · {cfg.warehouse_id})",
        'databricks_activo': True,
        'configurado': True,
        'activo': True,
        'sincronizado': True,
        'desde_cache': False,
        'warehouse_iniciando': False,
        'latencia_ms': int((time.monotonic() - t0) * 1000),
        'mensaje': f'Métricas y proyecciones SQL calculadas en Databricks ({ns}).',
        'warehouse_id': cfg.warehouse_id,
        'catalog': cfg.catalog,
        'schema': cfg.schema,
        'embed_url': cfg.embed_url,
        'ultima_sincronizacion': fecha_corte_str,
        'ultima_sincronizacion_utc': fecha_corte_str,
        'filtros_aplicados': filtros,
        'catalogos_filtro': {
            'tipos_peticion': [r.get('tipo') for r in res_sql['tipos_catalogo'] if r.get('tipo')],
            'especies': [r.get('especie') for r in res_sql['especies_catalogo'] if r.get('especie')],
        },
        'kpis': {
            'total_peticiones': total_pet_snap,
            'peticiones_duplicadas': pet_dup_snap,
            'peticiones_vigentes': pet_vig_snap,
            'casos_atendidos': casos_at_snap,
            'peticiones_pendientes': int(snap.get('peticiones_pendientes') or 0),
            'alertas_duplicados_pendientes': int(snap.get('alertas_duplicados_pendientes') or 0),
            'tasa_resolucion_pct': tasa_global_pct,
            'peticiones_ventana': peticiones_ventana,
            'peticiones_vigentes_ventana': vigentes_ven,
            'casos_atendidos_ventana': atendidas_ven,
            'peticiones_pendientes_ventana': peticiones_pendientes_ventana,
            'total_atenciones': int(snap.get('total_atenciones') or 0),
            'total_consultas_clinicas': int(snap.get('total_consultas_clinicas') or consultas_periodo),
            'total_animales_activos': int(snap.get('total_animales_activos') or 0),
            'total_esterilizados': int(snap.get('total_esterilizados') if snap.get('total_esterilizados') is not None else tot_ester_fil),
            'animales_filtrados': tot_anim_fil,
            'esterilizados_filtrados': tot_ester_fil,
            'disponibles_adopcion_filtrados': disponibles_adopcion_fil,
            'publicaciones_adopcion_activas': int(snap.get('publicaciones_adopcion_activas') or 0),
            'solicitudes_adopcion_pendientes': int(snap.get('solicitudes_adopcion_pendientes') or 0),
            'sedes_activas': int(snap.get('sedes_activas') or 0),
            'lotes_vencidos': int(snap.get('lotes_vencidos') or 0),
            'lotes_proximos_vencer': int(snap.get('lotes_proximos_vencer') or 0),
            'stock_total_unidades': int(snap.get('stock_total_unidades') or stock_tot_calc),
            'stock_bodega_unidades': stock_bodega_tot,
            'stock_kit_unidades': stock_kit_tot,
            'total_insumos_monitoreados': len(inventario_cobertura),
            'insumos_agotados': insumos_agotados,
            'insumos_en_alerta': insumos_en_alerta,
            'consumo_total_periodo': consumo_tot_periodo,
            'rotacion_kit_periodo': rotacion_kit_tot,
        },
        'peticiones_por_estado': res_sql['peticiones_por_estado'],
        'peticiones_por_tipo': res_sql['peticiones_por_tipo'],
        'peticiones_tendencia_diaria': peticiones_tendencia,
        'atenciones_por_sede': res_sql['atenciones_por_sede'],
        'atenciones_tendencia_diaria': atenciones_tendencia,
        'adopciones_resumen': res_sql['adopciones_resumen'],
        'animales_por_especie': animales_por_especie,
        'inventario_por_estado': res_sql['inventario_por_estado'],
        'proyecciones': {
            'demanda_peticiones': {
                'horizonte_dias': horizonte_n,
                'pendiente_diaria': pendiente_diaria,
                'promedio_diario_reciente': prom_reciente,
                'variacion_semanal_pct': var_semanal_pct,
                'total_proyectado_periodo': total_proyectado_periodo,
                'serie': serie_demanda,
                'por_tipo': res_sql['demanda_por_tipo'],
            },
            'capacidad_clinica': {
                'tasa_resolucion_vigente_pct': tasa_ventana_pct,
                'horas_promedio_asignacion': tiempos_row.get('horas_promedio_asignacion'),
                'horas_mediana_asignacion': tiempos_row.get('horas_mediana_asignacion'),
                'horas_promedio_visita': tiempos_row.get('horas_promedio_visita'),
                'horas_mediana_visita': tiempos_row.get('horas_mediana_visita'),
                'consultas_periodo': consultas_periodo,
                'promedio_consultas_semanal': round(consultas_periodo / semanas_ventana, 1),
                'esterilizacion_global_pct': round((tot_ester_fil / tot_anim_fil) * 100.0, 1) if tot_anim_fil > 0 else 0.0,
                'meta_esterilizacion_pct': _META_ESTERILIZACION_PCT,
                'esterilizacion_por_especie': ester_por_especie,
                'tendencia_consultas': consultas_tendencia,
                'consultas_por_especie': consultas_por_especie,
            },
            'inventario_cobertura': inventario_cobertura,
            'inventario_movimientos': inv_mov_resumen,
            'analisis_territorial': res_sql['analisis_territorial'],
        },
    }
    cache.set(cache_key, resultado, timeout=cfg.cache_ttl)
    return resultado
