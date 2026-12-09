from collections import Counter
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.contacts.asignacion import elegir_agente
from apps.whatsapp.models import Conversacion, NumeroWhatsApp
from apps.whatsapp.tasks import process_incoming_message


class RepartoDiarioTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.numero, _ = NumeroWhatsApp.objects.get_or_create(instance_name='waply', defaults={'nombre': 'x'})
        self.carina = User.objects.create_user('carina', rol=User.ROL_AGENTE)
        self.andrea = User.objects.create_user('andrea', rol=User.ROL_AGENTE)
        self.tel = 0

    def conv(self, agente, hace=timedelta(0), origen='entrante', archivada=False):
        self.tel += 1
        c = Conversacion.objects.create(numero=self.numero, telefono=f'+54911000{self.tel:05d}', agente=agente,
                                        origen_conversacion=origen, archivada=archivada)
        Conversacion.objects.filter(pk=c.pk).update(created_at=timezone.now() - hace)
        return c

    def test_no_premia_archivar(self):
        # Carina archiva todo pero ya recibió 2 hoy; Andrea tiene 3 abiertas viejas y 0 hoy
        self.conv(self.carina, archivada=True)
        self.conv(self.carina, archivada=True)
        for _ in range(3):
            self.conv(self.andrea, hace=timedelta(days=3))
        self.assertEqual(elegir_agente(), self.andrea)

    def test_empate_gana_el_que_hace_mas_que_no_recibe(self):
        self.conv(self.carina, hace=timedelta(minutes=5))
        self.conv(self.andrea, hace=timedelta(minutes=30))
        self.assertEqual(elegir_agente(), self.andrea)

    def test_ayer_y_salientes_no_cuentan(self):
        hora = timezone.now() - timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        for _ in range(5):
            self.conv(self.andrea, hace=hora + timedelta(minutes=5))   # ayer
            self.conv(self.andrea, origen='saliente')
        self.conv(self.carina)
        self.assertEqual(elegir_agente(), self.andrea)

    def test_respeta_turno_y_cola(self):
        self.conv(self.carina)
        self.conv(self.carina)
        get_user_model().objects.filter(pk=self.andrea.pk).update(recibe_asignaciones=False)
        self.assertEqual(elegir_agente(), self.carina)
        get_user_model().objects.filter(pk=self.andrea.pk).update(recibe_asignaciones=True, en_turno=False)
        self.assertEqual(elegir_agente(), self.carina)

    def test_reparto_parejo_de_mensajes_entrantes(self):
        jazmin = get_user_model().objects.create_user('jazmin', rol='agente')
        with mock.patch('apps.whatsapp.tasks.forward_to_n8n_task'):
            for i in range(9):
                process_incoming_message.apply(args=[{
                    'from_phone': f'54911999{i:05d}', 'content': 'hola', 'contact_name': 'x',
                    'message_id': f'm{i}', 'timestamp': timezone.now(),
                }], kwargs={'numero_id': self.numero.pk})
        reparto = Counter(Conversacion.objects.values_list('agente__username', flat=True))
        self.assertEqual(reparto, {'carina': 3, 'andrea': 3, 'jazmin': 3})
