import json
import logging
import re

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.generic import ListView
from django.views.decorators.csrf import csrf_exempt

from apps.users.models import User
from .models import Conversacion, Mensaje, PlantillaHSM, ConfiguracionWhatsApp, Campana, GrupoAgentes, NumeroWhatsApp
from .tasks import process_incoming_message, send_whatsapp_message_task
from .webhook import parse_incoming_webhook, verify_webhook_token

logger = logging.getLogger('apps.whatsapp')


class SupervisorRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.is_supervisor:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden('Solo supervisores y administradores.')
        return super().dispatch(request, *args, **kwargs)


def _numeros_visibles(user):
    """Números activos que el usuario puede ver: todos si es supervisor/admin, los asignados si es agente."""
    qs = NumeroWhatsApp.objects.filter(activo=True)
    if not user.can_see_all:
        assigned = qs.filter(agentes=user)
        if assigned.exists():
            qs = assigned
    return qs.distinct().order_by('orden', 'nombre')


def _get_convs_qs(user, include_archived=False, numero_id=None, grupo_id=None):
    from django.db.models import Q
    qs = Conversacion.objects.select_related('agente', 'campana', 'numero').order_by('-ultimo_mensaje_at', '-pk')
    if not include_archived:
        qs = qs.filter(archivada=False)
    if not user.can_see_all:
        qs = qs.filter(agente=user)
    qs = qs.filter(numero_id__in=_numeros_visibles(user).values_list('pk', flat=True))
    if numero_id:
        qs = qs.filter(numero_id=numero_id)
    if grupo_id:
        qs = qs.filter(agente__grupos_whatsapp__pk=grupo_id)
    return qs


@method_decorator(csrf_exempt, name='dispatch')
class WebhookView(View):
    def get(self, request):
        return HttpResponse('OK', status=200)

    def post(self, request):
        try:
            payload = json.loads(request.body)
        except Exception:
            return HttpResponse('Bad Request', status=400)

        # Identificar el NumeroWhatsApp por instance_name del payload
        instance_name = payload.get('instance', '')
        numero = None
        if instance_name:
            numero = NumeroWhatsApp.objects.filter(instance_name=instance_name, activo=True).first()
        if numero is None:
            numero = NumeroWhatsApp.objects.filter(activo=True).order_by('orden').first()

        # Verificar token contra el numero o el global
        token = request.headers.get('apikey', '')
        expected_token = (numero.webhook_token if numero else None) or ConfiguracionWhatsApp.get_setting('webhook_token')
        evo_api_key = (numero.get_api_key() if numero else None) or ConfiguracionWhatsApp.get_setting('evolution_api_key')
        if not verify_webhook_token(token, expected_token) and token != evo_api_key:
            return HttpResponse('Forbidden', status=403)

        try:
            event = payload.get('event', '')
            # Cache QR code delivered by webhook
            if event in ('QRCODE_UPDATED', 'qrcode.updated'):
                from django.core.cache import cache
                qr_data = payload.get('data', {})
                qr_obj = qr_data.get('qrcode', qr_data)
                qr_code = qr_obj.get('code', '')
                qr_b64 = qr_obj.get('base64', '')
                if qr_b64 and ',' in qr_b64:
                    qr_b64 = qr_b64.split(',', 1)[1]
                if qr_code:
                    cache_key = f'whatsapp_qr_code_{numero.pk}' if numero else 'whatsapp_qr_code'
                    cache.set(cache_key, qr_b64, timeout=55)
                    cache.set('whatsapp_qr_code', qr_b64, timeout=55)  # backward compat
                    cache.set('whatsapp_qr_text', qr_code, timeout=55)
                    logger.info('QR code cached from webhook (code len=%d)', len(qr_code))
                return HttpResponse('OK', status=200)
            messages_data = parse_incoming_webhook(payload)
            for msg_data in messages_data:
                process_incoming_message.delay(msg_data, numero_id=numero.pk if numero else None)
        except Exception as e:
            logger.exception('Webhook error: %s', e)
        return HttpResponse('OK', status=200)


def _etapas_si_contacto(conv):
    if conv is None or not conv.contacto_id:
        return []
    from apps.contacts.models import Etapa
    return list(Etapa.objects.all())


def _motivos_archivo():
    from apps.contacts.models import MotivoArchivo
    return list(MotivoArchivo.objects.filter(activo=True))


class InboxView(LoginRequiredMixin, View):
    template_name = 'whatsapp/inbox.html'

    def get(self, request):
        from django.db.models import Q, Count

        numeros = list(_numeros_visibles(request.user))
        numero_ids = [n.pk for n in numeros]

        # Calcular no leídos por número para las tabs
        unread_by_numero = dict(
            _get_convs_qs(request.user).filter(mensajes_no_leidos__gt=0)
            .values('numero_id').annotate(c=Count('pk')).values_list('numero_id', 'c')
        )
        for n in numeros:
            n.unread_count = unread_by_numero.get(n.pk, 0)

        # Número seleccionado (tab activa)
        numero_pk = request.GET.get('numero', '').strip()
        numero_sel = None
        if numero_pk and numero_pk.isdigit() and int(numero_pk) in numero_ids:
            numero_sel = int(numero_pk)
        elif len(numeros) == 1:
            numero_sel = numeros[0].pk

        grupo_id = request.GET.get('grupo', '').strip()
        if grupo_id and not grupo_id.isdigit():
            grupo_id = ''

        qs = _get_convs_qs(request.user, numero_id=numero_sel, grupo_id=grupo_id or None)

        q = request.GET.get('q', '').strip()
        if q:
            qs = qs.filter(Q(nombre_contacto__icontains=q) | Q(telefono__icontains=q))

        sin_agente = request.GET.get('sin_agente', '').strip()
        if sin_agente:
            qs = qs.filter(agente__isnull=True)

        solo_no_leidos = request.GET.get('no_leidos', '').strip()
        if solo_no_leidos:
            qs = qs.filter(mensajes_no_leidos__gt=0)

        sin_contacto = request.GET.get('sin_contacto', '').strip()
        if sin_contacto:
            qs = qs.filter(contacto__isnull=True)

        campana_id = request.GET.get('campana', '').strip()
        if campana_id:
            if campana_id == 'ninguna':
                qs = qs.filter(campana__isnull=True)
            else:
                qs = qs.filter(campana_id=campana_id)

        etapa_id = request.GET.get('etapa', '').strip()
        if etapa_id and etapa_id.isdigit():
            qs = qs.filter(contacto__etapa_id=etapa_id)

        archivadas = request.GET.get('archivadas', '').strip()
        if archivadas:
            qs = _get_convs_qs(request.user, include_archived=True, numero_id=numero_sel, grupo_id=grupo_id or None).filter(archivada=True)
            if q:
                qs = qs.filter(Q(nombre_contacto__icontains=q) | Q(telefono__icontains=q))
            if campana_id:
                if campana_id == 'ninguna':
                    qs = qs.filter(campana__isnull=True)
                else:
                    qs = qs.filter(campana_id=campana_id)
            if etapa_id and etapa_id.isdigit():
                qs = qs.filter(contacto__etapa_id=etapa_id)
            qs = qs.order_by('-ultimo_mensaje_at')

        conversaciones = list(qs[:100])
        unread_total = _get_convs_qs(request.user).filter(mensajes_no_leidos__gt=0).count()

        # Conversación seleccionada
        selected_conv = None
        mensajes = []
        plantillas = []
        agents = None
        last_msg_id = 0

        contacto_campos = []
        conv_pk = request.GET.get('conv', '').strip()
        if conv_pk:
            try:
                # Si viene del filtro archivadas, buscar también en archivadas
                if archivadas:
                    conv_qs = Conversacion.objects.filter(archivada=True)
                    if not request.user.can_see_all:
                        conv_qs = conv_qs.filter(agente=request.user)
                else:
                    conv_qs = _get_convs_qs(request.user)
                selected_conv = (
                    conv_qs
                    .select_related('contacto', 'campana')
                    .get(pk=int(conv_pk))
                )
                Conversacion.objects.filter(pk=selected_conv.pk).update(mensajes_no_leidos=0)
                msgs_qs = selected_conv.mensajes.order_by('timestamp')
                total = msgs_qs.count()
                mensajes = list(msgs_qs[max(0, total - 60):])
                plantillas = PlantillaHSM.objects.filter(activa=True)
                agents = User.objects.filter(is_active=True, rol=User.ROL_AGENTE).order_by('first_name', 'username')
                if request.user.can_see_all:
                    agents = User.objects.filter(is_active=True).order_by('first_name', 'username')
                last_msg = selected_conv.mensajes.order_by('timestamp').last()
                last_msg_id = last_msg.pk if last_msg else 0
                if selected_conv.contacto:
                    contacto_campos = selected_conv.contacto.get_campos_con_valores()
            except (Conversacion.DoesNotExist, ValueError):
                selected_conv = None

        campanas = Campana.objects.filter(activa=True).order_by('nombre')
        grupos_filtro = GrupoAgentes.objects.all() if request.user.can_see_all else GrupoAgentes.objects.none()
        grupos_reasignar = GrupoAgentes.objects.all()
        from apps.contacts.models import Etapa
        etapas_filtro = list(Etapa.objects.all())
        return render(request, self.template_name, {
            'conversaciones': conversaciones,
            'unread_total': unread_total,
            'q': q,
            'sin_agente': sin_agente,
            'solo_no_leidos': solo_no_leidos,
            'sin_contacto': sin_contacto,
            'archivadas': archivadas,
            'campana_id': campana_id,
            'campanas': campanas,
            'etapa_id': etapa_id,
            'etapas_filtro': etapas_filtro,
            'grupo_id': grupo_id,
            'grupos_filtro': grupos_filtro,
            'numeros': numeros,
            'numero_sel': numero_sel,
            'selected_conv': selected_conv,
            'mensajes': mensajes,
            'plantillas': plantillas,
            'agents': agents,
            'last_msg_id': last_msg_id,
            'contacto_campos': contacto_campos,
            'etapas': _etapas_si_contacto(selected_conv),
            'motivos_archivo': _motivos_archivo() if selected_conv else [],
            'grupos_reasignar': grupos_reasignar,
        })

    def post(self, request):
        conv_pk = request.POST.get('conv_pk', '').strip()
        if not conv_pk:
            return redirect('whatsapp:inbox')

        conv = get_object_or_404(_get_convs_qs(request.user, include_archived=True), pk=conv_pk)
        action = request.POST.get('action', '')

        if action == 'send_text':
            body = request.POST.get('body', '').strip()
            if body:
                msg = Mensaje.objects.create(
                    conversacion=conv, direccion=Mensaje.DIR_SALIENTE,
                    tipo=Mensaje.TIPO_TEXTO, contenido=body,
                    status=Mensaje.STATUS_PENDIENTE,
                    enviado_por=request.user, timestamp=timezone.now(),
                )
                send_whatsapp_message_task.delay(msg.pk)
                Conversacion.objects.filter(pk=conv.pk).update(ultimo_mensaje_at=timezone.now())
                if conv.contacto_id:
                    from apps.contacts.pipeline import avanzar_etapa_si_nuevo
                    avanzar_etapa_si_nuevo(conv.contacto)

        elif action == 'send_template':
            plantilla_id = request.POST.get('plantilla_id')
            if plantilla_id:
                plantilla = get_object_or_404(PlantillaHSM, pk=plantilla_id)
                vals = [request.POST.get(f'var_{i+1}', '') for i in range(len(plantilla.variables or []))]
                text = plantilla.preview(vals if any(vals) else None)
                try:
                    from .sender import describir_error, send_text_message
                    result = send_text_message(conv.telefono, text, numero=conv.numero)
                    Mensaje.objects.create(
                        conversacion=conv, direccion=Mensaje.DIR_SALIENTE,
                        tipo=Mensaje.TIPO_PLANTILLA, contenido=text,
                        whatsapp_message_id=result.get('id', ''),
                        status=Mensaje.STATUS_ENVIADO,
                        enviado_por=request.user, timestamp=timezone.now(),
                    )
                    Conversacion.objects.filter(pk=conv.pk).update(ultimo_mensaje_at=timezone.now())
                    if conv.contacto_id:
                        from apps.contacts.pipeline import avanzar_etapa_si_nuevo
                        avanzar_etapa_si_nuevo(conv.contacto)
                    messages.success(request, 'Plantilla enviada.')
                except Exception as e:
                    logger.error('Error enviando plantilla a %s: %s', conv.telefono, e)
                    messages.error(request, describir_error(e, conv.telefono))

        params = f'conv={conv.pk}'
        if request.POST.get('_q'):
            params += f'&q={request.POST.get("_q")}'
        if request.POST.get('_archivadas'):
            params += '&archivadas=1'
        if request.POST.get('_sin_contacto'):
            params += '&sin_contacto=1'
        from django.urls import reverse
        return redirect(f"{reverse('whatsapp:inbox')}?{params}")


