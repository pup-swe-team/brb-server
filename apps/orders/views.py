"""Views for order lifecycle (CP-501, CP-502, CP-503) and unreturned cases/status overrides (CP-506)."""

from __future__ import annotations

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.codes.views import _extract_uploaded_evidence_files

from .models import Dispute, Order
from .selectors import (
    get_dispute_dossier,
    get_unreturned_case_dossier,
    list_disputes,
    list_unreturned_cases,
)
from .serializers import (
    BorrowRequestResultSerializer,
    BorrowRequestSerializer,
    CancelOrderSerializer,
    CloseUnreturnedCaseSerializer,
    DisputeActionSerializer,
    DisputeDetailSerializer,
    EscalateUnreturnedCaseSerializer,
    OrderDetailSerializer,
    OrderStatusOverrideInputSerializer,
    OrderStatusOverrideResultSerializer,
    UnreturnedCaseSummarySerializer,
)
from .services import (
    cancel_order,
    close_unreturned_case,
    escalate_dispute,
    escalate_unreturned_case,
    expire_unanswered_requests,
    override_order_status,
    process_overdue_and_unreturned_orders,
    request_borrow,
    resolve_dispute,
    respond_to_borrow_request,
    submit_damage_report,
    sync_order_time_derived_status,
)


class BorrowRequestView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        role = (request.query_params.get("role") or "").strip().lower()
        expire_unanswered_requests()
        process_overdue_and_unreturned_orders()
        queryset = (
            Order.objects.select_related(
                "listing",
                "listing__pickup_location",
                "listing__lender",
                "borrower",
                "status",
            )
            .prefetch_related(
                "disputes__evidences",
                "reviews__reviewer",
                "reviews__order__listing__lender",
                "reviews__order__borrower",
                "auth_codes__code_type",
                "auth_codes__auth_status",
            )
            .order_by("-created_at")
        )
        if role in ("borrower",):
            orders = queryset.filter(borrower=request.user)
        elif role in ("lender",):
            orders = queryset.filter(listing__lender=request.user)
        else:
            orders = queryset.filter(
                Q(borrower=request.user) | Q(listing__lender=request.user)
            )
        return Response(
            OrderDetailSerializer(orders, many=True, context={"request": request}).data
        )

    def post(self, request):
        if not request.user.has_verified_identity():
            raise PermissionDenied("Identity verification required to borrow items.")
        serializer = BorrowRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = request_borrow(borrower=request.user, **serializer.validated_data)
        return Response(
            BorrowRequestResultSerializer(order).data,
            status=status.HTTP_201_CREATED,
        )


class BorrowRequestResponseView(APIView):
    permission_classes = (IsAuthenticated,)
    action = ""

    def post(self, request, pk: int):
        order, outcome = respond_to_borrow_request(
            lender=request.user, order_id=pk, action=self.action
        )
        return Response(
            BorrowRequestResultSerializer(order).data,
            status=(
                status.HTTP_409_CONFLICT if outcome == "expired" else status.HTTP_200_OK
            ),
        )


class AcceptBorrowRequestView(BorrowRequestResponseView):
    action = "accept"


class DeclineBorrowRequestView(BorrowRequestResponseView):
    action = "decline"


class OrderDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, pk: int):
        order = get_object_or_404(
            Order.objects.select_related(
                "listing",
                "listing__pickup_location",
                "listing__lender",
                "borrower",
                "status",
            ).prefetch_related(
                "disputes__evidences",
                "reviews__reviewer",
                "reviews__order__listing__lender",
                "reviews__order__borrower",
                "auth_codes__code_type",
                "auth_codes__auth_status",
            ),
            pk=pk,
        )
        if request.user.pk not in (order.borrower_id, order.listing.lender_id):
            raise PermissionDenied("Only the borrower or lender can view this order.")
        order = sync_order_time_derived_status(order)
        return Response(OrderDetailSerializer(order, context={"request": request}).data)


