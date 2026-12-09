"""Forward recorded payments to Glashaus, the house's shared THC ledger.

Bubble keeps its own ledger for its UI; Glashaus is the community-wide record.
When ``GLASHAUS_URL`` is set, every bubble ledger transaction is pushed there
once it is committed, signed with bubble's own Ed25519 key (see Glashaus'
docs/INTEGRATION.md):

1. ``prepare`` returns the exact Glashaus payload and its ``tx_hash``;
2. bubble signs the hash and ``commit``\\s it.

Members are identified by their Authentik subject, which allauth stores as the
``SocialAccount.uid`` of the OIDC provider. A member who never logged in
through Authentik cannot be matched; that transaction is skipped and can be
pushed later with ``manage.py glashaus_sync``.
"""

import base64
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from decimal import Decimal

import httpx
from allauth.socialaccount.models import SocialAccount
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings

from bubble.items.models import SalesType
from bubble.ledger.models import Transaction, TransactionKind

logger = logging.getLogger(__name__)


class GlashausError(Exception):
    """Glashaus refused the transaction or could not be reached."""


class MemberNotLinked(GlashausError):  # noqa: N818 - a reason to skip, not a crash
    """A participant has no Authentik login, so Glashaus cannot know who they are."""


def enabled() -> bool:
    return bool(getattr(settings, "GLASHAUS_URL", ""))


@dataclass
class Client:
    base_url: str
    service: str
    key_id: str
    private_key: Ed25519PrivateKey
    timeout: float = 10.0
    transport: httpx.BaseTransport | None = None

    @classmethod
    def from_settings(cls, transport: httpx.BaseTransport | None = None) -> "Client":
        return cls(
            base_url=settings.GLASHAUS_URL.rstrip("/"),
            service=settings.GLASHAUS_SERVICE,
            key_id=settings.GLASHAUS_KEY_ID,
            private_key=Ed25519PrivateKey.from_private_bytes(
                base64.b64decode(settings.GLASHAUS_PRIVATE_KEY)
            ),
            transport=transport,
        )

    def _call(self, method: str, path: str, body=None, idempotency_key=None) -> dict:
        raw = json.dumps(body).encode() if body is not None else b""
        timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
        message = (
            f"{method}\n{path}\n{timestamp}\n{nonce}\n{hashlib.sha256(raw).hexdigest()}"
        )
        headers = {
            "X-Glashaus-Service": self.service,
            "X-Glashaus-Key": self.key_id,
            "X-Glashaus-Timestamp": timestamp,
            "X-Glashaus-Nonce": nonce,
            "X-Glashaus-Signature": base64.b64encode(
                self.private_key.sign(message.encode())
            ).decode(),
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as http:
                response = http.request(
                    method, self.base_url + path, content=raw, headers=headers
                )
        except httpx.HTTPError as exc:
            msg = f"Glashaus not reachable: {exc}"
            raise GlashausError(msg) from exc
        if response.status_code >= 400:  # noqa: PLR2004
            msg = f"Glashaus answered {response.status_code}: {response.text[:300]}"
            raise GlashausError(msg)
        return response.json()

    def book(self, body: dict, idempotency_key: str) -> list[dict]:
        """Prepare, sign every new entry's hash, commit. Returns Glashaus' items."""
        items = self._call(
            "POST", "/api/v1/service/transactions/prepare", body, idempotency_key
        )["items"]
        todo = [
            {
                "id": item["id"],
                "signature": base64.b64encode(
                    self.private_key.sign(bytes.fromhex(item["tx_hash"]))
                ).decode(),
            }
            for item in items
            if item["status"] == "awaiting_signature"
        ]
        if not todo:
            return items
        return self._call(
            "POST", "/api/v1/service/transactions/commit", {"signatures": todo}
        )["items"]


def member_ref(user) -> dict:
    """How Glashaus identifies a bubble user: their Authentik subject."""
    social = SocialAccount.objects.filter(
        user=user, provider=settings.GLASHAUS_SOCIAL_PROVIDER
    ).first()
    if social is None:
        msg = f"{user} has no {settings.GLASHAUS_SOCIAL_PROVIDER} login"
        raise MemberNotLinked(msg)
    return {
        "user_uid": social.uid,
        "provider": settings.GLASHAUS_IDENTITY_PROVIDER,
        "display_name": user.get_full_name() or user.username,
    }


CATEGORY_BY_SALES_TYPE = {
    SalesType.SELL: "item_sale",
    SalesType.RENT: "item_rental",
    SalesType.BORROW: "item_rental",
    SalesType.DONATE: "donation",
}


def to_cents(amount: Decimal) -> int:
    cents = amount * 100
    if cents != cents.to_integral_value():
        msg = f"{amount} has more than two decimals"
        raise GlashausError(msg)
    return int(cents)


def request_for(transaction: Transaction) -> dict:
    """The Glashaus request body for one bubble ledger transaction."""
    if transaction.kind == TransactionKind.REVERSAL:
        return {
            "kind": "reversal",
            "reason": f"Korrektur: {transaction.description}"[:500],
            "reverses": transaction.reverses.idempotency_key,
        }
    postings = list(transaction.postings.select_related("account__user"))
    debit = next(p for p in postings if p.amount.amount < 0)
    credit = next(p for p in postings if p.amount.amount > 0)
    if str(credit.amount.currency) != "EUR":
        msg = f"Only EUR maps to THC, not {credit.amount.currency}"
        raise GlashausError(msg)
    booking = transaction.booking
    item = booking.item if booking else None
    return {
        "kind": "booking_payment",
        "reason": (transaction.description or "bubble")[:500],
        "category": CATEGORY_BY_SALES_TYPE.get(item.sales_type, "other")
        if item
        else "other",
        "source_ref": f"booking:{booking.pk}" if booking else None,
        "amount_cents": to_cents(credit.amount.amount),
        "payer": member_ref(debit.account.user),
        "recipient": member_ref(credit.account.user),
    }


def push(transaction: Transaction, client: Client | None = None) -> list[dict]:
    """Send one transaction to Glashaus. Idempotent: bubble's key is reused there."""
    client = client or Client.from_settings()
    return client.book(request_for(transaction), transaction.idempotency_key)
