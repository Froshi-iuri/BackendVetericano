"""
Pruebas reales sobre PostgreSQL local aislado (test_vetericano clonada de template_vetericano_test)
del registro y conteo de atenciones clínicas por veterinario (tabla atencion_clinica).

Regla vigente: una atención se registra ÚNICAMENTE al guardar correctamente una consulta nueva,
en la misma transacción que la consulta.

Cubre:
- Abrir historia / formulario, consultar, recargar o abandonar: 0 atenciones.
- Guardar consulta nueva: +1; reintento del mismo guardado y fallback /consultas/: 0 adicional.
- Editar o reabrir consultas existentes: 0.
- Un guardado que falla dentro de la transacción no deja consulta ni atención.
- Concurrencia real multi-hilo con threading.Barrier (mismo guardado con la misma clave).
- Identidad del veterinario tomada solo de request.user; aislamiento entre veterinarios.
- Compatibilidad Android/legacy: POST /consultas/ sin clave registra su atención al guardar.
- Restricciones de PostgreSQL y estadísticas (dashboard, jurídico, super administrador) vs SQL.

NOTA: la plantilla template_vetericano_test debe contener la tabla atencion_clinica con el
esquema de clinica/migrations/0001_atencion_clinica.py vigente.
"""

from __future__ import annotations

import threading
from unittest import skipUnless
from unittest.mock import patch

from django.db import IntegrityError, connection, connections, transaction
from django.urls import Resolver404, resolve
from rest_framework import status
from rest_framework.test import APIClient

from clinica.models import AtencionClinica, Consulta, Diagnostico
from inventario.tests.base import VetericanoTestCase, VetericanoTransactionTestCase
from inventario.tests.factories import crear_animal_con_historia, crear_peticion_visita, crear_usuario
from inventario.tests.helpers import obtener_headers_jwt, payload_expediente_clinico
from peticiones.models import EstadoPeticiones
from users.models import Rol

URL_ESTADISTICAS = '/api/clinica/atenciones/estadisticas/'
URL_EXPEDIENTE = '/api/clinica/expediente-completo/'
URL_CONSULTAS = '/api/clinica/consultas/'
URL_DASHBOARD = '/api/dashboard/'
URL_JURIDICO = '/api/peticiones/dashboard-juridico/'
URL_SUPER_ADMIN = '/api/super-administrador/reportes/estadisticas/'


def _es_postgresql() -> bool:
    return connection.vendor == 'postgresql'


