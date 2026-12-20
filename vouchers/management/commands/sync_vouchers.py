import time

from django.core.management.base import BaseCommand

from vouchers import service, uber_client


class Command(BaseCommand):
    help = (
        "Sync active Uber voucher rules: create/update each rule's Uber program, "
        "top up its pool of voucher codes, and send vouchers that were waiting for "
        "a code. Run once from cron, or continuously with --loop."
    )

    def add_arguments(self, parser):
        parser.add_argument('--loop', type=int, metavar='SECONDS',
                            help='Run continuously, sleeping SECONDS between passes.')

    def handle(self, *args, **options):
        loop_secs = options.get('loop')
        if not loop_secs:
            self._run_pass()
            return
        self.stdout.write(self.style.SUCCESS(
            f'sync_vouchers worker started (every {loop_secs}s). Ctrl-C to stop.'
        ))
        try:
            while True:
                self._run_pass()
                time.sleep(loop_secs)
        except KeyboardInterrupt:
            self.stdout.write('\nWorker stopped.')

    def _run_pass(self):
        if not uber_client.is_configured():
            self.stdout.write('Uber is not configured; skipping voucher sync.')
            return
        results = service.sync_all()
        if not results:
            self.stdout.write('No active voucher rules.')
        for rule, result in results:
            if result.ok:
                self.stdout.write(f'[ok] {rule.name}: {result.summary()}')
            else:
                self.stdout.write(self.style.ERROR(f'[error] {rule.name}: {result.error}'))
