# -*- coding: utf-8 -*-
"""Management command to migrate artifacts from database to S3.

Usage:
    # Dry run (show what would be migrated)
    python manage.py migrate_artifacts_to_s3 --dry-run

    # Migrate all artifacts
    python manage.py migrate_artifacts_to_s3

    # Migrate specific project
    python manage.py migrate_artifacts_to_s3 --project-id 2161

    # Migrate specific tenant
    python manage.py migrate_artifacts_to_s3 --tenant-id abc-123
"""
import logging
from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    """Migrate execution artifacts from database storage to S3."""

    help = 'Migrate execution artifacts from database to S3 with multi-tenant hierarchy'

    def add_arguments(self, parser):
        """Add command arguments."""
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be migrated without actually migrating',
        )
        parser.add_argument(
            '--project-id',
            type=int,
            help='Only migrate artifacts for this project ID',
        )
        parser.add_argument(
            '--tenant-id',
            type=str,
            help='Only migrate artifacts for this tenant ID',
        )
        parser.add_argument(
            '--execution-round-id',
            type=str,
            help='Only migrate artifacts for this execution round ID',
        )
        parser.add_argument(
            '--batch-size',
            type=int,
            default=100,
            help='Number of artifacts to process per batch (default: 100)',
        )

    def handle(self, *args, **options):
        """Execute the migration command."""
        from execution.models import ExecutionArtifact
        from execution.storage import migrate_artifact_to_s3, _is_s3_enabled

        dry_run = options['dry_run']
        project_id = options['project_id']
        tenant_id = options['tenant_id']
        execution_round_id = options['execution_round_id']
        batch_size = options['batch_size']

        # Check S3 is enabled
        if not _is_s3_enabled():
            self.stderr.write(
                self.style.ERROR('S3 storage is not enabled. Set USE_AWS=True in settings.')
            )
            return

        # Build queryset
        queryset = ExecutionArtifact.objects.filter(
            content__isnull=False,  # Has content in DB
            s3_key='',  # Not yet in S3
        ).exclude(content='')

        if project_id:
            queryset = queryset.filter(execution_round__project_id=project_id)
            self.stdout.write(f'Filtering by project_id: {project_id}')

        if tenant_id:
            queryset = queryset.filter(execution_round__tenant_id=tenant_id)
            self.stdout.write(f'Filtering by tenant_id: {tenant_id}')

        if execution_round_id:
            queryset = queryset.filter(execution_round_id=execution_round_id)
            self.stdout.write(f'Filtering by execution_round_id: {execution_round_id}')

        total_count = queryset.count()
        self.stdout.write(f'\nFound {total_count} artifacts to migrate\n')

        if total_count == 0:
            self.stdout.write(self.style.SUCCESS('No artifacts need migration.'))
            return

        if dry_run:
            self.stdout.write(self.style.WARNING('DRY RUN - No changes will be made\n'))

            # Show sample of what would be migrated
            for artifact in queryset[:10]:
                execution_round = artifact.execution_round
                tenant_id = str(execution_round.tenant_id) if execution_round.tenant_id else 'N/A'
                project_id = execution_round.project_id or 'N/A'

                self.stdout.write(
                    f'  - {artifact.file_path} '
                    f'({artifact.size_bytes} bytes) '
                    f'[tenant={tenant_id}, project={project_id}]'
                )

            if total_count > 10:
                self.stdout.write(f'  ... and {total_count - 10} more')

            self.stdout.write(f'\nTotal size: {self._format_size(sum(a.size_bytes for a in queryset))}')
            return

        # Perform migration
        migrated = 0
        failed = 0
        total_bytes = 0

        for i, artifact in enumerate(queryset.iterator(chunk_size=batch_size)):
            try:
                if migrate_artifact_to_s3(artifact):
                    migrated += 1
                    total_bytes += artifact.size_bytes

                    if migrated % 10 == 0:
                        self.stdout.write(
                            f'Progress: {migrated}/{total_count} migrated, {failed} failed'
                        )
                else:
                    failed += 1
                    self.stderr.write(
                        self.style.WARNING(f'Failed to migrate: {artifact.file_path}')
                    )
            except Exception as e:
                failed += 1
                self.stderr.write(
                    self.style.ERROR(f'Error migrating {artifact.file_path}: {e}')
                )

        # Summary
        self.stdout.write('\n' + '=' * 50)
        self.stdout.write(self.style.SUCCESS(f'Migration complete!'))
        self.stdout.write(f'  Migrated: {migrated}')
        self.stdout.write(f'  Failed: {failed}')
        self.stdout.write(f'  Total size: {self._format_size(total_bytes)}')

    def _format_size(self, size_bytes: int) -> str:
        """Format size in human-readable format."""
        if size_bytes < 1024:
            return f'{size_bytes} B'
        elif size_bytes < 1024 * 1024:
            return f'{size_bytes / 1024:.1f} KB'
        elif size_bytes < 1024 * 1024 * 1024:
            return f'{size_bytes / (1024 * 1024):.1f} MB'
        else:
            return f'{size_bytes / (1024 * 1024 * 1024):.1f} GB'
