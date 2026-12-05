"""
Catálogo público de adopciones (GET /api/adopciones/) — auditoría A-01 / JMeter PUB-02 [DEF-03].

Todos los usuarios (incluido el Administrador) ven únicamente animales con publicación
activa en el catálogo y nunca las observaciones veterinarias. Los pacientes clínicos
no publicados responden 404 para todos y la edición directa por PUT devuelve 405.
"""

from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from adopciones.api.views import AdopcionAnimalViewSet
from adopciones.models import PublicacionAdopcion
from animales.models import Animal
from especies.models import Especie, Raza
from users.models import Rol, Usuarios

NOTA_CLINICA_DISPONIBLE = 'NOTA CLINICA PRIVADA: tratamiento antibiotico y control de herida'
NOTA_CLINICA_PACIENTE = 'PACIENTE CLINICO PRIVADO: caso de maltrato en seguimiento'
DESCRIPCION_ADOPCION = 'Jugueton y sociable, ideal para familias'
CAMPOS_CONTRATO = {'id', 'nombre', 'raza', 'descripcion', 'imagen', 'estado', 'fecha'}

lista = AdopcionAnimalViewSet.as_view({'get': 'list'})
detalle = AdopcionAnimalViewSet.as_view({'get': 'retrieve'})


class CatalogoAdopcionesPrivacidadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        especie = Especie.objects.create(nombre='Canino QA adopciones')
        cls.raza = Raza.objects.create(id_especie=especie, nombre='Mestizo QA adopciones')
        roles = {}
        for id_rol, nombre in (
            (1, 'Administrador'),
            (2, 'Jurídico'),
            (3, 'Veterinario'),
            (4, 'Peticionario'),
            (5, 'super_administrador'),
        ):
            roles[id_rol], _ = Rol.objects.get_or_create(id_rol=id_rol, defaults={'nombre_rol': nombre})
        cls.usuarios = {
            id_rol: Usuarios.objects.create(
                id_rol=rol,
                nombre=f'QA{id_rol}',
                email=f'qa.adopciones.{id_rol}@vetericano.test',
                password='x',
                activo=True,
            )
            for id_rol, rol in roles.items()
        }
        cls.disponible = Animal.objects.create(
            id_raza=cls.raza,
            nombre='QA_Disponible',
            caracteristicas=DESCRIPCION_ADOPCION,
            observaciones=NOTA_CLINICA_DISPONIBLE,
            disponible_adopcion=True,
            activo=True,
        )
        cls.publicacion = PublicacionAdopcion.objects.create(
            animal=cls.disponible,
            descripcion=DESCRIPCION_ADOPCION,
            foto_1_url='https://res.cloudinary.com/x/a.jpg',
            publicado_por=cls.usuarios[3],
        )
        cls.paciente = Animal.objects.create(
            id_raza=cls.raza,
            nombre='QA_ClinicoPrivado',
            caracteristicas='cicatriz quirurgica',
            observaciones=NOTA_CLINICA_PACIENTE,
            disponible_adopcion=False,
            activo=True,
        )

    def _get(self, vista, usuario=None, query='', **kwargs):
        request = APIRequestFactory().get(f'/api/adopciones/{query}')
        if usuario is not None:
            force_authenticate(request, user=usuario)
        return vista(request, **kwargs)

    def _cuerpo(self, response):
        response.render()
        return response.content.decode('utf-8')

    def _todos_los_actores(self):
        yield 'anonimo', None
        for id_rol in (1, 2, 3, 4, 5):
            yield f'rol {id_rol}', self.usuarios[id_rol]

    def test_lista_publica_solo_disponibles_y_sin_observaciones(self):
        for etiqueta, usuario in self._todos_los_actores():
            with self.subTest(quien=etiqueta):
                resp = self._get(lista, usuario)
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                cuerpo = self._cuerpo(resp)
                nombres = [a['nombre'] for a in resp.data]
                self.assertIn('QA_Disponible', nombres)
                self.assertNotIn('QA_ClinicoPrivado', nombres)
                self.assertNotIn(NOTA_CLINICA_DISPONIBLE, cuerpo)
                self.assertNotIn(NOTA_CLINICA_PACIENTE, cuerpo)
                self.assertNotIn('cicatriz quirurgica', cuerpo)

    def test_detalle_publico_de_paciente_clinico_da_404(self):
        for etiqueta, usuario in self._todos_los_actores():
            with self.subTest(quien=etiqueta):
                resp = self._get(detalle, usuario, pk=self.paciente.pk)
                self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_detalle_publico_de_disponible_usa_la_descripcion_de_adopcion(self):
        resp = self._get(detalle, None, pk=self.disponible.pk)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['descripcion'], DESCRIPCION_ADOPCION)
        self.assertNotIn(NOTA_CLINICA_DISPONIBLE, self._cuerpo(resp))

    def test_contrato_android_lista_plana_con_estado(self):
        resp = self._get(lista, self.usuarios[4])
        self.assertIsInstance(resp.data, list)
        animal = next(a for a in resp.data if a['nombre'] == 'QA_Disponible')
        self.assertTrue(CAMPOS_CONTRATO.issubset(set(animal)))
        self.assertEqual(animal['estado'], 'Disponible')
        self.assertEqual(animal['descripcion'], self.publicacion.descripcion)

    def test_paginacion_opcional_sigue_funcionando(self):
        resp = self._get(lista, None, query='?page=1&page_size=50')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        nombres = [a['nombre'] for a in resp.data['results']]
        self.assertIn('QA_Disponible', nombres)
        self.assertNotIn('QA_ClinicoPrivado', nombres)

    def test_put_en_catalogo_responde_405(self):
        cliente = APIClient()
        cliente.force_authenticate(user=self.usuarios[1])
        resp = cliente.put(
            f'/api/adopciones/{self.disponible.pk}/',
            {'nombre': 'Editado', 'descripcion': 'Otro texto'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_escritura_anonima_y_otros_roles_rechazada(self):
        cliente = APIClient()
        resp_anon = cliente.put(
            f'/api/adopciones/{self.disponible.pk}/',
            {'nombre': 'x'},
            format='json',
        )
        self.assertIn(
            resp_anon.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN, status.HTTP_405_METHOD_NOT_ALLOWED),
        )
        for id_rol in (2, 3, 4, 5):
            with self.subTest(rol=id_rol):
                cliente.force_authenticate(user=self.usuarios[id_rol])
                resp = cliente.put(
                    f'/api/adopciones/{self.disponible.pk}/',
                    {'nombre': 'hack'},
                    format='json',
                )
                self.assertIn(
                    resp.status_code,
                    (status.HTTP_403_FORBIDDEN, status.HTTP_405_METHOD_NOT_ALLOWED),
                )
