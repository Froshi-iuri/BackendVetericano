"""Pruebas completas del flujo de publicación, retiro, adopción y solicitudes."""

import io
from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from adopciones.models import PublicacionAdopcion, SolicitudAdopcion
from animales.models import Animal
from especies.models import Especie, Raza
from users.models import Rol, Usuarios


def _crear_imagen_prueba(nombre='foto.jpg', formato='JPEG', content_type='image/jpeg'):
    buffer = io.BytesIO()
    imagen = Image.new('RGB', (10, 10), color='blue')
    imagen.save(buffer, format=formato)
    return SimpleUploadedFile(nombre, buffer.getvalue(), content_type=content_type)


class AdopcionesFlujoCompletoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.especie = Especie.objects.create(nombre='Canino Flujo')
        cls.raza = Raza.objects.create(id_especie=cls.especie, nombre='Criollo Flujo')
        cls.roles = {}
        for id_rol, nombre in (
            (1, 'Administrador'),
            (2, 'Jurídico'),
            (3, 'Veterinario'),
            (4, 'Peticionario'),
            (5, 'super_administrador'),
        ):
            cls.roles[id_rol], _ = Rol.objects.get_or_create(
                id_rol=id_rol,
                defaults={'nombre_rol': nombre},
            )

        cls.admin = Usuarios.objects.create(
            id_rol=cls.roles[1],
            nombre='Admin',
            apellido='Uno',
            identificacion='1001',
            telefono='3001000001',
            email='admin.flujo@vetericano.test',
            password='x',
            activo=True,
        )
        cls.juridico = Usuarios.objects.create(
            id_rol=cls.roles[2],
            nombre='Juridico',
            apellido='Uno',
            identificacion='1002',
            telefono='3001000002',
            email='juridico.flujo@vetericano.test',
            password='x',
            activo=True,
        )
        cls.vet1 = Usuarios.objects.create(
            id_rol=cls.roles[3],
            nombre='Vet',
            apellido='Uno',
            identificacion='1003',
            telefono='3001000003',
            email='vet1.flujo@vetericano.test',
            password='x',
            activo=True,
        )
        cls.vet2 = Usuarios.objects.create(
            id_rol=cls.roles[3],
            nombre='Vet',
            apellido='Dos',
            identificacion='1004',
            telefono='3001000004',
            email='vet2.flujo@vetericano.test',
            password='x',
            activo=True,
        )
        cls.peticionario = Usuarios.objects.create(
            id_rol=cls.roles[4],
            nombre='Ciudadano',
            apellido='Completo',
            identificacion='1005',
            telefono='3001000005',
            email='pet1.flujo@vetericano.test',
            password='x',
            activo=True,
        )
        cls.peticionario2 = Usuarios.objects.create(
            id_rol=cls.roles[4],
            nombre='Ciudadano',
            apellido='Segundo',
            identificacion='1006',
            telefono='3001000006',
            email='pet2.flujo@vetericano.test',
            password='x',
            activo=True,
        )
        cls.superadmin = Usuarios.objects.create(
            id_rol=cls.roles[5],
            nombre='Super',
            apellido='Admin',
            identificacion='1007',
            telefono='3001000007',
            email='super.flujo@vetericano.test',
            password='x',
            activo=True,
        )

    def setUp(self):
        cache.clear()
        self.cliente = APIClient()

    def _crear_animal(self, nombre='Firulais', disponible=False, fecha_nacimiento=None):
        return Animal.objects.create(
            id_raza=self.raza,
            nombre=nombre,
            sexo='Macho',
            fecha_nacimiento=fecha_nacimiento or date(2024, 5, 1),
            observaciones='Historia clínica confidencial',
            disponible_adopcion=disponible,
            activo=True,
        )

    def _publicar_directo(self, animal, vet=None, descripcion='Muy cariñoso'):
        animal.disponible_adopcion = True
        animal.caracteristicas = descripcion
        animal.save(update_fields=['disponible_adopcion', 'caracteristicas'])
        return PublicacionAdopcion.objects.create(
            animal=animal,
            descripcion=descripcion,
            foto_1_url='https://res.cloudinary.com/test/foto1.jpg',
            publicado_por=vet or self.vet1,
        )

    # ─── PUBLICAR ────────────────────────────────────────────────────────────────

    @patch(
        'adopciones.servicios.peticiones_utils.subir_o_asegurar_cloudinary',
        return_value='https://res.cloudinary.com/test/foto.jpg',
    )
    def test_publicar_con_una_y_dos_fotos(self, mock_cloud):
        animal1 = self._crear_animal('Luna')
        animal2 = self._crear_animal('Max')
        self.cliente.force_authenticate(user=self.vet1)

        resp1 = self.cliente.post(
            f'/api/adopciones/{animal1.pk}/publicar/',
            {'descripcion': 'Alegre y vacunada', 'fotos': [_crear_imagen_prueba('a.jpg')]},
            format='multipart',
        )
        self.assertEqual(resp1.status_code, status.HTTP_201_CREATED)
        animal1.refresh_from_db()
        self.assertTrue(animal1.disponible_adopcion)
        self.assertEqual(len(resp1.data['imagenes']), 1)

        resp2 = self.cliente.post(
            f'/api/adopciones/{animal2.pk}/publicar/',
            {
                'descripcion': 'Tranquilo y noble',
                'fotos': [_crear_imagen_prueba('1.jpg'), _crear_imagen_prueba('2.png', 'PNG', 'image/png')],
            },
            format='multipart',
        )
        self.assertEqual(resp2.status_code, status.HTTP_201_CREATED)
        animal2.refresh_from_db()
        self.assertTrue(animal2.disponible_adopcion)
        self.assertEqual(len(resp2.data['imagenes']), 2)
        self.assertEqual(mock_cloud.call_count, 3)

    @patch(
        'adopciones.servicios.peticiones_utils.subir_o_asegurar_cloudinary',
        return_value='https://res.cloudinary.com/test/foto.jpg',
    )
    def test_publicar_validaciones_fotos_descripcion_y_duplicado(self, _mock_cloud):
        animal = self._crear_animal('Toby')
        self.cliente.force_authenticate(user=self.vet1)

        # 0 fotos
        r0 = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {'descripcion': 'Texto válido'},
            format='multipart',
        )
        self.assertEqual(r0.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r0.data['codigo'], 'fotos_invalidas')

        # 3 fotos
        r3 = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {
                'descripcion': 'Texto válido',
                'fotos': [
                    _crear_imagen_prueba('1.jpg'),
                    _crear_imagen_prueba('2.jpg'),
                    _crear_imagen_prueba('3.jpg'),
                ],
            },
            format='multipart',
        )
        self.assertEqual(r3.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r3.data['codigo'], 'fotos_invalidas')

        # Archivo mayor a 5 MB
        pesado = SimpleUploadedFile('grande.jpg', b'a' * (5 * 1024 * 1024 + 1), content_type='image/jpeg')
        r_pesado = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {'descripcion': 'Texto válido', 'fotos': [pesado]},
            format='multipart',
        )
        self.assertEqual(r_pesado.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_pesado.data['codigo'], 'fotos_invalidas')

        # Archivo de texto renombrado a .jpg
        falso = SimpleUploadedFile('falso.jpg', b'no soy una imagen real', content_type='image/jpeg')
        r_falso = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {'descripcion': 'Texto válido', 'fotos': [falso]},
            format='multipart',
        )
        self.assertEqual(r_falso.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_falso.data['codigo'], 'fotos_invalidas')

        # Descripción vacía
        r_vacia = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {'descripcion': '   ', 'fotos': [_crear_imagen_prueba('ok.jpg')]},
            format='multipart',
        )
        self.assertEqual(r_vacia.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_vacia.data['codigo'], 'descripcion_requerida')

        # Publicar dos veces
        ok = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {'descripcion': 'Primera publicación', 'fotos': [_crear_imagen_prueba('ok.jpg')]},
            format='multipart',
        )
        self.assertEqual(ok.status_code, status.HTTP_201_CREATED)
        dup = self.cliente.post(
            f'/api/adopciones/{animal.pk}/publicar/',
            {'descripcion': 'Segunda publicación', 'fotos': [_crear_imagen_prueba('ok2.jpg')]},
            format='multipart',
        )
        self.assertEqual(dup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(dup.data['codigo'], 'ya_publicado')

    def test_publicar_prohibido_para_otros_roles(self):
        animal = self._crear_animal('Coco')
        for usuario in (self.admin, self.juridico, self.peticionario, self.superadmin):
            with self.subTest(rol=usuario.id_rol_id):
                self.cliente.force_authenticate(user=usuario)
                resp = self.cliente.post(
                    f'/api/adopciones/{animal.pk}/publicar/',
                    {'descripcion': 'Intento sin permiso', 'fotos': [_crear_imagen_prueba('a.jpg')]},
                    format='multipart',
                )
                self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    # ─── RETIRAR ─────────────────────────────────────────────────────────────────

    @patch('adopciones.servicios.notificar.notificar_usuarios')
    def test_retirar_veterinario_autor_cierra_solicitudes_y_notifica(self, mock_notif):
        animal = self._crear_animal('Rocky')
        pub = self._publicar_directo(animal, vet=self.vet1)
        sol = SolicitudAdopcion.objects.create(
            animal=animal,
            publicacion=pub,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )

        self.cliente.force_authenticate(user=self.vet1)
        resp = self.cliente.post(
            f'/api/adopciones/{animal.pk}/retirar/',
            {'motivo': 'Requiere tratamiento médico adicional'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        pub.refresh_from_db()
        sol.refresh_from_db()
        animal.refresh_from_db()
        self.assertEqual(pub.estado, PublicacionAdopcion.CANCELADA)
        self.assertEqual(sol.estado, SolicitudAdopcion.CERRADA)
        self.assertFalse(animal.disponible_adopcion)

        mock_notif.assert_called_once()
        args = mock_notif.call_args[0]
        self.assertEqual(args[0], 'adopcion.publicacion_cerrada')
        self.assertEqual(args[1], [self.peticionario.id_usuario])
        self.assertIn('ya no se encuentra en adopción', args[3])

    def test_retirar_permisos_y_motivo(self):
        animal = self._crear_animal('Milo')
        self._publicar_directo(animal, vet=self.vet1)

        # Otro veterinario -> 403
        self.cliente.force_authenticate(user=self.vet2)
        self.assertEqual(
            self.cliente.post(
                f'/api/adopciones/{animal.pk}/retirar/',
                {'motivo': 'Motivo válido cualquiera'},
                format='json',
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Administrador -> 403
        self.cliente.force_authenticate(user=self.admin)
        self.assertEqual(
            self.cliente.post(
                f'/api/adopciones/{animal.pk}/retirar/',
                {'motivo': 'Motivo válido cualquiera'},
                format='json',
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Jurídico con motivo corto -> 400
        self.cliente.force_authenticate(user=self.juridico)
        r_corto = self.cliente.post(
            f'/api/adopciones/{animal.pk}/retirar/',
            {'motivo': 'abc'},
            format='json',
        )
        self.assertEqual(r_corto.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_corto.data['codigo'], 'motivo_requerido')

        # Jurídico con motivo válido -> 200
        r_ok = self.cliente.post(
            f'/api/adopciones/{animal.pk}/retirar/',
            {'motivo': 'Retiro aprobado por jurídica'},
            format='json',
        )
        self.assertEqual(r_ok.status_code, status.HTTP_200_OK)

    # ─── MARCAR ADOPTADO ─────────────────────────────────────────────────────────

    def test_marcar_adoptado(self):
        animal = self._crear_animal('Canela')
        pub = self._publicar_directo(animal, vet=self.vet1)

        self.cliente.force_authenticate(user=self.vet1)
        self.assertEqual(
            self.cliente.post(f'/api/adopciones/{animal.pk}/marcar-adoptado/', {}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.cliente.force_authenticate(user=self.juridico)
        resp = self.cliente.post(
            f'/api/adopciones/{animal.pk}/marcar-adoptado/',
            {'motivo': 'Entregado con acta'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        pub.refresh_from_db()
        animal.refresh_from_db()
        self.assertEqual(pub.estado, PublicacionAdopcion.ADOPTADA)
        self.assertFalse(animal.disponible_adopcion)

        self.cliente.force_authenticate(user=None)
        self.assertEqual(
            self.cliente.get(f'/api/adopciones/{animal.pk}/').status_code,
            status.HTTP_404_NOT_FOUND,
        )

    # ─── SOLICITAR ───────────────────────────────────────────────────────────────

    @patch('adopciones.servicios.notificar.notificar_usuarios')
    def test_solicitar_exitosa_y_notifica_admin_y_juridico(self, mock_notif):
        animal = self._crear_animal('Kira')
        self._publicar_directo(animal, vet=self.vet1)

        self.cliente.force_authenticate(user=self.peticionario)
        resp = self.cliente.post(
            f'/api/adopciones/{animal.pk}/solicitar/',
            {'mensaje': 'Tengo patio grande'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['codigo'], 'enviada')

        mock_notif.assert_called_once()
        args = mock_notif.call_args[0]
        self.assertEqual(args[0], 'adopcion.solicitud_recibida')
        ids_notificados = {u.id_usuario for u in args[1]}
        self.assertIn(self.admin.id_usuario, ids_notificados)
        self.assertIn(self.juridico.id_usuario, ids_notificados)
        self.assertNotIn(self.superadmin.id_usuario, ids_notificados)

    def test_solicitar_validaciones_perfil_duplicado_disponibilidad_y_anonimo(self):
        animal_pub = self._crear_animal('Simba')
        self._publicar_directo(animal_pub, vet=self.vet1)
        animal_no_pub = self._crear_animal('Nala')

        # Anónimo -> 401
        self.assertEqual(
            self.cliente.post(f'/api/adopciones/{animal_pub.pk}/solicitar/', {}, format='json').status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        # Falta identificación o teléfono -> 400 faltan_datos
        sin_datos = Usuarios.objects.create(
            id_rol=self.roles[4],
            nombre='Incompleto',
            identificacion='',
            telefono='',
            email='incompleto@vetericano.test',
            password='x',
            activo=True,
        )
        self.cliente.force_authenticate(user=sin_datos)
        r_faltan = self.cliente.post(f'/api/adopciones/{animal_pub.pk}/solicitar/', {}, format='json')
        self.assertEqual(r_faltan.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_faltan.data['codigo'], 'faltan_datos')
        self.assertEqual(set(r_faltan.data['faltantes']), {'cedula', 'telefono'})

        # Animal no publicado -> 400 no_disponible
        self.cliente.force_authenticate(user=self.peticionario)
        r_no_disp = self.cliente.post(f'/api/adopciones/{animal_no_pub.pk}/solicitar/', {}, format='json')
        self.assertEqual(r_no_disp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_no_disp.data['codigo'], 'no_disponible')

        # Dos veces -> 400 ya_solicitado
        r1 = self.cliente.post(f'/api/adopciones/{animal_pub.pk}/solicitar/', {}, format='json')
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        r2 = self.cliente.post(f'/api/adopciones/{animal_pub.pk}/solicitar/', {}, format='json')
        self.assertEqual(r2.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r2.data['codigo'], 'ya_solicitado')

    def test_solicitar_bloqueo_tras_rechazo(self):
        animal = self._crear_animal('Zeus')
        pub = self._publicar_directo(animal, vet=self.vet1)

        sol = SolicitudAdopcion.objects.create(
            animal=animal,
            publicacion=pub,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.RECHAZADA,
            fecha_respuesta=timezone.now() - timedelta(hours=1),
            respondida_por=self.juridico,
        )

        self.cliente.force_authenticate(user=self.peticionario)
        r_bloq = self.cliente.post(f'/api/adopciones/{animal.pk}/solicitar/', {}, format='json')
        self.assertEqual(r_bloq.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_bloq.data['codigo'], 'bloqueado_temporalmente')
        self.assertIn('disponible_desde', r_bloq.data)

        # Hace más de 3 horas -> permitido
        sol.fecha_respuesta = timezone.now() - timedelta(hours=4)
        sol.save(update_fields=['fecha_respuesta'])
        r_ok = self.cliente.post(f'/api/adopciones/{animal.pk}/solicitar/', {}, format='json')
        self.assertEqual(r_ok.status_code, status.HTTP_201_CREATED)

    def test_solicitar_limite_pendientes_y_limite_por_hora(self):
        # 7 pendientes en distintas publicaciones -> limite_pendientes
        for idx in range(7):
            a = self._crear_animal(f'Pend{idx}')
            p = self._publicar_directo(a)
            s = SolicitudAdopcion.objects.create(
                animal=a,
                publicacion=p,
                usuario=self.peticionario,
                nombre_adoptante='Ciudadano Completo',
                cedula='1005',
                correo_adoptante=self.peticionario.email,
                telefono='3001000005',
                estado=SolicitudAdopcion.PENDIENTE,
            )
            SolicitudAdopcion.objects.filter(pk=s.pk).update(
                fecha_solicitud=timezone.now() - timedelta(hours=5),
            )

        animal_extra = self._crear_animal('ExtraPend')
        self._publicar_directo(animal_extra)
        self.cliente.force_authenticate(user=self.peticionario)
        r_pend = self.cliente.post(f'/api/adopciones/{animal_extra.pk}/solicitar/', {}, format='json')
        self.assertEqual(r_pend.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_pend.data['codigo'], 'limite_pendientes')

        # 4 creadas en la última hora (usuario distinto sin 7 pendientes) -> 429 limite_por_hora
        for idx in range(4):
            a = self._crear_animal(f'Hora{idx}')
            p = self._publicar_directo(a)
            SolicitudAdopcion.objects.create(
                animal=a,
                publicacion=p,
                usuario=self.peticionario2,
                nombre_adoptante='Ciudadano Segundo',
                cedula='1006',
                correo_adoptante=self.peticionario2.email,
                telefono='3001000006',
                estado=SolicitudAdopcion.CERRADA,
            )

        self.cliente.force_authenticate(user=self.peticionario2)
        r_hora = self.cliente.post(f'/api/adopciones/{animal_extra.pk}/solicitar/', {}, format='json')
        self.assertEqual(r_hora.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(r_hora.data['codigo'], 'limite_por_hora')

    # ─── RECHAZAR / RECHAZAR TODAS ───────────────────────────────────────────────

    @patch('adopciones.servicios.notificar.notificar_usuarios')
    def test_rechazar_individual(self, mock_notif):
        animal1 = self._crear_animal('Bruno')
        pub1 = self._publicar_directo(animal1)
        animal2 = self._crear_animal('Maya')
        pub2 = self._publicar_directo(animal2)

        sol1 = SolicitudAdopcion.objects.create(
            animal=animal1,
            publicacion=pub1,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )
        sol_otra = SolicitudAdopcion.objects.create(
            animal=animal2,
            publicacion=pub2,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )

        # Administrador -> 403
        self.cliente.force_authenticate(user=self.admin)
        self.assertEqual(
            self.cliente.post(f'/api/adopciones/solicitudes/{sol1.pk}/rechazar/').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Jurídico -> 200
        self.cliente.force_authenticate(user=self.juridico)
        r_ok = self.cliente.post(f'/api/adopciones/solicitudes/{sol1.pk}/rechazar/')
        self.assertEqual(r_ok.status_code, status.HTTP_200_OK)
        sol1.refresh_from_db()
        pub1.refresh_from_db()
        sol_otra.refresh_from_db()
        self.assertEqual(sol1.estado, SolicitudAdopcion.RECHAZADA)
        self.assertEqual(pub1.estado, PublicacionAdopcion.PUBLICADA)
        self.assertEqual(sol_otra.estado, SolicitudAdopcion.PENDIENTE)

        mock_notif.assert_called_once()
        self.assertEqual(mock_notif.call_args[0][0], 'adopcion.solicitud_rechazada')
        self.assertEqual(mock_notif.call_args[0][1], [self.peticionario.id_usuario])

        # Ya rechazada -> 400 no_pendiente
        r_dup = self.cliente.post(f'/api/adopciones/solicitudes/{sol1.pk}/rechazar/')
        self.assertEqual(r_dup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_dup.data['codigo'], 'no_pendiente')

    @patch('adopciones.servicios.notificar.notificar_usuarios')
    def test_rechazar_todas(self, mock_notif):
        animal = self._crear_animal('Boby')
        pub = self._publicar_directo(animal)
        s1 = SolicitudAdopcion.objects.create(
            animal=animal,
            publicacion=pub,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )
        s2 = SolicitudAdopcion.objects.create(
            animal=animal,
            publicacion=pub,
            usuario=self.peticionario2,
            nombre_adoptante='Ciudadano Segundo',
            cedula='1006',
            correo_adoptante=self.peticionario2.email,
            telefono='3001000006',
            estado=SolicitudAdopcion.PENDIENTE,
        )

        # Administrador -> 403
        self.cliente.force_authenticate(user=self.admin)
        self.assertEqual(
            self.cliente.post(f'/api/adopciones/publicaciones/{pub.pk}/rechazar-todas/').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Jurídico -> 200
        self.cliente.force_authenticate(user=self.juridico)
        resp = self.cliente.post(f'/api/adopciones/publicaciones/{pub.pk}/rechazar-todas/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['rechazadas'], 2)
        s1.refresh_from_db()
        s2.refresh_from_db()
        self.assertEqual(s1.estado, SolicitudAdopcion.RECHAZADA)
        self.assertEqual(s2.estado, SolicitudAdopcion.RECHAZADA)
        mock_notif.assert_called_once()
        self.assertEqual(
            set(mock_notif.call_args[0][1]),
            {self.peticionario.id_usuario, self.peticionario2.id_usuario},
        )

    # ─── CONSULTA DE PUBLICACIONES, MIS SOLICITUDES Y CATÁLOGO ───────────────────

    def test_publicaciones_lista_y_detalle_permisos(self):
        animal = self._crear_animal('Sasha')
        pub = self._publicar_directo(animal)
        SolicitudAdopcion.objects.create(
            animal=animal,
            publicacion=pub,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )

        for permitido in (self.admin, self.juridico):
            with self.subTest(rol=permitido.id_rol_id):
                self.cliente.force_authenticate(user=permitido)
                r_lista = self.cliente.get('/api/adopciones/publicaciones/')
                self.assertEqual(r_lista.status_code, status.HTTP_200_OK)
                r_det = self.cliente.get(f'/api/adopciones/publicaciones/{pub.pk}/')
                self.assertEqual(r_det.status_code, status.HTTP_200_OK)
                solicitante = r_det.data['solicitudes'][0]
                self.assertEqual(solicitante['nombre'], 'Ciudadano Completo')
                self.assertEqual(solicitante['cedula'], '1005')
                self.assertEqual(solicitante['telefono'], '3001000005')

        for denegado in (self.vet1, self.peticionario, self.superadmin):
            with self.subTest(rol=denegado.id_rol_id):
                self.cliente.force_authenticate(user=denegado)
                self.assertEqual(
                    self.cliente.get('/api/adopciones/publicaciones/').status_code,
                    status.HTTP_403_FORBIDDEN,
                )
                self.assertEqual(
                    self.cliente.get(f'/api/adopciones/publicaciones/{pub.pk}/').status_code,
                    status.HTTP_403_FORBIDDEN,
                )

    def test_solicitudes_mias_solo_propias(self):
        animal1 = self._crear_animal('Oreo')
        pub1 = self._publicar_directo(animal1)
        animal2 = self._crear_animal('Bambi')
        pub2 = self._publicar_directo(animal2)

        SolicitudAdopcion.objects.create(
            animal=animal1,
            publicacion=pub1,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )
        SolicitudAdopcion.objects.create(
            animal=animal2,
            publicacion=pub2,
            usuario=self.peticionario2,
            nombre_adoptante='Ciudadano Segundo',
            cedula='1006',
            correo_adoptante=self.peticionario2.email,
            telefono='3001000006',
            estado=SolicitudAdopcion.PENDIENTE,
        )

        self.cliente.force_authenticate(user=self.peticionario)
        resp = self.cliente.get('/api/adopciones/solicitudes/mias/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsInstance(resp.data, list)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['animal']['nombre'], 'Oreo')
        self.assertEqual(resp.data[0]['mensaje_estado'], 'En revisión')
        self.assertNotIn('cedula', resp.data[0])
        self.assertNotIn('telefono', resp.data[0])

    def test_catalogo_campos_permisos_y_solicitudes_pendientes(self):
        animal = self._crear_animal('Princesa', fecha_nacimiento=timezone.now().date() - timedelta(days=400))
        pub = self._publicar_directo(animal, vet=self.vet1)
        SolicitudAdopcion.objects.create(
            animal=animal,
            publicacion=pub,
            usuario=self.peticionario,
            nombre_adoptante='Ciudadano Completo',
            cedula='1005',
            correo_adoptante=self.peticionario.email,
            telefono='3001000005',
            estado=SolicitudAdopcion.PENDIENTE,
        )

        # Anónimo
        self.cliente.force_authenticate(user=None)
        r_anon = self.cliente.get(f'/api/adopciones/{animal.pk}/')
        self.assertEqual(r_anon.status_code, status.HTTP_200_OK)
        for campo in ('imagenes', 'edad', 'especie', 'publicacion_id'):
            self.assertIn(campo, r_anon.data)
        self.assertNotIn('solicitudes_pendientes', r_anon.data)
        self.assertFalse(r_anon.data['puede_retirar'])

        # Peticionario
        self.cliente.force_authenticate(user=self.peticionario)
        r_pet = self.cliente.get(f'/api/adopciones/{animal.pk}/')
        self.assertNotIn('solicitudes_pendientes', r_pet.data)
        self.assertFalse(r_pet.data['puede_retirar'])

        # Veterinario autor vs otro Veterinario
        self.cliente.force_authenticate(user=self.vet1)
        self.assertTrue(self.cliente.get(f'/api/adopciones/{animal.pk}/').data['puede_retirar'])
        self.cliente.force_authenticate(user=self.vet2)
        self.assertFalse(self.cliente.get(f'/api/adopciones/{animal.pk}/').data['puede_retirar'])

        # Administrador: ve solicitudes_pendientes, pero puede_retirar=False
        self.cliente.force_authenticate(user=self.admin)
        r_admin = self.cliente.get(f'/api/adopciones/{animal.pk}/')
        self.assertEqual(r_admin.data['solicitudes_pendientes'], 1)
        self.assertFalse(r_admin.data['puede_retirar'])

        # Jurídico: ve solicitudes_pendientes y puede_retirar=True
        self.cliente.force_authenticate(user=self.juridico)
        r_jur = self.cliente.get(f'/api/adopciones/{animal.pk}/')
        self.assertEqual(r_jur.data['solicitudes_pendientes'], 1)
        self.assertTrue(r_jur.data['puede_retirar'])
