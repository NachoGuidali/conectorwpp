import logging
import requests
from datetime import timedelta
from celery import shared_task
from django.utils import timezone

logger = logging.getLogger('apps.whatsapp')


def auto_asignar_agente(conv) -> bool:
    """
    Asegura que la conversación (y su contacto) tengan agente.
    Retorna True si quedó asignada, False si no hay agentes activos.
    """
    from apps.contacts.asignacion import asegurar_agente
    return asegurar_agente(conv=conv) is not None


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def process_incoming_message(self, message_data: dict, numero_id: int = None):
    from .models import Conversacion, Mensaje, NumeroWhatsApp

    phone = message_data.get('from_phone', '')
    if not phone:
        return
    if not phone.startswith('+'):
        phone = '+' + phone

    try:
        numero = None
        if numero_id:
            numero = NumeroWhatsApp.objects.filter(pk=numero_id).first()
        if numero is None:
            numero = NumeroWhatsApp.objects.filter(activo=True).order_by('orden').first()
        if numero is None:
            logger.error('No hay NumeroWhatsApp activo para procesar mensaje de %s', phone)
            return

        # Buscar o crear contacto automáticamente al primer mensaje
        from apps.contacts.models import Contacto
        contact_name = message_data.get('contact_name', '')
        contacto, _ = Contacto.objects.get_or_create(
            telefono=phone,
            defaults={'nombre': contact_name or phone},
        )
        # Si el contacto existía pero le faltaba nombre, actualizarlo
        if not contacto.nombre or contacto.nombre == contacto.telefono:
            if contact_name:
                contacto.nombre = contact_name
                contacto.save(update_fields=['nombre'])

        conv, created = Conversacion.objects.get_or_create(
            telefono=phone,
            numero=numero,
            defaults={
                'nombre_contacto': contact_name,
                'contacto': contacto,
            },
        )
        if not created:
            update_fields = []
            if contact_name and not conv.nombre_contacto:
                conv.nombre_contacto = contact_name
                update_fields.append('nombre_contacto')
            if contacto and not conv.contacto_id:
                conv.contacto = contacto
                update_fields.append('contacto')
            if update_fields:
                conv.save(update_fields=update_fields)

        # Asegurar agente: el de la conversación, si no el dueño del contacto, si no por carga.
        # También reasigna si el agente actual fue desactivado.
        from apps.contacts.asignacion import asegurar_agente
        asegurar_agente(conv=conv, contacto=contacto)

        conv.ultimo_mensaje_at = message_data.get('timestamp', timezone.now())
        conv.mensajes_no_leidos = conv.mensajes_no_leidos + 1
        conv.ventana_activa = True
        conv.ventana_expira_at = timezone.now() + timedelta(hours=24)
        # Si estaba archivada y escribe de nuevo, desarchivar automáticamente (conversación y contacto)
        if conv.archivada or (contacto and contacto.archivado):
            from apps.contacts.archivo import desarchivar
            desarchivar(conv=conv, contacto=contacto, detalle='El cliente volvió a escribir')
            logger.info('Conv %s desarchivada automáticamente por nuevo mensaje', conv.pk)
        conv.save()

        msg_type = message_data.get('type', Mensaje.TIPO_TEXTO)
        media_url = message_data.get('media_url', '')
        message_id = message_data.get('message_id', '')

        # Para media recibida, descargar y guardar localmente (evita .enc)
        if msg_type in ('image', 'audio', 'video', 'document', 'sticker') and message_id:
            from .sender import download_and_save_media
            local_url = download_and_save_media(
                message_id, conv.pk,
                filename=message_data.get('media_filename', ''),
                numero=numero,
            )
            if local_url:
                media_url = local_url

        mensaje = Mensaje.objects.create(
            conversacion=conv,
            whatsapp_message_id=message_id,
            direccion=Mensaje.DIR_ENTRANTE,
            tipo=msg_type,
            contenido=message_data.get('content', ''),
            media_url=media_url,
            media_id=message_data.get('media_id', ''),
            media_mime=message_data.get('media_mime', ''),
            media_filename=message_data.get('media_filename', ''),
            status=Mensaje.STATUS_ENTREGADO,
            timestamp=message_data.get('timestamp', timezone.now()),
        )

        # Detectar campaña y origen por link. No solo en el primer mensaje: si el cliente
        # ya tenía conversación (escribió antes, le llegó una difusión) y después entra
        # por un anuncio, la conversación existente también se etiqueta.
        updates = {}
        if message_data.get('entry_point_source') == 'click_to_chat_link' and not conv.ingreso_por_link:
            updates['ingreso_por_link'] = True
            conv.ingreso_por_link = True

        if not conv.campana_id:
            from .models import Campana
            campana = Campana.detectar(message_data.get('content', ''))
            if campana:
                updates['campana'] = campana
                conv.campana = campana

        if updates:
            Conversacion.objects.filter(pk=conv.pk).update(**updates)

        # Avanzar etapa del contacto de "Nuevo" a "Contactado" al primer mensaje
        if contacto:
            from apps.contacts.pipeline import avanzar_etapa_si_nuevo
            avanzar_etapa_si_nuevo(contacto)

        # Reenviar a n8n si el bot está activo. Se espera unos segundos: si el cliente
        # sigue escribiendo, la tarea de su último mensaje le pasa todo junto al bot.
        if conv.bot_n8n_activo:
            from django.conf import settings
            forward_to_n8n_task.apply_async(
                args=[conv.pk, mensaje.pk],
                countdown=getattr(settings, 'N8N_AGRUPAR_SEGUNDOS', 8),
            )

    except Exception as exc:
        logger.exception('Error processing message from %s: %s', phone, exc)
        raise self.retry(exc=exc)