class ConversacionMessagesAPIView(LoginRequiredMixin, View):
    def get(self, request, pk):
        conv = get_object_or_404(_get_convs_qs(request.user, include_archived=True), pk=pk)
        since_id = int(request.GET.get('since_id', 0))
        nuevos = conv.mensajes.filter(pk__gt=since_id).order_by('timestamp')
        if nuevos.exists():
            Conversacion.objects.filter(pk=pk).update(mensajes_no_leidos=0)
        return JsonResponse({'mensajes': [{
            'id': m.pk, 'direccion': m.direccion, 'tipo': m.tipo,
            'contenido': m.contenido, 'media_url': m.media_url,
            'media_filename': m.media_filename, 'media_mime': m.media_mime,
            'status': m.status, 'borrado': m.borrado,
            'timestamp': m.timestamp.strftime('%d/%m %H:%M'),
            'enviado_por': m.enviado_por.get_full_name() if m.enviado_por else '',
        } for m in nuevos]})


class DashboardSupervisorView(LoginRequiredMixin, View):
    template_name = 'whatsapp/dashboard_supervisor.html'

    def get(self, request):
        if not request.user.can_see_all:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden()

        from django.contrib.auth import get_user_model
        from django.db.models import Count, Q as Qm
        User = get_user_model()

        grupo_id = request.GET.get('grupo', '').strip()
        grupo_sel = None
        if grupo_id and grupo_id.isdigit():
            grupo_sel = GrupoAgentes.objects.filter(pk=grupo_id).first()

        agentes_qs = User.objects.filter(rol=User.ROL_AGENTE)
        if grupo_sel:
            agentes_qs = agentes_qs.filter(grupos_whatsapp=grupo_sel)

        agentes = (
            agentes_qs
            .annotate(
                total=Count('conversaciones', filter=Qm(conversaciones__archivada=False)),
                bot=Count('conversaciones', filter=Qm(conversaciones__archivada=False, conversaciones__bot_n8n_activo=True)),
                pendiente=Count('conversaciones', filter=Qm(conversaciones__archivada=False, conversaciones__estado='pendiente')),
                abierta=Count('conversaciones', filter=Qm(conversaciones__archivada=False, conversaciones__estado='abierta', conversaciones__bot_n8n_activo=False)),
                archivadas=Count('conversaciones', filter=Qm(conversaciones__archivada=True)),
                total_historial=Count('conversaciones'),
            )
            .order_by('-en_turno', 'username')
        )

        conv_base = Conversacion.objects.filter(archivada=False)
        if grupo_sel:
            conv_base = conv_base.filter(agente__grupos_whatsapp=grupo_sel)

        sin_asignar = Conversacion.objects.filter(
            agente__isnull=True, archivada=False
        ).select_related('grupo_en_espera').order_by('-ultimo_mensaje_at')[:20]

        sin_contacto = conv_base.filter(
            contacto__isnull=True
        ).select_related('agente').order_by('-ultimo_mensaje_at')[:50]

        # Detalle de convs por agente (para el panel expandible)
        agente_pk = request.GET.get('agente')
        convs_agente = []
        agente_sel = None
        if agente_pk:
            try:
                agente_sel = User.objects.get(pk=agente_pk, rol=User.ROL_AGENTE)
                convs_agente = Conversacion.objects.filter(
                    agente=agente_sel, archivada=False
                ).order_by('-ultimo_mensaje_at').select_related('contacto')[:50]
            except User.DoesNotExist:
                pass

        return render(request, self.template_name, {
            'agentes': agentes,
            'sin_asignar': sin_asignar,
            'sin_contacto': sin_contacto,
            'agente_sel': agente_sel,
            'convs_agente': convs_agente,
            'todos_agentes': User.objects.filter(rol=User.ROL_AGENTE, is_active=True).order_by('username'),
            'campanas': Campana.objects.filter(activa=True).order_by('nombre'),
            'grupos_filtro': GrupoAgentes.objects.all(),
            'grupo_sel': grupo_sel,
        })

    def post(self, request):
        """Reasignar todas las conversaciones de un agente a otro, o togglear su disponibilidad para la cola."""
        if not request.user.can_see_all:
            return JsonResponse({'ok': False, 'error': 'Sin permisos'}, status=403)

        from django.contrib.auth import get_user_model
        User = get_user_model()

        toggle_pk = request.POST.get('toggle_recibe_pk')
        if toggle_pk:
            agente = get_object_or_404(User, pk=toggle_pk, rol=User.ROL_AGENTE)
            agente.recibe_asignaciones = not agente.recibe_asignaciones
            agente.save(update_fields=['recibe_asignaciones'])
            return redirect(request.POST.get('next') or request.path)

        from apps.contacts.asignacion import redistribuir_cartera
        from django.contrib import messages as msgs
        desde = get_object_or_404(User, pk=request.POST.get('desde_agente') or 0)
        hacia_pk = request.POST.get('hacia_agente') or None
        hacia = get_object_or_404(User, pk=hacia_pk, is_active=True) if hacia_pk else None

        if hacia and hacia.pk == desde.pk:
            msgs.error(request, 'Elegí un agente distinto.')
        else:
            n = redistribuir_cartera(desde, destino=hacia, solo_abiertas=True, usuario=request.user)
            if n is None:
                msgs.error(request, 'No hay otro agente activo para redistribuir. No se movió nada.')
            elif hacia:
                msgs.success(request, f'{n} conversaciones reasignadas.')
            else:
                msgs.success(request, f'{n} conversaciones redistribuidas automáticamente.')
        return redirect(f"{request.path}?agente={desde.pk}")


class ConversacionesExportarView(LoginRequiredMixin, View):
    def get(self, request):
        if not request.user.can_see_all:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden()

        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter

        from django.utils.dateparse import parse_date
        fecha_desde = request.GET.get('desde', '').strip()
        fecha_hasta = request.GET.get('hasta', '').strip()
        origen = request.GET.get('origen', '').strip()

        from apps.contacts.models import CampoPersonalizado, ValorCampo
        campos_custom = list(CampoPersonalizado.objects.filter(activo=True).order_by('orden', 'etiqueta'))

        qs = (
            Conversacion.objects.all()
            .select_related('agente', 'contacto', 'contacto__etapa', 'campana')
            .prefetch_related('contacto__valores__campo')
            .order_by('-ultimo_mensaje_at')
        )

        if fecha_desde:
            d = parse_date(fecha_desde)
            if d:
                qs = qs.filter(created_at__date__gte=d)
        if fecha_hasta:
            d = parse_date(fecha_hasta)
            if d:
                qs = qs.filter(created_at__date__lte=d)
        if origen in ('entrante', 'saliente'):
            qs = qs.filter(origen_conversacion=origen)
        archivada_filter = request.GET.get('archivada', '').strip()
        if archivada_filter == 'si':
            qs = qs.filter(archivada=True)
        elif archivada_filter == 'no':
            qs = qs.filter(archivada=False)
        agente_filter = request.GET.get('agente', '').strip()
        if agente_filter == 'sin_agente':
            qs = qs.filter(agente__isnull=True)
        elif agente_filter.isdigit():
            qs = qs.filter(agente_id=int(agente_filter))
        campana_filter = request.GET.get('campana', '').strip()
        if campana_filter == 'sin_campana':
            qs = qs.filter(campana__isnull=True)
        elif campana_filter.isdigit():
            qs = qs.filter(campana_id=int(campana_filter))
        if request.GET.get('link_wpp', '').strip() == 'si':
            qs = qs.filter(ingreso_por_link=True)

        wb = Workbook()
        ws = wb.active
        ws.title = 'Conversaciones'
        headers = [
            'Nombre', 'Teléfono', 'Email contacto', 'Grupo', 'Etapa', 'Notas',
            'Agente', 'Email agente', 'Estado', 'Archivada', 'Origen', 'Campaña',
            'Viene de link WPP', 'Último mensaje', 'Creado',
        ] + [c.etiqueta for c in campos_custom]
        ws.append(headers)

        estado_labels = dict(Conversacion.ESTADO_CHOICES)
        for conv in qs:
            agente_nombre = ''
            agente_email = ''
            if conv.agente:
                agente_nombre = f"{conv.agente.first_name} {conv.agente.last_name}".strip() or conv.agente.username
                agente_email = conv.agente.email or ''
            c = conv.contacto
            nombre = (c.nombre if c else None) or conv.nombre_contacto or conv.telefono
            email_contacto = c.email if c else ''
            grupo = c.grupo if c else ''
            etapa = c.etapa.nombre if (c and c.etapa) else ''
            notas = c.notas if c else ''
            # Valores de campos personalizados (ya prefetcheados)
            if c:
                val_map = {v.campo_id: v.valor for v in c.valores.all()}
            else:
                val_map = {}
            custom_vals = [val_map.get(campo.pk, '') for campo in campos_custom]

            ws.append([
                nombre,
                conv.telefono,
                email_contacto,
                grupo,
                etapa,
                notas,
                agente_nombre,
                agente_email,
                estado_labels.get(conv.estado, conv.estado),
                'Sí' if conv.archivada else 'No',
                dict(Conversacion.ORIGEN_CHOICES).get(conv.origen_conversacion, conv.origen_conversacion),
                conv.campana.nombre if conv.campana else '',
                'Sí' if conv.ingreso_por_link else 'No',
                conv.ultimo_mensaje_at.strftime('%d/%m/%Y %H:%M') if conv.ultimo_mensaje_at else '',
                conv.created_at.strftime('%d/%m/%Y %H:%M') if conv.created_at else '',
            ] + custom_vals)

        for i in range(1, len(headers) + 1):
            ws.column_dimensions[get_column_letter(i)].width = 24

        filename = 'conversaciones'
        if fecha_desde or fecha_hasta:
            filename += f'_{fecha_desde or "inicio"}_{fecha_hasta or "hoy"}'
        filename += '.xlsx'

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        wb.save(response)
        return response


