import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from peticiones.models import PeticionPosibleDuplicado, Peticiones
from peticiones.services.alertas_duplicados_service import detectar_y_registrar_duplicados_al_iniciar
from peticiones.services.duplicados_service import extraer_fotografias_peticion
from peticiones.utils import detectar_tipo_archivo
from triaje_ia.escenarios_demo import ESCENARIO_CON_IMAGEN, ESCENARIOS_DEMO, dibujar_imagen_demo
from triaje_ia.gemini import GeminiError, analizar_con_gemini
from triaje_ia.models import TriajePeticion
from triaje_ia.services import (
    StaleTriajeCallbackError,
    TriajeNoEncontradoError,
    _clasificar_prioridad_local_reglas,
    _descargar_foto_real_sanitizada,
    _registrar_fallo_envio,
    _reemplazar_imagen_sin_metadatos_jpeg,
    coincide_con_escenario_demo,
    ejecutar_deteccion_duplicados_triaje,
    escenario_demo_autorizado,
    evaluar_privacidad_para_gemini,
    obtener_config_triaje,
    recuperar_asignaciones_sin_cupo,
    registrar_resultado_triaje,
    sanitizar_texto_pii_para_ia,
    triaje_django_activo,
)

logger = logging.getLogger(__name__)
MAX_FOTOS_GEMINI = 3


@transaction.atomic
def encolar_triaje_django(peticion, *, reintentar=False):
    if not isinstance(peticion, Peticiones):
        peticion = Peticiones.objects.filter(pk=peticion).first()
    if peticion is None:
        return {'ejecutado': False, 'motivo': 'PETICION_NO_ENCONTRADA'}

    triaje, creada = TriajePeticion.objects.select_for_update().get_or_create(
        peticion=peticion,
        defaults={'clave_idempotencia': f'triaje-pet-{peticion.pk}',
                  'prioridad_original': peticion.prioridad,
                  'max_intentos': obtener_config_triaje()['max_reintentos']},
    )
    info = {'id_triaje': triaje.pk, 'creada': creada, 'estado_envio': triaje.estado_envio}
    if creada:
        return {**info, 'ejecutado': True, 'asincrono': True}
    if not reintentar or triaje.estado_analisis == triaje.ANALISIS_COMPLETADO:
        return {**info, 'ejecutado': False, 'idempotente': True}
    if triaje.estado_analisis == triaje.ANALISIS_EN_PROCESO or (
        triaje.estado_envio == triaje.ENVIO_FALLO_TEMPORAL
        and triaje.ultimo_codigo_http == 429
        and triaje.proximo_reintento_en and triaje.proximo_reintento_en > timezone.now()
    ):
        return {**info, 'ejecutado': False, 'idempotente': True}
    triaje.estado_envio = triaje.ENVIO_PENDIENTE
    triaje.estado_analisis = triaje.ANALISIS_PENDIENTE
    triaje.intentos_envio = 0
    triaje.despacho_token = ''
    triaje.lease_expira_en = None
    triaje.proximo_reintento_en = None
    if triaje.resultado_raw.get('checkpoint_django', {}).get('causa_terminal'):
        triaje.resultado_raw.pop('checkpoint_django', None)
    triaje.save(update_fields=['estado_envio', 'estado_analisis', 'intentos_envio', 'despacho_token',
                               'lease_expira_en', 'proximo_reintento_en', 'resultado_raw', 'fecha_actualizacion'])
    return {**info, 'estado_envio': triaje.estado_envio, 'ejecutado': True, 'asincrono': True}


def _duracion_lease(cfg):
    return timedelta(seconds=max(120, cfg['lease_timeout']))


