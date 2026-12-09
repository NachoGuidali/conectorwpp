import io
import json
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.contacts.importar import import_from_rows
from apps.contacts.models import Contacto
from apps.contacts.telefonos import error_telefono, limpiar_telefono, sugerir_telefono
from apps.whatsapp.models import Conversacion, Mensaje, NumeroWhatsApp
from apps.whatsapp.tasks import send_whatsapp_message_task

MALO = '+5491523643192'
BUENO = '+5491123643192'


def respuesta(status, body):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.url = 'http://evolution-api:8080/message/sendText/waply'
    return r


NO_EXISTE = {'status': 400, 'error': 'Bad Request',
             'response': {'message': [{'jid': 'x', 'exists': False, 'number': MALO[1:]}]}}


class ValidacionTests(SimpleTestCase):
    def test_validos(self):
        for t in (BUENO, BUENO[1:], '+54 9 11 2364-3192', '+5493514567890', '+5492944123456',
                  '+541143210000', '+59899123456', '59899123456', '+12025550123', '+34612345678'):
            self.assertEqual(error_telefono(t), '', t)

    def test_invalidos(self):
        for t in (MALO, MALO[1:], '1523643192', '1123643192', '01123643192', '+549112364319',
                  '+54911236431921', '+5499123643192', '+1523643192', 'abc', ''):
            self.assertNotEqual(error_telefono(t), '', t)
        self.assertIn('código de área', error_telefono(MALO))

    def test_sugerencia(self):
        self.assertEqual(sugerir_telefono('+549111523643192'), BUENO)
        self.assertEqual(sugerir_telefono(MALO), '')
        self.assertEqual(limpiar_telefono('+54 9 (11) 2364-3192'), BUENO)


