"""Serializers for items API."""

from django.db.models import Avg
from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from guardian.shortcuts import get_groups_with_perms, get_users_with_perms
from rest_framework import serializers, status

from bubble.core.storage import absolute_media_url
from bubble.items.models import (
    Image,
    Item,
    ItemStatus,
    Location,
    SalesType,
    money_defaults,
)


class LocationSerializer(serializers.ModelSerializer):
    """Serializer for the Location model (item placements)."""

    item_category_display = serializers.CharField(
        source="get_item_category_display", read_only=True
    )

    class Meta:
        model = Location
        fields = [
            "id",
            "name",
            "section",
            "item_category",
            "item_category_display",
            "description",
            "sort_order",
        ]


# Sentinel used to distinguish "no annotation present" from an annotated None
# (e.g. an item with no ratings yields ``_avg_rating = None``).
_UNSET = object()


class ItemOwnerException(serializers.ValidationError):
    status_code = status.HTTP_403_FORBIDDEN
    default_detail = _("You can only create images for items you own.")
    default_code = "permission_denied"


class ImageSerializer(serializers.ModelSerializer):
    """Serializer for Image model."""

    item = serializers.PrimaryKeyRelatedField(queryset=Item.objects.all())
    thumbnail = serializers.SerializerMethodField()
    preview = serializers.SerializerMethodField()
    ordering = serializers.IntegerField(required=False, allow_null=True)

    class Meta:
        model = Image
        fields = [
            "id",
            "original",
            "ordering",
            "thumbnail",
            "preview",
            "item",
        ]
        read_only_fields = ["id", "thumbnail", "preview"]

    def get_thumbnail(self, obj: Image) -> str | None:
        """Return absolute URL for the thumbnail spec field."""
        request = self.context.get("request")
        return absolute_media_url(obj.thumbnail, request=request)

    def get_preview(self, obj: Image) -> str | None:
        """Return absolute URL for the preview spec field."""
        request = self.context.get("request")
        return absolute_media_url(obj.preview, request=request)

    def get_fields(self):
        """Override to make fields read-only on update."""
        fields = super().get_fields()

        # For existing instances (updates), only allow ordering to be modified
        if self.instance is not None:
            fields["original"].read_only = True
            fields["item"].read_only = True

        return fields

    def validate_item(self, value):
        """Ensure only item owners can create images for their items."""
        request = self.context.get("request")
        if request and request.user:
            if value.user != request.user:
                raise ItemOwnerException
        return value