@transaction.atomic
def _reclamar_siguiente(cfg):
    ahora = timezone.now()
    vencidos = Q(proximo_reintento_en__isnull=True) | Q(proximo_reintento_en__lte=ahora)
    en_cola = Q(estado_envio__in=[TriajePeticion.ENVIO_PENDIENTE, TriajePeticion.ENVIO_FALLO_TEMPORAL]) & vencidos
    interrumpidos = Q(estado_envio=TriajePeticion.ENVIO_ENVIANDO) & (
        Q(lease_expira_en__isnull=True) | Q(lease_expira_en__lte=ahora)
    )
    n8n_sin_respuesta = Q(
        estado_envio=TriajePeticion.ENVIO_ENVIADO, estado_analisis=TriajePeticion.ANALISIS_EN_PROCESO,
    ) & (Q(enviado_en__isnull=True) | Q(enviado_en__lte=ahora - timedelta(seconds=cfg['analisis_timeout'])))
    n8n_pendiente = Q(
        estado_envio=TriajePeticion.ENVIO_ENVIADO, estado_analisis__in=[
            TriajePeticion.ANALISIS_PARCIAL, TriajePeticion.ANALISIS_FALLIDO,
        ], prioridad_sugerida__isnull=True, proximo_reintento_en__lte=ahora,
    )
    cola = (TriajePeticion.objects.filter(en_cola | interrumpidos | n8n_sin_respuesta | n8n_pendiente)
            .exclude(estado_analisis=TriajePeticion.ANALISIS_COMPLETADO)
            .order_by('fecha_actualizacion', 'pk'))
    triaje = cola.select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked).first()
    if triaje is None:
        return None

    agotado = triaje.intentos_envio >= triaje.max_intentos
    triaje.estado_envio = triaje.ENVIO_ENVIANDO
    triaje.estado_analisis = triaje.ANALISIS_EN_PROCESO
    triaje.despacho_token = f'django-{uuid.uuid4().hex}'
    if not agotado:
        triaje.intentos_envio += 1
    triaje.ultimo_intento_en = ahora
    triaje.lease_expira_en = ahora + _duracion_lease(cfg)
    triaje.proximo_reintento_en = None
    triaje.save(update_fields=['estado_envio', 'estado_analisis', 'despacho_token', 'intentos_envio',
                               'ultimo_intento_en', 'lease_expira_en', 'proximo_reintento_en', 'fecha_actualizacion'])
    return triaje, agotado


def _vigente(triaje):
    return TriajePeticion.objects.filter(
        pk=triaje.pk, despacho_token=triaje.despacho_token, estado_envio=triaje.ENVIO_ENVIANDO,
        lease_expira_en__gt=timezone.now(),
    )


def _renovar(triaje, cfg, *, verificando_duplicados=False, **cambios):
    duracion = _duracion_lease(cfg)
    if verificando_duplicados:
        duracion = max(duracion, timedelta(seconds=cfg['analisis_timeout']))
    if not _vigente(triaje).update(lease_expira_en=timezone.now() + duracion, **cambios):
        raise StaleTriajeCallbackError('El trabajador perdió el lease de triaje.')


def _resultado_local(texto, motivo, *, requiere_revision):
    prioridad, explicacion = _clasificar_prioridad_local_reglas(texto)
    return {
        'estado_analisis': TriajePeticion.ANALISIS_PARCIAL,
        'prioridad_sugerida': prioridad,
        'justificacion': f'{explicacion} {motivo}',
        'resumen_texto': texto,
        'modelo_texto_usado': 'reglas_locales',
        'resultado_raw': {'revision_humana_requerida': requiere_revision},
    }


def _aplazar_por_cuota(triaje):
    pausa = TriajePeticion.objects.filter(
        estado_envio=TriajePeticion.ENVIO_FALLO_TEMPORAL,
        despacho_token__startswith='django-', ultimo_codigo_http=429,
        proximo_reintento_en__gt=timezone.now(),
    ).order_by('-proximo_reintento_en').values_list('proximo_reintento_en', flat=True).first()
    if pausa is None:
        return False
    _vigente(triaje).update(
        estado_envio=triaje.ENVIO_PENDIENTE, estado_analisis=triaje.ANALISIS_PENDIENTE,
        intentos_envio=F('intentos_envio') - 1, lease_expira_en=None,
        proximo_reintento_en=pausa, fecha_actualizacion=timezone.now(),
    )
    return True


