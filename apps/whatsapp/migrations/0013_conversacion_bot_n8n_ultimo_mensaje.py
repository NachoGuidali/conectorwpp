from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('whatsapp', '0012_conversacion_bot_n8n_activo'),
    ]

    operations = [
        migrations.AddField(
            model_name='conversacion',
            name='bot_n8n_ultimo_mensaje',
            field=models.PositiveBigIntegerField(blank=True, editable=False, null=True),
        ),
    ]