@shared_task
def forward_to_n8n_task(conv_pk: int, mensaje):
    """
    Pasa al bot de n8n lo que escribió el cliente. `mensaje` es el pk del
    mensaje entrante que disparó la tarea; si después llegó otro, no hace nada
    (lo manda la tarea de ese otro), y si no, junta todos los entrantes que el
    bot todavía no recibió y los manda como un solo mensaje.
    """
    from django.db import transaction
    from .models import Conversacion, Mensaje

    if isinstance(mensaje, dict):
        # Tarea encolada antes del cambio (llevaba el message_data): se manda tal cual
        conv = Conversacion.objects.filter(pk=conv_pk).first()
        if conv is not None:
            _forward_to_n8n(conv, mensaje)
        return

    with transaction.atomic():
        conv = (
            Conversacion.objects.select_for_update(of=('self',))
            .select_related('numero', 'agente', 'campana').filter(pk=conv_pk).first()
        )
        if conv is None or not conv.bot_n8n_activo:
            return
        entrantes = Mensaje.objects.filter(conversacion=conv, direccion=Mensaje.DIR_ENTRANTE)
        if entrantes.filter(pk__gt=mensaje).exists():
            return  # el cliente siguió escribiendo: lo agrupa la tarea del último mensaje
        lote = entrantes.filter(pk__lte=mensaje)
        if conv.bot_n8n_ultimo_mensaje:
            lote = lote.filter(pk__gt=conv.bot_n8n_ultimo_mensaje)
        else:
            # Conversaciones de antes del cambio: lo que escribió desde la última respuesta, hasta 2 minutos atrás
            disparador = entrantes.filter(pk=mensaje).values_list('timestamp', flat=True).first()
            ultima_salida = (
                Mensaje.objects.filter(conversacion=conv, direccion=Mensaje.DIR_SALIENTE, pk__lt=mensaje)
                .order_by('-pk').values_list('pk', flat=True).first()
            )
            if ultima_salida:
                lote = lote.filter(pk__gt=ultima_salida)
            if disparador:
                lote = lote.filter(timestamp__gte=disparador - timedelta(minutes=2))
        lote = list(lote.order_by('pk'))
        if not lote:
            return
        Conversacion.objects.filter(pk=conv.pk).update(bot_n8n_ultimo_mensaje=lote[-1].pk)

    if len(lote) > 1:
        logger.info('Conv %s: %d mensajes agrupados para el bot', conv.pk, len(lote))
    _forward_to_n8n(conv, _agrupar_para_n8n(conv, lote))


