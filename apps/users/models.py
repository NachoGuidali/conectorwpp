from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class User(AbstractUser):
    ROL_ADMIN = 'admin'
    ROL_SUPERVISOR = 'supervisor'
    ROL_AGENTE = 'agente'
    ROL_CHOICES = [
        (ROL_ADMIN, 'Administrador'),
        (ROL_SUPERVISOR, 'Supervisor'),
        (ROL_AGENTE, 'Agente'),
    ]

    rol = models.CharField(max_length=20, choices=ROL_CHOICES, default=ROL_AGENTE)
    avatar = models.ImageField(upload_to='avatars/', blank=True, null=True)
    telefono = models.CharField(max_length=20, blank=True)
    en_turno = models.BooleanField(default=True, verbose_name='En turno')
    recibe_asignaciones = models.BooleanField(default=True, verbose_name='Recibe asignaciones automáticas')
    numeros = models.ManyToManyField(
        'whatsapp.NumeroWhatsApp',
        related_name='agentes',
        blank=True,
        verbose_name='Números de WhatsApp asignados',
        help_text='Vacío = ve todos los números activos.',
    )

    class Meta:
        verbose_name = 'Usuario'
        verbose_name_plural = 'Usuarios'

    def __str__(self):
        return f'{self.get_full_name() or self.username} ({self.get_rol_display()})'

    @property
    def is_admin(self):
        return self.rol == self.ROL_ADMIN or self.is_superuser

    @property
    def is_supervisor(self):
        return self.rol in (self.ROL_ADMIN, self.ROL_SUPERVISOR) or self.is_superuser

    @property
    def can_see_all(self):
        """Admin y supervisor ven todas las conversaciones."""
        return self.is_supervisor

    def en_horario(self, ahora=None):
        """
        True si `ahora` cae dentro de alguno de sus horarios cargados.
        Sin horarios cargados no hay restricción de horario (True).
        Usa self.horarios.all() para aprovechar prefetch_related('horarios').
        """
        horarios = list(self.horarios.all())
        if not horarios:
            return True
        local = timezone.localtime(ahora or timezone.now())
        dia, hora = local.weekday(), local.time()
        return any(h.dia == dia and h.desde <= hora < h.hasta for h in horarios)

    def esta_en_turno(self, ahora=None):
        """
        Disponible para que le deriven conversaciones: activo, sin pausa
        (el flag en_turno se apaga al cerrar sesión o con el botón de turno)
        y dentro de su horario.
        """
        return self.is_active and self.en_turno and self.en_horario(ahora)


class HorarioAgente(models.Model):
    """Franja de trabajo de un agente en un día de la semana (hora local)."""
    DIAS = [
        (0, 'Lunes'), (1, 'Martes'), (2, 'Miércoles'), (3, 'Jueves'),
        (4, 'Viernes'), (5, 'Sábado'), (6, 'Domingo'),
    ]

    usuario = models.ForeignKey(User, on_delete=models.CASCADE, related_name='horarios')
    dia = models.PositiveSmallIntegerField(choices=DIAS)
    desde = models.TimeField()
    hasta = models.TimeField()

    class Meta:
        verbose_name = 'Horario de agente'
        verbose_name_plural = 'Horarios de agentes'
        ordering = ['usuario', 'dia', 'desde']

    def __str__(self):
        return f'{self.usuario.username} {self.get_dia_display()} {self.desde:%H:%M}-{self.hasta:%H:%M}'
