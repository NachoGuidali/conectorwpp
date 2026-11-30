"""
Busca un texto en los mensajes de las conversaciones y cuenta cuántas lo tienen.
No distingue mayúsculas/minúsculas.

Uso:
    python manage.py buscar_mensajes "Ref: GADS"                 # en cualquier mensaje entrante
    python manage.py buscar_mensajes "Ref: GADS" --primer        # solo en el primer mensaje del cliente
    python manage.py buscar_mensajes "Ref: GADS" --desde 2026-11-01 --hasta 2026-11-30
    python manage.py buscar_mensajes "Ref: GADS" --listar        # además lista las conversaciones
    python manage.py buscar_mensajes "Ref: GADS" --csv /tmp/gads.csv
    python manage.py buscar_mensajes "hola" --salientes          # buscar en lo que mandamos nosotros
"""
import csv
from datetime import datetime, time as dtime

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, F, OuterRef, Subquery
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.whatsapp.models import Mensaje


def _fecha(valor, fin=False):
    try:
        d = datetime.strptime(valor, '%Y-%m-%d').date()
    except ValueError:
        raise CommandError(f'Fecha inválida: {valor} (usá AAAA-MM-DD)')
    return timezone.make_aware(datetime.combine(d, dtime.max if fin else dtime.min))


class Command(BaseCommand):
    help = 'Cuenta (y opcionalmente lista) las conversaciones cuyos mensajes contienen un texto.'

    def add_arguments(self, parser):
        parser.add_argument('texto', help='Texto a buscar (sin distinguir mayúsculas).')
        parser.add_argument('--primer', action='store_true',
                            help='Buscar solo en el primer mensaje entrante de cada conversación.')
        parser.add_argument('--salientes', action='store_true',
                            help='Buscar en los mensajes salientes en vez de los entrantes.')
        parser.add_argument('--desde', help='AAAA-MM-DD (fecha del mensaje).')
        parser.add_argument('--hasta', help='AAAA-MM-DD inclusive.')
        parser.add_argument('--listar', action='store_true', help='Listar las conversaciones encontradas.')
        parser.add_argument('--csv', dest='archivo_csv', help='Guardar el detalle en este archivo CSV.')

    def handle(self, *args, texto, primer, salientes, desde, hasta, listar, archivo_csv, **opts):
        if primer and salientes:
            raise CommandError('--primer y --salientes no se pueden combinar.')
        direccion = Mensaje.DIR_SALIENTE if salientes else Mensaje.DIR_ENTRANTE

        qs = Mensaje.objects.filter(direccion=direccion, borrado=False)
        if primer:
            primer_id = (
                Mensaje.objects.filter(conversacion=OuterRef('conversacion'), direccion=Mensaje.DIR_ENTRANTE)
                .order_by('timestamp', 'pk').values('pk')[:1]
            )
            qs = qs.annotate(primer_id=Subquery(primer_id)).filter(pk=F('primer_id'))
        qs = qs.filter(contenido__icontains=texto)
        if desde:
            qs = qs.filter(timestamp__gte=_fecha(desde))
        if hasta:
            qs = qs.filter(timestamp__lte=_fecha(hasta, fin=True))

        total_mensajes = qs.count()
        conv_ids = list(qs.values_list('conversacion_id', flat=True).distinct())

        donde = 'el primer mensaje' if primer else ('mensajes salientes' if salientes else 'mensajes entrantes')
        rango = ''
        if desde or hasta:
            rango = f' ({desde or "inicio"} → {hasta or "hoy"})'
        self.stdout.write(self.style.SUCCESS(
            f'"{texto}" en {donde}{rango}: {len(conv_ids)} conversaciones, {total_mensajes} mensajes.'
        ))

        if not conv_ids:
            return

        # Conversaciones por día (fecha del primer mensaje que coincide)
        por_dia = (
            qs.order_by().annotate(dia=TruncDate('timestamp', tzinfo=timezone.get_current_timezone()))
            .values('dia').annotate(convs=Count('conversacion', distinct=True)).order_by('dia')
        )
        self.stdout.write('\nPor día:')
        for fila in por_dia:
            self.stdout.write(f'  {fila["dia"]:%Y-%m-%d}  {fila["convs"]}')

        if not (listar or archivo_csv):
            return

        # Primera coincidencia de cada conversación
        filas = {}
        for m in qs.select_related('conversacion', 'conversacion__agente', 'conversacion__contacto').order_by('timestamp', 'pk'):
            if m.conversacion_id in filas:
                continue
            c = m.conversacion
            filas[m.conversacion_id] = {
                'fecha': timezone.localtime(m.timestamp).strftime('%Y-%m-%d %H:%M'),
                'telefono': c.telefono,
                'nombre': (c.contacto.nombre if c.contacto else '') or c.nombre_contacto,
                'agente': (c.agente.get_full_name() or c.agente.username) if c.agente else '',
                'estado': c.estado,
                'mensaje': ' '.join((m.contenido or '').split())[:200],
            }

        if listar:
            self.stdout.write('\nConversaciones:')
            for f in filas.values():
                self.stdout.write(
                    f'  {f["fecha"]}  {f["telefono"]:<16} {f["nombre"][:25]:<25} '
                    f'{f["agente"][:20]:<20} {f["mensaje"][:80]}'
                )

        if archivo_csv:
            with open(archivo_csv, 'w', newline='', encoding='utf-8') as fh:
                w = csv.writer(fh)
                w.writerow(['fecha', 'telefono', 'nombre', 'agente', 'estado', 'mensaje'])
                for f in filas.values():
                    w.writerow([f['fecha'], f['telefono'], f['nombre'], f['agente'], f['estado'], f['mensaje']])
            self.stdout.write(self.style.SUCCESS(f'\nCSV guardado en {archivo_csv}'))