def _agrupar_para_n8n(conv, lote):
    """Une varios mensajes entrantes en uno: textos en orden, uno por línea; el tipo es el del último adjunto."""
    from .models import Mensaje
    textos = [m.contenido.strip() for m in lote if (m.contenido or '').strip()]
    adjuntos = [m for m in lote if m.tipo != Mensaje.TIPO_TEXTO]
    ultimo = lote[-1]
    return {
        'from_phone': conv.telefono,
        'content': '\n'.join(textos),
        'type': adjuntos[-1].tipo if adjuntos else Mensaje.TIPO_TEXTO,
        'message_id': ultimo.whatsapp_message_id,
        'timestamp': ultimo.timestamp,
        'agrupados': len(lote),
    }


def _forward_to_n8n(conv, message_data: dict):
    from django.conf import settings
    # Per-number URL takes precedence over the global .env setting
    n8n_url = (getattr(conv.numero, 'n8n_webhook_url', '') or getattr(settings, 'N8N_WEBHOOK_URL', '')).strip()
    if not n8n_url:
        return
    crm_api_key = getattr(settings, 'CRM_API_KEY', '')
    public_url = getattr(settings, 'PUBLIC_URL', '')
    payload = {
        'event': 'message_received',
        'phone': message_data.get('from_phone', ''),
        'contact_name': conv.nombre_contacto or '',
        'message': message_data.get('content', ''),
        'message_type': message_data.get('type', 'text'),
        'message_id': message_data.get('message_id', ''),
        'conversation_id': conv.pk,
        'timestamp': message_data.get('timestamp', timezone.now()).isoformat()
            if hasattr(message_data.get('timestamp', ''), 'isoformat')
            else str(message_data.get('timestamp', '')),
        'vendedor': conv.agente.email if conv.agente else '',
        'anuncio': conv.campana.nombre if conv.campana_id else '',
        'origen_conversacion': conv.origen_conversacion,
        'mensajes_agrupados': message_data.get('agrupados', 1),
        # {grupo: hay alguien en turno}: el bot avisa "fuera de horario" si no hay nadie
        'grupos_disponibles': _grupos_disponibles_seguro(),
        # Para que n8n pueda responder de vuelta al CRM:
        'crm_reply_url': f'{public_url}/whatsapp/api/enviar/',
        'crm_api_key': crm_api_key,
    }
    try:
        r = requests.post(n8n_url, json=payload, timeout=10)
        r.raise_for_status()
        logger.info('Mensaje reenviado a n8n para conv %s (status %s)', conv.pk, r.status_code)
    except Exception as e:
        logger.warning('Error reenviando a n8n conv %s: %s', conv.pk, e)


@shared_task(max_retries=3, default_retry_delay=30)
def send_lead_to_crm_task(conv_pk: int):
    """Envía un lead nuevo al CRM externo (sólo en la creación de la conversación)."""
    from django.conf import settings
    from .models import Conversacion
    url = getattr(settings, 'CRM_LEAD_WEBHOOK_URL', '').strip()
    if not url:
        return
    try:
        conv = Conversacion.objects.select_related('contacto__etapa', 'agente', 'campana').get(pk=conv_pk)
    except Conversacion.DoesNotExist:
        return
    c = conv.contacto
    payload = {
        'telefono': conv.telefono,
        'nombre': conv.nombre_contacto or (c.nombre if c else ''),
        'integracion': 'conector SupReg',
        'campaign': conv.campana.nombre if conv.campana else ((c.grupo if c else '') or ''),
        'anuncio': conv.campana.nombre if conv.campana else '',
        'vendedor': conv.agente.email if conv.agente else '',
        'email': (c.email if c else '') or '',
        'etapa': (c.etapa.nombre if c and c.etapa else '') or '',
        'notas': (c.notas if c else '') or '',
        'origen': conv.origen_conversacion,
        'conversation_id': conv.pk,
        'created_at': conv.created_at.isoformat(),
    }
    try:
        logger.info('Enviando lead al CRM externo para conv %s: %s', conv.pk, payload)
        r = requests.post(url, json=payload, timeout=10)
        logger.info('Respuesta CRM conv %s — status %s — body: %s', conv.pk, r.status_code, r.text[:500])
        r.raise_for_status()
    except Exception as e:
        logger.warning('Error enviando lead al CRM externo para conv %s: %s', conv.pk, e)


