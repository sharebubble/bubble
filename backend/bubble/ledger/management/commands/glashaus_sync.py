"""Push ledger transactions that have not reached Glashaus yet (e.g. history)."""

from django.core.management.base import BaseCommand, CommandError

from bubble.ledger import glashaus
from bubble.ledger.models import GlashausSyncStatus, Transaction
from bubble.ledger.tasks import sync_transaction


class Command(BaseCommand):
    help = "Send bubble ledger transactions to Glashaus (oldest first, idempotent)."

    def handle(self, *args, **options):
        if not glashaus.enabled():
            msg = "GLASHAUS_URL is not set."
            raise CommandError(msg)
        pending = Transaction.objects.exclude(
            glashaus_sync__status=GlashausSyncStatus.SYNCED
        ).order_by("created_at")
        counts: dict[str, int] = {}
        for transaction in pending:
            try:
                status = sync_transaction(transaction.pk)
            except glashaus.GlashausError as exc:
                status = GlashausSyncStatus.FAILED
                self.stderr.write(f"{transaction.pk}: {exc}")
            counts[status] = counts.get(status, 0) + 1
        self.stdout.write(
            ", ".join(f"{k}: {v}" for k, v in counts.items()) or "nothing to do"
        )
