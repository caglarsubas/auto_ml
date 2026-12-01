import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('access_control', '0004_project_projectpolicy_projectartifact_and_more')]

    operations = [
        migrations.CreateModel(
            name='MissionContractVersion',
            fields=[
                ('event', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                                               primary_key=True, serialize=False,
                                               to='access_control.projectauthorityevent')),
                ('stream', models.CharField(max_length=64)),
                ('sequence', models.PositiveIntegerField()),
                ('receipt', models.JSONField()),
                ('receipt_sha256', models.CharField(max_length=64)),
            ],
            options={'constraints': [
                models.UniqueConstraint(fields=('stream', 'sequence'), name='mission_contract_revision_unique')
            ]},
        ),
    ]