def _analizar(triaje, agotado, cfg):
    peticion = triaje.peticion
    texto = sanitizar_texto_pii_para_ia(peticion.descripcion)
    _, evidencias = extraer_fotografias_peticion(peticion)
    urls_fotos = [url for url in evidencias if detectar_tipo_archivo(url) == 'imagen']
    escenario = escenario_demo_autorizado(peticion, triaje)
    if not escenario and settings.TRIAJE_GEMINI_DEMOS_AUTOMATICAS and not evidencias:
        escenario = next(
            (nombre for nombre, descripcion in ESCENARIOS_DEMO.items()
             if descripcion == str(peticion.descripcion or '').strip()
             and coincide_con_escenario_demo(peticion, nombre)),
            '',
        )
    permitido, motivos = evaluar_privacidad_para_gemini(
        peticion.descripcion, texto, prueba_ficticia_autorizada=bool(escenario),
    )
    if not permitido or not texto:
        local = _resultado_local(
            texto, 'Gemini omitido por privacidad o falta de texto apto para análisis.',
            requiere_revision=not texto,
        )
        local['resultado_raw']['motivos_privacidad'] = motivos
        if urls_fotos:
            local['resumen_vision'] = 'Análisis visual externo omitido por política de privacidad.'
        return local
    if agotado:
        return _resultado_local(texto, 'Intentos de análisis agotados. Requiere revisión humana.',
                                requiere_revision=True)
    if _aplazar_por_cuota(triaje):
        return None

    fotos = []
    aviso_foto = ''
    if cfg['enviar_fotos_gemini']:
        if escenario == ESCENARIO_CON_IMAGEN:
            fotos.append(_reemplazar_imagen_sin_metadatos_jpeg(dibujar_imagen_demo()))
        elif not escenario and urls_fotos and cfg['permitir_denuncias_reales_gemini']:
            for url in urls_fotos[:MAX_FOTOS_GEMINI]:
                try:
                    fotos.append(_descargar_foto_real_sanitizada(url))
                except TriajeNoEncontradoError:
                    continue
            if len(fotos) < len(urls_fotos):
                aviso_foto = f'Fotografías analizadas: {len(fotos)} de {len(urls_fotos)}.'
    elif urls_fotos:
        aviso_foto = 'El análisis visual externo está desactivado.'
    _renovar(triaje, cfg)
    analisis = analizar_con_gemini(sanitizar_texto_pii_para_ia(ESCENARIOS_DEMO[escenario]) if escenario else texto, fotos)
    if aviso_foto:
        analisis['resumen_vision'] = f"{analisis['resumen_vision']} {aviso_foto}".strip()
    analisis['resultado_raw'] = {
        'imagen_sintetica_demo': bool(escenario == ESCENARIO_CON_IMAGEN and fotos),
        'revision_humana_requerida': bool(
            analisis['contradiccion_foto_descripcion'] or analisis['advertencias_contradiccion'],
        ),
    }
    return analisis


@transaction.atomic
def _registrar_error(triaje, cfg, mensaje, *, codigo=None, espera=0):
    vigente = _vigente(triaje).select_for_update().first()
    if vigente is None:
        return
    _registrar_fallo_envio(
        vigente, error_msg=mensaje, codigo_http=codigo, incrementar_intento=False,
        backoff_base=cfg['backoff_base'], backoff_max=cfg['backoff_max'],
    )
    if vigente.proximo_reintento_en and espera:
        vigente.proximo_reintento_en = max(vigente.proximo_reintento_en,
                                          timezone.now() + timedelta(seconds=espera))
    vigente.estado_analisis = (vigente.ANALISIS_PENDIENTE if vigente.proximo_reintento_en
                               else vigente.ANALISIS_FALLIDO)
    vigente.save(update_fields=['estado_analisis', 'proximo_reintento_en'])
    logger.warning('Triaje Django #%s intento %s: %s', vigente.pk, vigente.intentos_envio, mensaje)


