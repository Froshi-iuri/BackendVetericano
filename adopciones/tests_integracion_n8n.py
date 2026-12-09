"""Pruebas unitarias aisladas y mockeadas para la integración adopciones + n8n."""

import io
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase, override_settings
from PIL import Image

from adopciones import integracion_n8n, servicios
from adopciones.models import PublicacionAdopcion
from animales.models import Animal
from especies.models import Especie, Raza
from users.models import Rol, Sede, Usuarios


def _crear_imagen_prueba(nombre='foto.jpg'):
    buffer = io.BytesIO()
    imagen = Image.new('RGB', (10, 10), color='green')
    imagen.save(buffer, format='JPEG')
    return SimpleUploadedFile(nombre, buffer.getvalue(), content_type='image/jpeg')


class AdopcionesIntegracionN8NTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.especie = Especie.objects.create(nombre='Canino N8N')
        cls.raza = Raza.objects.create(id_especie=cls.especie, nombre='Mestizo N8N')
        cls.rol_vet, _ = Rol.objects.get_or_create(
            id_rol=3,
            defaults={'nombre_rol': 'Veterinario'},
        )
        cls.sede = Sede.objects.create(
            nombre='CBA Popayán',
            direccion='Carrera 10 # 20-30',
            ciudad='Popayán',
            telefono='3000000000',
            codigo='CBA-POP-N8N',
        )
        cls.vet_con_sede = Usuarios.objects.create(
            id_rol=cls.rol_vet,
            id_sede=cls.sede,
            nombre='Laura',
            apellido='Gómez',
            identificacion='9001',
            telefono='3009000001',
            email='vet.sede.n8n@vetericano.test',
            password='x',
            activo=True,
        )
        cls.vet_sin_sede = Usuarios.objects.create(
            id_rol=cls.rol_vet,
            id_sede=None,
            nombre='Carlos',
            apellido='Ruiz',
            identificacion='9002',
            telefono='3009000002',
            email='vet.sinsede.n8n@vetericano.test',
            password='x',
            activo=True,
        )

    def _crear_animal(self, nombre='Max', fecha_nacimiento=None):
        return Animal.objects.create(
            id_raza=self.raza,
            nombre=nombre,
            sexo='Macho',
            fecha_nacimiento=fecha_nacimiento or (date.today() - timedelta(days=400)),
            disponible_adopcion=False,
            activo=True,
        )

    def test_configuracion_desactivada_por_defecto(self):
        self.assertFalse(settings.ADOPCIONES_N8N_ACTIVO)
        self.assertEqual(settings.ADOPCIONES_N8N_WEBHOOK_URL, '')
        self.assertEqual(settings.ADOPCIONES_N8N_TIMEOUT_SEGUNDOS, 5)

    @patch('adopciones.integracion_n8n.requests.post')
    @patch('adopciones.servicios.notificar.actualizacion_silenciosa')
    @patch(
        'adopciones.servicios.peticiones_utils.subir_o_asegurar_cloudinary',
        return_value='https://res.cloudinary.com/demo/image/upload/v1/max.jpg',
    )
    def test_no_envia_peticion_cuando_esta_desactivada(self, _mock_cloud, _mock_notif, mock_post):
        animal = self._crear_animal()
        with self.captureOnCommitCallbacks(execute=True):
            pub = servicios.publicar(
                animal,
                self.vet_con_sede,
                'Perro cariñoso en adopción',
                [_crear_imagen_prueba()],
            )

        self.assertEqual(pub.estado, PublicacionAdopcion.PUBLICADA)
        mock_post.assert_not_called()

    def test_payload_contiene_datos_reales_edad_cloudinary_sede_y_estado_adoptable(self):
        fecha_nac = date.today() - timedelta(days=400)
        animal = self._crear_animal(nombre='Luna', fecha_nacimiento=fecha_nac)
        pub = PublicacionAdopcion.objects.create(
            animal=animal,
            descripcion='Muy tranquila y vacunada',
            foto_1_url='https://res.cloudinary.com/demo/image/upload/v1/luna1.jpg',
            foto_2_url='https://res.cloudinary.com/demo/image/upload/v1/luna2.jpg',
            publicado_por=self.vet_con_sede,
        )

        payload = integracion_n8n.construir_payload_adopcion(pub)

        self.assertEqual(payload['publicacion_id'], pub.pk)
        self.assertEqual(payload['id_animal'], animal.id_animal)
        self.assertEqual(payload['nombre'], 'Luna')
        self.assertEqual(payload['especie'], 'Canino N8N')
        self.assertEqual(payload['raza'], 'Mestizo N8N')
        self.assertEqual(payload['edad'], servicios.edad_texto(fecha_nac))
        self.assertEqual(payload['sexo'], 'Macho')
        self.assertEqual(payload['descripcion'], 'Muy tranquila y vacunada')
        self.assertEqual(payload['ubicacion'], 'CBA Popayán, Carrera 10 # 20-30, Popayán')
        self.assertEqual(payload['estado'], 'ADOPTABLE')
        self.assertEqual(payload['imagen'], 'https://res.cloudinary.com/demo/image/upload/v1/luna1.jpg')
        self.assertEqual(payload['foto_2_url'], 'https://res.cloudinary.com/demo/image/upload/v1/luna2.jpg')

    def test_ubicacion_vacia_cuando_no_hay_sede(self):
        animal = self._crear_animal(nombre='Toby')
        pub = PublicacionAdopcion.objects.create(
            animal=animal,
            descripcion='Juguetón',
            foto_1_url='https://res.cloudinary.com/demo/image/upload/v1/toby.jpg',
            publicado_por=self.vet_sin_sede,
        )

        payload = integracion_n8n.construir_payload_adopcion(pub)

        self.assertEqual(payload['ubicacion'], '')
        self.assertEqual(payload['foto_2_url'], '')

    @override_settings(
        ADOPCIONES_N8N_ACTIVO=True,
        ADOPCIONES_N8N_WEBHOOK_URL='http://localhost:5678/webhook/animal-adoptable',
        ADOPCIONES_N8N_TIMEOUT_SEGUNDOS=5,
    )
    @patch('adopciones.integracion_n8n.threading.Thread')
    @patch('adopciones.integracion_n8n.requests.post')
    @patch('adopciones.servicios.notificar.actualizacion_silenciosa')
    @patch(
        'adopciones.servicios.peticiones_utils.subir_o_asegurar_cloudinary',
        return_value='https://res.cloudinary.com/demo/image/upload/v1/coco.jpg',
    )
    def test_notificacion_se_programa_despues_del_commit_con_headers_y_timeout(
        self, _mock_cloud, _mock_notif, mock_post, mock_thread_cls,
    ):
        respuesta_ok = MagicMock(status_code=200)
        mock_post.return_value = respuesta_ok

        def _hilo_sincrono(target=None, args=(), kwargs=None, name=None, daemon=None):
            self.assertTrue(daemon)
            hilo = MagicMock()
            hilo.start.side_effect = lambda: target(*args, **(kwargs or {}))
            return hilo

        mock_thread_cls.side_effect = _hilo_sincrono

        animal = self._crear_animal(nombre='Coco')
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            pub = servicios.publicar(
                animal,
                self.vet_con_sede,
                'Coco busca hogar',
                [_crear_imagen_prueba()],
            )

        self.assertGreaterEqual(len(callbacks), 1)
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], 'http://localhost:5678/webhook/animal-adoptable')
        self.assertEqual(kwargs['timeout'], 5)
        self.assertEqual(kwargs['headers'], {'X-Idempotency-Key': str(pub.pk)})
        self.assertEqual(kwargs['json']['publicacion_id'], pub.pk)
        self.assertEqual(kwargs['json']['estado'], 'ADOPTABLE')
        self.assertEqual(kwargs['json']['imagen'], 'https://res.cloudinary.com/demo/image/upload/v1/coco.jpg')

    @override_settings(
        ADOPCIONES_N8N_ACTIVO=True,
        ADOPCIONES_N8N_WEBHOOK_URL='http://localhost:5678/webhook/animal-adoptable',
        ADOPCIONES_N8N_TIMEOUT_SEGUNDOS=5,
    )
    @patch('adopciones.integracion_n8n.requests.post')
    @patch('adopciones.servicios.notificar.actualizacion_silenciosa')
    @patch(
        'adopciones.servicios.peticiones_utils.subir_o_asegurar_cloudinary',
        return_value='https://res.cloudinary.com/demo/image/upload/v1/rollback.jpg',
    )
    def test_rollback_no_provoca_envio(self, _mock_cloud, _mock_notif, mock_post):
        animal = self._crear_animal(nombre='Rocky')

        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    servicios.publicar(
                        animal,
                        self.vet_con_sede,
                        'Rocky en adopción',
                        [_crear_imagen_prueba()],
                    )
                    raise RuntimeError('Fallo simulado para rollback')

        mock_post.assert_not_called()
        self.assertFalse(PublicacionAdopcion.objects.filter(animal=animal).exists())

    @override_settings(
        ADOPCIONES_N8N_ACTIVO=True,
        ADOPCIONES_N8N_WEBHOOK_URL='http://localhost:5678/webhook/animal-adoptable',
        ADOPCIONES_N8N_TIMEOUT_SEGUNDOS=7,
    )
    @patch('adopciones.integracion_n8n.threading.Thread')
    @patch(
        'adopciones.integracion_n8n.requests.post',
        side_effect=requests.ConnectionError('n8n no disponible'),
    )
    @patch('adopciones.servicios.notificar.actualizacion_silenciosa')
    @patch(
        'adopciones.servicios.peticiones_utils.subir_o_asegurar_cloudinary',
        return_value='https://res.cloudinary.com/demo/image/upload/v1/milo.jpg',
    )
    def test_error_conexion_no_afecta_publicacion_y_usa_timeout(
        self, _mock_cloud, _mock_notif, mock_post, mock_thread_cls,
    ):
        def _hilo_sincrono(target=None, args=(), kwargs=None, name=None, daemon=None):
            hilo = MagicMock()
            hilo.start.side_effect = lambda: target(*args, **(kwargs or {}))
            return hilo

        mock_thread_cls.side_effect = _hilo_sincrono

        animal = self._crear_animal(nombre='Milo')
        with self.captureOnCommitCallbacks(execute=True):
            pub = servicios.publicar(
                animal,
                self.vet_con_sede,
                'Milo en adopción',
                [_crear_imagen_prueba()],
            )

        animal.refresh_from_db()
        self.assertTrue(animal.disponible_adopcion)
        self.assertEqual(pub.estado, PublicacionAdopcion.PUBLICADA)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.kwargs['timeout'], 7)
