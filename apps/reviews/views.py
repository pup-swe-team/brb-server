"""API views for mutual reviews and ratings (CP-601, CP-1102)."""

from __future__ import annotations

from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.orders.models import Order
from apps.users.models import User

from .models import Review
from .selectors import (
    get_order_reviews,
    get_user_rating_stats,
    get_user_received_reviews,
)
from .serializers import ReviewCreateSerializer, ReviewResponseSerializer
from .services import admin_remove_review, submit_review


class OrderReviewListCreateView(APIView):
    """
    GET  /api/v1/orders/<int:order_id>/reviews/ — list reviews for an order.
    POST /api/v1/orders/<int:order_id>/reviews/ — submit a review on a completed order (CP-601).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)

    def get(self, request: Request, order_id: int) -> Response:
        order = get_object_or_404(
            Order.objects.select_related("listing", "listing__lender", "borrower"),
            pk=order_id,
        )
        if not request.user.is_staff and request.user.pk not in (
            order.borrower_id,
            order.listing.lender_id,
        ):
            raise PermissionDenied(
                "Only participants of this order may view its reviews."
            )
        reviews = get_order_reviews(order)
        serializer = ReviewResponseSerializer(
            reviews,
            many=True,
            context={"request": request},
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request: Request, order_id: int) -> Response:
        serializer = ReviewCreateSerializer(
            data=request.data,
            context={"request": request, "order_id": order_id},
        )
        serializer.is_valid(raise_exception=True)
        review = submit_review(
            order_id=order_id,
            reviewer=request.user,
            rating=serializer.validated_data["rating"],
            comment=serializer.validated_data.get("comment"),
        )
        output = ReviewResponseSerializer(review, context={"request": request})
        return Response(output.data, status=status.HTTP_201_CREATED)


class OrderUserReviewDetailView(APIView):
    """
    GET  /api/v1/orders/<int:order_id>/review/ — retrieve both participants' reviews for this order (CP-601, FE-BUG-6004).
    POST /api/v1/orders/<int:order_id>/review/ — submit a review on a completed order (CP-601).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)

    def get(self, request: Request, order_id: int) -> Response:
        order = get_object_or_404(
            Order.objects.select_related("listing", "listing__lender", "borrower"),
            pk=order_id,
        )
        if not request.user.is_staff and request.user.pk not in (
            order.borrower_id,
            order.listing.lender_id,
        ):
            raise PermissionDenied(
                "Only participants of this order may view its reviews."
            )
        view_param = (request.query_params.get("view") or "").strip().lower()
        order_reviews = list(get_order_reviews(order))

        if view_param == "received":
            review = next(
                (r for r in order_reviews if r.reviewer_id != request.user.pk),
                None,
            )
            if review is None:
                raise Http404("No counterpart review found for this order yet.")
            serializer = ReviewResponseSerializer(review, context={"request": request})
            return Response(serializer.data, status=status.HTTP_200_OK)

        serialized_list = ReviewResponseSerializer(
            order_reviews,
            many=True,
            context={"request": request},
        ).data
        serialized_by_id = {item["id"]: item for item in serialized_list}

        my_review = next(
            (r for r in order_reviews if r.reviewer_id == request.user.pk),
            None,
        )
        counterpart_review = next(
            (r for r in order_reviews if r.reviewer_id != request.user.pk),
            None,
        )
        my_data = serialized_by_id.get(my_review.pk) if my_review else None
        counterpart_data = (
            serialized_by_id.get(counterpart_review.pk) if counterpart_review else None
        )

        if my_data is not None:
            return Response(
                {
                    **my_data,
                    "my_review": my_data,
                    "counterpart_review": counterpart_data,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "my_review": None,
                "counterpart_review": counterpart_data,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request: Request, order_id: int) -> Response:
        serializer = ReviewCreateSerializer(
            data=request.data,
            context={"request": request, "order_id": order_id},
        )
        serializer.is_valid(raise_exception=True)
        review = submit_review(
            order_id=order_id,
            reviewer=request.user,
            rating=serializer.validated_data["rating"],
            comment=serializer.validated_data.get("comment"),
        )
        output = ReviewResponseSerializer(review, context={"request": request})
        return Response(output.data, status=status.HTTP_201_CREATED)


class ReviewCreateView(APIView):
    """
    GET  /api/v1/reviews/ — list reviews received by target_user and/or role (FE-BUG-4009, CP-601).
    POST /api/v1/reviews/ — submit a review specifying order_id in the request body (CP-601).
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)

    def get(self, request: Request) -> Response:
        order_param = request.query_params.get("order_id") or request.query_params.get(
            "order"
        )
        if order_param is not None and str(order_param).strip():
            try:
                resolved_order_id = int(str(order_param).strip())
            except (ValueError, TypeError):
                return Response([], status=status.HTTP_200_OK)
            order = get_object_or_404(
                Order.objects.select_related("listing", "listing__lender", "borrower"),
                pk=resolved_order_id,
            )
            if not request.user.is_staff and request.user.pk not in (
                order.borrower_id,
                order.listing.lender_id,
            ):
                raise PermissionDenied(
                    "Only participants of this order may view its reviews."
                )
            qs = get_order_reviews(order)
            serializer = ReviewResponseSerializer(
                qs,
                many=True,
                context={"request": request},
            )
            return Response(serializer.data, status=status.HTTP_200_OK)

        target_user_param = request.query_params.get(
            "target_user"
        ) or request.query_params.get("reviewee")
        role_param = (request.query_params.get("role") or "").strip().lower() or None

        user_id = None
        if target_user_param:
            try:
                user_id = int(str(target_user_param).strip())
            except (ValueError, TypeError):
                user_id = None
        if user_id is None:
            user_id = request.user.pk

        qs = get_user_received_reviews(user_id, role=role_param)
        serializer = ReviewResponseSerializer(
            qs,
            many=True,
            context={"request": request},
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request: Request) -> Response:
        serializer = ReviewCreateSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        review = submit_review(
            order_id=serializer.validated_data["resolved_order_id"],
            reviewer=request.user,
            rating=serializer.validated_data["rating"],
            comment=serializer.validated_data.get("comment"),
        )
        output = ReviewResponseSerializer(review, context={"request": request})
        return Response(output.data, status=status.HTTP_201_CREATED)


class ReviewDetailView(APIView):
    """
    GET /api/v1/reviews/<int:pk>/ — retrieve a non-deleted review with its report action link.
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)

    def get(self, request: Request, pk: int) -> Response:
        review = get_object_or_404(
            Review.objects.select_related(
                "reviewer",
                "order",
                "order__listing",
                "order__listing__lender",
                "order__borrower",
            ),
            pk=pk,
            deleted_at__isnull=True,
        )
        serializer = ReviewResponseSerializer(review, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class UserReviewListView(APIView):
    """
    GET /api/v1/users/<int:user_id>/reviews/ — list reviews received by a user and their rating stats.
    """

    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)

    def get(self, request: Request, user_id: int) -> Response:
        user = get_object_or_404(User, pk=user_id)
        role_param = (request.query_params.get("role") or "").strip().lower() or None
        stats = get_user_rating_stats(user, role=role_param)
        reviews = get_user_received_reviews(user.pk, role=role_param)
        serializer = ReviewResponseSerializer(
            reviews,
            many=True,
            context={"request": request},
        )
        return Response(
            {
                "user_id": user.pk,
                "average_rating": stats["average_rating"],
                "review_count": stats["review_count"],
                "results": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class AdminRemoveReviewView(APIView):
    authentication_classes = (JWTAuthentication, SessionAuthentication)
    permission_classes = (IsAdminUser,)

    def delete(self, request, pk: int):
        admin_remove_review(review_id=pk)
        return Response(status=status.HTTP_204_NO_CONTENT)
