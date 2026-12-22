import json
from datetime import datetime, time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.contacts.asignacion import asegurar_agente, asignar_agente
from apps.contacts.models import Contacto
from apps.users.models import HorarioAgente
from apps.whatsapp.derivacion import asignar_en_espera, derivar_a_grupo, grupos_disponibles
from apps.whatsapp.models import Conversacion, GrupoAgentes, NumeroWhatsApp
from apps.whatsapp.tasks import asignar_conversaciones_sin_agente


def local(dia, hora, minuto=0):
    """Fecha local: dia 0 = lunes 21/12/2026."""
    return timezone.make_aware(datetime(2026, 12, 21 + dia, hora, minuto))


LUNES_10 = local(0, 10)
LUNES_20 = local(0, 20)
SABADO_10 = local(5, 10)


class DerivacionPorTurnoTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.numero, _ = NumeroWhatsApp.objects.get_or_create(instance_name='waply', defaults={'nombre': 'x'})
        self.vendedor = User.objects.create_user('vendedor', rol=User.ROL_AGENTE)
        self.claudia = User.objects.create_user('claudia', rol=User.ROL_AGENTE)
        self.emiliano = User.objects.create_user('emiliano', rol=User.ROL_AGENTE)
        for u in (self.claudia, self.emiliano):
            for dia in range(5):
                HorarioAgente.objects.create(usuario=u, dia=dia, desde=time(8), hasta=time(17))
        self.grupo = GrupoAgentes.objects.create(nombre='atencion_socio')
        self.grupo.agentes.set([self.claudia, self.emiliano])
        self.tel = 0

    def conv(self, agente=None):
        self.tel += 1
        tel = f'+54911000{self.tel:05d}'
        contacto = Contacto.objects.create(telefono=tel, nombre=tel, agente=agente)
        return Conversacion.objects.create(numero=self.numero, telefono=tel, agente=agente, contacto=contacto)

    # ── horario
    def test_horario(self):
        self.assertTrue(self.claudia.esta_en_turno(LUNES_10))
        self.assertFalse(self.claudia.esta_en_turno(LUNES_20))
        self.assertFalse(self.claudia.esta_en_turno(SABADO_10))
        self.assertTrue(self.claudia.esta_en_turno(local(0, 8)))      # desde incluido
        self.assertFalse(self.claudia.esta_en_turno(local(0, 17)))    # hasta excluido

    def test_sin_horario_cargado_no_restringe(self):
        self.assertTrue(self.vendedor.esta_en_turno(SABADO_10))

    def test_pausa_o_sesion_cerrada_saca_del_turno(self):
        get_user_model().objects.filter(pk=self.claudia.pk).update(en_turno=False)
        self.claudia.refresh_from_db()
        self.assertFalse(self.claudia.esta_en_turno(LUNES_10))

    # ── derivación
    def test_deriva_solo_a_quien_esta_en_turno(self):
        HorarioAgente.objects.filter(usuario=self.emiliano).update(desde=time(13))
        for _ in range(4):
            c = self.conv(self.vendedor)
            self.assertEqual(derivar_a_grupo(c, self.grupo, ahora=LUNES_10), self.claudia)

    def test_reparte_por_carga_entre_los_que_estan_en_turno(self):
        elegidos = [derivar_a_grupo(self.conv(self.vendedor), self.grupo, ahora=LUNES_10) for _ in range(4)]
        self.assertEqual(sorted(a.username for a in elegidos), ['claudia', 'claudia', 'emiliano', 'emiliano'])

    def test_sin_nadie_en_turno_queda_en_espera_y_se_asigna_al_entrar(self):
        c = self.conv(self.vendedor)
        self.assertIsNone(derivar_a_grupo(c, self.grupo, ahora=LUNES_20))
        c.refresh_from_db()
        self.assertIsNone(c.agente)
        self.assertEqual(c.grupo_en_espera, self.grupo)

        self.assertEqual(asignar_en_espera(ahora=local(1, 7, 59)), 0)   # martes antes de las 8
        self.assertEqual(asignar_en_espera(ahora=local(1, 8, 1)), 1)
        c.refresh_from_db()
        self.assertIn(c.agente, (self.claudia, self.emiliano))
        self.assertIsNone(c.grupo_en_espera)
        self.assertIsNone(c.en_espera_desde)

    def test_en_espera_no_la_toma_el_dueno_del_contacto(self):
        c = self.conv(self.vendedor)
        derivar_a_grupo(c, self.grupo, ahora=LUNES_20)
        c = Conversacion.objects.get(pk=c.pk)
        # Llega otro mensaje del socio / corre la red de seguridad / se sincroniza el contacto
        self.assertIsNone(asegurar_agente(conv=c, contacto=c.contacto))
        asignar_conversaciones_sin_agente()
        asignar_agente(self.vendedor, contacto=c.contacto)
        c.refresh_from_db()
        self.assertIsNone(c.agente)
        self.assertEqual(c.grupo_en_espera, self.grupo)

    def test_asignacion_manual_la_saca_de_la_espera(self):
        c = self.conv(self.vendedor)
        derivar_a_grupo(c, self.grupo, ahora=LUNES_20)
        c = Conversacion.objects.get(pk=c.pk)
        asignar_agente(self.emiliano, conv=c)
        c.refresh_from_db()
        self.assertEqual(c.agente, self.emiliano)
        self.assertIsNone(c.grupo_en_espera)

    def test_al_iniciar_sesion_se_asigna_lo_que_esperaba(self):
        c = self.conv(self.vendedor)
        get_user_model().objects.filter(pk__in=[self.claudia.pk, self.emiliano.pk]).update(en_turno=False)
        self.assertIsNone(derivar_a_grupo(c, self.grupo, ahora=LUNES_10))
        self.claudia.set_password('x')
        self.claudia.save()
        with mock.patch('django.utils.timezone.now', return_value=LUNES_10):
            self.client.login(username='claudia', password='x')
        c.refresh_from_db()
        self.assertEqual(c.agente, self.claudia)

    def test_grupos_disponibles(self):
        otro = GrupoAgentes.objects.create(nombre='autorizaciones')
        otro.agentes.set([self.vendedor])
        self.assertEqual(grupos_disponibles(LUNES_10), {'atencion_socio': True, 'autorizaciones': True})
        self.assertEqual(grupos_disponibles(LUNES_20), {'atencion_socio': False, 'autorizaciones': True})


