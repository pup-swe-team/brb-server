"""Django Admin registrations for orders, status overrides, disputes, and unreturned cases (CP-506)."""

from django.contrib import admin

from .models import (
    Dispute,
    DisputeEvidence,
    FileType,
    Order,
    OrderStatus,
    OrderStatusOverride,
    UnreturnedCase,
    UnreturnedCaseStatus,
)


@admin.register(OrderStatus)
class OrderStatusAdmin(admin.ModelAdmin):
    list_display = ("id", "name")
    search_fields = ("name",)


@admin.register(UnreturnedCaseStatus)
class UnreturnedCaseStatusAdmin(admin.ModelAdmin):
    list_display = ("id", "name")
    search_fields = ("name",)


@admin.register(FileType)
class FileTypeAdmin(admin.ModelAdmin):
    list_display = ("id", "name")
    search_fields = ("name",)


class OrderStatusOverrideInline(admin.TabularInline):
    model = OrderStatusOverride
    extra = 0
    can_delete = False
    readonly_fields = (
        "admin",
        "previous_status",
        "new_status",
        "reason",
        "overridden_at",
    )

    def has_add_permission(self, request, obj=None) -> bool:
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "listing",
        "borrower",
        "start_date",
        "end_date",
        "status",
        "created_at",
    )
    list_filter = ("status",)
    search_fields = ("listing__title", "borrower__email", "borrower__full_name")
    inlines = (OrderStatusOverrideInline,)

    def save_model(self, request, obj, form, change) -> None:
        previous_status_name = None
        if change and "status" in getattr(form, "changed_data", ()):
            previous_status_name = (
                Order.objects.filter(pk=obj.pk)
                .values_list("status__name", flat=True)
                .first()
            )

        super().save_model(request, obj, form, change)

        if change and "status" in getattr(form, "changed_data", ()):
            from apps.listings.services import deactivate_listing_for_unreturned_order

            from .constants import ORDER_STATUS_UNRETURNED
            from .services import _sync_order_unreturned_case

            new_status_name = obj.status.name if obj.status_id else ""
            if previous_status_name and previous_status_name != new_status_name:
                OrderStatusOverride.objects.create(
                    order=obj,
                    admin=request.user,
                    previous_status=previous_status_name,
                    new_status=new_status_name,
                    reason="Updated via Django Admin order editor.",
                )
            _sync_order_unreturned_case(
                order=obj,
                normalized_status=new_status_name,
            )
            if new_status_name == ORDER_STATUS_UNRETURNED:
                deactivate_listing_for_unreturned_order(
                    listing_id=obj.listing_id,
                    order_id=obj.pk,
                )
        elif not change and obj.status_id:
            from apps.listings.services import deactivate_listing_for_unreturned_order

            from .constants import ORDER_STATUS_UNRETURNED
            from .services import _sync_order_unreturned_case

            _sync_order_unreturned_case(
                order=obj,
                normalized_status=obj.status.name,
            )
            if obj.status.name == ORDER_STATUS_UNRETURNED:
                deactivate_listing_for_unreturned_order(
                    listing_id=obj.listing_id,
                    order_id=obj.pk,
                )


@admin.register(OrderStatusOverride)
class OrderStatusOverrideAdmin(admin.ModelAdmin):
    """Read-only audit log of manual administrator order status overrides (FR8, FR14)."""

    list_display = (
        "id",
        "order",
        "admin",
        "previous_status",
        "new_status",
        "overridden_at",
    )
    list_filter = ("previous_status", "new_status")
    search_fields = ("order__id", "admin__email", "reason")
    readonly_fields = (
        "order",
        "admin",
        "previous_status",
        "new_status",
        "reason",
        "overridden_at",
    )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(UnreturnedCase)
class UnreturnedCaseAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "order",
        "status",
        "escalated_at",
        "escalated_by",
        "created_at",
    )
    list_filter = ("status",)
    search_fields = (
        "order__id",
        "order__borrower__email",
        "order__borrower__full_name",
        "resolution_notes",
    )


class DisputeEvidenceInline(admin.TabularInline):
    model = DisputeEvidence
    extra = 0
    readonly_fields = ("submitted_by", "file_reference", "file_type", "uploaded_at")


@admin.register(Dispute)
class DisputeAdmin(admin.ModelAdmin):
    list_display = ("id", "order", "raised_by", "status", "resolved_by", "created_at")
    list_filter = ("status",)
    search_fields = ("order__id", "description", "resolution_notes")
    inlines = (DisputeEvidenceInline,)


@admin.register(DisputeEvidence)
class DisputeEvidenceAdmin(admin.ModelAdmin):
    list_display = ("id", "dispute", "submitted_by", "file_type", "uploaded_at")
    list_filter = ("file_type",)