class SinContactoExportarView(LoginRequiredMixin, View):
    def get(self, request):
        if not request.user.can_see_all:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden()

        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter

        qs = (
            Conversacion.objects.filter(contacto__isnull=True, archivada=False)
            .select_related('agente')
            .order_by('-ultimo_mensaje_at')
        )

        wb = Workbook()
        ws = wb.active
        ws.title = 'Sin contacto'
        headers = ['Nombre / Teléfono', 'Teléfono', 'Agente', 'Estado', 'Último mensaje', 'Creado']
        ws.append(headers)

        estado_labels = dict(Conversacion.ESTADO_CHOICES)
        for conv in qs:
            agente_nombre = ''
            if conv.agente:
                agente_nombre = f"{conv.agente.first_name} {conv.agente.last_name}".strip() or conv.agente.username
            ws.append([
                conv.nombre_contacto or conv.telefono,
                conv.telefono,
                agente_nombre,
                estado_labels.get(conv.estado, conv.estado),
                conv.ultimo_mensaje_at.strftime('%d/%m/%Y %H:%M') if conv.ultimo_mensaje_at else '',
                conv.created_at.strftime('%d/%m/%Y %H:%M') if conv.created_at else '',
            ])

        for i in range(1, len(headers) + 1):
            ws.column_dimensions[get_column_letter(i)].width = 24

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="conversaciones_sin_contacto.xlsx"'
        wb.save(response)
        return response


class ReporteConversacionesView(LoginRequiredMixin, View):
    template_name = 'whatsapp/reporte_conversaciones.html'

    def _rango(self, request):
        import datetime
        hoy = timezone.localdate()
        desde_str = request.GET.get('desde', '')
        hasta_str = request.GET.get('hasta', '')
        try:
            desde = datetime.date.fromisoformat(desde_str) if desde_str else hoy - datetime.timedelta(days=29)
        except ValueError:
            desde = hoy - datetime.timedelta(days=29)
        try:
            hasta = datetime.date.fromisoformat(hasta_str) if hasta_str else hoy
        except ValueError:
            hasta = hoy
        return desde, hasta

    def _datos(self, desde, hasta):
        from django.db.models import Count
        from django.db.models.functions import TruncDate

        qs = Conversacion.objects.filter(created_at__date__gte=desde, created_at__date__lte=hasta)

        por_dia = list(
            qs.annotate(dia=TruncDate('created_at'))
            .values('dia').annotate(total=Count('pk')).order_by('dia')
        )
        por_agente = list(
            qs.values('agente__username', 'agente__first_name', 'agente__last_name')
            .annotate(total=Count('pk')).order_by('-total')
        )
        por_estado = list(
            qs.values('estado').annotate(total=Count('pk')).order_by('-total')
        )
        por_origen = list(
            qs.values('origen_conversacion').annotate(total=Count('pk')).order_by('origen_conversacion')
        )
        estado_labels = dict(Conversacion.ESTADO_CHOICES)
        origen_labels = dict(Conversacion.ORIGEN_CHOICES)
        for row in por_estado:
            row['estado_label'] = estado_labels.get(row['estado'], row['estado'])
        for row in por_origen:
            row['origen_label'] = origen_labels.get(row['origen_conversacion'], row['origen_conversacion'])
        for row in por_agente:
            nombre = f"{row['agente__first_name']} {row['agente__last_name']}".strip()
            row['agente_nombre'] = nombre or row['agente__username'] or 'Sin agente'

        return {
            'total': qs.count(),
            'por_dia': por_dia,
            'por_agente': por_agente,
            'por_estado': por_estado,
            'por_origen': por_origen,
        }

    def get(self, request):
        if not request.user.can_see_all:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden()

        desde, hasta = self._rango(request)
        datos = self._datos(desde, hasta)

        return render(request, self.template_name, {
            'desde': desde,
            'hasta': hasta,
            **datos,
        })


class ReporteConversacionesExportarView(ReporteConversacionesView):
    def get(self, request):
        if not request.user.can_see_all:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden()

        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter

        desde, hasta = self._rango(request)
        datos = self._datos(desde, hasta)

        wb = Workbook()

        ws = wb.active
        ws.title = 'Por día'
        ws.append(['Fecha', 'Cantidad de conversaciones'])
        for row in datos['por_dia']:
            ws.append([row['dia'].strftime('%d/%m/%Y'), row['total']])
        ws.column_dimensions['A'].width = 16
        ws.column_dimensions['B'].width = 26

        ws2 = wb.create_sheet('Por agente')
        ws2.append(['Agente', 'Cantidad de conversaciones'])
        for row in datos['por_agente']:
            ws2.append([row['agente_nombre'], row['total']])
        ws2.column_dimensions['A'].width = 26
        ws2.column_dimensions['B'].width = 26

        ws3 = wb.create_sheet('Por estado')
        ws3.append(['Estado', 'Cantidad de conversaciones'])
        for row in datos['por_estado']:
            ws3.append([row['estado_label'], row['total']])
        ws3.column_dimensions['A'].width = 20
        ws3.column_dimensions['B'].width = 26

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        nombre = f'conversaciones_{desde.isoformat()}_a_{hasta.isoformat()}.xlsx'
        response['Content-Disposition'] = f'attachment; filename="{nombre}"'
        wb.save(response)
        return response


class DashboardAgenteView(LoginRequiredMixin, View):
    template_name = 'whatsapp/dashboard_agente.html'

    def get(self, request):
        from django.db.models import Q as Qm
        convs = Conversacion.objects.filter(
            agente=request.user, archivada=False
        ).order_by('-ultimo_mensaje_at').select_related('contacto')

        bot_activo = convs.filter(bot_n8n_activo=True)
        pendientes = convs.filter(estado=Conversacion.ESTADO_PENDIENTE)
        abiertas = convs.filter(
            estado=Conversacion.ESTADO_ABIERTA, bot_n8n_activo=False
        )
        cerradas_hoy = Conversacion.objects.filter(
            agente=request.user,
            estado=Conversacion.ESTADO_CERRADA,
            ultimo_mensaje_at__date=timezone.now().date(),
        ).count()

        return render(request, self.template_name, {
            'bot_activo': bot_activo,
            'pendientes': pendientes,
            'abiertas': abiertas,
            'cerradas_hoy': cerradas_hoy,
            'total': convs.count(),
        })


class InboxUpdatesAPIView(LoginRequiredMixin, View):
    def get(self, request):
        qs = _get_convs_qs(request.user).filter(mensajes_no_leidos__gt=0)
        return JsonResponse({
            'unread_total': qs.count(),
            'conv_ids': list(qs.values_list('id', flat=True)),
        })


class InboxSSEView(LoginRequiredMixin, View):
    """
    Fast-polling SSE: responde en <100ms con los eventos disponibles y cierra.
    El browser reconecta cada 1.5s via EventSource retry.
    Cada worker solo está ocupado <100ms por request, nunca bloqueado.
    """

    def get(self, request):
        conv_pk = request.GET.get('conv_pk') or None
        last_msg_id = int(request.headers.get('Last-Event-ID') or
                          request.GET.get('last_msg_id') or 0)
        last_conv_ts = request.GET.get('last_conv_ts') or '0'

        events = []

        # ── Nuevos mensajes en la conversación activa ──────────────────
        if conv_pk:
            try:
                nuevos = list(
                    Mensaje.objects.filter(
                        conversacion_id=conv_pk,
                        pk__gt=last_msg_id,
                    ).order_by('pk').select_related('enviado_por')[:20]
                )
                for m in nuevos:
                    last_msg_id = m.pk
                    data = json.dumps({
                        'id': m.pk, 'tipo': m.tipo,
                        'contenido': m.contenido,
                        'direccion': m.direccion,
                        'media_url': m.media_url,
                        'media_filename': m.media_filename,
                        'media_mime': m.media_mime,
                        'status': m.status, 'error': m.error_visible,
                        'timestamp': m.timestamp.strftime('%H:%M'),
                        'enviado_por': m.enviado_por.get_full_name() if m.enviado_por else '',
                    })
                    events.append(f'id: {m.pk}\nevent: message\ndata: {data}\n\n')

                # Estado de los últimos enviados (✓, ✓✓, no enviado)
                salientes = Mensaje.objects.filter(
                    conversacion_id=conv_pk, direccion=Mensaje.DIR_SALIENTE, borrado=False,
                ).order_by('-pk')[:20]
                estados = [{'id': m.pk, 'status': m.status, 'error': m.error_visible} for m in salientes]
                if estados:
                    events.append(f'event: msg_status\ndata: {json.dumps(estados)}\n\n')
            except Exception:
                pass

        # ── Lista de conversaciones ────────────────────────────────────
        try:
            convs = list(
                _get_convs_qs(request.user)
                .order_by('-ultimo_mensaje_at')[:30]
                .values('pk', 'nombre_contacto', 'telefono',
                        'mensajes_no_leidos', 'ultimo_mensaje_at',
                        'archivada', 'estado')
            )
            conv_hash = str(hash(str([
                (c['pk'], c['mensajes_no_leidos'], str(c['ultimo_mensaje_at']), c['estado'])
                for c in convs
            ])))
            if conv_hash != last_conv_ts:
                for c in convs:
                    c['ultimo_mensaje_at'] = (
                        c['ultimo_mensaje_at'].strftime('%d/%m %H:%M')
                        if c['ultimo_mensaje_at'] else ''
                    )
                events.append(f'event: conv_list\ndata: {json.dumps({"convs": convs, "hash": conv_hash})}\n\n')
        except Exception:
            conv_hash = last_conv_ts

        # retry: 1500 → browser reconecta cada 1.5s
        body = 'retry: 1500\n\n' + ''.join(events)
        if not events:
            body += ': poll\n\n'

        response = HttpResponse(body, content_type='text/event-stream; charset=utf-8')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        return response


