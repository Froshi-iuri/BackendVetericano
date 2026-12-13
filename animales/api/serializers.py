from rest_framework import serializers
from animales.fotos import normalizar_foto_animal
from animales.models import Responsables, Animal, EstadosAnimal, AnimalResponsable


class ResponsablesSerializer(serializers.ModelSerializer):
    class Meta:
        model = Responsables
        fields = '__all__'


class AnimalSerializer(serializers.ModelSerializer):
    raza_nombre = serializers.CharField(source='id_raza.nombre', read_only=True)
    # Se declara sin max_length para permitir data URI largas antes de subirlas a Cloudinary.
    foto_url = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Animal
        fields = '__all__'

    def validate_foto_url(self, value):
        return normalizar_foto_animal(value)


class EstadosAnimalSerializer(serializers.ModelSerializer):
    class Meta:
        model = EstadosAnimal
        fields = '__all__'


class AnimalResponsableSerializer(serializers.ModelSerializer):
    class Meta:
        model = AnimalResponsable
        fields = '__all__'