class FlujoTests(TestCase):
    def setUp(self):
        self.numero, _ = NumeroWhatsApp.objects.get_or_create(instance_name='waply', defaults={'nombre': 'x'})
        User = get_user_model()
        self.agente = User.objects.create_user('agente', password='x', rol=User.ROL_AGENTE)
        self.client.force_login(self.agente)
        p = mock.patch('apps.whatsapp.tasks.send_lead_to_crm_task')
        self.crm = p.start()
        self.addCleanup(p.stop)

    def conv(self, telefono):
        c = Contacto.objects.create(nombre='Romi', telefono=telefono, agente=self.agente)
        return Conversacion.objects.create(numero=self.numero, telefono=telefono, contacto=c, agente=self.agente)

    def mensaje(self, conv, direccion='out', **kw):
        return Mensaje.objects.create(conversacion=conv, direccion=direccion, contenido='hola',
                                      timestamp=timezone.now(), **kw)

    def test_link_y_nueva_conversacion(self):
        r = self.client.get(reverse('whatsapp:ir_a_conversacion', args=[MALO[1:]]))
        self.assertIn('código de área', str(list(get_messages(r.wsgi_request))[0]))
        self.client.post(reverse('whatsapp:nueva_conversacion'), {'telefono': MALO})
        self.assertFalse(Conversacion.objects.exists() or Contacto.objects.exists())
        self.crm.delay.assert_not_called()
        self.client.get(reverse('whatsapp:ir_a_conversacion', args=[BUENO[1:]]))
        self.assertEqual(Conversacion.objects.get().agente, self.agente)
        self.client.post(reverse('whatsapp:nueva_conversacion'), {'telefono': '+54 9 11 2364-3192'})
        self.assertEqual(Conversacion.objects.count(), 1)

    def test_conversacion_existente_se_abre_igual(self):
        conv = self.conv(MALO)
        r = self.client.get(reverse('whatsapp:ir_a_conversacion', args=[MALO[1:]]))
        self.assertIn(f'conv={conv.pk}', r.url)

    def test_contacto_crear_y_editar(self):
        self.client.post(reverse('contacts:create'), {'nombre': 'R', 'telefono': MALO})
        self.assertFalse(Contacto.objects.exists())
        c = self.conv(MALO).contacto
        url = reverse('contacts:update', args=[c.pk])
        self.client.post(url, {'nombre': 'Otro', 'telefono': MALO})
        c.refresh_from_db()
        self.assertEqual(c.nombre, 'Otro')
        self.client.post(url, {'nombre': 'Otro', 'telefono': '1123643192'})
        c.refresh_from_db()
        self.assertEqual(c.telefono, MALO)
        self.client.post(url, {'nombre': 'Otro', 'telefono': BUENO})
        c.refresh_from_db()
        self.assertEqual(c.telefono, BUENO)

    def test_importar(self):
        filas = [['A', '1123643192'], ['B', '1523643192'], ['C', '11 15 2364-3193']]
        creados, _, _, errores = import_from_rows(
            ['Nombre', 'Tel'], filas, {'0': 'nombre', '1': 'telefono'}, {}, asignador=lambda c: None)
        self.assertEqual((creados, len(errores)), (2, 1))
        self.assertIn('Fila 3 (B)', errores[0])

    def test_texto_a_numero_sin_whatsapp(self):
        msg = self.mensaje(self.conv(MALO))
        with mock.patch('apps.whatsapp.sender.requests.post', return_value=respuesta(400, NO_EXISTE)) as post:
            send_whatsapp_message_task.apply(args=[msg.pk])
        self.assertEqual(post.call_count, 1)
        msg.refresh_from_db()
        self.assertEqual(msg.status, 'failed')
        self.assertIn('no tiene WhatsApp', msg.error_visible)
        html = self.client.get(reverse('whatsapp:inbox') + f'?conv={msg.conversacion_id}').content.decode()
        self.assertIn('⚠ No enviado: El número', html)
        sse = self.client.get(f'/whatsapp/api/inbox/sse/?conv_pk={msg.conversacion_id}&last_msg_id={msg.pk}')
        self.assertIn('event: msg_status', sse.content.decode())
        self.assertIn('"status": "failed"', sse.content.decode())

    def test_texto_reintenta_otros_errores(self):
        msg = self.mensaje(self.conv(BUENO))
        ok = respuesta(201, {'key': {'id': 'abc'}})
        with mock.patch('apps.whatsapp.sender.requests.post', side_effect=[requests.ConnectionError(), ok]):
            send_whatsapp_message_task.apply(args=[msg.pk])
        msg.refresh_from_db()
        self.assertEqual((msg.status, msg.whatsapp_message_id), ('sent', 'abc'))
        msg = self.mensaje(msg.conversacion)
        with mock.patch('apps.whatsapp.sender.requests.post', side_effect=requests.ConnectionError()) as post:
            send_whatsapp_message_task.apply(args=[msg.pk])
        msg.refresh_from_db()
        self.assertEqual((msg.status, post.call_count), ('failed', 4))

    def test_media_a_numero_sin_whatsapp(self):
        conv = self.conv(MALO)
        with mock.patch('apps.whatsapp.sender.requests.post', return_value=respuesta(400, NO_EXISTE)) as post:
            r = self.client.post(f'/whatsapp/conversacion/{conv.pk}/enviar-media/',
                                 {'archivo': SimpleUploadedFile('a.png', b'x', 'image/png')})
        self.assertIn('no tiene WhatsApp', r.json()['error'])
        self.assertEqual(post.call_count, 1)

    def test_error_viejo_no_muestra_texto_tecnico(self):
        msg = self.mensaje(self.conv(MALO), status='failed', error_detalle='400 Client Error: Bad Request for url: x')
        self.assertEqual(msg.error_visible, '')

    def test_comando(self):
        self.conv(MALO)
        self.conv(BUENO)
        self.mensaje(self.conv('+5491500000000'), direccion='in')
        out = io.StringIO()
        call_command('revisar_telefonos', stdout=out)
        self.assertIn(MALO, out.getvalue())
        self.assertIn('1 contactos', out.getvalue())