def _conteos_sql():
    """Conteos por veterinario leídos directamente de PostgreSQL (fuente de verdad)."""
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT id_veterinario, COUNT(*), COUNT(DISTINCT id_animal)
            FROM atencion_clinica
            WHERE estado = 'FINALIZADA'
            GROUP BY id_veterinario
            """
        )
        return {fila[0]: {'total': fila[1], 'unicos': fila[2]} for fila in cur.fetchall()}


class _BaseAtenciones:
    def _preparar(self):
        self.client = APIClient()
        self.vet1 = crear_usuario(rol_id=3, nombre='Ana', apellido='Vet', email='ana.vet.atenciones@cba.test')
        self.vet2 = crear_usuario(rol_id=3, nombre='Bruno', apellido='Vet', email='bruno.vet.atenciones@cba.test')
        self.h_vet1 = obtener_headers_jwt(self.vet1)
        self.h_vet2 = obtener_headers_jwt(self.vet2)
        self.toby, self.hc_toby = crear_animal_con_historia(nombre='Toby', sexo='Macho')
        self.luna, self.hc_luna = crear_animal_con_historia(nombre='Luna')

    def _guardar_expediente(self, headers, id_animal, clave=None, motivo='Consulta de control'):
        payload = payload_expediente_clinico(id_animal=id_animal, motivo_consulta=motivo)
        if clave:
            payload['clave_atencion'] = clave
        return self.client.post(URL_EXPEDIENTE, payload, format='json', **headers)

    def _total(self, vet):
        return AtencionClinica.objects.filter(veterinario=vet, estado=AtencionClinica.ESTADO_FINALIZADA).count()

    def _consultas(self, historia):
        return Consulta.objects.filter(id_historia=historia).count()


@skipUnless(_es_postgresql(), 'Requiere PostgreSQL local aislado')
class AtencionesEscenariosNegocioTests(_BaseAtenciones, VetericanoTestCase):

    def setUp(self):
        super().setUp()
        self._preparar()

    def test_tabla_de_escenarios_nueva_regla(self):
        resultados = []

        # Abrir historia, abrir datos del animal, recargar (solo lecturas) -> 0
        for url in (
            f'/api/clinica/historias/?id_animal={self.toby.id_animal}',
            f'/api/clinica/expediente-por-animal/{self.toby.id_animal}/',
            f'/api/clinica/expediente-por-animal/{self.toby.id_animal}/',
            f'{URL_CONSULTAS}?id_animal={self.toby.id_animal}',
            URL_EXPEDIENTE,
            URL_ESTADISTICAS,
            URL_DASHBOARD,
        ):
            r = self.client.get(url, **self.h_vet1)
            self.assertEqual(r.status_code, status.HTTP_200_OK, url)
        resultados.append(('Abrir historia / consultar / recargar', self._total(self.vet1)))
        self.assertEqual(AtencionClinica.objects.count(), 0)

        # El endpoint de apertura ya no existe: abrir un formulario no puede escribir
        with self.assertRaises(Resolver404):
            resolve('/api/clinica/atenciones/iniciar/')

        # Guardar consulta nueva -> +1
        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'k-toby-1')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        id_consulta_1 = r.data['consulta_id']
        resultados.append(('Guardar consulta nueva (Toby)', self._total(self.vet1)))
        self.assertEqual(self._total(self.vet1), 1)
        at1 = AtencionClinica.objects.get(consulta_id=id_consulta_1)
        self.assertEqual((at1.veterinario_id, at1.animal_id, at1.historia_id, at1.estado),
                         (self.vet1.id_usuario, self.toby.id_animal, self.hc_toby.id_historia, 'FINALIZADA'))

        # Reintentar el guardado ya completado y fallback /consultas/ con la misma clave -> 0 adicional
        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'k-toby-1')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['consulta_id'], id_consulta_1)
        self.assertTrue(r.data['atencion_reutilizada'])
        r = self.client.post(URL_CONSULTAS, {
            'id_historia': self.hc_toby.id_historia, 'motivo_consulta': 'Fallback', 'clave_atencion': 'k-toby-1',
        }, format='json', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['id_consulta'], id_consulta_1)
        resultados.append(('Reintentar guardado completado + fallback', self._total(self.vet1)))
        self.assertEqual(self._total(self.vet1), 1)
        self.assertEqual(self._consultas(self.hc_toby), 1)

        # Editar consulta existente (PATCH expediente y PATCH consultas) y reabrirla -> 0
        r = self.client.patch(URL_EXPEDIENTE, {
            'id_animal': self.toby.id_animal, 'diagnostico_principal': 'Otitis externa',
            'evolucion': 'Mejora clínica', 'motivo_modificacion': 'Ajuste de diagnóstico',
        }, format='json', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        r = self.client.patch(f'{URL_CONSULTAS}{id_consulta_1}/', {'pronostico': 'Favorable'}, format='json', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        r = self.client.get(f'{URL_EXPEDIENTE}{id_consulta_1}/', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        resultados.append(('Editar y reabrir consulta existente', self._total(self.vet1)))
        self.assertEqual(self._total(self.vet1), 1)

        # Otra consulta nueva para el mismo animal -> +1; consulta a Luna -> +1
        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'k-toby-2')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        resultados.append(('Guardar otra consulta nueva (Toby)', self._total(self.vet1)))
        r = self._guardar_expediente(self.h_vet1, self.luna.id_animal, 'k-luna-1')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        resultados.append(('Guardar consulta nueva (Luna)', self._total(self.vet1)))
        self.assertEqual(self._total(self.vet1), 3)

        # Otro veterinario (incluso con la misma clave) solo incrementa su propio total
        r = self._guardar_expediente(self.h_vet2, self.toby.id_animal, 'k-toby-1')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        resultados.append(('Otro veterinario guarda (vet2)', self._total(self.vet2)))
        self.assertEqual((self._total(self.vet1), self._total(self.vet2)), (3, 1))

        sql = _conteos_sql()
        self.assertEqual(sql[self.vet1.id_usuario], {'total': 3, 'unicos': 2})
        self.assertEqual(sql[self.vet2.id_usuario], {'total': 1, 'unicos': 1})
        r = self.client.get(URL_ESTADISTICAS, **self.h_vet1)
        self.assertEqual((r.data['total_atenciones_clinicas'], r.data['total_animales_unicos_atendidos']), (3, 2))
        r = self.client.get(URL_DASHBOARD, **self.h_vet2)
        self.assertEqual((r.data['total_atenciones_clinicas'], r.data['total_animales_unicos_atendidos']), (1, 1))

        print('\n[ATENCIONES] Tabla de escenarios (operación -> total):')
        for operacion, total in resultados:
            print(f'  - {operacion}: {total}')
        print(f'  - SQL directo: {sql}')

    def test_criterio_aceptacion_tres_consultas_mismo_animal(self):
        ids_consulta = []
        for i in range(1, 4):
            r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, f'acept-{i}', motivo=f'Consulta {i}')
            self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
            ids_consulta.append(r.data['consulta_id'])
        for id_c in ids_consulta:
            r = self.client.patch(f'{URL_CONSULTAS}{id_c}/', {'pronostico': 'Reservado'}, format='json', **self.h_vet1)
            self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)

        self.assertEqual(len(set(ids_consulta)), 3)
        self.assertEqual(self._consultas(self.hc_toby), 3)
        self.assertEqual(AtencionClinica.objects.filter(veterinario=self.vet1, consulta_id__in=ids_consulta).count(), 3)
        r = self.client.get(URL_DASHBOARD, **self.h_vet1)
        self.assertEqual((r.data['total_atenciones_clinicas'], r.data['total_animales_unicos_atendidos']), (3, 1))

    def test_guardado_fallido_no_deja_consulta_ni_atencion(self):
        # Falla DESPUÉS de crear la consulta y su atención, dentro de la misma transacción
        with patch.object(Diagnostico.objects, 'create', side_effect=RuntimeError('fallo simulado')):
            with self.assertRaises(RuntimeError):
                self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'k-falla')
        self.assertEqual(self._consultas(self.hc_toby), 0)
        self.assertEqual(AtencionClinica.objects.count(), 0)

        # La misma clave sigue disponible: el reintento real guarda una sola vez
        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'k-falla')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertEqual((self._consultas(self.hc_toby), self._total(self.vet1)), (1, 1))

        # Validación previa fallida (400): tampoco escribe nada
        r = self.client.post(URL_EXPEDIENTE, {'id_animal': self.luna.id_animal, 'clave_atencion': 'k-400'},
                             format='json', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AtencionClinica.objects.filter(clave_idempotencia='k-400').exists())

    def test_veterinario_no_suplantable_desde_cliente(self):
        r = self.client.post(URL_CONSULTAS, {
            'id_historia': self.hc_toby.id_historia,
            'motivo_consulta': 'Control',
            'clave_atencion': 'suplantacion',
            'id_veterinario': self.vet2.id_usuario,
            'veterinario': self.vet2.id_usuario,
            'evaluacion_sistemas': {'_veterinario_responsable': 'Bruno Suplantado', 'piel': 'Normal'},
        }, format='json', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        consulta = Consulta.objects.get(pk=r.data['id_consulta'])
        self.assertEqual(consulta.evaluacion_sistemas['_veterinario_responsable'], 'Ana')
        self.assertEqual(AtencionClinica.objects.get(consulta=consulta).veterinario_id, self.vet1.id_usuario)

        r = self.client.patch(f'{URL_CONSULTAS}{consulta.id_consulta}/', {
            'evaluacion_sistemas': {'_veterinario_responsable': 'Otro', 'piel': 'Alopecia'},
        }, format='json', **self.h_vet2)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        consulta.refresh_from_db()
        self.assertEqual(consulta.evaluacion_sistemas['_veterinario_responsable'], 'Ana')
        self.assertEqual(self._total(self.vet2), 0)

        # La clave de un veterinario no permite a otro recuperar ni reutilizar su consulta
        r = self.client.post(URL_CONSULTAS, {
            'id_historia': self.hc_toby.id_historia, 'motivo_consulta': 'Vet2', 'clave_atencion': 'suplantacion',
        }, format='json', **self.h_vet2)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertNotEqual(r.data['id_consulta'], consulta.id_consulta)
        self.assertEqual((self._total(self.vet1), self._total(self.vet2)), (1, 1))

    def test_compatibilidad_legacy_android_sin_clave(self):
        r = self.client.post(URL_CONSULTAS, {
            'id_historia': self.hc_toby.id_historia, 'prioridad': 'Media',
            'motivo_consulta': 'Atención en campo', 'anamnesis': 'Cojera',
        }, format='json', **self.h_vet2)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        for campo in ('id_consulta', 'fecha_hora', 'motivo_consulta', 'anamnesis'):
            self.assertIn(campo, r.data)
        self.assertNotIn('atencion_reutilizada', r.data)
        at = AtencionClinica.objects.get(consulta_id=r.data['id_consulta'])
        self.assertEqual((at.veterinario_id, at.animal_id), (self.vet2.id_usuario, self.toby.id_animal))
        self.assertEqual(at.clave_idempotencia, f"implicita-consulta-{r.data['id_consulta']}")

        r = self.client.post(URL_EXPEDIENTE, payload_expediente_clinico(
            animal_nuevo={'nombre': 'Max', 'especie': 'Canino', 'raza': 'Mestizo'}
        ), format='json', **self.h_vet2)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertTrue(AtencionClinica.objects.filter(consulta_id=r.data['consulta_id'], veterinario=self.vet2).exists())
        self.assertEqual(self._total(self.vet2), 2)

    def test_validaciones_y_conflictos(self):
        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'x' * 101)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'implicita-consulta-1')
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._consultas(self.hc_toby), 0)

        r = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'k-unica')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        # Misma clave para otro animal -> 409 y nada se persiste
        r = self._guardar_expediente(self.h_vet1, self.luna.id_animal, 'k-unica')
        self.assertEqual(r.status_code, status.HTTP_409_CONFLICT, r.data)
        r = self.client.post(URL_CONSULTAS, {'id_historia': self.hc_luna.id_historia, 'clave_atencion': 'k-unica'},
                             format='json', **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_409_CONFLICT, r.data)
        self.assertEqual(self._consultas(self.hc_luna), 0)
        self.assertEqual(self._total(self.vet1), 1)

    def test_permisos_existentes(self):
        juridico = crear_usuario(rol_id=2, email='juridico.atenciones@cba.test')
        peticionario = crear_usuario(rol_id=4, email='ciudadano.atenciones@cba.test')
        admin = crear_usuario(rol_id=1, email='admin.atenciones@cba.test')
        for usuario in (juridico, peticionario):
            h = obtener_headers_jwt(usuario)
            r = self._guardar_expediente(h, self.toby.id_animal, 'sin-permiso')
            self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
            r = self.client.get(URL_ESTADISTICAS, **h)
            self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        r = self.client.get(URL_ESTADISTICAS)
        self.assertIn(r.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
        r = self.client.get(URL_JURIDICO, **self.h_vet1)
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        r = self._guardar_expediente(obtener_headers_jwt(admin), self.toby.id_animal, 'admin-ok')
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(AtencionClinica.objects.filter(veterinario__in=[juridico, peticionario]).count(), 0)

    def test_restricciones_postgresql(self):
        consulta = Consulta.objects.create(id_historia=self.hc_toby, motivo_consulta='pg')
        AtencionClinica.objects.create(veterinario=self.vet1, animal=self.toby, historia=self.hc_toby,
                                       consulta=consulta, clave_idempotencia='pg-1')
        otra = Consulta.objects.create(id_historia=self.hc_toby, motivo_consulta='pg2')
        # Sin consulta no puede existir una atención (no hay estados provisionales)
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "INSERT INTO atencion_clinica (uuid_atencion, clave_idempotencia, estado, fecha_inicio, fecha_fin,"
                    " id_animal, id_consulta, id_historia, id_veterinario)"
                    " VALUES (gen_random_uuid(), 'pg-null', 'FINALIZADA', now(), now(), %s, NULL, %s, %s)",
                    [self.toby.id_animal, self.hc_toby.id_historia, self.vet1.id_usuario],
                )
        # Una consulta = una atención
        with self.assertRaises(IntegrityError), transaction.atomic():
            AtencionClinica.objects.create(veterinario=self.vet2, animal=self.toby, historia=self.hc_toby,
                                           consulta=consulta, clave_idempotencia='pg-2')
        # Misma clave del mismo veterinario
        with self.assertRaises(IntegrityError), transaction.atomic():
            AtencionClinica.objects.create(veterinario=self.vet1, animal=self.toby, historia=self.hc_toby,
                                           consulta=otra, clave_idempotencia='pg-1')
        # Estado provisional rechazado por CHECK
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("UPDATE atencion_clinica SET estado = 'INICIADA' WHERE clave_idempotencia = 'pg-1'")

    def test_estadisticas_dashboards_coinciden_con_postgresql(self):
        rol_super, _ = Rol.objects.get_or_create(id_rol=5, defaults={'nombre_rol': 'Super Administrador'})
        super_admin = crear_usuario(rol_id=rol_super.id_rol, email='super.atenciones@cba.test')
        juridico = crear_usuario(rol_id=2, email='juridico.stats@cba.test')

        for i in range(3):
            self._guardar_expediente(self.h_vet1, self.toby.id_animal, f's-toby-{i}')
        self._guardar_expediente(self.h_vet1, self.luna.id_animal, 's-luna')
        self._guardar_expediente(self.h_vet2, self.luna.id_animal, 's-vet2')
        anulada = Consulta.objects.create(id_historia=self.hc_toby, motivo_consulta='anulada')
        AtencionClinica.objects.create(veterinario=self.vet2, animal=self.toby, historia=self.hc_toby,
                                       consulta=anulada, clave_idempotencia='s-anulada',
                                       estado=AtencionClinica.ESTADO_ANULADA)

        sql = _conteos_sql()
        self.assertEqual(sql[self.vet1.id_usuario], {'total': 4, 'unicos': 2})
        self.assertEqual(sql[self.vet2.id_usuario], {'total': 1, 'unicos': 1})

        r = self.client.get(URL_JURIDICO, **obtener_headers_jwt(juridico))
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        por_vet = {v['id_veterinario']: v for v in r.data['casosVeterinarios']}
        for vet in (self.vet1, self.vet2):
            self.assertEqual(por_vet[vet.id_usuario]['total_atenciones_clinicas'], sql[vet.id_usuario]['total'])
            self.assertEqual(por_vet[vet.id_usuario]['total_animales_unicos_atendidos'], sql[vet.id_usuario]['unicos'])
            self.assertEqual(por_vet[vet.id_usuario]['total_asignados'], 0)  # peticiones: concepto separado
        self.assertEqual(r.data['atenciones_clinicas']['total_atenciones_clinicas'], 5)

        r = self.client.get(URL_SUPER_ADMIN, **obtener_headers_jwt(super_admin))
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual((r.data['total_atenciones_clinicas'], r.data['total_animales_unicos_atendidos']), (5, 2))
        self.assertEqual(r.data['casos_atendidos'], 0)
        por_vet_sa = {v['id_veterinario']: v for v in r.data['atenciones_por_veterinario']}
        for vet in (self.vet1, self.vet2):
            self.assertEqual(por_vet_sa[vet.id_usuario]['total_atenciones_clinicas'], sql[vet.id_usuario]['total'])
        r = self.client.get(f'{URL_SUPER_ADMIN}?veterinario={self.vet2.id_usuario}', **obtener_headers_jwt(super_admin))
        self.assertEqual(r.data['total_atenciones_clinicas'], 1)


@skipUnless(_es_postgresql(), 'Requiere PostgreSQL local aislado')
class DashboardJuridicoRendimientoTests(_BaseAtenciones, VetericanoTestCase):
    """Rendimiento individual del Dashboard Jurídico: nadie con asignaciones o consultas queda oculto
    y cada petición cae en un único grupo, con la misma regla global y por profesional."""

    def setUp(self):
        super().setUp()
        self._preparar()
        self.juridico = crear_usuario(rol_id=2, email='juridico.rendimiento@cba.test')
        self.vet_inactivo = crear_usuario(rol_id=3, activo=False, email='vet.inactivo@cba.test')
        self.admin = crear_usuario(rol_id=1, email='admin.rendimiento@cba.test')
        self.est_obs = EstadoPeticiones.objects.create(nombre='En observación', activo=True)
        self.est_dup = EstadoPeticiones.objects.create(nombre='Duplicada', activo=True)
        self.est_rev = EstadoPeticiones.objects.create(nombre='En revisión', activo=True)

    def test_lista_todos_los_asignados_y_clasifica_cada_peticion_una_vez(self):
        # vet1: 1 en observación, 1 en revisión, 1 atendida (id 2), 1 duplicada
        for estado in (self.est_obs.id_estado, self.est_rev.id_estado, 2, self.est_dup.id_estado):
            crear_peticion_visita(veterinario=self.vet1, estado_id=estado)
        crear_peticion_visita(veterinario=self.vet_inactivo, estado_id=1)   # 'En Proceso'
        crear_peticion_visita(veterinario=self.admin, estado_id=self.est_obs.id_estado)
        crear_peticion_visita(veterinario=None, estado_id=self.est_rev.id_estado)  # sin asignar
        # El administrador guarda una consulta: también debe verse su atención
        self._guardar_expediente(obtener_headers_jwt(self.admin), self.toby.id_animal, 'k-admin')

        r = self.client.get(URL_JURIDICO, **obtener_headers_jwt(self.juridico))
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        por_id = {v['id_veterinario']: v for v in r.data['casosVeterinarios']}

        v1 = por_id[self.vet1.id_usuario]
        self.assertEqual((v1['total_asignados'], v1['pendientes'], v1['en_proceso'], v1['finalizadas'], v1['duplicadas']),
                         (4, 1, 1, 1, 1))
        self.assertEqual(v1['pendientes'] + v1['en_proceso'] + v1['finalizadas'] + v1['duplicadas'], v1['total_asignados'])

        inactivo = por_id[self.vet_inactivo.id_usuario]
        self.assertEqual((inactivo['activo'], inactivo['es_veterinario'], inactivo['en_proceso']), (False, True, 1))
        admin = por_id[self.admin.id_usuario]
        self.assertEqual((admin['es_veterinario'], admin['en_proceso'], admin['total_atenciones_clinicas']), (False, 1, 1))
        self.assertIn(self.vet2.id_usuario, por_id)  # veterinario activo sin asignaciones sigue listado

        # Tarjeta ASIGNADOS: peticiones con profesional asignado (6 de 7)
        self.assertEqual(r.data['peticiones']['asignadas'], 6)
        self.assertEqual(r.data['peticiones']['total'], 7)
        # Global con la misma regla: observación = en proceso; duplicada aparte
        self.assertEqual(
            (r.data['peticiones']['pendientes'], r.data['peticiones']['en_proceso'], r.data['peticiones']['finalizadas']),
            (2, 3, 1),
        )
        self.assertEqual(r.data['atenciones_clinicas']['total_atenciones_clinicas'], 1)


@skipUnless(_es_postgresql(), 'Requiere PostgreSQL local aislado')
class AtencionesConcurrenciaTests(_BaseAtenciones, VetericanoTransactionTestCase):
    """Carreras reales: cada hilo usa su propia conexión PostgreSQL."""

    HILOS = 6

    def setUp(self):
        super().setUp()
        self._preparar()

    def _ejecutar_en_paralelo(self, funcion):
        barrera = threading.Barrier(self.HILOS)
        resultados, errores = [], []
        lock = threading.Lock()

        def trabajador(indice):
            try:
                barrera.wait(timeout=10)
                valor = funcion(indice)
                with lock:
                    resultados.append(valor)
            except Exception as exc:  # pragma: no cover - se reporta en la aserción
                with lock:
                    errores.append(repr(exc))
            finally:
                connections.close_all()

        hilos = [threading.Thread(target=trabajador, args=(i,)) for i in range(self.HILOS)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(timeout=30)
        return resultados, errores

    def _guardar_en_hilo(self, clave):
        cliente = APIClient()
        payload = payload_expediente_clinico(id_animal=self.toby.id_animal)
        payload['clave_atencion'] = clave
        r = cliente.post(URL_EXPEDIENTE, payload, format='json', **self.h_vet1)
        return r.status_code, r.data.get('consulta_id')

    def test_mismo_guardado_concurrente_crea_una_sola_consulta_y_atencion(self):
        resultados, errores = self._ejecutar_en_paralelo(lambda _i: self._guardar_en_hilo('carrera-guardado'))
        self.assertEqual(errores, [])
        codigos = sorted(c for c, _ in resultados)
        self.assertEqual(codigos.count(201), 1, codigos)
        self.assertEqual(codigos.count(200), self.HILOS - 1, codigos)
        self.assertEqual(len({c for _, c in resultados}), 1)
        self.assertEqual(Consulta.objects.filter(id_historia=self.hc_toby).count(), 1)
        self.assertEqual(AtencionClinica.objects.filter(veterinario=self.vet1).count(), 1)
        print(f'\n[ATENCIONES] Concurrencia guardado: códigos={codigos} -> 1 consulta, 1 atención')

    def test_guardados_distintos_concurrentes_registran_uno_cada_uno(self):
        resultados, errores = self._ejecutar_en_paralelo(lambda i: self._guardar_en_hilo(f'dist-{i}'))
        self.assertEqual(errores, [])
        self.assertTrue(all(c == 201 for c, _ in resultados), resultados)
        self.assertEqual(Consulta.objects.filter(id_historia=self.hc_toby).count(), self.HILOS)
        self.assertEqual(AtencionClinica.objects.filter(veterinario=self.vet1).count(), self.HILOS)


@skipUnless(_es_postgresql(), 'Requiere PostgreSQL local aislado')
class SuperAdminReportesFiltroVeterinarioPostgresTests(_BaseAtenciones, VetericanoTestCase):
    """
    Validación integral de CP-021 / PROD-D3 / HU-010 sobre PostgreSQL local aislado.
    Comprueba que peticiones y atenciones clínicas usen el mismo criterio de filtrado
    por veterinario (ID único, nombre, apellido y nombre completo) y cumplan CA-01..CA-08.
    """

    URL_ESTADISTICAS_SA = '/api/super-administrador/reportes/estadisticas/'
    URL_PETICIONES_SA = '/api/super-administrador/reportes/peticiones/'
    URL_ATENDIDAS_SA = '/api/super-administrador/reportes/atendidas/'

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        rol_super, _ = Rol.objects.get_or_create(id_rol=5, defaults={'nombre_rol': 'Super Administrador'})
        self.super_admin = crear_usuario(
            rol_id=rol_super.id_rol,
            nombre='Sofia',
            apellido='SuperAdmin',
            email='super.cp021@cba.test',
        )
        self.h_super = obtener_headers_jwt(self.super_admin)

        self.vet1 = crear_usuario(rol_id=3, nombre='Ana', apellido='Morales', email='ana.morales.cp021@cba.test')
        self.vet2 = crear_usuario(rol_id=3, nombre='Bruno', apellido='Salazar', email='bruno.salazar.cp021@cba.test')
        self.vet3_sin_atenciones = crear_usuario(
            rol_id=3,
            nombre='Camila',
            apellido='Rios',
            email='camila.rios.cp021@cba.test',
        )
        self.h_vet1 = obtener_headers_jwt(self.vet1)
        self.h_vet2 = obtener_headers_jwt(self.vet2)

        self.toby, self.hc_toby = crear_animal_con_historia(nombre='TobyCP021', sexo='Macho')
        self.luna, self.hc_luna = crear_animal_con_historia(nombre='LunaCP021')
        self.max_animal, self.hc_max = crear_animal_con_historia(nombre='MaxCP021', sexo='Macho')

        self.peticionario = crear_usuario(rol_id=4, nombre='Pedro', apellido='Ciudadano', email='pedro.cp021@cba.test')
        self.est_pendiente = EstadoPeticiones.objects.create(nombre='Pendiente CP021', activo=True)
        self.est_atendida = EstadoPeticiones.objects.create(nombre='Atendida CP021', activo=True)

        # Peticiones aisladas: vet1 (2: 1 atendida + 1 pendiente), vet2 (1 atendida), vet3 (1 atendida, 0 atenciones)
        from datetime import datetime
        from django.utils import timezone
        from peticiones.models import Peticiones

        self.fecha_enero = timezone.make_aware(datetime(2026, 1, 15, 10, 0, 0))
        self.fecha_febrero = timezone.make_aware(datetime(2026, 2, 20, 14, 0, 0))

        self.p_vet1_a = crear_peticion_visita(
            peticionario=self.peticionario,
            veterinario=self.vet1,
            estado_id=self.est_atendida.id_estado,
            radicado='RAD-CP021-V1A',
        )
        self.p_vet1_b = crear_peticion_visita(
            peticionario=self.peticionario,
            veterinario=self.vet1,
            estado_id=self.est_pendiente.id_estado,
            radicado='RAD-CP021-V1B',
        )
        self.p_vet2 = crear_peticion_visita(
            peticionario=self.peticionario,
            veterinario=self.vet2,
            estado_id=self.est_atendida.id_estado,
            radicado='RAD-CP021-V2',
        )
        self.p_vet3 = crear_peticion_visita(
            peticionario=self.peticionario,
            veterinario=self.vet3_sin_atenciones,
            estado_id=self.est_atendida.id_estado,
            radicado='RAD-CP021-V3',
        )

        Peticiones.objects.filter(pk=self.p_vet1_a.pk).update(fecha=self.fecha_enero)
        Peticiones.objects.filter(pk=self.p_vet1_b.pk).update(fecha=self.fecha_febrero)
        Peticiones.objects.filter(pk=self.p_vet2.pk).update(fecha=self.fecha_enero)
        Peticiones.objects.filter(pk=self.p_vet3.pk).update(fecha=self.fecha_febrero)

        # Atenciones clínicas reales:
        # vet1 -> 3 finalizadas sobre 2 animales distintos (2 en enero, 1 en febrero)
        # vet2 -> 1 finalizada en enero (+ 1 ANULADA que no debe contar)
        # vet3 -> 0 atenciones clínicas
        r1 = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'cp021-v1-1')
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED, r1.data)
        r2 = self._guardar_expediente(self.h_vet1, self.toby.id_animal, 'cp021-v1-2')
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED, r2.data)
        r3 = self._guardar_expediente(self.h_vet1, self.luna.id_animal, 'cp021-v1-3')
        self.assertEqual(r3.status_code, status.HTTP_201_CREATED, r3.data)
        r4 = self._guardar_expediente(self.h_vet2, self.max_animal.id_animal, 'cp021-v2-1')
        self.assertEqual(r4.status_code, status.HTTP_201_CREATED, r4.data)

        AtencionClinica.objects.filter(clave_idempotencia__in=['cp021-v1-1', 'cp021-v1-2', 'cp021-v2-1']).update(
            fecha_inicio=self.fecha_enero,
            fecha_fin=self.fecha_enero,
        )
        AtencionClinica.objects.filter(clave_idempotencia='cp021-v1-3').update(
            fecha_inicio=self.fecha_febrero,
            fecha_fin=self.fecha_febrero,
        )

        consulta_anulada = Consulta.objects.create(id_historia=self.hc_max, motivo_consulta='Anulada CP021')
        AtencionClinica.objects.create(
            veterinario=self.vet2,
            animal=self.max_animal,
            historia=self.hc_max,
            consulta=consulta_anulada,
            clave_idempotencia='cp021-v2-anulada',
            estado=AtencionClinica.ESTADO_ANULADA,
            fecha_inicio=self.fecha_enero,
            fecha_fin=self.fecha_enero,
        )

    def test_ca01_consulta_general_sin_filtros(self):
        """CA-01: sin filtros devuelve totales generales consistentes de peticiones y atenciones clínicas."""
        r_est = self.client.get(self.URL_ESTADISTICAS_SA, **self.h_super)
        self.assertEqual(r_est.status_code, status.HTTP_200_OK, r_est.data)
        self.assertEqual(r_est.data['total_peticiones'], 4)
        self.assertEqual(r_est.data['casos_atendidos'], 3)
        self.assertEqual(r_est.data['total_atenciones_clinicas'], 4)
        self.assertEqual(r_est.data['total_animales_unicos_atendidos'], 3)
        self.assertEqual(
            r_est.data['resumen_atenciones_clinicas'],
            {'total_atenciones_clinicas': 4, 'total_animales_unicos_atendidos': 3},
        )
        ids_atenciones = {item['id_veterinario'] for item in r_est.data['atenciones_por_veterinario']}
        self.assertEqual(ids_atenciones, {self.vet1.id_usuario, self.vet2.id_usuario})

    def test_ca02_ca03_ca04_filtro_por_veterinario_id_y_nombre_cambio_y_limpieza(self):
        """CA-02, CA-03 y CA-04: filtrar por vet1, cambiar a vet2 (por ID, nombre, apellido y nombre completo) y limpiar."""
        # CA-02: vet1 por ID, nombre, apellido, nombre completo y alias
        for query in (
            f'veterinario={self.vet1.id_usuario}',
            'veterinario=Ana',
            'veterinario=Morales',
            'veterinario=Ana%20Morales',
            f'asignado_a={self.vet1.id_usuario}',
            'id_veterinario=Ana%20Morales',
        ):
            with self.subTest(vet='vet1', query=query):
                r_est = self.client.get(f'{self.URL_ESTADISTICAS_SA}?{query}', **self.h_super)
                self.assertEqual(r_est.status_code, status.HTTP_200_OK, r_est.data)
                self.assertEqual(r_est.data['total_peticiones'], 2)
                self.assertEqual(r_est.data['casos_atendidos'], 1)
                self.assertEqual(r_est.data['total_atenciones_clinicas'], 3)
                self.assertEqual(r_est.data['total_animales_unicos_atendidos'], 2)
                self.assertEqual(
                    [v['id_veterinario'] for v in r_est.data['atenciones_por_veterinario']],
                    [self.vet1.id_usuario],
                )
                self.assertEqual(
                    [v['id_veterinario'] for v in r_est.data['por_veterinario']],
                    [self.vet1.id_usuario],
                )

                r_pet = self.client.get(f'{self.URL_PETICIONES_SA}?{query}', **self.h_super)
                self.assertEqual(r_pet.status_code, status.HTTP_200_OK)
                self.assertEqual(len(r_pet.data), 2)

                r_ate = self.client.get(f'{self.URL_ATENDIDAS_SA}?{query}', **self.h_super)
                self.assertEqual(r_ate.status_code, status.HTTP_200_OK)
                self.assertEqual(len(r_ate.data), 1)

        # CA-03: cambio de selección a vet2 (por ID y por nombre completo)
        for query in (
            f'veterinario={self.vet2.id_usuario}',
            'veterinario=Bruno',
            'veterinario=Bruno%20Salazar',
        ):
            with self.subTest(vet='vet2', query=query):
                r_est = self.client.get(f'{self.URL_ESTADISTICAS_SA}?{query}', **self.h_super)
                self.assertEqual(r_est.status_code, status.HTTP_200_OK, r_est.data)
                self.assertEqual(r_est.data['total_peticiones'], 1)
                self.assertEqual(r_est.data['casos_atendidos'], 1)
                self.assertEqual(r_est.data['total_atenciones_clinicas'], 1)
                self.assertEqual(r_est.data['total_animales_unicos_atendidos'], 1)
                self.assertEqual(
                    [v['id_veterinario'] for v in r_est.data['atenciones_por_veterinario']],
                    [self.vet2.id_usuario],
                )

        # CA-04: limpieza del filtro (sin parámetro o vacío) recupera totales generales
        for query in ('', '?veterinario='):
            r_limpio = self.client.get(f'{self.URL_ESTADISTICAS_SA}{query}', **self.h_super)
            self.assertEqual(r_limpio.status_code, status.HTTP_200_OK)
            self.assertEqual(r_limpio.data['total_peticiones'], 4)
            self.assertEqual(r_limpio.data['total_atenciones_clinicas'], 4)

    def test_ca05_veterinario_sin_atenciones_clinicas_muestra_cero(self):
        """CA-05: veterinario con peticiones pero 0 atenciones clínicas devuelve 0 y no filtra datos de otros."""
        for query in (f'veterinario={self.vet3_sin_atenciones.id_usuario}', 'veterinario=Camila', 'veterinario=Camila%20Rios'):
            with self.subTest(query=query):
                r = self.client.get(f'{self.URL_ESTADISTICAS_SA}?{query}', **self.h_super)
                self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
                self.assertEqual(r.data['total_peticiones'], 1)
                self.assertEqual(r.data['casos_atendidos'], 1)
                self.assertEqual(r.data['total_atenciones_clinicas'], 0)
                self.assertEqual(r.data['total_animales_unicos_atendidos'], 0)
                self.assertEqual(r.data['atenciones_por_veterinario'], [])
                self.assertEqual(r.data['por_veterinario'][0]['id_veterinario'], self.vet3_sin_atenciones.id_usuario)
                self.assertEqual(r.data['por_veterinario'][0]['total_atenciones_clinicas'], 0)

    def test_ca06_identificador_o_nombre_inexistente_devuelve_cero_sin_error(self):
        """CA-06: ID inexistente, negativo o nombre inexistente no devuelve datos globales ni produce error 500."""
        for query in ('veterinario=999999', 'veterinario=-5', 'veterinario=NoExisteXYZ'):
            with self.subTest(query=query):
                r_est = self.client.get(f'{self.URL_ESTADISTICAS_SA}?{query}', **self.h_super)
                self.assertEqual(r_est.status_code, status.HTTP_200_OK, r_est.data)
                self.assertEqual(r_est.data['total_peticiones'], 0)
                self.assertEqual(r_est.data['casos_atendidos'], 0)
                self.assertEqual(r_est.data['total_atenciones_clinicas'], 0)
                self.assertEqual(r_est.data['total_animales_unicos_atendidos'], 0)
                self.assertEqual(r_est.data['por_veterinario'], [])
                self.assertEqual(r_est.data['atenciones_por_veterinario'], [])

                r_ate = self.client.get(f'{self.URL_ATENDIDAS_SA}?{query}', **self.h_super)
                self.assertEqual(r_ate.status_code, status.HTTP_200_OK)
                self.assertEqual(r_ate.data, [])

    def test_ca07_seguridad_solo_super_administrador_activo(self):
        """CA-07: otros roles (1, 2, 3, 4), sin token y Super Admin inactivo reciben 401/403."""
        admin = crear_usuario(rol_id=1, email='admin.cp021@cba.test')
        juridico = crear_usuario(rol_id=2, email='juridico.cp021@cba.test')
        super_inactivo = crear_usuario(rol_id=5, activo=False, email='super.inactivo.cp021@cba.test')

        r_anon = self.client.get(f'{self.URL_ESTADISTICAS_SA}?veterinario=Ana')
        self.assertEqual(r_anon.status_code, status.HTTP_401_UNAUTHORIZED)

        for usuario in (admin, juridico, self.vet1, self.peticionario):
            with self.subTest(rol=usuario.id_rol_id, activo=usuario.activo):
                headers = obtener_headers_jwt(usuario)
                for url in (
                    f'{self.URL_ESTADISTICAS_SA}?veterinario=Ana',
                    f'{self.URL_PETICIONES_SA}?veterinario=Ana',
                    f'{self.URL_ATENDIDAS_SA}?veterinario=Ana',
                ):
                    r = self.client.get(url, **headers)
                    self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)

        headers_inactivo = obtener_headers_jwt(super_inactivo)
        for url in (
            f'{self.URL_ESTADISTICAS_SA}?veterinario=Ana',
            f'{self.URL_PETICIONES_SA}?veterinario=Ana',
            f'{self.URL_ATENDIDAS_SA}?veterinario=Ana',
        ):
            r = self.client.get(url, **headers_inactivo)
            self.assertIn(r.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_ca08_compatibilidad_filtros_fecha_rango_y_estado(self):
        """CA-08: filtros de fecha exacta, rango de fechas y estado conservan funcionamiento junto con veterinario."""
        # Fecha exacta 2026-01-15 + vet1 (por nombre): 1 petición atendida y 2 atenciones sobre 1 animal (Toby)
        r_fecha = self.client.get(
            f'{self.URL_ESTADISTICAS_SA}?fecha=2026-01-15&veterinario=Ana%20Morales',
            **self.h_super,
        )
        self.assertEqual(r_fecha.status_code, status.HTTP_200_OK, r_fecha.data)
        self.assertEqual(r_fecha.data['total_peticiones'], 1)
        self.assertEqual(r_fecha.data['total_atenciones_clinicas'], 2)
        self.assertEqual(r_fecha.data['total_animales_unicos_atendidos'], 1)

        # Rango febrero + vet1 (por ID): 1 petición pendiente y 1 atención sobre Luna
        r_rango = self.client.get(
            f'{self.URL_ESTADISTICAS_SA}?fecha_desde=2026-02-01&fecha_hasta=2026-02-28&veterinario={self.vet1.id_usuario}',
            **self.h_super,
        )
        self.assertEqual(r_rango.status_code, status.HTTP_200_OK, r_rango.data)
        self.assertEqual(r_rango.data['total_peticiones'], 1)
        self.assertEqual(r_rango.data['casos_atendidos'], 0)
        self.assertEqual(r_rango.data['total_atenciones_clinicas'], 1)
        self.assertEqual(r_rango.data['total_animales_unicos_atendidos'], 1)

        # Estado + vet1 (por nombre): estado filtra solo peticiones, atenciones permanecen filtradas por vet1
        r_estado = self.client.get(
            f'{self.URL_ESTADISTICAS_SA}?id_estado={self.est_pendiente.id_estado}&veterinario=Ana',
            **self.h_super,
        )
        self.assertEqual(r_estado.status_code, status.HTTP_200_OK, r_estado.data)
        self.assertEqual(r_estado.data['total_peticiones'], 1)
        self.assertEqual(r_estado.data['total_atenciones_clinicas'], 3)

        # Fecha inválida -> 400 Bad Request
        r_invalida = self.client.get(
            f'{self.URL_ESTADISTICAS_SA}?fecha=2026-99-99&veterinario=Ana',
            **self.h_super,
        )
        self.assertEqual(r_invalida.status_code, status.HTTP_400_BAD_REQUEST)
