from django.conf import settings
from django.db import models
from django.core.cache import cache


class ConfiguracionWhatsApp(models.Model):
    evolution_api_url = models.CharField(max_length=300, default='http://evolution-api:8080')
    evolution_api_key = models.CharField(max_length=300, blank=True)
    evolution_instance_name = models.CharField(max_length=100, default='waply')
    webhook_token = models.CharField(max_length=200, blank=True)
    telefono_negocio = models.CharField(
        max_length=30, blank=True,
        help_text='Número de WhatsApp del negocio con código de país, ej: +5491155667788. Se usa para generar links de campañas.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Configuración WhatsApp'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)
        cache.delete('whatsapp_config')

    @classmethod
    def get_setting(cls, key: str):
        config = cache.get('whatsapp_config')
        if config is None:
            try:
                obj = cls.objects.get(pk=1)
                config = {
                    'evolution_api_url': obj.evolution_api_url,
                    'evolution_api_key': obj.evolution_api_key,
                    'evolution_instance_name': obj.evolution_instance_name,
                    'webhook_token': obj.webhook_token,
                    'telefono_negocio': obj.telefono_negocio,
                }
            except cls.DoesNotExist:
                config = {}
            cache.set('whatsapp_config', config, 300)
        return config.get(key, getattr(settings, key.upper(), ''))


class NumeroWhatsApp(models.Model):
    ESTADO_OPEN = 'open'
    ESTADO_CLOSE = 'close'
    ESTADO_CONNECTING = 'connecting'
    ESTADO_CHOICES = [
        (ESTADO_OPEN, 'Conectado'),
        (ESTADO_CLOSE, 'Desconectado'),
        (ESTADO_CONNECTING, 'Conectando'),
    ]

    nombre = models.CharField(max_length=100, help_text='Ej: "Ventas", "Soporte", "Principal".')
    instance_name = models.SlugField(max_length=100, unique=True, help_text='Nombre de instancia en Evolution API.')
    telefono = models.CharField(max_length=20, blank=True, help_text='Número del negocio con código de país.')
    evolution_api_url = models.CharField(max_length=300, blank=True, help_text='Vacío = usar el global del .env.')
    evolution_api_key = models.CharField(max_length=300, blank=True, help_text='Vacío = usar el global del .env.')
    webhook_token = models.CharField(max_length=200, blank=True)
    n8n_webhook_url = models.CharField(max_length=500, blank=True, help_text='URL del webhook n8n para este número. Vacío = usar el global del .env.')
    activo = models.BooleanField(default=True)
    orden = models.PositiveSmallIntegerField(default=0)
    estado_conexion = models.CharField(max_length=20, choices=ESTADO_CHOICES, default=ESTADO_CLOSE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Número de WhatsApp'
        verbose_name_plural = 'Números de WhatsApp'
        ordering = ['orden', 'nombre']

    def __str__(self):
        return f'{self.nombre} ({self.telefono or self.instance_name})'

    def get_api_url(self) -> str:
        from django.conf import settings as dj
        return (self.evolution_api_url or getattr(dj, 'EVOLUTION_API_URL', 'http://evolution-api:8080')).rstrip('/')

    def get_api_key(self) -> str:
        from django.conf import settings as dj
        return self.evolution_api_key or getattr(dj, 'EVOLUTION_API_KEY', '')


class GrupoAgentes(models.Model):
    nombre = models.CharField(max_length=100, unique=True)
    agentes = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name='grupos_whatsapp',
    )

    class Meta:
        verbose_name = 'Grupo de agentes'
        verbose_name_plural = 'Grupos de agentes'
        ordering = ['nombre']

    def __str__(self):
        return self.nombre

    def agentes_en_turno(self, ahora=None):
        """Agentes del grupo disponibles ahora (activos, sin pausa y dentro de su horario)."""
        agentes = self.agentes.filter(is_active=True).prefetch_related('horarios')
        return [a for a in agentes if a.esta_en_turno(ahora)]

    def agente_en_turno(self, ahora=None):
        """
        El agente en turno con menos conversaciones abiertas (empate: al azar),
        o None si no hay nadie del grupo en turno.
        """
        import random
        from django.db.models import Count
        disponibles = self.agentes_en_turno(ahora)
        if not disponibles:
            return None
        cargas = dict(
            Conversacion.objects.filter(agente__in=disponibles, archivada=False)
            .values('agente').annotate(n=Count('pk')).values_list('agente', 'n')
        )
        return min(disponibles, key=lambda a: (cargas.get(a.pk, 0), random.random()))