def _validar_telefono_saliente(telefono):
    """
    (teléfono, error) para iniciar un chat. Si ya hay conversación con ese número
    se abre igual, para poder ver el historial.
    """
    from apps.contacts.telefonos import error_telefono, limpiar_telefono
    tal_cual = telefono if telefono.startswith('+') else '+' + telefono
    if Conversacion.objects.filter(telefono=tal_cual).exists():
        return tal_cual, ''
    limpio = limpiar_telefono(telefono)
    if Conversacion.objects.filter(telefono=limpio).exists():
        return limpio, ''
    return limpio, error_telefono(telefono)


def _abrir_conversacion_saliente(user, telefono, nombre='', contacto=None, desarchivar=True):
    """
    Busca o crea contacto y conversación para un chat iniciado por `user`.
    El dueño se respeta si ya existe; si no, queda para el agente que la inicia
    (o se reparte por carga si la inicia un supervisor).
    """
    from apps.contacts.asignacion import asegurar_agente
    from apps.contacts.models import Contacto

    if contacto is None:
        contacto, _ = Contacto.objects.get_or_create(
            telefono=telefono,
            defaults={'nombre': nombre or telefono},
        )
        if contacto.nombre == contacto.telefono and nombre:
            contacto.nombre = nombre
            contacto.save(update_fields=['nombre'])

    numero = NumeroWhatsApp.objects.filter(activo=True).order_by('orden').first()
    lookup = {'telefono': telefono}
    if numero:
        lookup['numero'] = numero
    conv, created = Conversacion.objects.get_or_create(
        **lookup,
        defaults={
            'nombre_contacto': contacto.nombre or telefono,
            'contacto': contacto,
            'origen_conversacion': Conversacion.ORIGEN_SALIENTE,
            **(({'numero': numero}) if numero else {}),
        },
    )
    update_fields = []
    if not conv.contacto_id:
        conv.contacto = contacto
        update_fields.append('contacto')
    if update_fields:
        conv.save(update_fields=update_fields)
    if desarchivar and (conv.archivada or conv.contacto.archivado):
        from apps.contacts.archivo import desarchivar as desarchivar_contacto
        desarchivar_contacto(conv=conv, usuario=user, detalle='Se inició una conversación')

    asegurar_agente(conv=conv, contacto=conv.contacto, iniciador=user)

    if created:
        from .tasks import send_lead_to_crm_task
        send_lead_to_crm_task.delay(conv.pk)

    return conv


def _redirect_a_conversacion(request, conv):
    """Redirige al chat, salvo que un agente intente abrir un contacto de otro agente."""
    from django.urls import reverse
    if not request.user.can_see_all and conv.agente_id != request.user.pk:
        dueno = (conv.agente.get_full_name() or conv.agente.username) if conv.agente else 'otro agente'
        messages.error(request, f'Este contacto está asignado a {dueno}. Pedile a un supervisor que te lo reasigne.')
        return redirect('whatsapp:inbox')
    return redirect(f"{reverse('whatsapp:inbox')}?conv={conv.pk}")


class IrAConversacionView(LoginRequiredMixin, View):
    """
    Deep link desde CRM externo. Acepta el teléfono en la URL (con o sin +),
    busca o crea la conversación y redirige al inbox.
    Ejemplo: /whatsapp/ir/5491133558877/
    """
    def get(self, request, telefono):
        telefono, error = _validar_telefono_saliente(telefono)
        if error:
            messages.error(request, error)
            return redirect('whatsapp:inbox')
        conv = _abrir_conversacion_saliente(request.user, telefono)
        return _redirect_a_conversacion(request, conv)


class NuevaConversacionView(LoginRequiredMixin, View):
    def post(self, request):
        telefono = request.POST.get('telefono', '').strip()
        nombre = request.POST.get('nombre', '').strip()
        contacto_id = request.POST.get('contacto_id', '').strip()

        if not telefono and not contacto_id:
            messages.error(request, 'Ingresá un número de teléfono.')
            return redirect('whatsapp:inbox')

        contacto = None
        if contacto_id:
            from apps.contacts.models import Contacto
            contacto = Contacto.objects.filter(pk=contacto_id).first() if contacto_id.isdigit() else None
            if contacto:
                telefono = contacto.telefono
        if not contacto and not telefono:
            messages.error(request, 'Ingresá un número de teléfono.')
            return redirect('whatsapp:inbox')
        telefono, error = _validar_telefono_saliente(telefono)
        if error:
            messages.error(request, error)
            return redirect('whatsapp:inbox')

        conv = _abrir_conversacion_saliente(request.user, telefono, nombre, contacto)
        return _redirect_a_conversacion(request, conv)


class AsignarAgenteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        if not request.user.can_see_all:
            return JsonResponse({'ok': False, 'error': 'Sin permisos'}, status=403)
        from apps.contacts.asignacion import asignar_agente
        conv = get_object_or_404(Conversacion.objects.select_related('contacto'), pk=pk)
        agente = User.objects.filter(pk=request.POST.get('agente_id') or 0, is_active=True).first()
        if agente is None:
            return JsonResponse({'ok': False, 'error': 'Elegí un agente activo.'}, status=400)
        asignar_agente(agente, conv=conv, usuario=request.user)
        return JsonResponse({'ok': True, 'agente_nombre': agente.get_full_name() or agente.username})


class ArchivarConversacionView(LoginRequiredMixin, View):
    """Archiva la conversación y su contacto. Requiere un motivo."""
    def post(self, request, pk):
        from apps.contacts.archivo import archivar
        from apps.contacts.models import MotivoArchivo
        conv = get_object_or_404(_get_convs_qs(request.user).select_related('contacto'), pk=pk)
        motivo = MotivoArchivo.objects.filter(pk=request.POST.get('motivo_id') or 0, activo=True).first()
        if motivo is None:
            return JsonResponse({'ok': False, 'error': 'Elegí un motivo.'}, status=400)
        archivar(conv=conv, motivo=motivo, comentario=request.POST.get('comentario', ''), usuario=request.user)
        return JsonResponse({'ok': True})


class DesarchivarConversacionView(LoginRequiredMixin, View):
    def post(self, request, pk):
        from apps.contacts.archivo import desarchivar
        conv = get_object_or_404(_get_convs_qs(request.user, include_archived=True).select_related('contacto'), pk=pk)
        desarchivar(conv=conv, usuario=request.user)
        return JsonResponse({'ok': True})


class MarcarLeidoView(LoginRequiredMixin, View):
    def post(self, request, pk):
        Conversacion.objects.filter(pk=pk).update(mensajes_no_leidos=0)
        return JsonResponse({'ok': True})


class BorrarMensajeView(LoginRequiredMixin, View):
    def post(self, request, pk):
        from .models import Mensaje
        msg = get_object_or_404(Mensaje, pk=pk)
        conv = msg.conversacion
        if not request.user.can_see_all and conv.agente != request.user:
            return JsonResponse({'ok': False, 'error': 'Sin permisos'}, status=403)
        if msg.direccion != Mensaje.DIR_SALIENTE:
            return JsonResponse({'ok': False, 'error': 'Solo mensajes enviados'}, status=400)
        if msg.borrado:
            return JsonResponse({'ok': True})
        from .sender import delete_message
        if msg.whatsapp_message_id:
            delete_message(msg.whatsapp_message_id, conv.telefono, numero=conv.numero)
        Mensaje.objects.filter(pk=pk).update(borrado=True, contenido='')
        return JsonResponse({'ok': True})


class AbrirConversacionView(LoginRequiredMixin, View):
    """Cuando el agente abre una conv pendiente, la pasa a 'abierta'."""
    def post(self, request, pk):
        Conversacion.objects.filter(pk=pk, estado=Conversacion.ESTADO_PENDIENTE).update(
            estado=Conversacion.ESTADO_ABIERTA
        )
        return JsonResponse({'ok': True})


