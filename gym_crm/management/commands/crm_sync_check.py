from django.core.management.base import BaseCommand

from gym_crm import sync


class Command(BaseCommand):
    help = 'Diagnose the connection to ByteBoot Day (DNS, TLS, Cloudflare, token). Sends no lead data.'

    def handle(self, *args, **options):
        ok, lines = sync.diagnose()
        for line in lines:
            self.stdout.write(line)
        if not ok:
            raise SystemExit(1)