@shared_task
def liberar_asesor_n8n_task(phone: str):
    from django.conf import settings
    url = getattr(settings, 'N8N_LIBERAR_ASESOR_URL', '').strip()
    if not url:
        return
    try:
        r = requests.post(url, json={'phone': phone.lstrip('+')}, timeout=10)
        r.raise_for_status()
        logger.info('Notificado liberar-asesor a n8n para %s (status %s)', phone, r.status_code)
    except Exception as e:
        logger.warning('Error notificando liberar-asesor a n8n para %s: %s', phone, e)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def send_whatsapp_message_task(self, mensaje_id: int):
    from .models import Mensaje
    from .sender import describir_error, numero_sin_whatsapp, send_text_message
    msg = Mensaje.objects.select_related('conversacion__numero').get(pk=mensaje_id)
    try:
        result = send_text_message(msg.conversacion.telefono, msg.contenido, numero=msg.conversacion.numero)
        Mensaje.objects.filter(pk=mensaje_id).update(
            whatsapp_message_id=result.get('id', ''),
            status=Mensaje.STATUS_ENVIADO,
            error_detalle='',
        )
    except Exception as exc:
        # Se marca fallido recién cuando no se va a reintentar: si no, el agente
        # lo reenviaría a mano y el reintento lo duplicaría.
        definitivo = numero_sin_whatsapp(exc) or self.request.retries >= self.max_retries
        if definitivo:
            Mensaje.objects.filter(pk=mensaje_id).update(
                status=Mensaje.STATUS_FALLIDO,
                error_detalle=describir_error(exc, msg.conversacion.telefono),
            )
            logger.error('Mensaje %s no enviado: %s', mensaje_id, exc)
            return
        raise self.retry(exc=exc)


def _grupos_disponibles_seguro():
    try:
        from .derivacion import grupos_disponibles
        return grupos_disponibles()
    except Exception as e:
        logger.warning('No se pudo calcular la disponibilidad de grupos: %s', e)
        return {}


@shared_task
def asignar_conversaciones_en_espera():
    """Asigna las conversaciones derivadas a un grupo sin nadie en turno, cuando alguien entra."""
    from .derivacion import asignar_en_espera
    asignar_en_espera()


@shared_task
def expire_24h_windows():
    from .models import Conversacion
    updated = Conversacion.objects.filter(
        ventana_activa=True, ventana_expira_at__lt=timezone.now()
    ).update(ventana_activa=False)
    if updated:
        logger.info('Expired %d WhatsApp 24h windows', updated)


@shared_task
def asignar_conversaciones_sin_agente():
    """Red de seguridad: asigna conversaciones activas que hayan quedado sin agente
    (por ejemplo, si en algún momento no había ningún agente activo)."""
    from apps.contacts.asignacion import asegurar_agente
    from .models import Conversacion
    pendientes = list(
        Conversacion.objects.filter(agente__isnull=True, archivada=False, grupo_en_espera__isnull=True)
        .select_related('contacto__agente')
    )
    asignadas = sum(1 for conv in pendientes if asegurar_agente(conv=conv))
    if pendientes:
        logger.info('Conversaciones sin agente: %d asignadas de %d', asignadas, len(pendientes))