class EnviarMediaView(LoginRequiredMixin, View):
    MAX_SIZE_MB = 16

    def post(self, request, pk):
        import base64
        from .sender import describir_error, get_mediatype, numero_sin_whatsapp, send_media_message

        conv = get_object_or_404(Conversacion, pk=pk)
        archivo = request.FILES.get('archivo')
        caption = request.POST.get('caption', '').strip()
        is_ptt = request.POST.get('ptt') == '1'

        if not archivo:
            return JsonResponse({'ok': False, 'error': 'No se recibió ningún archivo.'}, status=400)

        max_bytes = self.MAX_SIZE_MB * 1024 * 1024
        if archivo.size > max_bytes:
            return JsonResponse({'ok': False, 'error': f'El archivo supera los {self.MAX_SIZE_MB}MB.'}, status=400)

        import os
        from django.conf import settings as dj_settings

        mime = archivo.content_type or 'application/octet-stream'
        mediatype = get_mediatype(mime)
        filename = archivo.name or 'archivo'

        # Guardar localmente para tener URL de referencia
        local_url = ''
        try:
            upload_dir = os.path.join(dj_settings.MEDIA_ROOT, 'uploads', f'conv_{pk}')
            os.makedirs(upload_dir, exist_ok=True)
            safe_name = re.sub(r'[^\w.\-]', '_', filename)
            local_path = os.path.join(upload_dir, safe_name)
            archivo.seek(0)
            with open(local_path, 'wb') as f:
                for chunk in archivo.chunks():
                    f.write(chunk)
            local_url = f'{dj_settings.MEDIA_URL}uploads/conv_{pk}/{safe_name}'
            archivo.seek(0)
        except Exception as save_err:
            logger.warning('No se pudo guardar archivo localmente: %s', save_err)

        try:
            raw = archivo.read()
            b64 = base64.b64encode(raw).decode('utf-8')
            # Evolution API v2: some versions need raw base64, others need data URI
            # Try raw base64 first; if falla, reintentar con data URI
            send_fns = []
            if is_ptt and mediatype == 'audio':
                from .sender import send_whatsapp_audio
                send_fns.append(lambda data: send_whatsapp_audio(conv.telefono, data, filename=filename, numero=conv.numero))
            send_fns.append(lambda data: send_media_message(
                conv.telefono, data, mediatype, filename=filename, caption=caption, numero=conv.numero,
            ))

            result = None
            last_exc = None
            for send_fn in send_fns:
                for media_data in [b64, f'data:{mime};base64,{b64}']:
                    try:
                        result = send_fn(media_data)
                        break
                    except Exception as exc:
                        last_exc = exc
                        if numero_sin_whatsapp(exc):
                            raise
                        logger.warning('Retry con formato alternativo para media...')
                if result is not None:
                    break
            if result is None:
                raise last_exc
            msg_id = result.get('id', '')
        except Exception as e:
            logger.error('Error enviando media a %s: %s', conv.telefono, e)
            return JsonResponse({'ok': False, 'error': f'No se envió el archivo. {describir_error(e, conv.telefono)}'}, status=500)

        # Registrar en DB
        tipo_map = {'image': Mensaje.TIPO_IMAGEN, 'video': Mensaje.TIPO_VIDEO,
                    'audio': Mensaje.TIPO_AUDIO, 'document': Mensaje.TIPO_DOCUMENTO}
        msg = Mensaje.objects.create(
            conversacion=conv,
            whatsapp_message_id=msg_id,
            direccion=Mensaje.DIR_SALIENTE,
            tipo=tipo_map.get(mediatype, Mensaje.TIPO_DOCUMENTO),
            contenido=caption,
            media_url=local_url,
            media_mime=mime,
            media_filename=filename,
            status=Mensaje.STATUS_ENVIADO,
            timestamp=timezone.now(),
            enviado_por=request.user,
        )
        Conversacion.objects.filter(pk=conv.pk).update(ultimo_mensaje_at=timezone.now())

        return JsonResponse({
            'ok': True,
            'mensaje': {
                'pk': msg.pk,
                'tipo': msg.tipo,
                'contenido': caption,
                'media_filename': filename,
                'media_mime': mime,
                'timestamp': msg.timestamp.strftime('%H:%M'),
                'enviado_por': request.user.get_full_name() or request.user.username,
            }
        })


class BotToggleView(LoginRequiredMixin, View):
    def post(self, request, pk):
        conv = get_object_or_404(Conversacion, pk=pk)
        bot_type = request.POST.get('bot_type', '')
        activo = request.POST.get('activo', 'true').lower() == 'true'
        if bot_type == 'crm':
            conv.bot_crm_activo = activo
            conv.save(update_fields=['bot_crm_activo'])
        elif bot_type == 'n8n':
            conv.bot_n8n_activo = activo
            conv.save(update_fields=['bot_n8n_activo'])
            if activo:
                from .tasks import liberar_asesor_n8n_task
                liberar_asesor_n8n_task.delay(conv.telefono)
        else:
            return JsonResponse({'ok': False, 'error': 'bot_type inválido'}, status=400)
        return JsonResponse({'ok': True, 'bot_type': bot_type, 'activo': activo})


class PlantillaListView(LoginRequiredMixin, ListView):
    model = PlantillaHSM
    template_name = 'whatsapp/plantilla_list.html'
    context_object_name = 'plantillas'
    paginate_by = 25


class PlantillaCreateView(LoginRequiredMixin, View):
    template_name = 'whatsapp/plantilla_form.html'

    def get(self, request):
        return render(request, self.template_name, {'data': {'nombre': '', 'cuerpo': ''}})

    def post(self, request):
        nombre = request.POST.get('nombre', '').strip()
        cuerpo = request.POST.get('cuerpo', '').strip()
        if not nombre or not cuerpo:
            messages.error(request, 'Nombre y cuerpo son requeridos.')
            return render(request, self.template_name, {'data': request.POST.dict()})
        vars_raw = request.POST.get('variables_raw', '').strip()
        variables = [v.strip() for v in vars_raw.splitlines() if v.strip()] if vars_raw else []
        PlantillaHSM.objects.create(nombre=nombre, cuerpo=cuerpo, variables=variables)
        messages.success(request, 'Plantilla creada.')
        return redirect('whatsapp:plantilla_list')


class PlantillaUpdateView(LoginRequiredMixin, View):
    template_name = 'whatsapp/plantilla_form.html'

    def get(self, request, pk):
        p = get_object_or_404(PlantillaHSM, pk=pk)
        data = {'nombre': p.nombre or '', 'cuerpo': p.cuerpo or ''}
        return render(request, self.template_name, {'obj': p, 'data': data})

    def post(self, request, pk):
        p = get_object_or_404(PlantillaHSM, pk=pk)
        p.nombre = request.POST.get('nombre', p.nombre).strip()
        p.cuerpo = request.POST.get('cuerpo', p.cuerpo).strip()
        vars_raw = request.POST.get('variables_raw', '').strip()
        p.variables = [v.strip() for v in vars_raw.splitlines() if v.strip()] if vars_raw else []
        p.activa = request.POST.get('activa') == 'on'
        p.save()
        messages.success(request, 'Plantilla actualizada.')
        return redirect('whatsapp:plantilla_list')


class PlantillaDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        get_object_or_404(PlantillaHSM, pk=pk).delete()
        messages.success(request, 'Plantilla eliminada.')
        return redirect('whatsapp:plantilla_list')


class ConfigView(SupervisorRequiredMixin, View):
    template_name = 'whatsapp/config.html'

    def get(self, request):
        try:
            config = ConfiguracionWhatsApp.objects.get(pk=1)
        except ConfiguracionWhatsApp.DoesNotExist:
            config = ConfiguracionWhatsApp()
        from .sender import get_connection_state
        try:
            state = get_connection_state()
        except Exception:
            state = 'error'
        from django.contrib.auth import get_user_model
        User = get_user_model()
        numeros = NumeroWhatsApp.objects.all()
        grupos = GrupoAgentes.objects.prefetch_related('agentes').all()
        agentes = User.objects.filter(is_active=True).order_by('first_name', 'username')
        return render(request, self.template_name, {
            'config': config,
            'connection_state': state,
            'numeros': numeros,
            'grupos': grupos,
            'agentes': agentes,
        })

    def post(self, request):
        try:
            config = ConfiguracionWhatsApp.objects.get(pk=1)
        except ConfiguracionWhatsApp.DoesNotExist:
            config = ConfiguracionWhatsApp()
        config.evolution_api_url = request.POST.get('evolution_api_url', '').strip()
        config.evolution_api_key = request.POST.get('evolution_api_key', '').strip()
        config.evolution_instance_name = request.POST.get('evolution_instance_name', '').strip() or 'waply'
        config.webhook_token = request.POST.get('webhook_token', '').strip()
        config.telefono_negocio = request.POST.get('telefono_negocio', '').strip()
        config.save()
        from .sender import setup_instance_webhook, ensure_instance_exists
        from django.urls import reverse
        webhook_url = request.build_absolute_uri(reverse('whatsapp:webhook'))
        ensure_instance_exists()
        setup_instance_webhook(webhook_url)
        messages.success(request, 'Configuración guardada. Webhook registrado.')
        return redirect('whatsapp:config')


class QRCodeView(SupervisorRequiredMixin, View):
    def get(self, request):
        from .sender import get_connection_state, ensure_instance_exists, trigger_connect
        from django.core.cache import cache
        try:
            ensure_instance_exists()
            state = get_connection_state()
            if state == 'open':
                cache.delete('whatsapp_qr_code')
                return JsonResponse({'connected': True, 'qr_base64': None})
            # Only trigger connect if no QR in cache yet
            qr_text = cache.get('whatsapp_qr_text')
            qr_b64 = cache.get('whatsapp_qr_code')
            if not qr_text:
                trigger_connect()
            return JsonResponse({'connected': False, 'qr_base64': qr_b64, 'qr_code': qr_text})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)


class ConnectionStatusView(LoginRequiredMixin, View):
    def get(self, request):
        from .sender import get_connection_state
        try:
            state = get_connection_state()
            return JsonResponse({'state': state, 'connected': state == 'open'})
        except Exception as e:
            return JsonResponse({'state': 'error', 'connected': False, 'detail': str(e)})


class LogoutInstanceView(SupervisorRequiredMixin, View):
    def post(self, request):
        action = request.POST.get('action', 'logout')
        from .sender import logout_instance, reset_instance
        try:
            if action == 'reset':
                reset_instance()
            else:
                logout_instance()
            return JsonResponse({'ok': True})
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)


class GrupoAgentesCreateView(SupervisorRequiredMixin, View):
    def post(self, request):
        nombre = request.POST.get('nombre', '').strip()
        if not nombre:
            messages.error(request, 'El nombre del grupo es obligatorio.')
            return redirect('whatsapp:config')
        from django.contrib.auth import get_user_model
        User = get_user_model()
        grupo, created = GrupoAgentes.objects.get_or_create(nombre=nombre)
        agentes_ids = request.POST.getlist('agentes')
        grupo.agentes.set(User.objects.filter(pk__in=agentes_ids))
        msg = 'Grupo creado.' if created else 'Grupo actualizado.'
        messages.success(request, msg)
        return redirect('whatsapp:config')


class GrupoAgentesDeleteView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        grupo = get_object_or_404(GrupoAgentes, pk=pk)
        nombre = grupo.nombre
        grupo.delete()
        return JsonResponse({'ok': True, 'nombre': nombre})