@override_settings(CRM_API_KEY='k')
class APIReasignarTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.numero, _ = NumeroWhatsApp.objects.get_or_create(instance_name='waply', defaults={'nombre': 'x'})
        self.claudia = User.objects.create_user('claudia', rol=User.ROL_AGENTE)
        HorarioAgente.objects.create(usuario=self.claudia, dia=0, desde=time(8), hasta=time(17))
        self.grupo = GrupoAgentes.objects.create(nombre='atencion_socio')
        self.grupo.agentes.set([self.claudia])
        self.c = Conversacion.objects.create(numero=self.numero, telefono='+5491100000001')

    def post(self):
        return self.client.post(
            '/whatsapp/api/reasignar/', json.dumps({'conversation_id': self.c.pk, 'grupo': 'atencion_socio',
                                                    'mantener_bot_activo': True}),
            content_type='application/json', HTTP_X_API_KEY='k',
        ).json()

    def test_en_turno(self):
        with mock.patch('django.utils.timezone.now', return_value=LUNES_10):
            r = self.post()
        self.assertEqual((r['ok'], r['agente_asignado'], r['en_espera']), (True, 'claudia', False))

    def test_fuera_de_turno(self):
        with mock.patch('django.utils.timezone.now', return_value=LUNES_20):
            r = self.post()
        self.assertEqual((r['ok'], r['agente_asignado'], r['en_espera']), (True, None, True))
        self.c.refresh_from_db()
        self.assertEqual(self.c.grupo_en_espera, self.grupo)
        self.assertTrue(self.c.bot_n8n_activo)


class PantallaHorarioTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user('admin', password='x', rol=User.ROL_ADMIN)
        self.claudia = User.objects.create_user('claudia', rol=User.ROL_AGENTE)
        self.client.login(username='admin', password='x')

    def test_editar_horario(self):
        url = f'/usuarios/{self.claudia.pk}/editar/'
        self.assertContains(self.client.get(url), 'Horario de trabajo')
        r = self.client.post(url, {'rol': 'agente', 'h_0_on': 'on', 'h_0_desde': '08:00', 'h_0_hasta': '17:00',
                                   'h_4_on': 'on', 'h_4_desde': '09:30', 'h_4_hasta': '13:00'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(
            [(h.dia, h.desde, h.hasta) for h in self.claudia.horarios.all()],
            [(0, time(8), time(17)), (4, time(9, 30), time(13))],
        )
        self.assertContains(self.client.get('/usuarios/'), 'Lun 08:00–17:00')

    def test_horario_invalido_no_guarda(self):
        url = f'/usuarios/{self.claudia.pk}/editar/'
        self.client.post(url, {'rol': 'agente', 'h_0_on': 'on', 'h_0_desde': '17:00', 'h_0_hasta': '08:00'})
        self.assertFalse(self.claudia.horarios.exists())
