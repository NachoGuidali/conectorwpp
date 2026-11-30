"""
Asigna la campaña a conversaciones que quedaron sin campaña aunque el cliente
mandó la keyword de un anuncio (pasaba cuando el cliente ya tenía conversación
abierta antes de entrar por el anuncio: solo se detectaba en el primer mensaje).

Uso:
    python manage.py reparar_campanas             # solo muestra qué cambiaría
    python manage.py reparar_campanas --aplicar
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.whatsapp.models import Campana, Conversacion, Mensaje


class Command(BaseCommand):
    help = 'Asigna campaña a conversaciones sin campaña cuyos mensajes entrantes tienen la keyword de un anuncio.'

    def add_arguments(self, parser):
        parser.add_argument('--aplicar', action='store_true', help='Guardar los cambios (sin esto es simulación).')

    def handle(self, *args, aplicar, **opts):
        campanas = [c for c in Campana.objects.filter(activa=True) if c.keyword.strip()]
        if not campanas:
            self.stdout.write('No hay campañas activas.')
            return

        # conv_id -> (timestamp de la primera coincidencia, campaña)
        encontradas = {}
        otra_campana = {}
        for campana in campanas:
            msgs = (
                Mensaje.objects.filter(
                    direccion=Mensaje.DIR_ENTRANTE,
                    contenido__icontains=campana.keyword.strip(),
                )
                .values_list('conversacion_id', 'conversacion__campana_id', 'timestamp')
                .order_by('timestamp')
            )
            for conv_id, campana_actual, ts in msgs:
                if campana_actual:
                    if campana_actual != campana.pk:
                        otra_campana.setdefault(conv_id, (campana, campana_actual))
                    continue
                previo = encontradas.get(conv_id)
                if previo is None or ts < previo[0]:
                    encontradas[conv_id] = (ts, campana)

        convs = Conversacion.objects.in_bulk(list(encontradas))
        por_campana = {}
        self.stdout.write(f'Conversaciones sin campaña con keyword de anuncio: {len(encontradas)}\n')
        for conv_id, (ts, campana) in sorted(encontradas.items(), key=lambda x: x[1][0]):
            conv = convs[conv_id]
            por_campana[campana.nombre] = por_campana.get(campana.nombre, 0) + 1
            self.stdout.write(
                f'  {timezone.localtime(ts):%Y-%m-%d %H:%M}  {conv.telefono:<16} '
                f'{(conv.nombre_contacto or "")[:25]:<25} → {campana.nombre}'
            )

        if por_campana:
            self.stdout.write('\nPor campaña:')
            for nombre, n in sorted(por_campana.items()):
                self.stdout.write(f'  {nombre}: +{n}')

        if otra_campana:
            self.stdout.write(
                f'\n{len(otra_campana)} conversaciones ya tienen otra campaña y también mandaron '
                f'la keyword de un segundo anuncio (no se tocan).'
            )

        if not encontradas:
            return
        if not aplicar:
            self.stdout.write(self.style.WARNING('\nSimulación: no se guardó nada. Usá --aplicar para asignarlas.'))
            return

        actualizadas = 0
        for conv_id, (_, campana) in encontradas.items():
            actualizadas += Conversacion.objects.filter(pk=conv_id, campana__isnull=True).update(campana=campana)
        self.stdout.write(self.style.SUCCESS(f'\nListo: {actualizadas} conversaciones actualizadas.'))