class Campana(models.Model):
    nombre = models.CharField(max_length=150)
    keyword = models.CharField(
        max_length=500,
        help_text='Texto pre-cargado que manda el usuario al clickear el ad. Se usa para detectar la campaña automáticamente.',
    )
    color = models.CharField(max_length=7, default='#3b82f6')
    activa = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Campaña'
        verbose_name_plural = 'Campañas'
        ordering = ['-created_at']

    def __str__(self):
        return self.nombre

    @classmethod
    def detectar(cls, texto, campanas=None):
        """Campaña activa cuya keyword aparece en el texto (sin distinguir mayúsculas), o None."""
        texto = (texto or '').strip().lower()
        if not texto:
            return None
        if campanas is None:
            campanas = cls.objects.filter(activa=True)
        for campana in campanas:
            kw = campana.keyword.strip().lower()
            if kw and kw in texto:
                return campana
        return None

    def whatsapp_link(self, telefono_negocio=''):
        import urllib.parse
        phone = telefono_negocio.lstrip('+').replace(' ', '')
        if not phone:
            return ''
        return f'https://wa.me/{phone}?text={urllib.parse.quote(self.keyword)}'


class Conversacion(models.Model):
    ESTADO_BOT = 'bot'
    ESTADO_PENDIENTE = 'pendiente'
    ESTADO_ABIERTA = 'abierta'
    ESTADO_CERRADA = 'cerrada'
    ESTADO_CHOICES = [
        (ESTADO_BOT, 'Bot activo'),
        (ESTADO_PENDIENTE, 'Pendiente de agente'),
        (ESTADO_ABIERTA, 'Abierta'),
        (ESTADO_CERRADA, 'Cerrada'),
    ]

    ORIGEN_ENTRANTE = 'entrante'
    ORIGEN_SALIENTE = 'saliente'
    ORIGEN_CHOICES = [
        (ORIGEN_ENTRANTE, 'Entrante'),
        (ORIGEN_SALIENTE, 'Saliente'),
    ]

    numero = models.ForeignKey(
        NumeroWhatsApp,
        on_delete=models.PROTECT,
        related_name='conversaciones',
        verbose_name='Número de WhatsApp',
    )
    telefono = models.CharField(max_length=20, db_index=True)
    nombre_contacto = models.CharField(max_length=200, blank=True)
    contacto = models.ForeignKey(
        'contacts.Contacto',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='conversaciones',
    )
    agente = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='conversaciones',
    )
    estado = models.CharField(
        max_length=20, choices=ESTADO_CHOICES,
        default=ESTADO_ABIERTA, db_index=True,
    )
    ultimo_mensaje_at = models.DateTimeField(null=True, blank=True)
    mensajes_no_leidos = models.PositiveIntegerField(default=0)
    ventana_activa = models.BooleanField(default=False)
    ventana_expira_at = models.DateTimeField(null=True, blank=True)
    bot_crm_activo = models.BooleanField(default=True)
    bot_n8n_activo = models.BooleanField(default=True)
    # Último mensaje entrante ya reenviado al bot de n8n (para agrupar los que llegan seguidos)
    bot_n8n_ultimo_mensaje = models.PositiveBigIntegerField(null=True, blank=True, editable=False)
    archivada = models.BooleanField(default=False, db_index=True)
    # Derivada a un grupo cuando no había nadie en turno: queda sin agente hasta
    # que entre alguien del grupo (ver apps/whatsapp/derivacion.py)
    grupo_en_espera = models.ForeignKey(
        GrupoAgentes,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='conversaciones_en_espera',
        verbose_name='En espera del grupo',
    )
    en_espera_desde = models.DateTimeField(null=True, blank=True)
    campana = models.ForeignKey(
        Campana,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='conversaciones',
        verbose_name='Campaña',
    )
    origen_conversacion = models.CharField(
        max_length=10, choices=ORIGEN_CHOICES,
        default=ORIGEN_ENTRANTE,
    )
    ingreso_por_link = models.BooleanField(
        default=False,
        help_text='El primer mensaje vino a través de un link de WhatsApp (wa.me).',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Conversación'
        verbose_name_plural = 'Conversaciones'
        ordering = ['-ultimo_mensaje_at']
        unique_together = [('numero', 'telefono')]

    def __str__(self):
        return self.nombre_contacto or self.telefono

    def get_display_name(self):
        if self.contacto_id and self.contacto:
            return self.contacto.nombre
        return self.nombre_contacto or self.telefono


class Mensaje(models.Model):
    TIPO_TEXTO = 'text'
    TIPO_IMAGEN = 'image'
    TIPO_DOCUMENTO = 'document'
    TIPO_AUDIO = 'audio'
    TIPO_VIDEO = 'video'
    TIPO_PLANTILLA = 'template'
    TIPO_INTERACTIVO = 'interactive'
    TIPO_CONTACTO = 'contact'
    TIPO_STICKER = 'sticker'
    TIPO_CHOICES = [
        (TIPO_TEXTO, 'Texto'), (TIPO_IMAGEN, 'Imagen'), (TIPO_DOCUMENTO, 'Documento'),
        (TIPO_AUDIO, 'Audio'), (TIPO_VIDEO, 'Video'),
        (TIPO_PLANTILLA, 'Plantilla'), (TIPO_INTERACTIVO, 'Interactivo'),
        (TIPO_CONTACTO, 'Contacto'), (TIPO_STICKER, 'Sticker'),
    ]

    DIR_ENTRANTE = 'in'
    DIR_SALIENTE = 'out'
    DIR_CHOICES = [(DIR_ENTRANTE, 'Entrante'), (DIR_SALIENTE, 'Saliente')]

    STATUS_PENDIENTE = 'pending'
    STATUS_ENVIADO = 'sent'
    STATUS_ENTREGADO = 'delivered'
    STATUS_LEIDO = 'read'
    STATUS_FALLIDO = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDIENTE, 'Pendiente'), (STATUS_ENVIADO, 'Enviado'),
        (STATUS_ENTREGADO, 'Entregado'), (STATUS_LEIDO, 'Leído'), (STATUS_FALLIDO, 'Fallido'),
    ]

    conversacion = models.ForeignKey(Conversacion, on_delete=models.CASCADE, related_name='mensajes')
    whatsapp_message_id = models.CharField(max_length=100, blank=True, db_index=True)
    direccion = models.CharField(max_length=3, choices=DIR_CHOICES)
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES, default=TIPO_TEXTO)
    contenido = models.TextField(blank=True)
    media_url = models.URLField(blank=True, max_length=1000)
    media_id = models.CharField(max_length=100, blank=True)
    media_mime = models.CharField(max_length=100, blank=True)
    media_filename = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDIENTE)
    borrado = models.BooleanField(default=False)
    enviado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    timestamp = models.DateTimeField()
    error_detalle = models.TextField(blank=True)

    @property
    def error_visible(self):
        """Motivo del fallo para el agente (los errores viejos guardaban el texto técnico)."""
        if self.status != self.STATUS_FALLIDO or 'for url' in self.error_detalle:
            return ''
        return self.error_detalle

    class Meta:
        verbose_name = 'Mensaje'
        verbose_name_plural = 'Mensajes'
        ordering = ['timestamp']

    def __str__(self):
        return f'[{self.get_direccion_display()}] {self.conversacion} — {self.timestamp}'


class PlantillaHSM(models.Model):
    nombre = models.CharField(max_length=100, unique=True)
    cuerpo = models.TextField(help_text='Usar {{1}}, {{2}}... para variables.')
    variables = models.JSONField(default=list, blank=True)
    activa = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Plantilla'
        verbose_name_plural = 'Plantillas'
        ordering = ['nombre']

    def __str__(self):
        return self.nombre

    def preview(self, valores=None):
        text = self.cuerpo
        if valores:
            for i, val in enumerate(valores, start=1):
                text = text.replace(f'{{{{{i}}}}}', str(val))
        return text


class LogAPIWhatsApp(models.Model):
    endpoint = models.CharField(max_length=200)
    method = models.CharField(max_length=10)
    request_body = models.TextField(blank=True)
    response_status = models.IntegerField(null=True)
    response_body = models.TextField(blank=True)
    duracion_ms = models.IntegerField(null=True)
    exitoso = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Log API'
        verbose_name_plural = 'Logs API'
        ordering = ['-created_at']