class NumeroWhatsAppCreateView(SupervisorRequiredMixin, View):
    def post(self, request):
        nombre = request.POST.get('nombre', '').strip()
        instance_name = request.POST.get('instance_name', '').strip()
        if not nombre or not instance_name:
            messages.error(request, 'Nombre e instancia son obligatorios.')
            return redirect('whatsapp:config')
        numero = NumeroWhatsApp(
            nombre=nombre,
            instance_name=instance_name,
            telefono=request.POST.get('telefono', '').strip(),
            evolution_api_url=request.POST.get('evolution_api_url', '').strip(),
            evolution_api_key=request.POST.get('evolution_api_key', '').strip(),
            webhook_token=request.POST.get('webhook_token', '').strip(),
            n8n_webhook_url=request.POST.get('n8n_webhook_url', '').strip(),
            activo=request.POST.get('activo') == '1',
            orden=int(request.POST.get('orden', 0) or 0),
        )
        try:
            numero.save()
            from .sender import ensure_instance_exists, setup_instance_webhook
            from django.urls import reverse
            webhook_url = request.build_absolute_uri(reverse('whatsapp:webhook'))
            ensure_instance_exists(numero)
            setup_instance_webhook(webhook_url, numero)
            messages.success(request, f'Número "{nombre}" creado y webhook configurado.')
        except Exception as e:
            messages.error(request, f'Error al crear número: {e}')
        return redirect('whatsapp:config')


class NumeroWhatsAppUpdateView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        numero = get_object_or_404(NumeroWhatsApp, pk=pk)
        numero.nombre = request.POST.get('nombre', numero.nombre).strip()
        numero.instance_name = request.POST.get('instance_name', numero.instance_name).strip()
        numero.telefono = request.POST.get('telefono', '').strip()
        numero.evolution_api_url = request.POST.get('evolution_api_url', '').strip()
        numero.evolution_api_key = request.POST.get('evolution_api_key', '').strip()
        numero.webhook_token = request.POST.get('webhook_token', '').strip()
        numero.n8n_webhook_url = request.POST.get('n8n_webhook_url', '').strip()
        numero.activo = request.POST.get('activo') == '1'
        numero.orden = int(request.POST.get('orden', numero.orden) or numero.orden)
        try:
            numero.save()
            messages.success(request, f'Número "{numero.nombre}" actualizado.')
        except Exception as e:
            messages.error(request, f'Error: {e}')
        return redirect('whatsapp:config')


class NumeroWhatsAppDeleteView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        numero = get_object_or_404(NumeroWhatsApp, pk=pk)
        if numero.conversaciones.exists():
            return JsonResponse({'ok': False, 'error': 'Tiene conversaciones asociadas, no se puede eliminar.'}, status=400)
        nombre = numero.nombre
        numero.delete()
        return JsonResponse({'ok': True, 'nombre': nombre})


class NumeroQRView(SupervisorRequiredMixin, View):
    def get(self, request, pk):
        from .sender import get_connection_state, ensure_instance_exists, trigger_connect
        from django.core.cache import cache
        numero = get_object_or_404(NumeroWhatsApp, pk=pk)
        try:
            ensure_instance_exists(numero)
            state = get_connection_state(numero)
            cache_key = f'whatsapp_qr_code_{numero.pk}'
            if state == 'open':
                cache.delete(cache_key)
                return JsonResponse({'connected': True, 'qr_base64': None})
            qr_text = cache.get(f'whatsapp_qr_text_{numero.pk}') or cache.get('whatsapp_qr_text')
            qr_b64 = cache.get(cache_key)
            if not qr_text:
                trigger_connect(numero)
            return JsonResponse({'connected': False, 'qr_base64': qr_b64, 'qr_code': qr_text})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)


class NumeroConnectionStatusView(SupervisorRequiredMixin, View):
    def get(self, request, pk):
        from .sender import get_connection_state
        numero = get_object_or_404(NumeroWhatsApp, pk=pk)
        try:
            state = get_connection_state(numero)
            NumeroWhatsApp.objects.filter(pk=pk).update(estado_conexion=state)
            return JsonResponse({'state': state, 'connected': state == 'open'})
        except Exception as e:
            return JsonResponse({'state': 'error', 'connected': False, 'detail': str(e)})


class NumeroLogoutView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        numero = get_object_or_404(NumeroWhatsApp, pk=pk)
        action = request.POST.get('action', 'logout')
        from .sender import logout_instance, reset_instance
        try:
            if action == 'reset':
                reset_instance(numero)
            else:
                logout_instance(numero)
            return JsonResponse({'ok': True})
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)


class CampanaListView(SupervisorRequiredMixin, View):
    template_name = 'whatsapp/campanas.html'

    def get(self, request):
        try:
            config = ConfiguracionWhatsApp.objects.get(pk=1)
            telefono_negocio = config.telefono_negocio
        except ConfiguracionWhatsApp.DoesNotExist:
            telefono_negocio = ''
        campanas_data = [
            {'campana': c, 'link': c.whatsapp_link(telefono_negocio)}
            for c in Campana.objects.all()
        ]
        total_por_link = Conversacion.objects.filter(ingreso_por_link=True).count()
        return render(request, self.template_name, {
            'campanas_data': campanas_data,
            'telefono_negocio': telefono_negocio,
            'total_por_link': total_por_link,
        })


class CampanaCreateView(SupervisorRequiredMixin, View):
    def post(self, request):
        nombre = request.POST.get('nombre', '').strip()
        keyword = request.POST.get('keyword', '').strip()
        color = request.POST.get('color', '#3b82f6').strip()
        if not nombre or not keyword:
            messages.error(request, 'Nombre y keyword son obligatorios.')
            return redirect('whatsapp:campana_list')
        Campana.objects.create(nombre=nombre, keyword=keyword, color=color)
        messages.success(request, f'Campaña "{nombre}" creada.')
        return redirect('whatsapp:campana_list')


class CampanaUpdateView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        campana = get_object_or_404(Campana, pk=pk)
        campana.nombre = request.POST.get('nombre', '').strip() or campana.nombre
        campana.keyword = request.POST.get('keyword', '').strip() or campana.keyword
        campana.color = request.POST.get('color', campana.color).strip()
        campana.save()
        messages.success(request, 'Campaña actualizada.')
        return redirect('whatsapp:campana_list')


class CampanaToggleView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        campana = get_object_or_404(Campana, pk=pk)
        campana.activa = not campana.activa
        campana.save(update_fields=['activa'])
        return JsonResponse({'ok': True, 'activa': campana.activa})


class CampanaDeleteView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        campana = get_object_or_404(Campana, pk=pk)
        nombre = campana.nombre
        campana.delete()
        messages.success(request, f'Campaña "{nombre}" eliminada.')
        return redirect('whatsapp:campana_list')


@method_decorator(csrf_exempt, name='dispatch')
class APIEnviarMensajeView(View):
    def post(self, request):
        from django.conf import settings as dj
        from .sender import send_text_message, send_media_message
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Unauthorized'}, status=401)
        try:
            data = json.loads(request.body)
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)
        # Aceptar 'phone' o 'telefono' indistintamente
        phone = (data.get('phone') or data.get('telefono') or '').strip()
        message = data.get('message', '').strip()
        media_url = data.get('media_url', '').strip()
        media_type = data.get('media_type', 'image')
        if not phone:
            return JsonResponse({'ok': False, 'error': '"phone" requerido'}, status=400)
        if not phone.startswith('+'):
            phone = '+' + phone
        try:
            conv = _abrir_conversacion_saliente(None, phone, desarchivar=False)
            if media_url:
                result = send_media_message(phone, media_url, media_type, caption=message, numero=conv.numero)
                tipo = Mensaje.TIPO_IMAGEN
            else:
                result = send_text_message(phone, message, numero=conv.numero)
                tipo = Mensaje.TIPO_TEXTO
            msg = Mensaje.objects.create(
                conversacion=conv, direccion=Mensaje.DIR_SALIENTE, tipo=tipo,
                contenido=message, media_url=media_url,
                whatsapp_message_id=result.get('id', ''),
                status=Mensaje.STATUS_ENVIADO, timestamp=timezone.now(),
            )
            conv.ultimo_mensaje_at = timezone.now()
            conv.save(update_fields=['ultimo_mensaje_at'])
            return JsonResponse({'ok': True, 'message_id': result.get('id', ''), 'conversacion_id': conv.pk})
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@method_decorator(csrf_exempt, name='dispatch')
class APIContactoView(View):
    """
    Crea o actualiza un contacto en el CRM con datos adicionales.
    Los campos extra se guardan como CampoPersonalizado + ValorCampo.
    POST /whatsapp/api/contacto/
    Body: {
        "phone": "+549...",
        "nombre": "Juan García",        (opcional)
        "email": "juan@mail.com",       (opcional)
        "notas": "...",                 (opcional)
        "etapa": "Interesado",          (opcional: nombre o id de la etapa del pipeline)
        "campos": {                     (opcional)
            "localidad": "Canning",
            "origen": "whatsapp",
            "obra_social": "UP"
        }
    }
    """
    def post(self, request):
        from django.conf import settings as dj
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Unauthorized'}, status=401)
        try:
            data = json.loads(request.body)
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)

        phone = (data.get('phone') or data.get('telefono') or '').strip()
        if not phone:
            return JsonResponse({'ok': False, 'error': '"phone" requerido'}, status=400)
        if not phone.startswith('+'):
            phone = '+' + phone

        from apps.contacts.models import Contacto, CampoPersonalizado, ValorCampo
        import re as _re

        nombre = data.get('nombre') or data.get('nombre_completo') or ''
        email = data.get('email', '')
        notas = data.get('notas', '')

        defaults = {}
        if nombre:
            defaults['nombre'] = nombre
        if email:
            defaults['email'] = email
        if notas:
            defaults['notas'] = notas

        contacto, created = Contacto.objects.get_or_create(
            telefono=phone,
            defaults={**defaults, 'nombre': nombre or phone},
        )
        if not created and defaults:
            for k, v in defaults.items():
                if v:
                    setattr(contacto, k, v)
            contacto.save()

        # Campos personalizados
        campos_data = data.get('campos') or {}
        campos_guardados = []
        for slug, valor in campos_data.items():
            if not slug or valor is None:
                continue
            slug_clean = _re.sub(r'[^\w]', '_', slug.lower().strip())[:100]
            etiqueta = slug.replace('_', ' ').title()
            campo, _ = CampoPersonalizado.objects.get_or_create(
                nombre=slug_clean,
                defaults={'etiqueta': etiqueta, 'tipo': 'text'},
            )
            ValorCampo.objects.update_or_create(
                contacto=contacto, campo=campo,
                defaults={'valor': str(valor)},
            )
            campos_guardados.append(slug_clean)

        # Etapa del pipeline (opcional)
        etapa_error = None
        etapa_valor = data.get('etapa')
        if etapa_valor not in (None, ''):
            from apps.contacts.models import Etapa
            from apps.contacts.pipeline import cambiar_etapa
            etapa_valor = str(etapa_valor).strip()
            etapa = (
                Etapa.objects.filter(pk=int(etapa_valor)).first() if etapa_valor.isdigit()
                else Etapa.objects.filter(nombre__iexact=etapa_valor).first()
            )
            if etapa:
                cambiar_etapa(contacto, etapa)
            else:
                etapa_error = f'Etapa "{etapa_valor}" no existe'

        # Vincular conversación si existe, sincronizar dueño y obtener agente asignado
        agente_id = None
        agente_username = None
        agente_nombre = None
        try:
            from apps.contacts.asignacion import asegurar_agente, vincular_conversacion
            conv = vincular_conversacion(phone, contacto, nombre or None)
            if conv is None or conv.contacto_id != contacto.pk:
                asegurar_agente(contacto=contacto)

            # Buscar agente en la conversación activa (ya vinculada o recién vinculada)
            conv_activa = Conversacion.objects.filter(
                telefono=phone, archivada=False
            ).select_related('agente').order_by('-ultimo_mensaje_at').first()
            if conv_activa and conv_activa.agente:
                ag = conv_activa.agente
                agente_id = ag.pk
                agente_username = ag.username
                agente_nombre = f"{ag.first_name} {ag.last_name}".strip() or ag.username
        except Exception as e:
            logger.warning('API contacto: error sincronizando agente de %s: %s', phone, e)

        respuesta = {
            'ok': True,
            'contacto_id': contacto.pk,
            'created': created,
            'campos_guardados': campos_guardados,
            'agente_id': agente_id,
            'agente_username': agente_username,
            'agente_nombre': agente_nombre,
            'etapa': contacto.etapa.nombre if contacto.etapa_id else None,
        }
        if etapa_error:
            respuesta['etapa_error'] = etapa_error
        return JsonResponse(respuesta)


