import logging
import random
import time

from celery import shared_task
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger('apps.whatsapp')

LOCK_TTL = 7200  # 2 horas máximo por difusión


def _personalizar(mensaje: str, dc) -> str:
    """Sustituye {variables} en el mensaje con datos del contacto."""
    if '{' not in mensaje:
        return mensaje

    contacto = dc.contacto
    # Siempre incluir el snapshot como fallback
    vals = {
        'nombre': dc.nombre or '',
        'telefono': dc.telefono or '',
        'email': '',
        'grupo': '',
    }

    if contacto:
        vals.update({
            'nombre': contacto.nombre or dc.nombre or '',
            'telefono': contacto.telefono or dc.telefono or '',
            'email': contacto.email or '',
            'grupo': contacto.grupo or '',
        })
        # Campos personalizados — iterar objetos con prefetch
        try:
            for vc in contacto.valores.select_related('campo').all():
                if vc.campo_id and vc.campo:
                    vals[vc.campo.nombre] = vc.valor or ''
        except Exception as e:
            logger.warning('Error cargando campos personalizados para %s: %s', dc.telefono, e)

    result = mensaje
    for key, value in vals.items():
        result = result.replace(f'{{{key}}}', value)

    if result != mensaje:
        logger.info('Variables sustituidas para %s: %s → %s', dc.telefono, list(vals.keys()), result[:80])

    return result


def numero_de_envio():
    """
    NumeroWhatsApp por el que salen las difusiones: el de la instancia que usa
    el sender por defecto; si no hay uno así, el primero activo.
    """
    from apps.whatsapp.models import NumeroWhatsApp
    from apps.whatsapp.sender import _instance
    activos = NumeroWhatsApp.objects.filter(activo=True).order_by('orden', 'pk')
    return activos.filter(instance_name=_instance(None)).first() or activos.first()


def registrar_en_inbox(dc, mensaje, msg_id, enviado_at, iniciador=None, numero=None):
    """
    Deja el mensaje de difusión enviado en la conversación del destinatario
    (la crea si no existe) para que se vea en el inbox y en la ficha del contacto.
    Devuelve (conversacion, mensaje_creado).
    """
    from apps.whatsapp.models import Conversacion, Mensaje
    from apps.contacts.asignacion import asegurar_agente

    numero = numero or numero_de_envio()
    if numero is None:
        raise RuntimeError('No hay ningún NumeroWhatsApp activo')

    # Una conversación por (teléfono, número): la respuesta del cliente llega al número que le escribió
    conv = Conversacion.objects.filter(telefono=dc.telefono, numero=numero).first()
    if conv is None:
        conv = Conversacion.objects.create(
            telefono=dc.telefono,
            numero=numero,
            nombre_contacto=dc.nombre or dc.telefono,
            contacto=dc.contacto,
            origen_conversacion=Conversacion.ORIGEN_SALIENTE,
            ultimo_mensaje_at=enviado_at,
        )
    else:
        update_fields = {}
        if not conv.ultimo_mensaje_at or conv.ultimo_mensaje_at < enviado_at:
            update_fields['ultimo_mensaje_at'] = enviado_at
        if not conv.contacto_id and dc.contacto_id:
            update_fields['contacto_id'] = dc.contacto_id
            conv.contacto = dc.contacto
        if not conv.nombre_contacto and dc.nombre:
            update_fields['nombre_contacto'] = dc.nombre
        if update_fields:
            Conversacion.objects.filter(pk=conv.pk).update(**update_fields)

    # Dueño: el del contacto; si no tiene, quien creó la difusión (si es agente); si no, por carga
    asegurar_agente(conv=conv, contacto=conv.contacto, iniciador=iniciador)

    if msg_id and Mensaje.objects.filter(conversacion=conv, whatsapp_message_id=msg_id).exists():
        return conv, False
    Mensaje.objects.create(
        conversacion=conv,
        whatsapp_message_id=msg_id,
        direccion=Mensaje.DIR_SALIENTE,
        tipo=Mensaje.TIPO_TEXTO,
        contenido=mensaje,
        status=Mensaje.STATUS_ENVIADO,
        timestamp=enviado_at,
    )
    return conv, True


