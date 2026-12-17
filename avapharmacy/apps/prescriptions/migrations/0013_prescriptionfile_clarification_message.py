from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('prescriptions', '0012_prescriptionitem_selected_inventory'),
    ]

    operations = [
        migrations.AddField(
            model_name='prescriptionfile',
            name='clarification_message',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='attachments', to='prescriptions.prescriptionclarificationmessage',
            ),
        ),
    ]
