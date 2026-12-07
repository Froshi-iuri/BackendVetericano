"""
Servicio aislado de analítica institucional con Databricks SQL Warehouse (Free Edition).

Flujo compatible con Databricks Free Edition:
1. Lectura agregada y sin PII desde Supabase (Django ORM en modo lectura).
2. Sincronización hacia tablas Delta en Databricks mediante SQL Statement Execution API
   (evita conexiones salientes bloqueadas desde Databricks hacia Supabase).
3. Consulta de KPIs y series agregadas desde el Serverless Starter Warehouse con
   caché en Django para cuidar la cuota diaria y latencia de arranque en frío.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone as dt_timezone
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence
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
_CACHE_KEY_RESUMEN = 'databricks:analitica:resumen:v1'
_BATCH_INSERT_SIZE = 200
_POLL_INTERVAL_SEGUNDOS = 0.75


class DatabricksConfigError(RuntimeError):
    """Error de configuración faltante o insegura para Databricks."""


class DatabricksQueryError(RuntimeError):
    """Error al ejecutar o consultar sentencias SQL en Databricks."""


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
    texto = str(valor).replace('\x00', '').replace('\r', ' ').replace('\n', ' ').strip()
    if not texto:
        return default
    return texto[:max_len]


def _sql_str(valor: Any, *, max_len: int = 160, default: str = 'Sin especificar') -> str:
    texto = _limpiar_texto_sql(valor, max_len=max_len, default=default)
    escapado = texto.replace('\\', '\\\\').replace("'", "''")
    return f"'{escapado}'"


def _sql_int(valor: Any, default: int = 0) -> str:
    try:
        return str(int(valor if valor is not None else default))
    except (TypeError, ValueError):
        return str(default)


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


def ejecutar_sql_databricks(
    statement: str,
    *,
    config: Optional[DatabricksConfig] = None,
) -> List[Dict[str, Any]]:
    """
    Ejecuta una sentencia SQL en Databricks SQL Warehouse mediante la
    SQL Statement Execution API (/api/2.0/sql/statements) sin exponer credenciales.
    """
    cfg = config or obtener_config_databricks(exigir_activo=True)
    headers = {
        'Authorization': f'Bearer {cfg.token}',
        'Content-Type': 'application/json',
    }
    url_base = f'{cfg.host}/api/2.0/sql/statements'
    wait_sec = max(5, min(50, int(cfg.timeout)))
    cuerpo = {
        'warehouse_id': cfg.warehouse_id,
        'statement': statement,
        'wait_timeout': f'{wait_sec}s',
        'on_wait_timeout': 'CONTINUE',
        'disposition': 'INLINE',
        'format': 'JSON_ARRAY',
    }

    try:
        resp = requests.request(
            'POST',
            url_base,
            json=cuerpo,
            headers=headers,
            timeout=cfg.timeout + 5.0,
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
        raise DatabricksQueryError(
            f'Databricks rechazó la consulta (HTTP {resp.status_code}): {detalle[:240]}'
        )

    data = resp.json()
    statement_id = data.get('statement_id')
    estado = ((data.get('status') or {}).get('state') or '').upper()
    inicio = time.monotonic()

    while estado in ('PENDING', 'RUNNING'):
        if not statement_id:
            raise DatabricksQueryError('Databricks no devolvió statement_id para seguimiento.')
        if (time.monotonic() - inicio) > cfg.timeout:
            raise DatabricksQueryError(
                'La consulta en Databricks excedió el tiempo máximo de espera configurado.'
            )
        time.sleep(_POLL_INTERVAL_SEGUNDOS)
        try:
            poll = requests.request(
                'GET',
                f'{url_base}/{statement_id}',
                headers=headers,
                timeout=cfg.timeout,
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
        raise DatabricksQueryError(f'Sentencia Databricks en estado {estado}: {err_msg[:260]}')

    return _parsear_resultado_statement(data)


def _es_error_tabla_no_encontrada(exc: Exception) -> bool:
    texto = str(exc).upper()
    return (
        'TABLE_OR_VIEW_NOT_FOUND' in texto
        or 'SCHEMA_NOT_FOUND' in texto
        or 'CANNOT BE FOUND' in texto
        or 'DOES NOT EXIST' in texto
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


def extraer_resumen_operativo_supabase() -> Dict[str, Any]:
    """
    Lee únicamente agregados estadísticos y conteos operativos desde Supabase
    (sin datos personales / PII: sin nombres, correos, teléfonos, documentos ni direcciones).
    """
    from adopciones.models import PublicacionAdopcion, SolicitudAdopcion
    from animales.models import Animal
    from clinica.models import AtencionClinica
    from inventario.models import Inventarios, VInventarioGeneralLotes
    from peticiones.models import Peticiones
    from users.models import Sede

    ahora_utc = datetime.now(dt_timezone.utc)

    # 1. Peticiones agregadas por fecha, estado, tipo y prioridad
    peticiones_qs = Peticiones.objects.all()
    total_peticiones = peticiones_qs.count()
    casos_atendidos = peticiones_qs.filter(_filtro_peticiones_atendidas()).distinct().count()
    peticiones_pendientes = max(0, total_peticiones - casos_atendidos)

    peticiones_diario = [
        {
            'fecha': fila['fecha_dia'],
            'estado': _limpiar_texto_sql(fila['id_estado__nombre'], default='Sin estado'),
            'tipo': _limpiar_texto_sql(fila['id_tipo__nombre'], default='Sin tipo'),
            'prioridad': _limpiar_texto_sql(fila['prioridad'], default='Sin prioridad'),
            'total': int(fila['total'] or 0),
        }
        for fila in peticiones_qs.annotate(fecha_dia=TruncDate('fecha'))
        .values('fecha_dia', 'id_estado__nombre', 'id_tipo__nombre', 'prioridad')
        .annotate(total=Count('id_peticion'))
        .order_by('fecha_dia')
    ]

    # 2. Atenciones clínicas agregadas por fecha, estado y sede
    atenciones_qs = AtencionClinica.objects.all()
    total_atenciones = atenciones_qs.filter(estado=AtencionClinica.ESTADO_FINALIZADA).count()

    atenciones_diario = [
        {
            'fecha': fila['fecha_dia'],
            'estado': _limpiar_texto_sql(fila['estado'], default='FINALIZADA'),
            'sede': _limpiar_texto_sql(fila['veterinario__id_sede__nombre'], default='Sin sede'),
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

    # 4. Animales activos por especie
    animales_activos_qs = Animal.objects.filter(activo=True)
    total_animales_activos = animales_activos_qs.count()
    animales_especie = [
        {
            'especie': _limpiar_texto_sql(fila['id_raza__id_especie__nombre'], default='Sin especie'),
            'total_activos': int(fila['total_activos'] or 0),
            'esterilizados': int(fila['esterilizados'] or 0),
            'disponibles_adopcion': int(fila['disponibles_adopcion'] or 0),
        }
        for fila in animales_activos_qs.values('id_raza__id_especie__nombre')
        .annotate(
            total_activos=Count('id_animal'),
            esterilizados=Count('id_animal', filter=Q(esterilizado=True)),
            disponibles_adopcion=Count('id_animal', filter=Q(disponible_adopcion=True)),
        )
        .order_by('-total_activos')
    ]

    # 5. Inventario general (vista v_inventario_general_lotes con respaldo en inventarios)
    try:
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

    lotes_vencidos = sum(
        item['total_lotes'] for item in inventario_resumen if item['estado_vencimiento'] == 'vencido'
    )
    lotes_proximos_vencer = sum(
        item['total_lotes'] for item in inventario_resumen if item['estado_vencimiento'] == 'proximo_a_vencer'
    )

    sedes_activas = Sede.objects.filter(activo=True).count()
    publicaciones_adopcion_activas = publicaciones_por_estado.get(PublicacionAdopcion.PUBLICADA, 0)
    solicitudes_adopcion_pendientes = solicitudes_por_estado.get(SolicitudAdopcion.PENDIENTE, 0)

    snapshot_ejecutivo = {
        'total_peticiones': total_peticiones,
        'casos_atendidos': casos_atendidos,
        'peticiones_pendientes': peticiones_pendientes,
        'total_atenciones': total_atenciones,
        'total_animales_activos': total_animales_activos,
        'publicaciones_adopcion_activas': publicaciones_adopcion_activas,
        'solicitudes_adopcion_pendientes': solicitudes_adopcion_pendientes,
        'sedes_activas': sedes_activas,
        'lotes_vencidos': lotes_vencidos,
        'lotes_proximos_vencer': lotes_proximos_vencer,
        'fecha_corte_utc': ahora_utc,
    }

    return {
        'snapshot_ejecutivo': snapshot_ejecutivo,
        'peticiones_diario': peticiones_diario,
        'atenciones_diario': atenciones_diario,
        'adopciones_resumen': adopciones_resumen,
        'animales_especie': animales_especie,
        'inventario_resumen': inventario_resumen,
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


def sincronizar_hacia_databricks() -> Dict[str, Any]:
    """
    Extrae agregados no sensibles desde Supabase y los sincroniza hacia
    tablas Delta en Databricks SQL Warehouse (`<catalog>.<schema>.*`).
    """
    cfg = obtener_config_databricks(exigir_activo=True)
    datos = extraer_resumen_operativo_supabase()
    ns = f"{cfg.catalog}.{cfg.schema}"

    ejecutar_sql_databricks(f"CREATE SCHEMA IF NOT EXISTS {ns}", config=cfg)

    # 1. snapshot_ejecutivo
    snap = datos['snapshot_ejecutivo']
    t_snap = f"{ns}.snapshot_ejecutivo"
    ejecutar_sql_databricks(
        f"""
        CREATE OR REPLACE TABLE {t_snap} (
            total_peticiones BIGINT,
            casos_atendidos BIGINT,
            peticiones_pendientes BIGINT,
            total_atenciones BIGINT,
            total_animales_activos BIGINT,
            publicaciones_adopcion_activas BIGINT,
            solicitudes_adopcion_pendientes BIGINT,
            sedes_activas BIGINT,
            lotes_vencidos BIGINT,
            lotes_proximos_vencer BIGINT,
            fecha_corte_utc TIMESTAMP
        )
        """.strip(),
        config=cfg,
    )
    _insertar_en_lotes(
        t_snap,
        (
            'total_peticiones',
            'casos_atendidos',
            'peticiones_pendientes',
            'total_atenciones',
            'total_animales_activos',
            'publicaciones_adopcion_activas',
            'solicitudes_adopcion_pendientes',
            'sedes_activas',
            'lotes_vencidos',
            'lotes_proximos_vencer',
            'fecha_corte_utc',
        ),
        [
            f"({_sql_int(snap['total_peticiones'])}, {_sql_int(snap['casos_atendidos'])}, "
            f"{_sql_int(snap['peticiones_pendientes'])}, {_sql_int(snap['total_atenciones'])}, "
            f"{_sql_int(snap['total_animales_activos'])}, {_sql_int(snap['publicaciones_adopcion_activas'])}, "
            f"{_sql_int(snap['solicitudes_adopcion_pendientes'])}, {_sql_int(snap['sedes_activas'])}, "
            f"{_sql_int(snap['lotes_vencidos'])}, {_sql_int(snap['lotes_proximos_vencer'])}, "
            f"{_sql_timestamp(snap['fecha_corte_utc'])})"
        ],
        config=cfg,
    )

    # 2. peticiones_diario
    t_pet = f"{ns}.peticiones_diario"
    ejecutar_sql_databricks(
        f"""
        CREATE OR REPLACE TABLE {t_pet} (
            fecha DATE,
            estado STRING,
            tipo STRING,
            prioridad STRING,
            total BIGINT
        )
        """.strip(),
        config=cfg,
    )
    filas_pet = _insertar_en_lotes(
        t_pet,
        ('fecha', 'estado', 'tipo', 'prioridad', 'total'),
        [
            f"({_sql_date(r['fecha'])}, {_sql_str(r['estado'])}, {_sql_str(r['tipo'])}, "
            f"{_sql_str(r['prioridad'])}, {_sql_int(r['total'])})"
            for r in datos['peticiones_diario']
        ],
        config=cfg,
    )

    # 3. atenciones_diario
    t_ate = f"{ns}.atenciones_diario"
    ejecutar_sql_databricks(
        f"""
        CREATE OR REPLACE TABLE {t_ate} (
            fecha DATE,
            estado STRING,
            sede STRING,
            total_atenciones BIGINT,
            animales_unicos BIGINT
        )
        """.strip(),
        config=cfg,
    )
    filas_ate = _insertar_en_lotes(
        t_ate,
        ('fecha', 'estado', 'sede', 'total_atenciones', 'animales_unicos'),
        [
            f"({_sql_date(r['fecha'])}, {_sql_str(r['estado'])}, {_sql_str(r['sede'])}, "
            f"{_sql_int(r['total_atenciones'])}, {_sql_int(r['animales_unicos'])})"
            for r in datos['atenciones_diario']
        ],
        config=cfg,
    )

    # 4. adopciones_resumen
    t_adop = f"{ns}.adopciones_resumen"
    ejecutar_sql_databricks(
        f"""
        CREATE OR REPLACE TABLE {t_adop} (
            estado STRING,
            total_publicaciones BIGINT,
            total_solicitudes BIGINT
        )
        """.strip(),
        config=cfg,
    )
    filas_adop = _insertar_en_lotes(
        t_adop,
        ('estado', 'total_publicaciones', 'total_solicitudes'),
        [
            f"({_sql_str(r['estado'])}, {_sql_int(r['total_publicaciones'])}, {_sql_int(r['total_solicitudes'])})"
            for r in datos['adopciones_resumen']
        ],
        config=cfg,
    )

    # 5. animales_especie
    t_ani = f"{ns}.animales_especie"
    ejecutar_sql_databricks(
        f"""
        CREATE OR REPLACE TABLE {t_ani} (
            especie STRING,
            total_activos BIGINT,
            esterilizados BIGINT,
            disponibles_adopcion BIGINT
        )
        """.strip(),
        config=cfg,
    )
    filas_ani = _insertar_en_lotes(
        t_ani,
        ('especie', 'total_activos', 'esterilizados', 'disponibles_adopcion'),
        [
            f"({_sql_str(r['especie'])}, {_sql_int(r['total_activos'])}, "
            f"{_sql_int(r['esterilizados'])}, {_sql_int(r['disponibles_adopcion'])})"
            for r in datos['animales_especie']
        ],
        config=cfg,
    )

    # 6. inventario_resumen
    t_inv = f"{ns}.inventario_resumen"
    ejecutar_sql_databricks(
        f"""
        CREATE OR REPLACE TABLE {t_inv} (
            estado_vencimiento STRING,
            total_lotes BIGINT,
            unidades_totales BIGINT
        )
        """.strip(),
        config=cfg,
    )
    filas_inv = _insertar_en_lotes(
        t_inv,
        ('estado_vencimiento', 'total_lotes', 'unidades_totales'),
        [
            f"({_sql_str(r['estado_vencimiento'])}, {_sql_int(r['total_lotes'])}, {_sql_int(r['unidades_totales'])})"
            for r in datos['inventario_resumen']
        ],
        config=cfg,
    )

    cache.delete(_CACHE_KEY_RESUMEN)
    logger.info(
        "Sincronización Databricks completada en %s: peticiones=%d atenciones=%d adopciones=%d especies=%d inventario=%d",
        ns,
        filas_pet,
        filas_ate,
        filas_adop,
        filas_ani,
        filas_inv,
    )

    return {
        'sincronizado': True,
        'catalog': cfg.catalog,
        'schema': cfg.schema,
        'warehouse_id': cfg.warehouse_id,
        'fecha_corte_utc': snap['fecha_corte_utc'].isoformat(),
        'tablas': {
            'snapshot_ejecutivo': 1,
            'peticiones_diario': filas_pet,
            'atenciones_diario': filas_ate,
            'adopciones_resumen': filas_adop,
            'animales_especie': filas_ani,
            'inventario_resumen': filas_inv,
        },
    }


def _respuesta_vacia_databricks(
    cfg: Optional[DatabricksConfig],
    *,
    mensaje: str,
    fuente: str = 'supabase_fallback',
) -> Dict[str, Any]:
    activo = bool(cfg.activo) if cfg is not None else bool(getattr(settings, 'DATABRICKS_ACTIVO', False))
    configurado = bool(cfg and cfg.host and cfg.warehouse_id and cfg.token)
    return {
        'fuente': fuente,
        'databricks_activo': activo,
        'configurado': configurado,
        'activo': activo,
        'sincronizado': False,
        'desde_cache': False,
        'mensaje': mensaje,
        'warehouse_id': cfg.warehouse_id if cfg else '',
        'catalog': cfg.catalog if cfg else str(getattr(settings, 'DATABRICKS_CATALOG', 'workspace') or 'workspace'),
        'schema': cfg.schema if cfg else str(getattr(settings, 'DATABRICKS_SCHEMA', 'vetericano') or 'vetericano'),
        'embed_url': cfg.embed_url if cfg else '',
        'ultima_sincronizacion': None,
        'kpis': {
            'total_peticiones': 0,
            'casos_atendidos': 0,
            'peticiones_pendientes': 0,
            'total_atenciones': 0,
            'total_animales_activos': 0,
            'publicaciones_adopcion_activas': 0,
            'solicitudes_adopcion_pendientes': 0,
            'sedes_activas': 0,
            'lotes_vencidos': 0,
            'lotes_proximos_vencer': 0,
        },
        'peticiones_por_estado': [],
        'peticiones_por_tipo': [],
        'peticiones_tendencia_diaria': [],
        'atenciones_por_sede': [],
        'atenciones_tendencia_diaria': [],
        'adopciones_resumen': [],
        'animales_por_especie': [],
        'inventario_por_estado': [],
    }


def _fecha_iso(valor: Any) -> str:
    if isinstance(valor, datetime):
        return valor.date().isoformat()
    if isinstance(valor, date):
        return valor.isoformat()
    texto = str(valor or '').strip()[:10]
    return texto or '1970-01-01'


def _formatear_respaldo_supabase(
    cfg: Optional[DatabricksConfig],
    *,
    mensaje: str,
) -> Dict[str, Any]:
    """
    Construye la respuesta analítica usando los agregados directos de Supabase
    con exactamente el mismo contrato JSON esperado por el frontend.
    """
    try:
        datos = extraer_resumen_operativo_supabase()
    except Exception as exc:
        logger.warning('No fue posible generar respaldo analítico desde Supabase: %s', exc)
        return _respuesta_vacia_databricks(cfg, mensaje=mensaje, fuente='supabase_fallback')

    snap = datos['snapshot_ejecutivo']

    por_estado: Dict[str, int] = {}
    por_tipo: Dict[str, int] = {}
    tendencia_pet_map: Dict[str, int] = {}
    for row in datos['peticiones_diario']:
        total = int(row.get('total') or 0)
        estado = str(row.get('estado') or 'Sin estado')
        tipo = str(row.get('tipo') or 'Sin tipo')
        fecha = _fecha_iso(row.get('fecha'))
        por_estado[estado] = por_estado.get(estado, 0) + total
        por_tipo[tipo] = por_tipo.get(tipo, 0) + total
        tendencia_pet_map[fecha] = tendencia_pet_map.get(fecha, 0) + total

    peticiones_por_estado = [
        {'estado': k, 'total': v}
        for k, v in sorted(por_estado.items(), key=lambda par: (-par[1], par[0]))
    ]
    peticiones_por_tipo = [
        {'tipo': k, 'total': v}
        for k, v in sorted(por_tipo.items(), key=lambda par: (-par[1], par[0]))[:10]
    ]
    peticiones_tendencia = [
        {'fecha': k, 'total': tendencia_pet_map[k]}
        for k in sorted(tendencia_pet_map.keys())[-30:]
    ]

    por_sede: Dict[str, Dict[str, int]] = {}
    tendencia_ate_map: Dict[str, int] = {}
    for row in datos['atenciones_diario']:
        sede = str(row.get('sede') or 'Sin sede')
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

    activo = bool(cfg.activo) if cfg is not None else bool(getattr(settings, 'DATABRICKS_ACTIVO', False))
    configurado = bool(cfg and cfg.host and cfg.warehouse_id and cfg.token)
    fecha_corte = snap['fecha_corte_utc']
    fecha_str = (
        fecha_corte.astimezone(dt_timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        if isinstance(fecha_corte, datetime)
        else str(fecha_corte)
    )

    resultado = {
        'fuente': 'supabase_fallback',
        'databricks_activo': activo,
        'configurado': configurado,
        'activo': activo,
        'sincronizado': False,
        'desde_cache': False,
        'mensaje': mensaje,
        'warehouse_id': cfg.warehouse_id if cfg else '',
        'catalog': cfg.catalog if cfg else str(getattr(settings, 'DATABRICKS_CATALOG', 'workspace') or 'workspace'),
        'schema': cfg.schema if cfg else str(getattr(settings, 'DATABRICKS_SCHEMA', 'vetericano') or 'vetericano'),
        'embed_url': cfg.embed_url if cfg else '',
        'ultima_sincronizacion': fecha_str,
        'kpis': {
            'total_peticiones': int(snap.get('total_peticiones') or 0),
            'casos_atendidos': int(snap.get('casos_atendidos') or 0),
            'peticiones_pendientes': int(snap.get('peticiones_pendientes') or 0),
            'total_atenciones': int(snap.get('total_atenciones') or 0),
            'total_animales_activos': int(snap.get('total_animales_activos') or 0),
            'publicaciones_adopcion_activas': int(snap.get('publicaciones_adopcion_activas') or 0),
            'solicitudes_adopcion_pendientes': int(snap.get('solicitudes_adopcion_pendientes') or 0),
            'sedes_activas': int(snap.get('sedes_activas') or 0),
            'lotes_vencidos': int(snap.get('lotes_vencidos') or 0),
            'lotes_proximos_vencer': int(snap.get('lotes_proximos_vencer') or 0),
        },
        'peticiones_por_estado': peticiones_por_estado,
        'peticiones_por_tipo': peticiones_por_tipo,
        'peticiones_tendencia_diaria': peticiones_tendencia,
        'atenciones_por_sede': atenciones_por_sede,
        'atenciones_tendencia_diaria': atenciones_tendencia,
        'adopciones_resumen': list(datos['adopciones_resumen']),
        'animales_por_especie': list(datos['animales_especie']),
        'inventario_por_estado': list(datos['inventario_resumen']),
    }
    ttl_respaldo = min(cfg.cache_ttl, 120) if cfg else 120
    cache.set(_CACHE_KEY_RESUMEN, resultado, timeout=ttl_respaldo)
    return resultado


def obtener_analitica_databricks(*, forzar_refresco: bool = False) -> Dict[str, Any]:
    """
    Consulta las métricas consolidadas desde Databricks SQL Warehouse.
    Si Databricks está desactivado, sin configurar, sin tablas sincronizadas o
    falla en el despliegue, responde automáticamente con respaldo operativo desde Supabase.
    """
    try:
        cfg: Optional[DatabricksConfig] = obtener_config_databricks(exigir_activo=False)
    except DatabricksConfigError as exc:
        logger.warning('Configuración Databricks inválida en lectura; usando respaldo Supabase: %s', exc)
        if not forzar_refresco:
            en_cache = cache.get(_CACHE_KEY_RESUMEN)
            if isinstance(en_cache, dict):
                return {**en_cache, 'desde_cache': True}
        return _formatear_respaldo_supabase(
            None,
            mensaje='Configuración de Databricks incompleta o inválida en este entorno. Mostrando respaldo operativo desde Supabase.',
        )

    if not forzar_refresco:
        en_cache = cache.get(_CACHE_KEY_RESUMEN)
        if isinstance(en_cache, dict):
            return {**en_cache, 'desde_cache': True}

    if not cfg.activo:
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='Databricks está desactivado en este entorno (DATABRICKS_ACTIVO=False). Mostrando respaldo operativo desde Supabase.',
        )

    if not cfg.host or not cfg.warehouse_id or not cfg.token:
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='Faltan credenciales de Databricks en este entorno. Mostrando respaldo operativo desde Supabase.',
        )

    ns = f"{cfg.catalog}.{cfg.schema}"
    try:
        filas_snap = ejecutar_sql_databricks(
            f"SELECT total_peticiones, casos_atendidos, peticiones_pendientes, total_atenciones, "
            f"total_animales_activos, publicaciones_adopcion_activas, solicitudes_adopcion_pendientes, "
            f"sedes_activas, lotes_vencidos, lotes_proximos_vencer, CAST(fecha_corte_utc AS STRING) AS fecha_corte_utc "
            f"FROM {ns}.snapshot_ejecutivo LIMIT 1",
            config=cfg,
        )
        if not filas_snap:
            return _formatear_respaldo_supabase(
                cfg,
                mensaje='El esquema en Databricks aún está vacío. Mostrando respaldo operativo desde Supabase.',
            )

        snap = filas_snap[0]
        peticiones_por_estado = ejecutar_sql_databricks(
            f"SELECT estado, SUM(total) AS total FROM {ns}.peticiones_diario "
            f"GROUP BY estado ORDER BY total DESC",
            config=cfg,
        )
        peticiones_por_tipo = ejecutar_sql_databricks(
            f"SELECT tipo, SUM(total) AS total FROM {ns}.peticiones_diario "
            f"GROUP BY tipo ORDER BY total DESC LIMIT 10",
            config=cfg,
        )
        peticiones_tendencia = ejecutar_sql_databricks(
            f"SELECT CAST(fecha AS STRING) AS fecha, SUM(total) AS total FROM {ns}.peticiones_diario "
            f"GROUP BY fecha ORDER BY fecha DESC LIMIT 30",
            config=cfg,
        )
        peticiones_tendencia.reverse()

        atenciones_por_sede = ejecutar_sql_databricks(
            f"SELECT sede, SUM(total_atenciones) AS total_atenciones, SUM(animales_unicos) AS animales_unicos "
            f"FROM {ns}.atenciones_diario GROUP BY sede ORDER BY total_atenciones DESC",
            config=cfg,
        )
        atenciones_tendencia = ejecutar_sql_databricks(
            f"SELECT CAST(fecha AS STRING) AS fecha, SUM(total_atenciones) AS total_atenciones "
            f"FROM {ns}.atenciones_diario GROUP BY fecha ORDER BY fecha DESC LIMIT 30",
            config=cfg,
        )
        atenciones_tendencia.reverse()

        adopciones_resumen = ejecutar_sql_databricks(
            f"SELECT estado, total_publicaciones, total_solicitudes "
            f"FROM {ns}.adopciones_resumen ORDER BY estado",
            config=cfg,
        )
        animales_por_especie = ejecutar_sql_databricks(
            f"SELECT especie, total_activos, esterilizados, disponibles_adopcion "
            f"FROM {ns}.animales_especie ORDER BY total_activos DESC",
            config=cfg,
        )
        inventario_por_estado = ejecutar_sql_databricks(
            f"SELECT estado_vencimiento, total_lotes, unidades_totales "
            f"FROM {ns}.inventario_resumen ORDER BY estado_vencimiento",
            config=cfg,
        )
    except DatabricksQueryError as exc:
        if _es_error_tabla_no_encontrada(exc):
            return _formatear_respaldo_supabase(
                cfg,
                mensaje='Aún no existen tablas sincronizadas en Databricks. Mostrando respaldo operativo desde Supabase.',
            )
        logger.warning('Fallo consultando Databricks SQL Warehouse; usando respaldo Supabase: %s', exc)
        return _formatear_respaldo_supabase(
            cfg,
            mensaje='No fue posible consultar Databricks en este momento; mostrando respaldo operativo desde Supabase.',
        )

    resultado = {
        'fuente': 'databricks',
        'databricks_activo': True,
        'configurado': True,
        'activo': True,
        'sincronizado': True,
        'desde_cache': False,
        'mensaje': 'Métricas obtenidas desde Databricks SQL Warehouse.',
        'warehouse_id': cfg.warehouse_id,
        'catalog': cfg.catalog,
        'schema': cfg.schema,
        'embed_url': cfg.embed_url,
        'ultima_sincronizacion': snap.get('fecha_corte_utc'),
        'kpis': {
            'total_peticiones': int(snap.get('total_peticiones') or 0),
            'casos_atendidos': int(snap.get('casos_atendidos') or 0),
            'peticiones_pendientes': int(snap.get('peticiones_pendientes') or 0),
            'total_atenciones': int(snap.get('total_atenciones') or 0),
            'total_animales_activos': int(snap.get('total_animales_activos') or 0),
            'publicaciones_adopcion_activas': int(snap.get('publicaciones_adopcion_activas') or 0),
            'solicitudes_adopcion_pendientes': int(snap.get('solicitudes_adopcion_pendientes') or 0),
            'sedes_activas': int(snap.get('sedes_activas') or 0),
            'lotes_vencidos': int(snap.get('lotes_vencidos') or 0),
            'lotes_proximos_vencer': int(snap.get('lotes_proximos_vencer') or 0),
        },
        'peticiones_por_estado': peticiones_por_estado,
        'peticiones_por_tipo': peticiones_por_tipo,
        'peticiones_tendencia_diaria': peticiones_tendencia,
        'atenciones_por_sede': atenciones_por_sede,
        'atenciones_tendencia_diaria': atenciones_tendencia,
        'adopciones_resumen': adopciones_resumen,
        'animales_por_especie': animales_por_especie,
        'inventario_por_estado': inventario_por_estado,
    }
    cache.set(_CACHE_KEY_RESUMEN, resultado, timeout=cfg.cache_ttl)
    return resultado