def _lock_key(difusion_id):
    return f'difusion_lock_{difusion_id}'


def _acquire_lock(cache, difusion_id):
    from django.core.cache import cache as django_cache
    c = cache or django_cache
    return c.add(_lock_key(difusion_id), '1', LOCK_TTL)


def _release_lock(difusion_id):
    from django.core.cache import cache
    cache.delete(_lock_key(difusion_id))


@shared_task(bind=True, max_retries=0)
def send_difusion_task(self, difusion_id: int):
    from django.core.cache import cache
    from .models import Difusion, DifusionContacto
    from apps.whatsapp.sender import describir_error, send_text_message

    try:
        difusion = Difusion.objects.select_related('numero', 'creado_por').get(pk=difusion_id)
    except Difusion.DoesNotExist:
        logger.error('Difusion %s not found', difusion_id)
        return

    estados_validos = (Difusion.ESTADO_BORRADOR, Difusion.ESTADO_ENVIANDO)
    if difusion.estado not in estados_validos:
        logger.warning('Difusion %s already in state %s, skipping', difusion_id, difusion.estado)
        return

    # Lock para evitar dos workers en paralelo sobre la misma difusión
    if not _acquire_lock(cache, difusion_id):
        logger.warning('Difusion %s already running (lock active), skipping', difusion_id)
        return

    try:
        Difusion.objects.filter(pk=difusion_id).update(
            estado=Difusion.ESTADO_ENVIANDO,
            enviado_at=timezone.now(),
        )

        pendientes = list(
            DifusionContacto.objects
            .filter(difusion_id=difusion_id, estado='pending')
            .select_related('contacto')
            .prefetch_related('contacto__valores__campo')
        )

        logger.info('Difusion %s: %d pending recipients', difusion_id, len(pendientes))

        if not pendientes:
            Difusion.objects.filter(pk=difusion_id).update(estado=Difusion.ESTADO_COMPLETADA)
            logger.info('Difusion %s: no pending recipients, marking completed', difusion_id)
            return

        mensaje_base = difusion.get_mensaje_texto()
        # Número elegido; las difusiones viejas (sin número) salen por la instancia por defecto
        numero = difusion.numero
        numero_inbox = numero or numero_de_envio()
        first = True

        for dc in pendientes:
            if not first:
                time.sleep(random.uniform(20, 40))
            first = False
            try:
                mensaje = _personalizar(mensaje_base, dc)
                result = send_text_message(dc.telefono, mensaje, numero=numero)
                msg_id = result.get('id', '')
                now = timezone.now()

                DifusionContacto.objects.filter(pk=dc.pk).update(
                    estado='sent',
                    whatsapp_message_id=msg_id,
                    enviado_at=now,
                )
                Difusion.objects.filter(pk=difusion_id).update(enviados=F('enviados') + 1)

                # Registrar en inbox
                try:
                    registrar_en_inbox(dc, mensaje, msg_id, now, iniciador=difusion.creado_por,
                                       numero=numero_inbox)
                except Exception as inbox_err:
                    logger.exception('Error registrando en inbox para %s: %s', dc.telefono, inbox_err)
            except Exception as e:
                logger.error('Difusion %s: error sending to %s: %s', difusion_id, dc.telefono, e)
                DifusionContacto.objects.filter(pk=dc.pk).update(
                    estado='failed',
                    error=describir_error(e, dc.telefono)[:500],
                )
                Difusion.objects.filter(pk=difusion_id).update(fallidos=F('fallidos') + 1)

        Difusion.objects.filter(pk=difusion_id).update(estado=Difusion.ESTADO_COMPLETADA)
        logger.info('Difusion %s completed', difusion_id)

    finally:
        _release_lock(difusion_id)
