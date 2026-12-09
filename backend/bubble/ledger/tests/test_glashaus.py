"""Forwarding ledger transactions to Glashaus."""

import base64
import hashlib
import json
from decimal import Decimal

import httpx
import pytest
from allauth.socialaccount.models import SocialAccount
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings
from moneyed import Money

from bubble.ledger import glashaus
from bubble.ledger.models import GlashausSync, GlashausSyncStatus, Transaction
from bubble.ledger.services import record_booking_payment
from bubble.ledger.tasks import sync_transaction
from bubble.ledger.tests.factories import CompletedBookingFactory, PricedItemFactory
from bubble.users.tests.factories import UserFactory

PRIVATE = Ed25519PrivateKey.generate()


class FakeGlashaus:
    """Checks bubble's signatures and answers like the Glashaus service API."""

    def __init__(self):
        self.prepared: dict[str, dict] = {}
        self.booked: dict[str, dict] = {}
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.content
        message = "\n".join(
            [
                request.method,
                request.url.raw_path.decode(),
                request.headers["X-Glashaus-Timestamp"],
                request.headers["X-Glashaus-Nonce"],
                hashlib.sha256(body).hexdigest(),
            ]
        ).encode()
        PRIVATE.public_key().verify(
            base64.b64decode(request.headers["X-Glashaus-Signature"]), message
        )
        data = json.loads(body)
        if request.url.path.endswith("/prepare"):
            self.requests.append(data)
            key = request.headers["Idempotency-Key"]
            if key in self.booked:
                return httpx.Response(201, json={"items": [self.booked[key]]})
            if data["kind"] == "reversal" and data["reverses"] not in self.booked:
                return httpx.Response(404, json={"detail": "unknown"})
            item = {
                "id": f"gh-{len(self.prepared) + 1}",
                "status": "awaiting_signature",
                "tx_hash": hashlib.sha256(body).hexdigest(),
                "key": key,
            }
            self.prepared[item["id"]] = item
            return httpx.Response(201, json={"items": [item]})
        results = []
        for signature in data["signatures"]:
            item = self.prepared[signature["id"]]
            PRIVATE.public_key().verify(
                base64.b64decode(signature["signature"]), bytes.fromhex(item["tx_hash"])
            )
            booked = {"id": item["id"], "status": "committed"}
            self.booked[item["key"]] = booked
            results.append(booked)
        return httpx.Response(200, json={"items": results})


@pytest.fixture
def fake(settings):
    settings.GLASHAUS_URL = "https://glashaus.test"
    settings.GLASHAUS_KEY_ID = "key-1"
    settings.GLASHAUS_PRIVATE_KEY = base64.b64encode(
        PRIVATE.private_bytes_raw()
    ).decode()
    settings.GLASHAUS_SOCIAL_PROVIDER = "oidc"
    return FakeGlashaus()


@pytest.fixture
def client(fake):
    return glashaus.Client.from_settings(transport=httpx.MockTransport(fake))


def linked_user(uid):
    user = UserFactory()
    SocialAccount.objects.create(user=user, provider="oidc", uid=uid)
    return user


def euros(amount):
    return Money(Decimal(amount), settings.DEFAULT_CURRENCY)


@pytest.fixture
def booking(db):
    owner = linked_user("sub-owner")
    return CompletedBookingFactory(
        item=PricedItemFactory(user=owner), user=linked_user("sub-booker")
    )


def test_payment_and_correction_reach_glashaus(fake, client, booking):
    first = record_booking_payment(
        booking=booking, amount=euros("20.00"), recorded_by=booking.user
    )
    assert sync_transaction(first.pk, client) == GlashausSyncStatus.SYNCED
    sent = fake.requests[0]
    assert sent["kind"] == "booking_payment"
    assert sent["amount_cents"] == 2000  # noqa: PLR2004
    assert sent["payer"]["user_uid"] == "sub-booker"
    assert sent["recipient"]["user_uid"] == "sub-owner"
    assert sent["category"] == "item_sale"
    assert sent["source_ref"] == f"booking:{booking.pk}"

    record_booking_payment(
        booking=booking, amount=euros("15.50"), recorded_by=booking.user
    )
    for transaction in Transaction.objects.exclude(pk=first.pk).order_by("created_at"):
        assert sync_transaction(transaction.pk, client) == GlashausSyncStatus.SYNCED
    reversal = next(r for r in fake.requests if r["kind"] == "reversal")
    assert reversal["reverses"] == first.idempotency_key
    assert fake.requests[-1]["amount_cents"] == 1550  # noqa: PLR2004
    # Already synced: nothing is sent again.
    count = len(fake.requests)
    assert sync_transaction(first.pk, client) == GlashausSyncStatus.SYNCED
    assert len(fake.requests) == count


def test_member_without_authentik_login_is_skipped(fake, client, db):
    owner = UserFactory()  # never logged in via Authentik
    booking = CompletedBookingFactory(
        item=PricedItemFactory(user=owner), user=linked_user("sub-x")
    )
    payment = record_booking_payment(
        booking=booking, amount=euros("5.00"), recorded_by=booking.user
    )
    assert sync_transaction(payment.pk, client) == GlashausSyncStatus.SKIPPED
    assert "no oidc login" in GlashausSync.objects.get(transaction=payment).error
    assert fake.requests == []


def test_reversal_before_its_payment_fails_and_is_retried(fake, client, booking):
    first = record_booking_payment(
        booking=booking, amount=euros("20.00"), recorded_by=booking.user
    )
    record_booking_payment(
        booking=booking, amount=euros("10.00"), recorded_by=booking.user
    )
    reversal = Transaction.objects.get(reverses=first)
    with pytest.raises(glashaus.GlashausError):
        sync_transaction(reversal.pk, client)
    assert (
        GlashausSync.objects.get(transaction=reversal).status
        == GlashausSyncStatus.FAILED
    )
    assert sync_transaction(first.pk, client) == GlashausSyncStatus.SYNCED
    assert sync_transaction(reversal.pk, client) == GlashausSyncStatus.SYNCED


def test_payments_are_queued_on_commit_when_configured(
    fake, booking, monkeypatch, django_capture_on_commit_callbacks
):
    queued = []
    monkeypatch.setattr("bubble.ledger.tasks.push_to_glashaus", queued.append)
    with django_capture_on_commit_callbacks(execute=True):
        payment = record_booking_payment(
            booking=booking, amount=euros("3.00"), recorded_by=booking.user
        )
    assert queued == [payment.pk]


def test_nothing_is_queued_without_glashaus(
    settings, booking, monkeypatch, django_capture_on_commit_callbacks
):
    settings.GLASHAUS_URL = ""
    queued = []
    monkeypatch.setattr("bubble.ledger.tasks.push_to_glashaus", queued.append)
    with django_capture_on_commit_callbacks(execute=True):
        record_booking_payment(
            booking=booking, amount=euros("3.00"), recorded_by=booking.user
        )
    assert queued == []
