from copy import deepcopy
from unittest.mock import patch

from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from animales.models import Animal
from especies.models import Especie, Raza
from users.models import Rol, Usuarios

DATA_URI_PEQUENA = (
    'data:image/png;base64,'
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
)
URL_CLOUDINARY_MOCK = 'https://res.cloudinary.com/demo/image/upload/v1/paciente.jpg'


class FotoExpedienteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        rol_vet, _ = Rol.objects.get_or_create(id_rol=3, defaults={'nombre_rol': 'Veterinario'})
        cls.veterinario = Usuarios.objects.create(
            id_rol=rol_vet,
            nombre='VetFotoQA',
            email='qa.foto.expediente@vetericano.test',
            password='x',
            activo=True,
        )
        especie = Especie.objects.create(nombre='Canino')
        cls.raza = Raza.objects.create(id_especie=especie, nombre='Mestizo')

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(user=self.veterinario)

    def _payload_expediente(self, foto=None):
        payload = {
            'animal': {
                'nombre': 'Fluri',
                'especie': 'Canino',
                'raza': 'Mestizo',
                'sexo': 'Macho',
            },
            'tenedor': {
                'documentoIdentidad': '2222222222',
                'nombres': 'CBA',
            },
            'motivoConsulta': 'Ingreso',
            'hoja3': {
                'ingresaCBA': 'SI',
            },
        }
        if foto is not None:
            payload['animal']['fotoUrl'] = foto
        return deepcopy(payload)

    @patch('animales.fotos.peticiones_utils.subir_o_asegurar_cloudinary', return_value=URL_CLOUDINARY_MOCK)
    def test_expediente_completo_data_uri_guarda_url_cloudinary(self, mock_subir):
        resp = self.client.post(
            '/api/clinica/expediente-completo/',
            self._payload_expediente(foto=DATA_URI_PEQUENA),
            format='json',
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        mock_subir.assert_called_once_with(DATA_URI_PEQUENA)
        animal = Animal.objects.get(pk=resp.data['id_animal'])
        self.assertEqual(animal.foto_url, URL_CLOUDINARY_MOCK)

    @patch('animales.fotos.peticiones_utils.subir_o_asegurar_cloudinary', return_value=None)
    def test_expediente_completo_error_subida_devuelve_400_sin_crear_animal(self, mock_subir):
        cantidad_inicial = Animal.objects.count()

        resp = self.client.post(
            '/api/clinica/expediente-completo/',
            self._payload_expediente(foto=DATA_URI_PEQUENA),
            format='json',
        )

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('foto_url', resp.data)
        self.assertEqual(Animal.objects.count(), cantidad_inicial)
        mock_subir.assert_called_once_with(DATA_URI_PEQUENA)

    @patch('animales.fotos.peticiones_utils.subir_o_asegurar_cloudinary')
    def test_expediente_completo_conserva_url_https(self, mock_subir):
        url_directa = 'https://res.cloudinary.com/demo/image/upload/v1/existente.jpg'

        resp = self.client.post(
            '/api/clinica/expediente-completo/',
            self._payload_expediente(foto=url_directa),
            format='json',
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        mock_subir.assert_not_called()
        animal = Animal.objects.get(pk=resp.data['id_animal'])
        self.assertEqual(animal.foto_url, url_directa)

    @patch('animales.fotos.peticiones_utils.subir_o_asegurar_cloudinary')
    def test_expediente_completo_sin_foto(self, mock_subir):
        resp = self.client.post(
            '/api/clinica/expediente-completo/',
            self._payload_expediente(foto=None),
            format='json',
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        mock_subir.assert_not_called()
        animal = Animal.objects.get(pk=resp.data['id_animal'])
        self.assertEqual(animal.foto_url, '')

    @patch('animales.fotos.peticiones_utils.subir_o_asegurar_cloudinary', return_value=URL_CLOUDINARY_MOCK)
    def test_api_animales_data_uri_larga_guarda_url_cloudinary(self, mock_subir):
        data_uri_larga = 'data:image/png;base64,' + ('A' * 300)

        resp = self.client.post(
            '/api/animales/animales/',
            {
                'id_raza': self.raza.pk,
                'nombre': 'Luna',
                'foto_url': data_uri_larga,
            },
            format='json',
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        mock_subir.assert_called_once_with(data_uri_larga)
        animal = Animal.objects.get(pk=resp.data['id_animal'])
        self.assertEqual(animal.foto_url, URL_CLOUDINARY_MOCK)

    def test_historias_id_animal_no_numerico_devuelve_400(self):
        resp = self.client.get('/api/clinica/historias/?id_animal=undefined')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('id_animal', resp.data)
