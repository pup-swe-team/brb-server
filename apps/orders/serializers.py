"""Serializers for order lifecycle (CP-501, CP-502, CP-503) and admin controls (CP-506)."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from .constants import (
    ADMIN_OVERRIDE_TARGET_STATUSES,
    CLOSING_UNRETURNED_CASE_STATUSES,
)
from .models import (
    Dispute,
    DisputeEvidence,
    Order,
    OrderStatusOverride,
    UnreturnedCase,
)


class BorrowRequestSerializer(serializers.Serializer):
    listing_id = serializers.IntegerField(min_value=1)
    start_date = serializers.DateField()
    end_date = serializers.DateField()

    def validate(self, attrs):
        if attrs["start_date"] < timezone.localdate():
            raise serializers.ValidationError(
                {"start_date": "Start date must be today or later."}
            )
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError(
                {"end_date": "End date must be on or after start date."}
            )
        return attrs


class BorrowRequestResultSerializer(serializers.ModelSerializer):
    listing_id = serializers.IntegerField(read_only=True)
    borrower_id = serializers.IntegerField(read_only=True)
    status = serializers.CharField(source="status.name", read_only=True)

    class Meta:
        model = Order
        fields = [
            "id",
            "listing_id",
            "borrower_id",
            "start_date",
            "end_date",
            "status",
        ]


class CancelOrderSerializer(serializers.Serializer):
    reason = serializers.CharField(trim_whitespace=True, allow_blank=False)


class _OrderDetailListSerializer(serializers.ListSerializer):
    """Batch-load auth code attempt lockout histories across order pages (BE-BUG-6002)."""

    def to_representation(self, data):
        orders = list(data)
        if not orders:
            return []

        request = self.child.context.get("request")
        user = getattr(request, "user", None)
        if user and user.is_authenticated:
            eligible_ids = [
                o.pk
                for o in orders
                if getattr(o.status, "name", "") in ("confirmed", "active")
            ]
            if eligible_ids:
                from apps.codes.models import AuthCodeAttempt
                from apps.codes.services import (
                    auth_code_lockout_minutes,
                    auth_code_lockout_threshold,
                    compute_lockout_until_from_attempts,
                )

                now = timezone.now()
                threshold = auth_code_lockout_threshold()
                lockout_delta = timedelta(minutes=auth_code_lockout_minutes())
                rows = (
                    AuthCodeAttempt.objects.filter(
                        code__order_id__in=eligible_ids,
                        attempted_by_id=user.pk,
                    )
                    .order_by("attempted_at", "pk")
                    .values_list(
                        "code__order_id",
                        "code__code_type__name",
                        "was_successful",
                        "attempted_at",
                    )
                )
                grouped: dict[tuple[int, str], list[tuple[bool, object]]] = {}
                for order_id, code_type_name, was_successful, attempted_at in rows:
                    grouped.setdefault((order_id, code_type_name), []).append(
                        (was_successful, attempted_at)
                    )

                lockout_map: dict[int, dict] = {}
                for order in orders:
                    status_name = getattr(order.status, "name", "")
                    if status_name not in ("confirmed", "active"):
                        continue
                    code_type = "handover" if status_name == "confirmed" else "return"
                    attempts = grouped.get((order.pk, code_type), [])
                    locked_until = (
                        compute_lockout_until_from_attempts(
                            attempts,
                            threshold=threshold,
                            lockout_delta=lockout_delta,
                            now=now,
                        )
                        if attempts
                        else None
                    )
                    lockout_map[order.pk] = {
                        "is_locked_out": locked_until is not None,
                        "locked_until": locked_until.isoformat()
                        if locked_until
                        else None,
                        "remaining_lockout_seconds": max(
                            0, int((locked_until - now).total_seconds())
                        )
                        if locked_until
                        else 0,
                    }
                self.child.context["_lockout_info_map"] = lockout_map

        return [self.child.to_representation(order) for order in orders]


class OrderDetailSerializer(BorrowRequestResultSerializer):
    listing_title = serializers.CharField(source="listing.title", read_only=True)
    pickup_location = serializers.SerializerMethodField()
    price_per_day = serializers.SerializerMethodField()
    borrower_name = serializers.CharField(source="borrower.full_name", read_only=True)
    lender_id = serializers.IntegerField(source="listing.lender_id", read_only=True)
    lender_name = serializers.CharField(
        source="listing.lender.full_name", read_only=True
    )
    is_locked_out = serializers.SerializerMethodField()
    locked_until = serializers.SerializerMethodField()
    remaining_lockout_seconds = serializers.SerializerMethodField()
    handover_code_expires_at = serializers.SerializerMethodField()
    return_code_expires_at = serializers.SerializerMethodField()
    has_reviewed = serializers.SerializerMethodField()
    can_review = serializers.SerializerMethodField()
    review_deadline = serializers.SerializerMethodField()
    review = serializers.SerializerMethodField()
    reviews = serializers.SerializerMethodField()
    has_dispute = serializers.SerializerMethodField()
    has_borrower_response = serializers.SerializerMethodField()

    class Meta:
        model = Order
        list_serializer_class = _OrderDetailListSerializer
        fields = [
            "id",
            "listing_id",
            "listing_title",
            "borrower_id",
            "borrower_name",
            "lender_id",
            "lender_name",
            "start_date",
            "end_date",
            "status",
            "cancel_reason",
            "decline_reason",
            "pickup_location",
            "price_per_day",
            "is_locked_out",
            "locked_until",
            "remaining_lockout_seconds",
            "handover_code_expires_at",
            "return_code_expires_at",
            "has_reviewed",
            "can_review",
            "review_deadline",
            "review",
            "reviews",
            "has_dispute",
            "has_borrower_response",
            "completed_at",
            "created_at",
            "updated_at",
        ]

    def _get_dispute_flags(self, obj) -> tuple[bool, bool]:
        if not hasattr(obj, "_cached_dispute_flags"):
            prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("disputes")
            if prefetched is not None:
                disputes = list(prefetched)
            else:
                disputes = list(
                    Dispute.objects.filter(order_id=obj.pk).prefetch_related(
                        "evidences"
                    )
                )
            has_dispute = getattr(obj.status, "name", "") == "disputed" or any(
                d.status
                in (Dispute.StatusChoices.ESCALATED, Dispute.StatusChoices.RESOLVED)
                or (
                    bool(getattr(d, "_prefetched_objects_cache", {})["evidences"])
                    if "evidences" in getattr(d, "_prefetched_objects_cache", {})
                    else d.evidences.exists()
                )
                for d in disputes
            )
            has_borrower_resp = any(
                bool((d.borrower_response or "").strip()) for d in disputes
            )
            obj._cached_dispute_flags = (has_dispute, has_borrower_resp)
        return obj._cached_dispute_flags

    def get_has_dispute(self, obj) -> bool:
        return self._get_dispute_flags(obj)[0]

    def get_has_borrower_response(self, obj) -> bool:
        return self._get_dispute_flags(obj)[1]

    def _get_lockout_info(self, obj) -> dict:
        request = self.context.get("request")
        if not request or not request.user or not request.user.is_authenticated:
            return {}
        if not hasattr(obj, "_cached_lockout_info"):
            lockout_map = self.context.get("_lockout_info_map")
            if lockout_map is not None and obj.pk in lockout_map:
                obj._cached_lockout_info = lockout_map[obj.pk]
                return obj._cached_lockout_info
            status_name = getattr(obj.status, "name", "")
            if status_name not in ("confirmed", "active"):
                obj._cached_lockout_info = {
                    "is_locked_out": False,
                    "locked_until": None,
                    "remaining_lockout_seconds": 0,
                }
                return obj._cached_lockout_info

            from apps.codes.services import get_code_lockout_until

            now = timezone.now()
            code_type = "handover" if status_name == "confirmed" else "return"
            locked_until = get_code_lockout_until(
                order=obj, code_type_name=code_type, actor=request.user, now=now
            )
            obj._cached_lockout_info = {
                "is_locked_out": locked_until is not None,
                "locked_until": locked_until.isoformat() if locked_until else None,
                "remaining_lockout_seconds": max(
                    0, int((locked_until - now).total_seconds())
                )
                if locked_until
                else 0,
            }
        return obj._cached_lockout_info

    def get_is_locked_out(self, obj) -> bool:
        return self._get_lockout_info(obj).get("is_locked_out", False)

    def get_locked_until(self, obj) -> str | None:
        return self._get_lockout_info(obj).get("locked_until")

    def get_remaining_lockout_seconds(self, obj) -> int:
        return self._get_lockout_info(obj).get("remaining_lockout_seconds", 0)

    def _get_active_code_expires_at(self, obj, code_type_name: str) -> str | None:
        now = timezone.now()
        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("auth_codes")
        if prefetched is not None:
            matching = [
                c
                for c in prefetched
                if getattr(c.code_type, "name", "") == code_type_name
                and getattr(c.auth_status, "name", "") == "active"
                and c.expires_at > now
            ]
            if not matching:
                return None
            latest = max(matching, key=lambda c: c.generated_at)
            return latest.expires_at.isoformat()

        from apps.codes.models import AuthCode

        code = (
            AuthCode.objects.filter(
                order=obj,
                code_type__name=code_type_name,
                auth_status__name="active",
                expires_at__gt=now,
            )
            .order_by("-generated_at")
            .first()
        )
        return code.expires_at.isoformat() if code else None

    def get_handover_code_expires_at(self, obj) -> str | None:
        if getattr(obj.status, "name", "") != "confirmed":
            return None
        return self._get_active_code_expires_at(obj, "handover")

    def get_return_code_expires_at(self, obj) -> str | None:
        if getattr(obj.status, "name", "") not in ("active", "overdue"):
            return None
        return self._get_active_code_expires_at(obj, "return")

    def get_pickup_location(self, obj) -> str:
        if obj.listing and obj.listing.pickup_location:
            return obj.listing.pickup_location.name
        return ""

    def get_price_per_day(self, obj) -> float:
        if obj.listing and obj.listing.rate_per_day is not None:
            return float(obj.listing.rate_per_day)
        return 0.0

    def _get_order_reviews(self, obj) -> list:
        if not hasattr(obj, "_cached_all_reviews"):
            prefetched = getattr(obj, "_prefetched_objects_cache", {}).get("reviews")
            if prefetched is not None:
                obj._cached_all_reviews = sorted(
                    prefetched, key=lambda r: r.created_at, reverse=True
                )
            else:
                from apps.reviews.models import Review

                obj._cached_all_reviews = list(
                    Review.objects.filter(order_id=obj.pk)
                    .select_related(
                        "reviewer",
                        "order",
                        "order__listing",
                        "order__listing__lender",
                        "order__borrower",
                    )
                    .order_by("-created_at")
                )
        return obj._cached_all_reviews

    def get_has_reviewed(self, obj) -> bool:
        if getattr(obj.status, "name", "") not in ("completed", "returned"):
            return False
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return False
        return any(r.reviewer_id == user.pk for r in self._get_order_reviews(obj))

    def get_can_review(self, obj) -> bool:
        if getattr(obj.status, "name", "") != "completed":
            return False
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return False
        if user.pk not in (obj.borrower_id, obj.listing.lender_id):
            return False
        if not hasattr(self, "_cached_review_window_days"):
            from apps.reviews.services import review_window_days

            self._cached_review_window_days = review_window_days()
        completion_time = obj.completed_at or obj.updated_at
        if completion_time is not None:
            deadline = completion_time + timedelta(days=self._cached_review_window_days)
            if timezone.now() > deadline:
                return False
        return not any(r.reviewer_id == user.pk for r in self._get_order_reviews(obj))

    def get_review_deadline(self, obj) -> str | None:
        if getattr(obj.status, "name", "") != "completed":
            return None
        if not hasattr(self, "_cached_review_window_days"):
            from apps.reviews.services import review_window_days

            self._cached_review_window_days = review_window_days()
        completion_time = obj.completed_at or obj.updated_at
        if completion_time is None:
            return None
        deadline = completion_time + timedelta(days=self._cached_review_window_days)
        return deadline.isoformat()

    def get_review(self, obj) -> dict | None:
        if getattr(obj.status, "name", "") not in ("completed", "returned"):
            return None
        if not hasattr(obj, "_cached_counterpart_review"):
            request = self.context.get("request")
            user = getattr(request, "user", None)
            if not user or not user.is_authenticated:
                obj._cached_counterpart_review = None
                return None
            counterpart = next(
                (
                    r
                    for r in self._get_order_reviews(obj)
                    if r.deleted_at is None and r.reviewer_id != user.pk
                ),
                None,
            )
            if counterpart is None:
                obj._cached_counterpart_review = None
            else:
                from apps.reviews.serializers import ReviewResponseSerializer

                obj._cached_counterpart_review = ReviewResponseSerializer(
                    counterpart, context=self.context
                ).data
        return obj._cached_counterpart_review

    def get_reviews(self, obj) -> list[dict]:
        if getattr(obj.status, "name", "") not in ("completed", "returned"):
            return []
        active_reviews = [
            r for r in self._get_order_reviews(obj) if r.deleted_at is None
        ]
        if not active_reviews:
            return []
        from apps.reviews.serializers import ReviewResponseSerializer

        return ReviewResponseSerializer(
            active_reviews, many=True, context=self.context
        ).data


class UnreturnedCaseSummarySerializer(serializers.ModelSerializer):
    """Summary serializer for listing Admin UnreturnedCase records (CP-506)."""

    order_id = serializers.IntegerField(read_only=True)
    order_status = serializers.CharField(source="order.status.name", read_only=True)
    listing_id = serializers.IntegerField(source="order.listing_id", read_only=True)
    listing_title = serializers.CharField(source="order.listing.title", read_only=True)
    borrower_id = serializers.IntegerField(source="order.borrower_id", read_only=True)
    borrower_name = serializers.CharField(
        source="order.borrower.full_name", read_only=True
    )
    borrower_email = serializers.EmailField(
        source="order.borrower.email", read_only=True
    )
    lender_id = serializers.IntegerField(
        source="order.listing.lender_id", read_only=True
    )
    lender_name = serializers.CharField(
        source="order.listing.lender.full_name", read_only=True
    )
    status = serializers.CharField(source="status.name", read_only=True)
    escalated_by_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = UnreturnedCase
        fields = [
            "id",
            "order_id",
            "order_status",
            "listing_id",
            "listing_title",
            "borrower_id",
            "borrower_name",
            "borrower_email",
            "lender_id",
            "lender_name",
            "status",
            "escalated_at",
            "escalated_by_id",
            "resolution_notes",
            "created_at",
            "updated_at",
        ]


class EscalateUnreturnedCaseSerializer(serializers.Serializer):
    """Input payload for escalating an UnreturnedCase to OSS / Campus Security (CP-506)."""

    resolution_notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
    )
    notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
        write_only=True,
    )

    def validate(self, attrs: dict) -> dict:
        attrs["resolution_notes"] = (
            attrs.get("resolution_notes") or attrs.get("notes") or ""
        ).strip()
        return attrs


class CloseUnreturnedCaseSerializer(serializers.Serializer):
    """Input payload for closing an UnreturnedCase as 'returned' or 'unresolved' (CP-506)."""

    status = serializers.CharField(required=False, trim_whitespace=True)
    outcome = serializers.CharField(
        required=False, trim_whitespace=True, write_only=True
    )
    resolution_notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
    )
    notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
        write_only=True,
    )

    def validate(self, attrs: dict) -> dict:
        raw_status = (attrs.get("status") or attrs.get("outcome") or "").strip().lower()
        if raw_status not in CLOSING_UNRETURNED_CASE_STATUSES:
            raise serializers.ValidationError(
                {
                    "status": (
                        "Case closing status must be one of: "
                        f"{', '.join(CLOSING_UNRETURNED_CASE_STATUSES)}."
                    )
                }
            )
        attrs["status"] = raw_status
        attrs["resolution_notes"] = (
            attrs.get("resolution_notes") or attrs.get("notes") or ""
        ).strip()
        return attrs


class OrderStatusOverrideInputSerializer(serializers.Serializer):
    """Input payload for Admin manual order status correction (CP-506, FR8, FR14)."""

    new_status = serializers.CharField(required=False, trim_whitespace=True)
    status = serializers.CharField(
        required=False, trim_whitespace=True, write_only=True
    )
    reason = serializers.CharField(
        required=True, allow_blank=False, trim_whitespace=True
    )

    def validate(self, attrs: dict) -> dict:
        target = (attrs.get("new_status") or attrs.get("status") or "").strip().lower()
        if not target:
            raise serializers.ValidationError(
                {"new_status": "A target order status is required."}
            )
        if target not in ADMIN_OVERRIDE_TARGET_STATUSES:
            raise serializers.ValidationError(
                {
                    "new_status": (
                        f"Invalid order status '{target}'. Must be one of: "
                        f"{', '.join(ADMIN_OVERRIDE_TARGET_STATUSES)}."
                    )
                }
            )
        cleaned_reason = (attrs.get("reason") or "").strip()
        if not cleaned_reason:
            raise serializers.ValidationError(
                {"reason": "A reason is required for manual status correction."}
            )
        attrs["new_status"] = target
        attrs["reason"] = cleaned_reason
        return attrs


class OrderStatusOverrideSerializer(serializers.ModelSerializer):
    """Serialized representation of an OrderStatusOverride audit log record."""

    order_id = serializers.IntegerField(read_only=True)
    admin_id = serializers.IntegerField(read_only=True)
    admin_name = serializers.CharField(source="admin.full_name", read_only=True)

    class Meta:
        model = OrderStatusOverride
        fields = [
            "id",
            "order_id",
            "admin_id",
            "admin_name",
            "previous_status",
            "new_status",
            "reason",
            "overridden_at",
        ]


class OrderStatusOverrideResultSerializer(serializers.ModelSerializer):
    """Response payload returned after an Admin manual order status correction."""

    listing_id = serializers.IntegerField(read_only=True)
    borrower_id = serializers.IntegerField(read_only=True)
    lender_id = serializers.IntegerField(source="listing.lender_id", read_only=True)
    status = serializers.CharField(source="status.name", read_only=True)
    override = OrderStatusOverrideSerializer(read_only=True)

    class Meta:
        model = Order
        list_serializer_class = _OrderDetailListSerializer
        fields = [
            "id",
            "listing_id",
            "borrower_id",
            "lender_id",
            "start_date",
            "end_date",
            "status",
            "updated_at",
            "override",
        ]


class DisputeEvidenceSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()
    file_type = serializers.CharField(source="file_type.name", read_only=True)
    submitted_by_name = serializers.CharField(
        source="submitted_by.full_name", read_only=True
    )

    class Meta:
        model = DisputeEvidence
        fields = [
            "id",
            "file_url",
            "file_type",
            "submitted_by_id",
            "submitted_by_name",
            "uploaded_at",
        ]

    def get_file_url(self, obj) -> str:
        request = self.context.get("request")
        if obj.file_reference:
            url = obj.file_reference.url
            if request:
                return request.build_absolute_uri(url)
            return url
        return ""


class DisputeDetailSerializer(serializers.ModelSerializer):
    order_id = serializers.IntegerField(read_only=True)
    raised_by_name = serializers.CharField(source="raised_by.full_name", read_only=True)
    resolved_by_name = serializers.CharField(
        source="resolved_by.full_name", read_only=True, allow_null=True
    )
    evidences = DisputeEvidenceSerializer(many=True, read_only=True)

    class Meta:
        model = Dispute
        fields = [
            "id",
            "order_id",
            "raised_by_id",
            "raised_by_name",
            "description",
            "borrower_response",
            "status",
            "resolved_by_id",
            "resolved_by_name",
            "resolution_notes",
            "evidences",
            "created_at",
            "updated_at",
        ]


class DisputeActionSerializer(serializers.Serializer):
    """Input payload for resolving or escalating a damage dispute (CP-903)."""

    resolution_notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
    )
    notes = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        trim_whitespace=True,
        write_only=True,
    )

    def validate(self, attrs: dict) -> dict:
        attrs["resolution_notes"] = (
            attrs.get("resolution_notes") or attrs.get("notes") or ""
        ).strip()
        return attrs
