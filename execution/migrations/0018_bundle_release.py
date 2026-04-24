"""Add BundleRelease model + ExecutionRound.bundle_version field.

Introduces DB-managed bundle registry to replace the env-file
CODE_BUNDLE_URL pattern. Seed rows pre-populate the current
production release plus any known beta bundles so existing
behavior is preserved on day-zero.
"""
from django.db import migrations, models


def seed_bundles(apps, schema_editor):
    """Pre-populate current production + known beta bundles.

    Runs on migrate forward. Idempotent via update_or_create.
    """
    BundleRelease = apps.get_model('execution', 'BundleRelease')
    seeds = [
        {
            'version': 'v125.0',
            'url': (
                'https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/'
                'code-bundles/orchestrator-v125.0.tar.gz'
            ),
            'tier': 'production',
            'is_current': True,
            'description': 'Production bundle as of 2026-04-24',
        },
        {
            'version': 'v119.3',
            'url': (
                'https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/'
                'code-bundles/orchestrator-v119.3.tar.gz'
            ),
            'tier': 'beta',
            'is_current': False,
            'description': (
                'peer-comm push with shared-readonly-guard hook '
                '(feat/peer-comm-push branch snapshot)'
            ),
        },
    ]
    for spec in seeds:
        BundleRelease.objects.update_or_create(
            version=spec['version'], defaults=spec,
        )


def unseed_bundles(apps, schema_editor):
    BundleRelease = apps.get_model('execution', 'BundleRelease')
    BundleRelease.objects.filter(version__in=['v125.0', 'v119.3']).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('execution', '0017_preview_service_n_to_1'),
    ]

    operations = [
        migrations.CreateModel(
            name='BundleRelease',
            fields=[
                (
                    'id',
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID',
                    ),
                ),
                (
                    'version',
                    models.CharField(
                        help_text='Bundle version identifier, e.g. "v119.3" or "v119.3-beta"',
                        max_length=64,
                        unique=True,
                    ),
                ),
                (
                    'url',
                    models.URLField(
                        help_text='OSS (or S3) URL to the bundle tarball',
                        max_length=512,
                    ),
                ),
                (
                    'tier',
                    models.CharField(
                        choices=[
                            ('production', 'Production'),
                            ('beta', 'Beta'),
                            ('experimental', 'Experimental'),
                            ('retired', 'Retired'),
                        ],
                        default='beta',
                        max_length=16,
                    ),
                ),
                (
                    'is_current',
                    models.BooleanField(
                        default=False,
                        help_text=(
                            'Marks the default bundle within its tier. '
                            'Only one row per tier may have is_current=True.'
                        ),
                    ),
                ),
                ('description', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['-created_at'],
                'indexes': [
                    models.Index(
                        fields=['tier', 'is_current'],
                        name='execution_b_tier_f_current_idx',
                    ),
                ],
                'constraints': [
                    models.UniqueConstraint(
                        condition=models.Q(is_current=True),
                        fields=['tier'],
                        name='bundle_one_current_per_tier',
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name='executionround',
            name='bundle_version',
            field=models.CharField(
                blank=True,
                default='',
                help_text='BundleRelease.version to pin this round to (empty=current production)',
                max_length=64,
            ),
        ),
        migrations.RunPython(seed_bundles, unseed_bundles),
    ]
