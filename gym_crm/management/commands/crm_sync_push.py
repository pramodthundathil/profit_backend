from django.core.management.base import BaseCommand

from gym_crm import sync


class Command(BaseCommand):
    help = 'Push CRM leads and follow-ups that have not reached ByteBoot Day yet. Run from cron.'

    def handle(self, *args, **options):
        if not sync.is_configured():
            self.stderr.write('Set BYTEBOOT_CRM_URL and CRM_SYNC_TOKEN first.')
            return
        pushed, failed = sync.push_pending()
        self.stdout.write(f'Synced {pushed} lead(s), {failed} failed.')