@method_decorator(csrf_exempt, name='dispatch')
class APIArchivarConversacionView(View):
    """
    Archiva (o desarchiva) una conversación y su contacto desde el bot / n8n.
    POST /whatsapp/api/archivar/
    Body: {"phone": "+549..."} o {"conversation_id": 42}
          Opcional: {"archivar": false} para desarchivar (default: true)
          Opcional: {"motivo": "No responde", "comentario": "..."} (motivo por nombre o id)
    Header: X-Api-Key: <CRM_API_KEY>
    """
    def post(self, request):
        from django.conf import settings as dj
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Unauthorized'}, status=401)
        try:
            data = json.loads(request.body)
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)

        conv = None
        if data.get('conversation_id'):
            conv = Conversacion.objects.filter(pk=data['conversation_id']).first()
        elif data.get('phone'):
            phone = data['phone']
            if not phone.startswith('+'): phone = '+' + phone
            conv = Conversacion.objects.filter(telefono=phone).first()

        if not conv:
            return JsonResponse({'ok': False, 'error': 'Conversación no encontrada'}, status=404)

        from apps.contacts.archivo import archivar as archivar_contacto, desarchivar
        from apps.contacts.models import MotivoArchivo
        archivar = data.get('archivar', True)
        respuesta = {'ok': True, 'conversation_id': conv.pk, 'archivada': archivar}
        if archivar:
            motivo = None
            motivo_valor = str(data.get('motivo') or '').strip()
            if motivo_valor:
                motivo = (
                    MotivoArchivo.objects.filter(pk=int(motivo_valor)).first() if motivo_valor.isdigit()
                    else MotivoArchivo.objects.filter(nombre__iexact=motivo_valor).first()
                )
                if motivo is None:
                    respuesta['motivo_error'] = f'Motivo "{motivo_valor}" no existe'
            archivar_contacto(conv=conv, motivo=motivo, comentario=data.get('comentario') or 'Archivado desde n8n')
        else:
            desarchivar(conv=conv, detalle='Desarchivado desde n8n')
        return JsonResponse(respuesta)


@method_decorator(csrf_exempt, name='dispatch')
class APIBotToggleExternoView(View):
    """
    n8n puede prender/apagar el bot via API sin sesión de usuario.
    POST /whatsapp/api/bot/
    Body: {"conversation_id": 42, "activo": false}
      o:  {"phone": "+549...", "activo": true}
    """
    def post(self, request):
        from django.conf import settings as dj
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Unauthorized'}, status=401)
        try:
            data = json.loads(request.body)
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)

        activo = data.get('activo', False)
        conv = None
        if data.get('conversation_id'):
            conv = Conversacion.objects.filter(pk=data['conversation_id']).first()
        elif data.get('phone'):
            phone = data['phone']
            if not phone.startswith('+'): phone = '+' + phone
            conv = Conversacion.objects.filter(telefono=phone).first()

        if not conv:
            return JsonResponse({'ok': False, 'error': 'Conversación no encontrada'}, status=404)

        Conversacion.objects.filter(pk=conv.pk).update(bot_n8n_activo=activo)
        return JsonResponse({'ok': True, 'conversation_id': conv.pk, 'bot_n8n_activo': activo})


@method_decorator(csrf_exempt, name='dispatch')
class APIHandoffView(View):
    """
    n8n llama a este endpoint cuando el bot termina y quiere pasar la conv a un agente.
    Body JSON: {"conversation_id": 123}  o  {"phone": "+549..."}
    Header: X-Api-Key: <CRM_API_KEY>
    """
    def post(self, request):
        from django.conf import settings as dj
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Unauthorized'}, status=401)
        try:
            data = json.loads(request.body)
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)

        conv = None
        conv_id = data.get('conversation_id')
        phone = data.get('phone', '').strip()

        if conv_id:
            conv = Conversacion.objects.filter(pk=conv_id).first()
        elif phone:
            if not phone.startswith('+'):
                phone = '+' + phone
            conv = Conversacion.objects.filter(telefono=phone).first()

        if not conv:
            return JsonResponse({'ok': False, 'error': 'Conversación no encontrada'}, status=404)

        # Marcar como pendiente de agente y desactivar bot
        Conversacion.objects.filter(pk=conv.pk).update(
            estado=Conversacion.ESTADO_PENDIENTE,
            bot_n8n_activo=False,
        )
        logger.info('Handoff bot→agente para conv %s', conv.pk)
        return JsonResponse({'ok': True, 'conversation_id': conv.pk, 'estado': 'pendiente'})


@method_decorator(csrf_exempt, name='dispatch')
class APIStatsView(View):
    """
    Endpoint JSON de métricas para dashboards externos (Looker Studio, n8n, etc.).
    Autenticación: ?token=<webhook_token> (mismo token configurado en Configuración).
    Filtros opcionales: ?desde=YYYY-MM-DD&hasta=YYYY-MM-DD
    """

    def get(self, request):
        token = request.GET.get('token', '').strip()
        expected = ConfiguracionWhatsApp.get_setting('webhook_token')
        if not expected or token != expected:
            return JsonResponse({'error': 'Token inválido o no configurado'}, status=401)

        qs = Conversacion.objects.filter(origen_conversacion=Conversacion.ORIGEN_ENTRANTE)

        desde_str = request.GET.get('desde', '').strip()
        hasta_str = request.GET.get('hasta', '').strip()

        if desde_str:
            try:
                from datetime import date
                date.fromisoformat(desde_str)
                qs = qs.filter(created_at__date__gte=desde_str)
            except ValueError:
                return JsonResponse({'error': 'Formato inválido para "desde". Usar YYYY-MM-DD'}, status=400)

        if hasta_str:
            try:
                from datetime import date
                date.fromisoformat(hasta_str)
                qs = qs.filter(created_at__date__lte=hasta_str)
            except ValueError:
                return JsonResponse({'error': 'Formato inválido para "hasta". Usar YYYY-MM-DD'}, status=400)

        total = qs.count()
        por_link = qs.filter(ingreso_por_link=True).count()
        sin_campana_count = qs.filter(campana__isnull=True).count()

        filas = []
        for c in Campana.objects.order_by('nombre'):
            c_qs = qs.filter(campana=c)
            c_total = c_qs.count()
            if c_total > 0:
                filas.append({
                    'campana': c.nombre,
                    'total': c_total,
                    'por_link_wpp': c_qs.filter(ingreso_por_link=True).count(),
                })

        sin_link = qs.filter(campana__isnull=True, ingreso_por_link=False).count()
        if sin_campana_count > 0:
            filas.append({
                'campana': '(Sin campaña)',
                'total': sin_campana_count,
                'por_link_wpp': qs.filter(campana__isnull=True, ingreso_por_link=True).count(),
            })

        # ?formato=plano → array de filas para Looker Studio
        if request.GET.get('formato') == 'plano':
            return JsonResponse(filas, safe=False)

        return JsonResponse({
            'periodo': {
                'desde': desde_str or None,
                'hasta': hasta_str or None,
            },
            'resumen': {
                'total_conversaciones': total,
                'con_campana': total - sin_campana_count,
                'sin_campana': sin_campana_count,
                'por_link_wpp': por_link,
            },
            'por_campana': filas,
            'generado_at': timezone.now().isoformat(),
        })


