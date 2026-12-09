"""
Lista los contactos con el teléfono mal cargado (no modifica nada).
No incluye a quienes ya nos escribieron: si llegó un mensaje, el número funciona.

Uso:
    python manage.py revisar_telefonos
    python manage.py revisar_telefonos --csv /app/telefonos.csv
"""
import csv

from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from apps.contacts.models import Contacto
from apps.contacts.telefonos import error_telefono, sugerir_telefono
from apps.whatsapp.models import Mensaje


class Command(BaseCommand):
    help = 'Lista los contactos con el teléfono mal cargado.'

    def add_arguments(self, parser):
        parser.add_argument('--csv', dest='archivo_csv', help='Guardar el listado en este archivo CSV.')

    def handle(self, *args, archivo_csv, **opts):
        entrantes = Mensaje.objects.filter(
            conversacion__telefono=OuterRef('telefono'), direccion=Mensaje.DIR_ENTRANTE,
        )
        contactos = (
            Contacto.objects.filter(~Exists(entrantes)).select_related('agente').order_by('pk')
        )
        filas = []
        for c in contactos.iterator():
            error = error_telefono(c.telefono)
            if error:
                agente = (c.agente.get_full_name() or c.agente.username) if c.agente else ''
                filas.append([c.pk, c.nombre, c.telefono, agente, sugerir_telefono(c.telefono), error])

        for pk, nombre, telefono, agente, _, error in filas:
            self.stdout.write(f'  #{pk:<6} {nombre[:25]:<25} {agente[:20]:<20} {error}')
        self.stdout.write(self.style.SUCCESS(f'\n{len(filas)} contactos con el teléfono mal cargado.'))

        if archivo_csv:
            with open(archivo_csv, 'w', newline='', encoding='utf-8-sig') as fh:
                w = csv.writer(fh)
                w.writerow(['id', 'nombre', 'telefono', 'agente', 'telefono_sugerido', 'problema'])
                w.writerows(filas)
            self.stdout.write(f'CSV guardado en {archivo_csv}')
