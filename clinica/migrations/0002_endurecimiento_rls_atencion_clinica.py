"""
Endurecimiento de la tabla nueva ``atencion_clinica`` desde su creación (mismo patrón que
realtime/0002_endurecimiento_rls): ENABLE ROW LEVEL SECURITY (sin FORCE: Django se conecta como
owner y no le aplica) + REVOKE ALL a PUBLIC/anon/authenticated en tabla y secuencia.
No toca datos ni otras tablas. Si los roles de Supabase no existen (PostgreSQL local), solo se
revoca a PUBLIC.
"""
from django.db import migrations

ENDURECER = """
DO $$
DECLARE
  seq text;
  r text;
BEGIN
  EXECUTE 'ALTER TABLE public.atencion_clinica ENABLE ROW LEVEL SECURITY';
  EXECUTE 'REVOKE ALL ON TABLE public.atencion_clinica FROM PUBLIC';
  seq := pg_get_serial_sequence('public.atencion_clinica', 'id_atencion');
  IF seq IS NOT NULL THEN
    EXECUTE format('REVOKE ALL ON SEQUENCE %s FROM PUBLIC', seq);
  END IF;
  FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('REVOKE ALL ON TABLE public.atencion_clinica FROM %I', r);
      IF seq IS NOT NULL THEN
        EXECUTE format('REVOKE ALL ON SEQUENCE %s FROM %I', seq, r);
      END IF;
    END IF;
  END LOOP;
END $$;
"""

REVERTIR = """
ALTER TABLE public.atencion_clinica DISABLE ROW LEVEL SECURITY;
"""


def _solo_postgres(sql):
    def aplicar(apps, schema_editor):
        if schema_editor.connection.vendor == 'postgresql':
            # params=None: el SQL usa format('%I'/'%s') de PostgreSQL, no marcadores de psycopg.
            schema_editor.execute(sql, params=None)
    return aplicar


class Migration(migrations.Migration):

    dependencies = [
        ('clinica', '0001_atencion_clinica'),
    ]

    operations = [
        migrations.RunPython(_solo_postgres(ENDURECER), _solo_postgres(REVERTIR)),
    ]