@method_decorator(csrf_exempt, name='dispatch')
class APIReasignarView(View):
    """
    Reasigna una conversación a un grupo de agentes (asignación aleatoria).
    Usado por n8n cuando el bot detecta el tipo de atención (ej: socio → autorizaciones).

    POST { "phone": "+549...", "grupo": "autorizaciones" }
    o    { "conversation_id": 123, "grupo": "autorizaciones" }
    """

    def post(self, request):
        from django.conf import settings as dj
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Token inválido'}, status=401)

        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

        grupo_nombre = data.get('grupo', '').strip()
        if not grupo_nombre:
            return JsonResponse({'ok': False, 'error': 'Falta el campo "grupo"'}, status=400)

        try:
            grupo = GrupoAgentes.objects.get(nombre__iexact=grupo_nombre)
        except GrupoAgentes.DoesNotExist:
            return JsonResponse({'ok': False, 'error': f'Grupo "{grupo_nombre}" no encontrado'}, status=404)

        conv = None
        conv_id = data.get('conversation_id')
        phone = data.get('phone', '').strip()

        if conv_id:
            conv = Conversacion.objects.filter(pk=conv_id).first()
        elif phone:
            if not phone.startswith('+'):
                phone = '+' + phone
            conv = Conversacion.objects.filter(telefono=phone).first()

        if not conv:
            return JsonResponse({'ok': False, 'error': 'Conversación no encontrada'}, status=404)

        if not grupo.agentes.filter(is_active=True).exists():
            return JsonResponse({'ok': False, 'error': f'El grupo "{grupo_nombre}" no tiene agentes activos'}, status=400)

        # Va a alguien del grupo que esté en turno; si no hay nadie, queda en espera
        # del grupo y se asigna sola cuando alguien entra en turno.
        from .derivacion import derivar_a_grupo
        mantener_bot = bool(data.get('mantener_bot_activo', False))
        agente = derivar_a_grupo(conv, grupo, extra={} if mantener_bot else {'bot_n8n_activo': False})

        # Marcar el contacto como socio y moverlo a la etapa "Soy socio" si existe
        conv.refresh_from_db()
        if conv.contacto_id:
            try:
                from apps.contacts.models import Contacto, Etapa
                from apps.contacts.pipeline import cambiar_etapa
                contacto = Contacto.objects.get(pk=conv.contacto_id)
                if not contacto.es_socio:
                    contacto.es_socio = True
                    contacto.save(update_fields=['es_socio'])
                etapa_socio = Etapa.objects.filter(nombre__iexact='Socio').first()
                if etapa_socio and contacto.etapa_id != etapa_socio.pk:
                    cambiar_etapa(contacto, etapa_socio)
            except Exception as e:
                logger.warning('APIReasignar: error marcando socio en conv %s: %s', conv.pk, e)

        return JsonResponse({
            'ok': True,
            'conversation_id': conv.pk,
            'grupo': grupo.nombre,
            'agente_asignado': agente.username if agente else None,
            'en_espera': agente is None,
        })


class APIReasignarManualView(LoginRequiredMixin, View):
    """
    Reasigna una conversación manualmente desde el inbox (agente o supervisor).
    POST { "conversation_id": 123, "agente_id": 5 }
    o    { "conversation_id": 123, "grupo": "autorizaciones" }
    """

    def post(self, request):
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

        conv_id = data.get('conversation_id')
        if not conv_id:
            return JsonResponse({'ok': False, 'error': 'Falta conversation_id'}, status=400)

        conv = Conversacion.objects.filter(pk=conv_id).first()
        if not conv:
            return JsonResponse({'ok': False, 'error': 'Conversación no encontrada'}, status=404)

        if not request.user.can_see_all and conv.agente_id != request.user.pk:
            return JsonResponse({'ok': False, 'error': 'Sin permiso'}, status=403)

        agente_id = data.get('agente_id')
        grupo_nombre = (data.get('grupo') or '').strip()

        if agente_id:
            agente = User.objects.filter(pk=agente_id, is_active=True).first()
            if not agente:
                return JsonResponse({'ok': False, 'error': 'Agente no encontrado'}, status=404)
        elif grupo_nombre:
            try:
                grupo = GrupoAgentes.objects.get(nombre__iexact=grupo_nombre)
            except GrupoAgentes.DoesNotExist:
                return JsonResponse({'ok': False, 'error': f'Grupo "{grupo_nombre}" no encontrado'}, status=404)
            if not grupo.agentes.filter(is_active=True).exists():
                return JsonResponse({'ok': False, 'error': f'El grupo "{grupo_nombre}" no tiene agentes activos'}, status=400)
            from .derivacion import derivar_a_grupo
            agente = derivar_a_grupo(conv, grupo)
            logger.info('Conv %s derivada manualmente por %s al grupo "%s"', conv.pk, request.user.username, grupo.nombre)
            if agente is None:
                return JsonResponse({
                    'ok': True, 'agente_id': None, 'en_espera': True,
                    'agente_nombre': f'En espera: {grupo.nombre} (nadie en turno)',
                })
            return JsonResponse({
                'ok': True,
                'agente_id': agente.pk,
                'agente_nombre': agente.get_full_name() or agente.username,
            })
        else:
            return JsonResponse({'ok': False, 'error': 'Falta agente_id o grupo'}, status=400)

        Conversacion.objects.filter(pk=conv.pk).update(
            agente=agente, estado=Conversacion.ESTADO_ABIERTA, grupo_en_espera=None, en_espera_desde=None,
        )
        logger.info('Conv %s reasignada manualmente por %s → agente %s', conv.pk, request.user.username, agente.username)
        return JsonResponse({
            'ok': True,
            'agente_id': agente.pk,
            'agente_nombre': agente.get_full_name() or agente.username,
        })


@method_decorator(csrf_exempt, name='dispatch')
class APILiberarBotView(View):
    """
    Desactiva el bot n8n de una conversación y opcionalmente guarda datos del contacto.
    Llamado por n8n al finalizar la recolección de datos de socio (DNI + email).

    POST {
        "phone": "+549...",         (o "conversation_id": 123)
        "dni": "12345678",          (opcional)
        "email": "x@mail.com",      (opcional)
    }
    """

    def post(self, request):
        from django.conf import settings as dj
        api_key = getattr(dj, 'CRM_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key', '') != api_key:
            return JsonResponse({'ok': False, 'error': 'Unauthorized'}, status=401)

        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

        conv_id = data.get('conversation_id')
        phone = data.get('phone', '').strip()

        conv = None
        if conv_id:
            conv = Conversacion.objects.filter(pk=conv_id).first()
        elif phone:
            if not phone.startswith('+'):
                phone = '+' + phone
            conv = Conversacion.objects.filter(telefono=phone, archivada=False).order_by('-ultimo_mensaje_at').first()

        if not conv:
            return JsonResponse({'ok': False, 'error': 'Conversación no encontrada'}, status=404)

        Conversacion.objects.filter(pk=conv.pk).update(bot_n8n_activo=False)
        logger.info('Bot liberado en conversación %s', conv.pk)

        # Guardar DNI y email en el contacto si se pasaron
        dni = (data.get('dni') or '').strip()
        email = (data.get('email') or '').strip()
        if (dni or email) and conv.contacto_id:
            try:
                from apps.contacts.models import Contacto, CampoPersonalizado, ValorCampo
                import re as _re
                contacto = Contacto.objects.get(pk=conv.contacto_id)
                if email:
                    contacto.email = email
                    contacto.save(update_fields=['email'])
                if dni:
                    slug = 'dni'
                    campo, _ = CampoPersonalizado.objects.get_or_create(
                        nombre=slug,
                        defaults={'etiqueta': 'DNI', 'tipo': 'text'},
                    )
                    ValorCampo.objects.update_or_create(
                        contacto=contacto, campo=campo,
                        defaults={'valor': dni},
                    )
            except Exception as e:
                logger.warning('APILiberarBot: error guardando datos en contacto %s: %s', conv.contacto_id, e)

        return JsonResponse({'ok': True, 'conversation_id': conv.pk})


class MediaProxyView(LoginRequiredMixin, View):
    """Sirve un archivo de media con el nombre y extensión correctos."""

    # Extensiones que se consideran válidas (no fechas/números)
    _KNOWN_EXTS = {
        '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
        '.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg',
        '.mp4', '.mov', '.avi', '.webm',
        '.mp3', '.ogg', '.opus', '.aac', '.wav', '.m4a',
        '.zip', '.rar', '.txt', '.csv',
    }

    def _fix_filename(self, filename, mime):
        """Devuelve el filename con la extensión correcta según el mime type."""
        # Extensión esperada para este mime
        expected_ext = None
        if mime == 'application/pdf':
            expected_ext = '.pdf'
        elif mime == 'application/msword':
            expected_ext = '.doc'
        elif mime == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document':
            expected_ext = '.docx'
        elif mime == 'application/vnd.ms-excel':
            expected_ext = '.xls'
        elif mime == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet':
            expected_ext = '.xlsx'
        else:
            import mimetypes
            expected_ext = mimetypes.guess_extension(mime)

        if not expected_ext:
            return filename

        # Verificar si ya tiene esa extensión (ignorando mayúsculas)
        if filename.lower().endswith(expected_ext.lower()):
            return filename

        # Verificar si tiene OTRA extensión conocida → no tocar
        for ext in self._KNOWN_EXTS:
            if filename.lower().endswith(ext):
                return filename

        # No tiene extensión válida → agregar la del mime
        return filename.rstrip('.') + expected_ext

    def get(self, request, pk):
        import os
        from django.conf import settings as dj

        msg = get_object_or_404(Mensaje, pk=pk)
        if not _get_convs_qs(request.user, include_archived=True).filter(pk=msg.conversacion_id).exists():
            from django.http import Http404
            raise Http404

        if not msg.media_url:
            from django.http import Http404
            raise Http404

        mime = msg.media_mime or 'application/octet-stream'
        filename = self._fix_filename(msg.media_filename or 'archivo', mime)
        safe_name = re.sub(r'[^\w.\- ]', '_', filename).strip()

        # URL local (/media/...) → servir desde filesystem
        if msg.media_url.startswith('/'):
            rel = msg.media_url.lstrip('/')
            prefix = dj.MEDIA_URL.lstrip('/')
            if rel.startswith(prefix):
                rel = rel[len(prefix):]
            file_path = os.path.join(dj.MEDIA_ROOT, rel)
            if not os.path.exists(file_path):
                from django.http import Http404
                raise Http404
            from django.http import FileResponse
            resp = FileResponse(open(file_path, 'rb'), content_type=mime)
            resp['Content-Disposition'] = f'attachment; filename="{safe_name}"'
            return resp

        # URL remota → fetch y stream
        import requests as req
        from django.http import StreamingHttpResponse
        try:
            r = req.get(msg.media_url, timeout=30, stream=True)
            r.raise_for_status()
            if mime == 'application/octet-stream':
                mime = r.headers.get('Content-Type', mime).split(';')[0].strip()
                filename = self._fix_filename(filename, mime)
                safe_name = re.sub(r'[^\w.\- ]', '_', filename).strip()
        except Exception as e:
            logger.warning('MediaProxy pk=%s fetch error: %s url=%s', pk, e, msg.media_url)
            return redirect(msg.media_url)

        resp = StreamingHttpResponse(r.iter_content(chunk_size=8192), content_type=mime)
        resp['Content-Disposition'] = f'attachment; filename="{safe_name}"'
        return resp