class CancelOrderView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, pk: int):
        serializer = CancelOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = cancel_order(
            actor=request.user, order_id=pk, reason=serializer.validated_data["reason"]
        )
        return Response(
            OrderDetailSerializer(order, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class UnreturnedCaseListView(APIView):
    """
    GET /api/v1/unreturned-cases/
    Admin-only list of UnreturnedCase records, optionally filtered by `?status=open|escalated|returned|unresolved`.
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def get(self, request: Request) -> Response:
        status_filter = request.query_params.get("status")
        cases = list_unreturned_cases(status_filter=status_filter)
        return Response(
            UnreturnedCaseSummarySerializer(cases, many=True).data,
            status=status.HTTP_200_OK,
        )


class UnreturnedCaseDetailView(APIView):
    """
    GET /api/v1/unreturned-cases/<int:pk>/
    Admin-only review dossier linking identity, contact, order, chat, code attempts, and evidence (CP-506).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def get(self, request: Request, pk: int) -> Response:
        dossier = get_unreturned_case_dossier(
            case_id=pk,
            admin=request.user,
            request=request,
        )
        return Response(dossier, status=status.HTTP_200_OK)


class EscalateUnreturnedCaseView(APIView):
    """
    POST /api/v1/unreturned-cases/<int:pk>/escalate/
    Admin escalates an UnreturnedCase to PUP OSS / Campus Security with attached evidence and notes (CP-506).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def post(self, request: Request, pk: int) -> Response:
        serializer = EscalateUnreturnedCaseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        evidence_files = _extract_uploaded_evidence_files(request)
        case = escalate_unreturned_case(
            case_id=pk,
            admin=request.user,
            resolution_notes=serializer.validated_data["resolution_notes"],
            evidence_files=evidence_files,
        )
        dossier = get_unreturned_case_dossier(
            case_id=case.pk,
            admin=request.user,
            request=request,
        )
        return Response(dossier, status=status.HTTP_200_OK)


class CloseUnreturnedCaseView(APIView):
    """
    POST /api/v1/unreturned-cases/<int:pk>/close/
    Admin closes an UnreturnedCase as 'returned' or 'unresolved' with resolution notes (CP-506).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def post(self, request: Request, pk: int) -> Response:
        serializer = CloseUnreturnedCaseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        case = close_unreturned_case(
            case_id=pk,
            admin=request.user,
            close_status=serializer.validated_data["status"],
            resolution_notes=serializer.validated_data["resolution_notes"],
        )
        dossier = get_unreturned_case_dossier(
            case_id=case.pk,
            admin=request.user,
            request=request,
        )
        return Response(dossier, status=status.HTTP_200_OK)


class OrderStatusOverrideView(APIView):
    """
    POST /api/v1/orders/<int:pk>/override-status/
    Admin manual order status correction with a recorded reason (CP-506, FR8, FR14).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def post(self, request: Request, pk: int) -> Response:
        serializer = OrderStatusOverrideInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order, override_record = override_order_status(
            order_id=pk,
            admin=request.user,
            new_status=serializer.validated_data["new_status"],
            reason=serializer.validated_data["reason"],
        )
        order.override = override_record
        return Response(
            OrderStatusOverrideResultSerializer(order).data,
            status=status.HTTP_200_OK,
        )


class DamageReportView(APIView):
    """
    POST /api/v1/orders/<int:order_id>/damage-report/
    GET  /api/v1/orders/<int:order_id>/damage-report/
    Lender or borrower submits or retrieves damage report and evidence (CP-505, CP-903).
    """

    permission_classes = (IsAuthenticated,)

    def get(self, request: Request, order_id: int) -> Response:
        order = get_object_or_404(Order.objects.select_related("listing"), pk=order_id)
        if (
            request.user.pk not in (order.borrower_id, order.listing.lender_id)
            and not request.user.is_staff
        ):
            raise PermissionDenied(
                "Only the order parties or admin can view this damage report."
            )
        dispute = (
            Dispute.objects.filter(order=order)
            .select_related("raised_by", "resolved_by")
            .prefetch_related(
                "evidences", "evidences__file_type", "evidences__submitted_by"
            )
            .order_by("-created_at")
            .first()
        )
        if dispute is None:
            return Response(
                {"detail": "No damage report found for this order."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            DisputeDetailSerializer(dispute, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    def post(self, request: Request, order_id: int) -> Response:
        description = (
            request.data.get("description")
            or request.data.get("dispute_description")
            or request.data.get("borrower_response")
            or ""
        )
        raw_return_code = (
            request.data.get("return_code") or request.data.get("code") or ""
        )
        return_code = (
            str(raw_return_code).strip() if raw_return_code is not None else ""
        )
        evidence_files = _extract_uploaded_evidence_files(request)
        dispute = submit_damage_report(
            actor=request.user,
            order_id=order_id,
            description=description,
            evidence_files=evidence_files,
            return_code=return_code,
        )
        return Response(
            DisputeDetailSerializer(dispute, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class AdminDisputeListView(APIView):
    """
    GET /api/v1/disputes/
    GET /api/v1/admin/disputes/
    Admin-only listing of all damage disputes (CP-505, CP-903).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def get(self, request: Request) -> Response:
        status_filter = request.query_params.get("status")
        disputes = list_disputes(status_filter=status_filter)
        return Response(
            DisputeDetailSerializer(
                disputes, many=True, context={"request": request}
            ).data,
            status=status.HTTP_200_OK,
        )


class AdminDisputeDetailView(APIView):
    """
    GET /api/v1/disputes/<int:pk>/
    GET /api/v1/admin/disputes/<int:pk>/
    Admin-only review dossier linking order, photos, reports, chat history, and audited identity info (CP-903).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def get(self, request: Request, pk: int) -> Response:
        dossier = get_dispute_dossier(
            dispute_id=pk,
            admin=request.user,
            request=request,
        )
        return Response(dossier, status=status.HTTP_200_OK)


class AdminDisputeResolveView(APIView):
    """
    POST /api/v1/disputes/<int:pk>/resolve/
    POST /api/v1/admin/disputes/<int:pk>/resolve/
    Admin marks damage dispute resolved and transitions order to completed (CP-903).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def post(self, request: Request, pk: int) -> Response:
        serializer = DisputeActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        dispute = resolve_dispute(
            dispute_id=pk,
            admin=request.user,
            resolution_notes=serializer.validated_data["resolution_notes"],
        )
        return Response(
            {
                "message": "Dispute resolved successfully.",
                "status": dispute.status,
                "dispute_id": dispute.pk,
                "order_id": dispute.order_id,
                "order_status": "completed",
                "resolution_notes": dispute.resolution_notes or "",
            },
            status=status.HTTP_200_OK,
        )


class AdminDisputeEscalateView(APIView):
    """
    POST /api/v1/disputes/<int:pk>/escalate/
    POST /api/v1/admin/disputes/<int:pk>/escalate/
    Admin escalates damage dispute to PUP OSS / Campus Security (CP-903).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def post(self, request: Request, pk: int) -> Response:
        serializer = DisputeActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        evidence_files = _extract_uploaded_evidence_files(request)
        dispute = escalate_dispute(
            dispute_id=pk,
            admin=request.user,
            resolution_notes=serializer.validated_data["resolution_notes"],
            evidence_files=evidence_files,
        )
        return Response(
            {
                "message": "Dispute escalated successfully.",
                "status": dispute.status,
                "dispute_id": dispute.pk,
                "order_id": dispute.order_id,
                "order_status": "disputed",
                "resolution_notes": dispute.resolution_notes or "",
            },
            status=status.HTTP_200_OK,
        )
