"""
Derivación de conversaciones a un grupo de agentes respetando el turno.

Si hay alguien del grupo en turno, la conversación va al que menos carga tiene.
Si no hay nadie, queda sin agente "en espera" del grupo, y se asigna sola
cuando alguien del grupo entra en turno (al iniciar sesión, al activar el
botón de turno o cuando empieza su horario: tarea periódica).
"""
import logging

from django.utils import timezone

logger = logging.getLogger('apps.whatsapp')


def grupos_disponibles(ahora=None):
    """{nombre del grupo: hay alguien en turno} para todos los grupos (se le pasa al bot)."""
    from .models import GrupoAgentes
    return {g.nombre: bool(g.agentes_en_turno(ahora)) for g in GrupoAgentes.objects.all()}


def derivar_a_grupo(conv, grupo, extra=None, ahora=None):
    """
    Deriva `conv` al grupo. Devuelve el agente asignado, o None si quedó en espera.
    `extra`: otros campos a actualizar en la conversación (ej. bot_n8n_activo).
    """
    from .models import Conversacion
    extra = dict(extra or {})
    agente = grupo.agente_en_turno(ahora)
    if agente:
        campos = {'agente': agente, 'grupo_en_espera': None, 'en_espera_desde': None}
    else:
        campos = {'agente': None, 'grupo_en_espera': grupo, 'en_espera_desde': ahora or timezone.now()}
    campos.update(estado=Conversacion.ESTADO_ABIERTA, **extra)
    Conversacion.objects.filter(pk=conv.pk).update(**campos)
    for k, v in campos.items():
        setattr(conv, k, v)
    if agente:
        logger.info('Conv %s derivada al grupo "%s" → %s', conv.pk, grupo.nombre, agente.username)
    else:
        logger.info('Conv %s en espera del grupo "%s": nadie en turno', conv.pk, grupo.nombre)
    return agente


def asignar_en_espera(ahora=None):
    """Asigna las conversaciones en espera (la más vieja primero) a quien esté en turno en su grupo."""
    from .models import Conversacion
    pendientes = list(
        Conversacion.objects.filter(grupo_en_espera__isnull=False, archivada=False)
        .select_related('grupo_en_espera').order_by('en_espera_desde', 'pk')
    )
    sin_nadie = set()
    asignadas = 0
    for conv in pendientes:
        grupo = conv.grupo_en_espera
        if grupo.pk in sin_nadie:
            continue
        agente = grupo.agente_en_turno(ahora)
        if agente is None:
            sin_nadie.add(grupo.pk)
            continue
        actualizadas = Conversacion.objects.filter(pk=conv.pk, grupo_en_espera=grupo).update(
            agente=agente, grupo_en_espera=None, en_espera_desde=None,
        )
        if actualizadas:
            asignadas += 1
            logger.info('Conv %s en espera de "%s" asignada a %s', conv.pk, grupo.nombre, agente.username)
    return asignadas
