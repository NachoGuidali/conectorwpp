from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from .models import HorarioAgente, User


def _horario_form(user=None):
    """Filas del editor de horario: una por día, con la franja cargada si hay."""
    cargados = {h.dia: h for h in user.horarios.all()} if user else {}
    filas = []
    for dia, nombre in HorarioAgente.DIAS:
        h = cargados.get(dia)
        filas.append({
            'dia': dia, 'nombre': nombre, 'activo': h is not None,
            'desde': h.desde.strftime('%H:%M') if h else '08:00',
            'hasta': h.hasta.strftime('%H:%M') if h else '17:00',
        })
    return filas


def _leer_horario(post):
    """Lee el editor de horario del POST. Devuelve (franjas, error)."""
    from datetime import time
    franjas = []
    for dia, nombre in HorarioAgente.DIAS:
        if post.get(f'h_{dia}_on') != 'on':
            continue
        try:
            desde = time.fromisoformat(post.get(f'h_{dia}_desde', ''))
            hasta = time.fromisoformat(post.get(f'h_{dia}_hasta', ''))
        except ValueError:
            return None, f'Horario del {nombre.lower()}: hora inválida.'
        if desde >= hasta:
            return None, f'Horario del {nombre.lower()}: "desde" tiene que ser antes que "hasta".'
        franjas.append((dia, desde, hasta))
    return franjas, None


def _guardar_horario(user, franjas):
    user.horarios.all().delete()
    HorarioAgente.objects.bulk_create(
        HorarioAgente(usuario=user, dia=d, desde=a, hasta=b) for d, a, b in franjas
    )


class AdminRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.is_admin:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden('Solo administradores.')
        return super().dispatch(request, *args, **kwargs)


class UserListView(AdminRequiredMixin, View):
    template_name = 'users/list.html'

    def get(self, request):
        users = list(User.objects.all().order_by('rol', 'username').prefetch_related('horarios'))
        for u in users:
            u.turno_ahora = u.esta_en_turno()
        return render(request, self.template_name, {'users': users})


class UserCreateView(AdminRequiredMixin, View):
    template_name = 'users/form.html'

    def get(self, request):
        from apps.whatsapp.models import NumeroWhatsApp
        data = {'username': '', 'first_name': '', 'last_name': '', 'email': '', 'telefono': '', 'rol': ''}
        return render(request, self.template_name, {
            'rol_choices': User.ROL_CHOICES, 'data': data,
            'numeros': NumeroWhatsApp.objects.filter(activo=True).order_by('orden', 'nombre'),
            'numeros_asignados': [],
            'horario': _horario_form(),
        })

    def post(self, request):
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        rol = request.POST.get('rol', User.ROL_AGENTE)
        telefono = request.POST.get('telefono', '').strip()
        password = request.POST.get('password', '').strip()
        recibe_asignaciones = request.POST.get('recibe_asignaciones') == 'on'

        franjas, error_horario = _leer_horario(request.POST)
        if error_horario:
            messages.error(request, error_horario)
            return redirect('users:create')

        if not username or not password:
            messages.error(request, 'Usuario y contraseña son requeridos.')
            return render(request, self.template_name, {'rol_choices': User.ROL_CHOICES, 'data': request.POST.dict()})

        if User.objects.filter(username=username).exists():
            messages.error(request, 'Ese nombre de usuario ya existe.')
            return render(request, self.template_name, {'rol_choices': User.ROL_CHOICES, 'data': request.POST.dict()})

        user = User.objects.create_user(
            username=username, email=email, password=password,
            first_name=first_name, last_name=last_name,
            rol=rol, telefono=telefono, recibe_asignaciones=recibe_asignaciones,
        )
        numeros_ids = request.POST.getlist('numeros')
        if numeros_ids:
            from apps.whatsapp.models import NumeroWhatsApp
            user.numeros.set(NumeroWhatsApp.objects.filter(pk__in=numeros_ids))
        _guardar_horario(user, franjas)
        messages.success(request, f'Usuario {user.username} creado.')
        return redirect('users:list')


class UserUpdateView(AdminRequiredMixin, View):
    template_name = 'users/form.html'

    def get(self, request, pk):
        from apps.whatsapp.models import NumeroWhatsApp
        user = get_object_or_404(User, pk=pk)
        data = {
            'first_name': user.first_name or '',
            'last_name': user.last_name or '',
            'email': user.email or '',
            'telefono': getattr(user, 'telefono', '') or '',
            'rol': user.rol or '',
            'recibe_asignaciones': user.recibe_asignaciones,
        }
        return render(request, self.template_name, {
            'obj': user, 'rol_choices': User.ROL_CHOICES, 'data': data,
            'numeros': NumeroWhatsApp.objects.filter(activo=True).order_by('orden', 'nombre'),
            'numeros_asignados': list(user.numeros.values_list('pk', flat=True)),
            'horario': _horario_form(user),
        })

    def post(self, request, pk):
        user = get_object_or_404(User, pk=pk)
        franjas, error_horario = _leer_horario(request.POST)
        if error_horario:
            messages.error(request, error_horario)
            return redirect('users:update', pk=pk)
        user.email = request.POST.get('email', '').strip()
        user.first_name = request.POST.get('first_name', '').strip()
        user.last_name = request.POST.get('last_name', '').strip()
        user.rol = request.POST.get('rol', user.rol)
        user.telefono = request.POST.get('telefono', '').strip()
        user.recibe_asignaciones = request.POST.get('recibe_asignaciones') == 'on'
        password = request.POST.get('password', '').strip()
        if password:
            user.set_password(password)
        user.save()
        numeros_ids = request.POST.getlist('numeros')
        from apps.whatsapp.models import NumeroWhatsApp
        user.numeros.set(NumeroWhatsApp.objects.filter(pk__in=numeros_ids))
        _guardar_horario(user, franjas)
        messages.success(request, 'Usuario actualizado.')
        return redirect('users:list')


class TurnoToggleView(LoginRequiredMixin, View):
    """El agente activa/desactiva su disponibilidad para recibir conversaciones."""
    def post(self, request):
        user = request.user
        user.en_turno = not user.en_turno
        user.save(update_fields=['en_turno'])
        if user.en_turno:
            from .signals import asignar_espera_seguro
            asignar_espera_seguro()
        return JsonResponse({'ok': True, 'en_turno': user.en_turno})


class UserToggleView(AdminRequiredMixin, View):
    def post(self, request, pk):
        user = get_object_or_404(User, pk=pk)
        if user == request.user:
            return JsonResponse({'ok': False, 'error': 'No podés desactivarte a vos mismo.'})
        was_active = user.is_active
        user.is_active = not user.is_active
        user.save(update_fields=['is_active'])

        # Si se desactiva un usuario, repartir toda su cartera (contactos y conversaciones)
        # entre los agentes activos, para que nada quede a nombre de alguien inactivo.
        if was_active and not user.is_active:
            from apps.contacts.asignacion import redistribuir_cartera
            if redistribuir_cartera(user) is None:
                return JsonResponse({
                    'ok': True, 'is_active': user.is_active,
                    'warning': 'No hay otros agentes activos: su cartera queda asignada hasta que haya uno.',
                })

        return JsonResponse({'ok': True, 'is_active': user.is_active})
