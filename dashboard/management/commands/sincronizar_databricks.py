"""Comando de gestión para sincronizar agregados no sensibles desde Supabase hacia Databricks."""

from django.core.management.base import BaseCommand, CommandError

from dashboard.services.databricks_service import (
    DatabricksConfigError,
    DatabricksQueryError,
    sincronizar_hacia_databricks,
)


class Command(BaseCommand):
    help = 'Sincroniza métricas agregadas (sin PII) desde Supabase hacia Databricks SQL Warehouse.'

    def handle(self, *args, **options):
        try:
            resultado = sincronizar_hacia_databricks()
        except (DatabricksConfigError, DatabricksQueryError) as exc:
            raise CommandError(str(exc)) from exc

        tablas = resultado.get('tablas') or {}
        self.stdout.write(
            self.style.SUCCESS(
                f"Sincronización completada en {resultado['catalog']}.{resultado['schema']} "
                f"(warehouse {resultado['warehouse_id']}): {tablas}"
            )
        )
