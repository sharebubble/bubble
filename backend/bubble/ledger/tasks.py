"""Background delivery of ledger transactions to Glashaus."""

import logging

from huey.contrib.djhuey import task

from bubble.ledger import glashaus
from bubble.ledger.models import GlashausSync, GlashausSyncStatus, Transaction

logger = logging.getLogger(__name__)


def sync_transaction(transaction_id, client: "glashaus.Client | None" = None) -> str:
    """Push one transaction and record the outcome. Returns the resulting status."""
    transaction = Transaction.objects.select_related("booking__item", "reverses").get(
        pk=transaction_id
    )
    state, _created = GlashausSync.objects.get_or_create(transaction=transaction)
    if state.status == GlashausSyncStatus.SYNCED:
        return state.status
    state.attempts += 1
    try:
        items = glashaus.push(transaction, client)
    except glashaus.MemberNotLinked as exc:
        state.status, state.error = GlashausSyncStatus.SKIPPED, str(exc)
    except glashaus.GlashausError as exc:
        state.status, state.error = GlashausSyncStatus.FAILED, str(exc)
        state.save()
        raise
    else:
        state.status, state.error = GlashausSyncStatus.SYNCED, ""
        state.glashaus_ids = ",".join(item["id"] for item in items)[:400]
    state.save()
    return state.status


@task(retries=6, retry_delay=300)
def push_to_glashaus(transaction_id) -> None:
    """Retried while Glashaus is unreachable, or a reversal overtook its payment."""
    sync_transaction(transaction_id)