def _procesar(triaje, agotado, cfg):
    analisis = triaje.resultado_raw.get('checkpoint_django')
    if not analisis:
        try:
            analisis = _analizar(triaje, agotado, cfg)
        except GeminiError as exc:
            if exc.reintentar and triaje.intentos_envio < triaje.max_intentos:
                _registrar_error(triaje, cfg, str(exc), codigo=exc.codigo, espera=exc.espera)
                return
            logger.warning('Triaje Django #%s intento %s: %s', triaje.pk, triaje.intentos_envio, exc)
            analisis = _resultado_local(
                sanitizar_texto_pii_para_ia(triaje.peticion.descripcion),
                f'{exc} Requiere revisión humana.', requiere_revision=True,
            )
            analisis['causa_terminal'] = str(exc)
            analisis['codigo_http_terminal'] = exc.codigo
        if analisis is None:
            return
        _renovar(triaje, cfg, resultado_raw={**triaje.resultado_raw, 'checkpoint_django': analisis})

    _renovar(triaje, cfg, verificando_duplicados=True)
    meta = analisis['resultado_raw'].copy()
    candidatos = []
    causa_duplicados = ''
    try:
        if agotado:
            raise RuntimeError('Se agotaron los intentos antes de confirmar los duplicados.')
        rapida = detectar_y_registrar_duplicados_al_iniciar(
            triaje.peticion, usuario_accion=triaje.peticion.responsable_id,
        )
        if rapida.error:
            raise RuntimeError('La detección por texto y GPS no terminó.')
        duplicados = ejecutar_deteccion_duplicados_triaje(triaje.peticion_id, exigir_alertas_persistidas=True)
        candidatos = duplicados['posibles_duplicados']
        meta['duplicados_meta'] = duplicados['parametros']
        if not isinstance(candidatos, list) or not meta['duplicados_meta']:
            raise ValueError('Detección sin evidencia verificable')
        candidatos = list(candidatos)
        conocidos = {c['id_peticion'] for c in candidatos}
        alertas = PeticionPosibleDuplicado.objects.filter(
            Q(peticion_menor_id=triaje.peticion_id) | Q(peticion_mayor_id=triaje.peticion_id),
            estado_revision='PENDIENTE',
        ).select_related('peticion_menor', 'peticion_mayor')
        for alerta in alertas:
            otro = (alerta.peticion_mayor if alerta.peticion_menor_id == triaje.peticion_id
                    else alerta.peticion_menor)
            if otro.pk not in conocidos:
                candidatos.append({'id_peticion': otro.pk, 'numero_radicado': otro.numero_radicado})
        if meta['duplicados_meta'].get('metodo_imagen') in ('dhash_fallback', 'dinov2_no_disponible'):
            causa_duplicados = 'DINOv2 no disponible para verificar posibles duplicados.'
    except Exception as exc:
        logger.warning('Fallo de duplicados en triaje Django #%s (%s).', triaje.pk, type(exc).__name__)
        causa_duplicados = 'No fue posible verificar posibles duplicados.'

    if causa_duplicados:
        if triaje.intentos_envio < triaje.max_intentos:
            _registrar_error(triaje, cfg, causa_duplicados)
            return
        meta.update(revision_humana_requerida=True, checkpoint_django=analisis)
        analisis = {
            **analisis, 'estado_analisis': triaje.ANALISIS_PARCIAL,
            'causa_terminal': ' '.join(filter(None, (analisis.get('causa_terminal'), causa_duplicados))),
        }

    motivo = ''
    if meta.get('revision_humana_requerida'):
        motivo = causa_duplicados or 'Asignación pendiente de revisión humana del análisis o de los duplicados.'
    elif not settings.TRIAJE_ASIGNACION_AUTOMATICA:
        motivo = 'La asignación automática está desactivada.'
    elif not cfg['max_casos_vet']:
        motivo = 'Asignación pendiente: configura un máximo válido de casos activos por veterinario.'
        meta['asignacion_espera_cupo'] = True
        logger.warning('Triaje Django #%s pendiente por falta de cupo configurado.', triaje.pk)
    elif triaje.peticion.asignado_a_id:
        motivo = 'La petición conserva el veterinario asignado.'

    resultado = registrar_resultado_triaje(triaje.peticion_id, {
        **analisis, 'resultado_raw': {**meta, 'modo': 'django'},
        'despacho_token': triaje.despacho_token, 'posibles_duplicados': candidatos,
        'justificacion_recomendacion': motivo,
    }, desde_django=True)
    logger.info('Triaje Django #%s %s; intento %s; veterinario %s.', triaje.pk, resultado.estado_analisis,
                triaje.intentos_envio, resultado.veterinario_asignado_decision_id)


def procesar_ciclo_django(*, limite=20):
    if not triaje_django_activo():
        return {'activo': False, 'procesados': 0}
    limite = max(1, min(100, int(limite)))
    cfg = obtener_config_triaje()
    if cfg['max_casos_vet']:
        recuperar_asignaciones_sin_cupo(limite)
    procesados = 0
    for _ in range(limite):
        trabajo = _reclamar_siguiente(cfg)
        if trabajo is None:
            break
        triaje, agotado = trabajo
        try:
            _procesar(triaje, agotado, cfg)
        except StaleTriajeCallbackError:
            logger.warning('Lease perdido en triaje Django #%s.', triaje.pk)
        except Exception as exc:
            logger.error('Fallo en triaje Django #%s (%s).', triaje.pk, type(exc).__name__)
            _registrar_error(triaje, cfg, 'Error interno de triaje. Contacta al equipo si persiste.')
        procesados += 1
    return {'activo': True, 'procesados': procesados}
