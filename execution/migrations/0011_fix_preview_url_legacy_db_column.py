# Generated manually — fix db_column mismatch for _preview_url_legacy
#
# Migration 0010 renamed the DB column from "preview_url" to
# "_preview_url_legacy" via RenameField. However the model still
# declared db_column='preview_url', causing Django to query a column
# that no longer exists. This migration removes the explicit db_column
# so Django uses the default (the field name itself), which matches
# the actual DB column.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('execution', '0010_add_failed_status_to_checkpoint'),
    ]

    operations = [
        migrations.AlterField(
            model_name='previewsession',
            name='_preview_url_legacy',
            field=models.URLField(blank=True),
        ),
    ]