class ItemSerializer(serializers.ModelSerializer):
    """Serializer for Item model."""

    images = ImageSerializer(many=True, read_only=True)
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    first_image = serializers.SerializerMethodField()
    price = MoneyField(**money_defaults, required=False, allow_null=True)
    co_owners = serializers.SerializerMethodField()
    # Writable via the auto-generated ``location`` PK field; this exposes the
    # resolved name/section for display without an extra request.
    location_detail = LocationSerializer(source="location", read_only=True)
    average_rating = serializers.SerializerMethodField()
    rating_count = serializers.SerializerMethodField()
    comment_count = serializers.SerializerMethodField()

    class Meta:
        model = Item
        fields = "__all__"
        read_only_fields = [
            "id",
            "user",
            "created_at",
            "date_updated",
            "images",
            "co_owners",
        ]

    def get_first_image(self, obj):
        """Get the first image of the item as an absolute URL."""
        first_image = obj.get_first_image()
        if first_image:
            request = self.context.get("request")
            return absolute_media_url(first_image.thumbnail, request=request)
        return None

    def get_average_rating(self, obj) -> float | None:
        """Average star rating across comments that include a rating.

        Prefers the ``_avg_rating`` annotation (set on list/detail querysets)
        and falls back to an aggregate query when it is not present.
        """
        value = getattr(obj, "_avg_rating", _UNSET)
        if value is _UNSET:
            value = obj.comments.aggregate(avg=Avg("rating"))["avg"]
        return round(value, 1) if value is not None else None

    def get_rating_count(self, obj) -> int:
        """Number of comments that include a star rating."""
        value = getattr(obj, "_rating_count", _UNSET)
        if value is _UNSET:
            value = obj.comments.filter(rating__isnull=False).count()
        return value or 0

    def get_comment_count(self, obj) -> int:
        """Total number of comments left on the item."""
        value = getattr(obj, "_comment_count", _UNSET)
        if value is _UNSET:
            value = obj.comments.count()
        return value or 0

    def get_co_owners(self, obj):
        """Return list of co-owner user IDs and group IDs (those with change_item)."""
        users = get_users_with_perms(obj, attach_perms=True, with_group_users=False)
        groups = get_groups_with_perms(obj, attach_perms=True)

        co_owner_users = [
            {"id": u.pk, "username": u.username}
            for u, perms in users.items()
            if "change_item" in perms and u != obj.user
        ]
        co_owner_groups = [
            {"id": g.pk, "name": g.name}
            for g, perms in groups.items()
            if "change_item" in perms
        ]
        return {"users": co_owner_users, "groups": co_owner_groups}

    def validate(self, attrs):
        """
        Enforce price rules based on sales_type.

        - sell / rent:      price is optional, but if set must be > 0
        - donate / borrow:  price must be null (auto-cleared on sales_type change)
        - want_buy / want_rent: price is unconstrained (any value or null)

        Enforces status restrictions per sales_type:
        - sell / donate / want_buy:   Draft, Available, Reserved, Sold
        - rent / borrow / want_rent:  Draft, Available, Rented

        Processing (1) is not a valid status for any listing type.

        Respects partial updates: missing fields fall back to instance values.
        When sales_type changes to donate/borrow, price is automatically cleared.
        """
        instance = self.instance
        sales_type = attrs.get(
            "sales_type",
            getattr(instance, "sales_type", None) if instance else None,
        )
        price = attrs.get(
            "price",
            getattr(instance, "price", None) if instance else None,
        )
        item_status = attrs.get(
            "status",
            getattr(instance, "status", None) if instance else None,
        )

        # Check if sales_type is being changed in this request
        sales_type_changing = "sales_type" in attrs

        if sales_type in (SalesType.SELL, SalesType.RENT):
            # Price is optional, but if provided must be > 0
            if price is not None and price.amount <= 0:
                raise serializers.ValidationError(
                    {"price": _("Price must be greater than 0 if provided.")}
                )

        elif sales_type in (SalesType.DONATE, SalesType.BORROW):
            if price is not None:
                # Auto-clear price when sales_type changes to donate/borrow
                if sales_type_changing:
                    attrs["price"] = None
                # Only raise error if explicitly setting price on donate/borrow
                elif "price" in attrs:
                    raise serializers.ValidationError(
                        {
                            "price": _("Price must be empty for '%(type)s' items.")
                            % {"type": sales_type}
                        }
                    )

        # want_buy / want_rent: no price constraint

        # A booking limit is counted from start to end, so it cannot be
        # combined with open-ended rentals (which have no end).
        def current(name):
            return attrs.get(name, getattr(instance, name, None) if instance else None)

        if current("booking_quota_hours") and current("rental_open_end"):
            raise serializers.ValidationError(
                {
                    "booking_quota_hours": _(
                        "A booking limit cannot be combined with open-ended "
                        "rentals. Turn off open-ended rentals first."
                    )
                }
            )

        # Validate status is allowed for the given sales_type
        if item_status is not None and sales_type is not None:
            allowed = ItemStatus.for_sales_type(sales_type)
            if item_status not in allowed:
                raise serializers.ValidationError(
                    {
                        "status": _(
                            "Status '%(status)s' is not valid for listing type "
                            "'%(sales_type)s'."
                        )
                        % {"status": item_status, "sales_type": sales_type}
                    }
                )

        return super().validate(attrs)


class ItemListSerializer(ItemSerializer):
    """Lightweight serializer for item lists."""

    images = None
    co_owners = None


class ItemMinimalSerializer(ItemListSerializer):
    class Meta:
        model = Item
        fields = [
            "id",
            "name",
            "first_image",
            "sales_type",
            "price",
            "price_currency",
            "rental_period",
        ]
