"""
Portal tests (BE-BUG-0006): server-rendered CoPUPAdmin verification workflow.

Covers screens 76 (sign-in), 77 (dashboard), 82 (verification queue),
83 (verification review) and 84 (reject overlay). Uses Django's `TestCase`
client because the portal is regular session-based Django pages, not DRF.

Authority is `is_staff` (D-03): the sign-in rejects non-staff, and every
staff-gated page logs a non-staff member out.
"""

from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.audit.models import AdminAccessLog
from apps.listings.models import Listing, ListingCategory, ListingStatus, PickupLocation
from apps.notifications.models import Notification
from apps.reports.models import UserReport, UserReportCategory
from apps.reviews.models import Review
from apps.users.models import (
    IdentityDocument,
    IdentityDocumentStatus,
    IdentityDocumentType,
    LenderRevocation,
    User,
)

from .tests import PNG_BYTES, make_user


def make_document(
    user,
    *,
    id_number: str = "2024-00100-MN-0",
    document_type_name: str = "pup_id",
    status_name: str = "pending",
):
    return IdentityDocument.objects.create(
        user=user,
        document_type=IdentityDocumentType.objects.get(name=document_type_name),
        id_number=id_number,
        document_data=PNG_BYTES,
        status=IdentityDocumentStatus.objects.get(name=status_name),
    )


class PortalAccessTests(TestCase):
    """Screens 76 / staff gating: only administrator accounts get in."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-portal@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Ash Reyes",
        )
        self.member = make_user(
            "member-portal@iskolarngbayan.pup.edu.ph", full_name="Bela Cruz"
        )
        self.document = make_document(self.member)

    def test_login_page_loads(self) -> None:
        response = self.client.get(reverse("portal-login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Administrator Portal")
        self.assertContains(response, "Only administrator accounts can sign in here.")

    def test_login_rejects_non_staff_account(self) -> None:
        response = self.client.post(
            reverse("portal-login"),
            {"username": self.member.email, "password": "StrongPassword123!"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Only administrator accounts can sign in here.")
        self.assertEqual(self.client.session.get("_auth_user_id"), None)

    def test_login_allows_staff_redirects_to_dashboard(self) -> None:
        response = self.client.post(
            reverse("portal-login"),
            {"username": self.admin.email, "password": "StrongPassword123!"},
        )
        self.assertRedirects(response, reverse("portal-dashboard"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.admin.pk)

    def test_portal_pages_redirect_anonymous_to_sign_in(self) -> None:
        for url in (
            reverse("portal-dashboard"),
            reverse("portal-verification-queue"),
            reverse("portal-verification-review", args=[self.document.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("login", response.url)

    def test_non_staff_member_is_logged_out_of_portal(self) -> None:
        self.client.force_login(self.member)
        response = self.client.get(reverse("portal-dashboard"))
        self.assertRedirects(response, reverse("portal-login"))
        self.assertNotIn("_auth_user_id", self.client.session)


class PortalDashboardTests(TestCase):
    """Screen 77: stat cards, orders-by-status and activity feed."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-dash@iskolarngbayan.pup.edu.ph", is_staff=True, full_name="Ash Reyes"
        )
        self.client.force_login(self.admin)
        self.member = make_user("dash-member@iskolarngbayan.pup.edu.ph")
        make_document(self.member)

    def test_dashboard_renders_relevant_figures(self) -> None:
        response = self.client.get(reverse("portal-dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Total Users")
        self.assertContains(response, "Pending Verifications")
        self.assertContains(response, "Open Disputes")
        self.assertContains(response, "Unreturned Cases")
        self.assertContains(response, "Orders by Status")
        self.assertContains(response, "Ash Reyes")

    def test_dashboard_stats_match_metrics_api_endpoint(self) -> None:
        portal_res = self.client.get(reverse("portal-dashboard"))
        api_res = self.client.get(reverse("api-admin-metrics"))
        self.assertEqual(portal_res.status_code, 200)
        self.assertEqual(api_res.status_code, 200)

        api_data = api_res.json()
        stats = portal_res.context["stats"]
        self.assertEqual(stats["total_users"], api_data["total_users"])
        self.assertEqual(stats["active_listings"], api_data["active_listings"])
        self.assertEqual(stats["open_reports"], api_data["open_reports"])
        self.assertEqual(
            stats["pending_verifications"], api_data["pending_verifications"]
        )
        self.assertEqual(stats["open_disputes"], api_data["open_disputes"])
        self.assertEqual(
            stats["open_unreturned_cases"], api_data["open_unreturned_cases"]
        )
        self.assertEqual(stats["total_orders"], api_data["total_orders"])


class PortalVerificationQueueTests(TestCase):
    """Screen 82: tabs, table rows, pagination."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-queue@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Ash Reyes",
        )
        self.client.force_login(self.admin)
        self.member = make_user(
            "queue-member@iskolarngbayan.pup.edu.ph", full_name="Bela Cruz"
        )
        make_document(self.member, id_number="2024-99100")

    def test_queue_renders_pending_tab_with_submission(self) -> None:
        response = self.client.get(reverse("portal-verification-queue"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pending Review")
        self.assertContains(response, "Bela Cruz")
        self.assertContains(response, "PUP ID")
        self.assertContains(response, "Review")

    def test_queue_tab_counts_reflect_each_status(self) -> None:
        approved = make_user("queue-approved@iskolarngbayan.pup.edu.ph")
        make_document(approved, id_number="2024-99101", status_name="approved")
        rejected = make_user("queue-rejected@iskolarngbayan.pup.edu.ph")
        make_document(rejected, id_number="2024-99102", status_name="rejected")

        response = self.client.get(reverse("portal-verification-queue"))
        self.assertContains(response, "Pending Review (1)")
        self.assertContains(response, "Approved (1)")
        self.assertContains(response, "Rejected (1)")

    def test_queue_filters_by_tab(self) -> None:
        approved = make_user(
            "queue-approved2@iskolarngbayan.pup.edu.ph", full_name="Mina Ocampo"
        )
        make_document(approved, id_number="2024-99103", status_name="approved")

        response = self.client.get(
            reverse("portal-verification-queue"), {"status": "approved"}
        )
        self.assertContains(response, "Mina Ocampo")
        self.assertNotContains(response, "Bela Cruz")
        response_pending = self.client.get(
            reverse("portal-verification-queue"), {"status": "pending"}
        )
        self.assertContains(response_pending, "Bela Cruz")
        self.assertNotContains(response_pending, "Mina Ocampo")

    def test_queue_paginates(self) -> None:
        emails = [f"queue-page-{i}@iskolarngbayan.pup.edu.ph" for i in range(7)]
        for index, email in enumerate(emails, start=1):
            member = make_user(email)
            make_document(member, id_number=f"2024-99{index + 100}")

        response = self.client.get(reverse("portal-verification-queue"))
        self.assertContains(response, "Showing 1 to 6 of 8 results")
        response_page_2 = self.client.get(
            reverse("portal-verification-queue"), {"page": 2}
        )
        self.assertEqual(response_page_2.status_code, 200)


class PortalVerificationReviewTests(TestCase):
    """Screens 83/84: document, checks, approve/reject via buttons."""

    def setUp(self) -> None:
        self.key_email = "admin-review@iskolarngbayan.pup.edu.ph"
        self.admin = make_user(self.key_email, is_staff=True, full_name="Ash Reyes")
        self.member = make_user(
            "review-member@iskolarngbayan.pup.edu.ph",
            full_name="Bela Cruz",
            account_status="active",
        )
        self.document = make_document(self.member, id_number="2024-77200-MN-0")
        self.client.force_login(self.admin)

    def test_review_page_shows_document_name_and_details(self) -> None:
        url = reverse("portal-verification-review", args=[self.document.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Verification Review")
        self.assertContains(response, "Bela Cruz")
        self.assertContains(response, "Submitted ID")
        self.assertContains(response, "Matches the ID and account name")
        self.assertContains(response, "Consent recorded: ID storage")

    def test_review_page_confirms_a_well_formed_pup_id(self) -> None:
        response = self.client.get(
            reverse("portal-verification-review", args=[self.document.pk])
        )

        check = self._format_check(response)
        self.assertTrue(check["pass"])
        self.assertContains(response, "ID number uses the PUP format")
        self.assertContains(response, "2024-77200-MN-0")

    def test_review_page_flags_a_malformed_pup_id(self) -> None:
        """BE-BUG-2005: legacy or mistyped numbers lose the campus segment."""
        self.document.id_number = "2024-77200"
        self.document.save(update_fields=["id_number"])
        response = self.client.get(
            reverse("portal-verification-review", args=[self.document.pk])
        )

        check = self._format_check(response)
        self.assertFalse(check["pass"])

    def test_government_id_skips_the_pup_format_check(self) -> None:
        self.document.document_type = IdentityDocumentType.objects.get(
            name="government_id"
        )
        self.document.id_number = "N01-23-456789"
        self.document.save(update_fields=["document_type", "id_number"])
        response = self.client.get(
            reverse("portal-verification-review", args=[self.document.pk])
        )

        self.assertNotContains(response, "ID number uses the PUP format")

    def _format_check(self, response) -> dict:
        return next(
            check
            for check in response.context["checks"]
            if check["label"].startswith("ID number uses the PUP format")
        )

    def test_viewing_page_logs_an_audit_entry(self) -> None:
        url = reverse("portal-verification-review", args=[self.document.pk])
        self.client.get(url)
        log = AdminAccessLog.objects.get(
            document=self.document, admin=self.admin, action="view"
        )
        self.assertIsNotNone(log)

    def test_approve_button_marks_document_approved(self) -> None:
        url = reverse("portal-verification-review-submit", args=[self.document.pk])
        response = self.client.post(url, {"action": "approve"})
        self.assertRedirects(response, reverse("portal-verification-queue"))

        self.document.refresh_from_db()
        self.assertEqual(self.document.status.name, "approved")
        self.assertEqual(self.document.reviewed_by, self.admin)
        self.assertEqual(self.document.rejection_reason, "")
        self.assertTrue(
            AdminAccessLog.objects.filter(
                document=self.document, admin=self.admin, action="review"
            ).exists()
        )
        self.assertTrue(Notification.objects.filter(user=self.member).exists())
        self.assertEqual(len(mail.outbox), 1)

    def test_reject_without_reason_is_refused(self) -> None:
        url = reverse("portal-verification-review-submit", args=[self.document.pk])
        response = self.client.post(url, {"action": "reject", "rejection_reason": "  "})
        self.assertRedirects(
            response, reverse("portal-verification-review", args=[self.document.pk])
        )

        self.document.refresh_from_db()
        self.assertEqual(self.document.status.name, "pending")
        self.assertFalse(AdminAccessLog.objects.filter(action="review").exists())

    def test_reject_requires_reason_and_stores_it(self) -> None:
        url = reverse("portal-verification-review-submit", args=[self.document.pk])
        response = self.client.post(
            url, {"action": "reject", "rejection_reason": "Photo is blurry."}
        )
        self.assertRedirects(response, reverse("portal-verification-queue"))

        self.document.refresh_from_db()
        self.assertEqual(self.document.status.name, "rejected")
        self.assertEqual(self.document.rejection_reason, "Photo is blurry.")
        self.assertTrue(
            AdminAccessLog.objects.filter(
                document=self.document, action="review"
            ).exists()
        )

    def test_reviewed_document_cannot_be_reviewed_again(self) -> None:
        self.client.post(
            reverse("portal-verification-review-submit", args=[self.document.pk]),
            {"action": "reject", "rejection_reason": "Photo is blurry."},
        )
        self.document.refresh_from_db()
        self.assertEqual(self.document.status.name, "rejected")

        second = self.client.post(
            reverse("portal-verification-review-submit", args=[self.document.pk]),
            {"action": "approve"},
        )
        self.assertRedirects(
            second,
            reverse("portal-verification-review", args=[self.document.pk]),
        )
        self.document.refresh_from_db()
        self.assertEqual(self.document.status.name, "rejected")


class PickupLocationPortalTests(TestCase):
    """CP-1108: portal mirror of CP-1105 -- staff manage fixed locations."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-pickup@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Ash Reyes",
        )
        self.member = make_user(
            "member-pickup@iskolarngbayan.pup.edu.ph", full_name="Bela Cruz"
        )
        self.main = PickupLocation.objects.create(
            name="Main Library Front Desk",
            description="Beside the circulation counter",
        )
        self.lobby = PickupLocation.objects.create(name="Engineering Lobby")
        self.old = PickupLocation.objects.create(name="Old Gym Entrance")
        self.old.deleted_at = timezone.now()
        self.old.save(update_fields=["deleted_at"])
        self.url = reverse("portal-pickup-locations")

    def test_anonymous_redirected_to_sign_in(self) -> None:
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_non_staff_member_is_logged_out(self) -> None:
        self.client.force_login(self.member)
        response = self.client.get(self.url)
        self.assertRedirects(response, reverse("portal-login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_list_splits_active_and_archived(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        active_names = [loc.name for loc in response.context["locations"]]
        self.assertEqual(active_names, ["Engineering Lobby", "Main Library Front Desk"])
        archived_names = [loc.name for loc in response.context["archived"]]
        self.assertEqual(archived_names, ["Old Gym Entrance"])
        self.assertContains(response, "Main Library Front Desk")
        self.assertContains(response, "Old Gym Entrance")
        self.assertContains(response, self.url)

    def test_actions_read_remove_not_archive(self) -> None:
        """BE-BUG-2003: the review action matches the user story wording."""
        self.client.force_login(self.admin)
        response = self.client.get(self.url)

        self.assertContains(response, ">Remove<")
        self.assertContains(response, "Removed (1)")
        self.assertContains(response, 'class="row-actions"')
        self.assertNotContains(response, "Archive")

    def test_remove_reports_the_new_wording(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("portal-pickup-location-delete", args=[self.lobby.pk]),
            follow=True,
        )
        self.assertContains(response, "removed.")

    def test_nav_link_is_enabled_on_shell(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal-dashboard"))
        self.assertContains(response, self.url)

    def test_create_trims_name_and_feeds_api_dropdown(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.post(
            self.url,
            {"name": "  Student Center Counter  ", "description": "2nd floor"},
        )
        self.assertRedirects(response, self.url)

        created = PickupLocation.objects.get(name="Student Center Counter")
        self.assertEqual(created.description, "2nd floor")

        # The API's exact dropdown queryset must now contain the new row.
        dropdown = PickupLocation.objects.filter(deleted_at__isnull=True).order_by(
            "name"
        )
        self.assertIn(created, list(dropdown))

        api = APIClient()
        api.force_authenticate(user=self.admin)
        payload = api.get("/api/v1/pickup-locations/")
        self.assertEqual(payload.status_code, 200)
        self.assertIn("Student Center Counter", [row["name"] for row in payload.data])

    def test_blank_name_rejected_with_serializer_wording(self) -> None:
        self.client.force_login(self.admin)
        before = PickupLocation.objects.count()
        response = self.client.post(self.url, {"name": "   "})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Location name cannot be blank.")
        self.assertEqual(PickupLocation.objects.count(), before)

    def test_edit_updates_active_location(self) -> None:
        self.client.force_login(self.admin)
        edit_url = reverse("portal-pickup-location-edit", args=[self.main.pk])

        page = self.client.get(edit_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'value="Main Library Front Desk"')

        response = self.client.post(
            edit_url,
            {"name": "Main Library Desk (North Wing)", "description": "New spot"},
        )
        self.assertRedirects(response, self.url)
        self.main.refresh_from_db()
        self.assertEqual(self.main.name, "Main Library Desk (North Wing)")
        self.assertEqual(self.main.description, "New spot")

    def test_edit_archived_location_is_404(self) -> None:
        self.client.force_login(self.admin)
        edit_url = reverse("portal-pickup-location-edit", args=[self.old.pk])
        response = self.client.get(edit_url)
        self.assertEqual(response.status_code, 404)

    def test_soft_delete_archives_location(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("portal-pickup-location-delete", args=[self.lobby.pk])
        )
        self.assertRedirects(response, self.url)
        self.lobby.refresh_from_db()
        self.assertIsNotNone(self.lobby.deleted_at)
        self.assertNotIn(
            self.lobby.pk,
            [loc.pk for loc in PickupLocation.objects.filter(deleted_at__isnull=True)],
        )

    def test_restore_returns_location_to_active(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("portal-pickup-location-restore", args=[self.old.pk])
        )
        self.assertRedirects(response, self.url)
        self.old.refresh_from_db()
        self.assertIsNone(self.old.deleted_at)

    def test_delete_and_restore_reject_get(self) -> None:
        self.client.force_login(self.admin)
        delete_url = reverse("portal-pickup-location-delete", args=[self.lobby.pk])
        restore_url = reverse("portal-pickup-location-restore", args=[self.old.pk])
        self.assertEqual(self.client.get(delete_url).status_code, 405)
        self.assertEqual(self.client.get(restore_url).status_code, 405)


class PortalListingCategoryTests(TestCase):
    """
    Configuration > Categories: the pick list a Lender publishes from.

    Categories gate listing creation (CP-401), and the mobile app only reads
    them, so the administrator fills the list in here.
    """

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-categories@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Ash Reyes",
        )
        self.client.force_login(self.admin)
        self.url = reverse("portal-listing-categories")

    def test_page_loads_with_the_empty_state(self) -> None:
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add a category")
        self.assertContains(response, "No categories yet.")

    def test_add_creates_a_category(self) -> None:
        response = self.client.post(
            self.url, {"name": "Textbooks", "description": "Course books"}
        )

        self.assertRedirects(response, self.url)
        category = ListingCategory.objects.get(name="Textbooks")
        self.assertEqual(category.description, "Course books")

    def test_blank_name_is_rejected(self) -> None:
        response = self.client.post(self.url, {"name": "   "})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Category name cannot be blank.")
        self.assertEqual(ListingCategory.objects.count(), 0)

    def test_duplicate_name_is_rejected(self) -> None:
        ListingCategory.objects.create(name="Textbooks")

        response = self.client.post(self.url, {"name": "textbooks"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists")
        self.assertEqual(ListingCategory.objects.count(), 1)

    def test_edit_renames_a_category(self) -> None:
        category = ListingCategory.objects.create(name="Textbooks")
        edit_url = reverse("portal-listing-category-edit", args=[category.pk])

        page = self.client.get(edit_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'value="Textbooks"')

        response = self.client.post(
            edit_url, {"name": "Books", "description": "Every book"}
        )
        self.assertRedirects(response, self.url)
        category.refresh_from_db()
        self.assertEqual(category.name, "Books")
        self.assertEqual(category.description, "Every book")

    def test_edit_accepts_the_name_it_already_has(self) -> None:
        category = ListingCategory.objects.create(name="Textbooks")
        edit_url = reverse("portal-listing-category-edit", args=[category.pk])

        response = self.client.post(edit_url, {"name": "Textbooks"})

        self.assertRedirects(response, self.url)
        self.assertEqual(ListingCategory.objects.count(), 1)

    def test_delete_removes_an_unused_category(self) -> None:
        category = ListingCategory.objects.create(name="Textbooks")

        response = self.client.post(
            reverse("portal-listing-category-delete", args=[category.pk])
        )

        self.assertRedirects(response, self.url)
        self.assertFalse(ListingCategory.objects.filter(pk=category.pk).exists())

    def test_delete_is_refused_while_a_listing_uses_the_category(self) -> None:
        category = ListingCategory.objects.create(name="Textbooks")
        lender = make_user(
            "lender-categories@iskolarngbayan.pup.edu.ph",
            full_name="Bela Cruz",
        )
        Listing.objects.create(
            lender=lender,
            title="Calculus: Early Transcendentals",
            description="Complete calculus reference in good condition.",
            category=category,
            condition="Good",
            pickup_location=PickupLocation.objects.create(name="Main Library"),
            rate_per_day="25.00",
            is_ownership_confirmed=True,
            status=ListingStatus.objects.create(name="active"),
        )

        response = self.client.post(
            reverse("portal-listing-category-delete", args=[category.pk]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cannot be deleted")
        self.assertTrue(ListingCategory.objects.filter(pk=category.pk).exists())

    def test_delete_rejects_get(self) -> None:
        category = ListingCategory.objects.create(name="Textbooks")
        delete_url = reverse("portal-listing-category-delete", args=[category.pk])

        self.assertEqual(self.client.get(delete_url).status_code, 405)

    def test_page_requires_an_administrator(self) -> None:
        member = make_user("member-categories@iskolarngbayan.pup.edu.ph")
        self.client.force_login(member)

        response = self.client.get(self.url)

        self.assertRedirects(response, reverse("portal-login"))


class PortalSidebarTests(TestCase):
    """
    The sidebar names each admin capability after the sprint ticket and test
    cases it covers, and says which ticket will switch it on (D-31).
    """

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-sidebar@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Ash Reyes",
        )
        self.client.force_login(self.admin)

    def test_sidebar_groups_follow_the_sprints(self) -> None:
        response = self.client.get(reverse("portal-dashboard"))

        self.assertEqual(response.status_code, 200)
        for group in (
            "Overview",
            "Verification",
            "Configuration",
            "Moderation",
            "System",
        ):
            self.assertContains(response, f">{group}")

    def test_live_sections_are_linked(self) -> None:
        response = self.client.get(reverse("portal-dashboard"))

        self.assertContains(response, reverse("portal-verification-queue"))
        self.assertContains(response, reverse("portal-listing-categories"))
        self.assertContains(response, reverse("portal-pickup-locations"))
        self.assertContains(response, reverse("portal-listings-reviews"))
        self.assertContains(response, reverse("portal-orders"))
        self.assertContains(response, reverse("portal-users"))
        self.assertContains(response, reverse("portal-reports-queue"))
        self.assertContains(response, reverse("portal-system-parameters"))
        self.assertContains(response, reverse("portal-audit-log"))
        self.assertContains(response, reverse("portal-review-queues"))
        self.assertContains(response, reverse("portal-disputes-queue"))
        self.assertContains(response, reverse("portal-unreturned-cases"))

    def test_locked_sections_carry_their_ticket(self) -> None:
        response = self.client.get(reverse("portal-dashboard"))

        # All Sprint 1-5 portal sections are now unlocked and live.
        self.assertNotContains(response, "is-disabled")

    def test_locked_sections_are_not_links(self) -> None:
        response = self.client.get(reverse("portal-dashboard"))

        self.assertContains(response, "Users &amp; Roles")
        self.assertContains(response, "Reports &amp; Flags")
        self.assertContains(response, "Unreturned Cases")
        self.assertContains(response, "Disputes")
        self.assertContains(response, "System Parameters")
        self.assertContains(response, "Audit Log")

    def test_reports_badge_counts_open_reports(self) -> None:
        reporter = make_user("reporter-sidebar@iskolarngbayan.pup.edu.ph")
        target = make_user("target-sidebar@iskolarngbayan.pup.edu.ph")
        category = UserReportCategory.objects.create(name="Harassment")
        UserReport.objects.create(
            reporter=reporter,
            target_user=target,
            category=category,
            description="Repeated abusive messages.",
        )

        response = self.client.get(reverse("portal-dashboard"))

        self.assertContains(response, '<span class="nav-badge">1</span>', html=True)

    def test_reports_badge_ignores_resolved_reports(self) -> None:
        reporter = make_user("reporter-resolved@iskolarngbayan.pup.edu.ph")
        target = make_user("target-resolved@iskolarngbayan.pup.edu.ph")
        category = UserReportCategory.objects.create(name="Spam")
        UserReport.objects.create(
            reporter=reporter,
            target_user=target,
            category=category,
            description="Already handled.",
            status="resolved",
        )

        response = self.client.get(reverse("portal-dashboard"))

        self.assertNotContains(response, 'class="nav-badge"')


class AdminPortalListingsReviewsTests(TestCase):
    """Automated tests for CP-1110 (Listings & Reviews moderation in Admin Portal)."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-moderation@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Staff Admin",
        )
        self.lender = make_user(
            "lender-mod@iskolarngbayan.pup.edu.ph", full_name="Lender Mod"
        )
        self.borrower = make_user(
            "borrower-mod@iskolarngbayan.pup.edu.ph", full_name="Borrower Mod"
        )

        self.category = ListingCategory.objects.create(
            name="Books", description="Textbooks"
        )
        self.location = PickupLocation.objects.create(name="Main Campus Gate")
        self.active_status, _ = ListingStatus.objects.get_or_create(name="active")
        self.deleted_status, _ = ListingStatus.objects.get_or_create(name="deleted")

        self.listing = Listing.objects.create(
            lender=self.lender,
            title="Linear Algebra 4th Ed",
            description="Good condition book",
            category=self.category,
            pickup_location=self.location,
            status=self.active_status,
            rate_per_day=15.00,
        )

        from apps.orders.models import Order, OrderStatus

        order_status, _ = OrderStatus.objects.get_or_create(name="completed")
        from datetime import timedelta

        self.order = Order.objects.create(
            listing=self.listing,
            borrower=self.borrower,
            status=order_status,
            start_date=timezone.localdate() - timedelta(days=5),
            end_date=timezone.localdate() - timedelta(days=2),
        )

        self.review = Review.objects.create(
            order=self.order,
            reviewer=self.borrower,
            rating=4,
            comment="Great textbook, fast handover!",
        )

    def test_anonymous_redirected_to_login(self) -> None:
        res = self.client.get(reverse("portal-listings-reviews"))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_listings_tab_loads_successfully(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(reverse("portal-listings-reviews") + "?tab=listings")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Linear Algebra 4th Ed")
        self.assertContains(res, "Lender Mod")
        self.assertContains(res, "Active")
        self.assertContains(res, "Remove")

    def test_reviews_tab_loads_successfully(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(reverse("portal-listings-reviews") + "?tab=reviews")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Great textbook, fast handover!")
        self.assertContains(res, "Borrower Mod")
        self.assertContains(res, "★ 4/5")
        self.assertContains(res, "Remove")

    def test_admin_removes_listing(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(reverse("portal-listing-remove", args=[self.listing.pk]))
        self.assertEqual(res.status_code, 302)
        self.assertIn("tab=listings", res.url)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status.name, "deleted")

    def test_admin_removes_review(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(reverse("portal-review-remove", args=[self.review.pk]))
        self.assertEqual(res.status_code, 302)
        self.assertIn("tab=reviews", res.url)

        self.review.refresh_from_db()
        self.assertIsNotNone(self.review.deleted_at)

    def test_search_and_filtering(self) -> None:
        self.client.force_login(self.admin)
        # Search by query
        res = self.client.get(
            reverse("portal-listings-reviews") + "?tab=listings&q=Algebra"
        )
        self.assertContains(res, "Linear Algebra 4th Ed")

        res_none = self.client.get(
            reverse("portal-listings-reviews") + "?tab=listings&q=NonExistentItem"
        )
        self.assertContains(res_none, "No listings found")


class AdminPortalUsersRolesTests(TestCase):
    """
    Tests for Users & Roles Moderation UI (/portal/users/) - CP-1109 / CP-1101 / CP-206.
    """

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-users-roles@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Admin Moderator",
        )
        self.superuser = make_user(
            "super-users-roles@pup.edu.ph",
            is_staff=True,
            full_name="Super Administrator",
        )
        self.superuser.is_superuser = True
        self.superuser.save()
        self.target_user = make_user(
            "target-user@iskolarngbayan.pup.edu.ph",
            full_name="Target Student",
            contact_number="09171234567",
        )
        self.target_user.account_status = User.AccountStatusChoices.ACTIVE
        self.target_user.lender_status = User.LenderStatusChoices.ACTIVE
        self.target_user.save()

    def test_anonymous_redirected_to_login(self) -> None:
        res = self.client.get(reverse("portal-users"))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_users_page_loads_successfully(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(reverse("portal-users"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Users &amp; Roles Moderation")
        self.assertContains(res, "Target Student")
        self.assertContains(res, "target-user@iskolarngbayan.pup.edu.ph")
        self.assertContains(res, "Active Lender")
        self.assertContains(res, "Suspend")
        self.assertContains(res, "Ban")
        self.assertContains(res, "Revoke Lender")
        self.assertContains(res, "Revoke Lender Status")
        self.assertContains(res, "Repeated late returns")
        self.assertContains(res, "data-open-revoke-lender")
        self.assertContains(res, "revoke_lender_reason")

    def test_search_and_filters(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(reverse("portal-users") + "?q=Target")
        self.assertContains(res, "Target Student")

        res_none = self.client.get(reverse("portal-users") + "?q=NonExistentUserXYZ")
        self.assertContains(res_none, "No users found matching your filter criteria")

        res_active = self.client.get(reverse("portal-users") + "?status=active")
        self.assertContains(res_active, "Target Student")

        res_suspended = self.client.get(reverse("portal-users") + "?status=suspended")
        self.assertNotContains(res_suspended, "Target Student")

    def test_admin_suspends_user(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-user-suspend", args=[self.target_user.pk]),
            {"reason": "Violating community standards"},
        )
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-users"), res.url)

        self.target_user.refresh_from_db()
        self.assertEqual(
            self.target_user.account_status, User.AccountStatusChoices.SUSPENDED
        )

        # Login attempt fails
        login_res = self.client.post(
            reverse("auth-login"),
            {"email": self.target_user.email, "password": "StrongPassword123!"},
        )
        self.assertEqual(login_res.status_code, 401)
        self.assertEqual(login_res.data.get("code"), "suspended")

    def test_admin_reinstates_user(self) -> None:
        self.target_user.account_status = User.AccountStatusChoices.SUSPENDED
        self.target_user.save()

        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-user-reinstate", args=[self.target_user.pk]),
            {"reason": "Appeal accepted"},
        )
        self.assertEqual(res.status_code, 302)

        self.target_user.refresh_from_db()
        self.assertEqual(
            self.target_user.account_status, User.AccountStatusChoices.ACTIVE
        )

    def test_admin_bans_user(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-user-ban", args=[self.target_user.pk]),
            {"reason": "Fraudulent behavior"},
        )
        self.assertEqual(res.status_code, 302)

        self.target_user.refresh_from_db()
        self.assertEqual(
            self.target_user.account_status, User.AccountStatusChoices.BANNED
        )

        # Login blocked
        login_res = self.client.post(
            reverse("auth-login"),
            {"email": self.target_user.email, "password": "StrongPassword123!"},
        )
        self.assertEqual(login_res.status_code, 401)
        self.assertEqual(login_res.data.get("code"), "banned")

    def test_banned_user_cannot_be_reinstated(self) -> None:
        """Permanently banned user accounts cannot be reinstated via portal (BE-BUG-4004 / CP-1101)."""
        self.target_user.account_status = User.AccountStatusChoices.BANNED
        self.target_user.save()

        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-user-reinstate", args=[self.target_user.pk]),
            {"reason": "Attempting to reinstate"},
            follow=True,
        )
        self.assertEqual(res.status_code, 200)

        self.target_user.refresh_from_db()
        self.assertEqual(
            self.target_user.account_status, User.AccountStatusChoices.BANNED
        )
        self.assertContains(
            res, "Permanently banned user accounts cannot be reinstated."
        )

        # Confirm users portal table shows "Permanently Banned" badge and no Reinstate form/button
        users_page_res = self.client.get(reverse("portal-users"))
        self.assertEqual(users_page_res.status_code, 200)
        self.assertContains(users_page_res, "Permanently Banned")
        self.assertNotContains(
            users_page_res,
            reverse("portal-user-reinstate", args=[self.target_user.pk]),
        )

    def test_admin_cannot_suspend_or_ban_self(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(reverse("portal-user-suspend", args=[self.admin.pk]))
        self.assertEqual(res.status_code, 302)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.account_status, User.AccountStatusChoices.ACTIVE)

        res_ban = self.client.post(reverse("portal-user-ban", args=[self.admin.pk]))
        self.assertEqual(res_ban.status_code, 302)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.account_status, User.AccountStatusChoices.ACTIVE)

    def test_admin_cannot_suspend_or_ban_superuser(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(reverse("portal-user-suspend", args=[self.superuser.pk]))
        self.assertEqual(res.status_code, 302)
        self.superuser.refresh_from_db()
        self.assertEqual(
            self.superuser.account_status, User.AccountStatusChoices.ACTIVE
        )

    def test_admin_revokes_lender_role(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-user-revoke-lender", args=[self.target_user.pk]),
            {"reason": "repeated_late_returns", "detail": "Test detail reason"},
        )
        self.assertEqual(res.status_code, 302)
        self.target_user.refresh_from_db()
        self.assertEqual(
            self.target_user.lender_status, User.LenderStatusChoices.REVOKED
        )
        revocation = LenderRevocation.objects.filter(user=self.target_user).first()
        self.assertIsNotNone(revocation)
        self.assertEqual(revocation.reason, "repeated_late_returns")
        self.assertEqual(revocation.detail, "Test detail reason")

    def test_flagged_user_indicator_in_admin_ui(self) -> None:
        self.target_user.account_status = User.AccountStatusChoices.PENDING_REVIEW
        self.target_user.save()

        self.client.force_login(self.admin)
        res = self.client.get(reverse("portal-users"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "FLAGGED")
        self.assertContains(res, "Flagged (Review)")

    def test_admin_confirms_and_dismisses_user_flag(self) -> None:
        self.target_user.is_flagged = True
        self.target_user.save()

        self.client.force_login(self.admin)
        page_res = self.client.get(reverse("portal-users"))
        self.assertEqual(page_res.status_code, 200)
        self.assertContains(page_res, "AUTO-FLAGGED")
        self.assertContains(page_res, "Confirm Flag")

        confirm_res = self.client.post(
            reverse("portal-user-confirm-flag", args=[self.target_user.pk]),
            {"reason": "Confirmed reports"},
        )
        self.assertEqual(confirm_res.status_code, 302)
        self.target_user.refresh_from_db()
        self.assertTrue(self.target_user.is_flag_confirmed)

        dismiss_res = self.client.post(
            reverse("portal-user-dismiss-flag", args=[self.target_user.pk]),
            {"reason": "Dismissed flag"},
        )
        self.assertEqual(dismiss_res.status_code, 302)
        self.target_user.refresh_from_db()
        self.assertFalse(self.target_user.is_flagged)
        self.assertFalse(self.target_user.is_flag_confirmed)

    def test_admin_clears_lender_application_hold(self) -> None:
        self.target_user.lender_status = User.LenderStatusChoices.REVOKED
        self.target_user.lender_reapplication_hold = True
        self.target_user.save()

        self.client.force_login(self.admin)
        page_res = self.client.get(reverse("portal-users"))
        self.assertEqual(page_res.status_code, 200)
        self.assertContains(page_res, "Hold Active")
        self.assertContains(page_res, "Clear Hold")

        clear_res = self.client.post(
            reverse("portal-user-clear-lender-hold", args=[self.target_user.pk])
        )
        self.assertEqual(clear_res.status_code, 302)
        self.target_user.refresh_from_db()
        self.assertFalse(self.target_user.lender_reapplication_hold)


class AdminPortalReportsQueueTests(TestCase):
    """Staff review queue for reported users, listings, reviews, messages (CP-1111 / CP-1103 / TC-109)."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-reports@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Staff Admin",
        )
        self.member = make_user(
            "reporter@iskolarngbayan.pup.edu.ph", full_name="Reporter User"
        )
        self.target_user = make_user(
            "reported@iskolarngbayan.pup.edu.ph", full_name="Reported User"
        )
        self.category = UserReportCategory.objects.create(name="Harassment")
        self.report = UserReport.objects.create(
            reporter=self.member,
            target_user=self.target_user,
            category=self.category,
            description="Inappropriate behavior in chat",
            status="open",
        )

    def test_anonymous_redirected_to_login(self) -> None:
        res = self.client.get(reverse("portal-reports-queue"))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_reports_queue_renders_open_reports(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(reverse("portal-reports-queue"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Reports &amp; Flags Moderation")
        self.assertContains(res, "Reported User")
        self.assertContains(res, "Inappropriate behavior in chat")
        self.assertContains(res, "Harassment")
        self.assertContains(res, "Resolve")

    def test_filter_by_status(self) -> None:
        self.client.force_login(self.admin)
        res_open = self.client.get(reverse("portal-reports-queue") + "?status=open")
        self.assertContains(res_open, "Inappropriate behavior in chat")

        res_resolved = self.client.get(
            reverse("portal-reports-queue") + "?status=resolved"
        )
        self.assertNotContains(res_resolved, "Inappropriate behavior in chat")

    def test_resolve_report(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-report-resolve", args=["user", self.report.pk])
        )
        self.assertEqual(res.status_code, 302)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "resolved")


class PortalSystemParametersTests(TestCase):
    """CP-1112 / CP-1104 / TC-111 / TC-112: System parameters configuration portal tests."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-params@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Admin Params",
        )
        self.member = make_user(
            "regular@iskolarngbayan.pup.edu.ph",
            is_staff=False,
            full_name="Regular Member",
        )
        self.url = reverse("portal-system-parameters")

    def test_anonymous_redirected_to_login(self) -> None:
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_non_staff_redirected(self) -> None:
        self.client.force_login(self.member)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_admin_can_view_parameters_page(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "System Parameters")
        self.assertContains(res, "Borrowing Limit")
        self.assertContains(res, "Lending Limit")
        self.assertContains(res, "Request Expiry (Hours)")
        self.assertContains(res, "Code Expiry (Hours)")
        self.assertContains(res, "Review Window (Days)")
        self.assertContains(res, "Save Parameters")

    def test_admin_submits_updated_parameters(self) -> None:
        """TC-111 / TC-112: Admin updates system config via portal."""
        from apps.core.models import SystemConfig
        from apps.core.selectors import get_int_config

        self.client.force_login(self.admin)
        data = {
            "borrowing_limit": "6",
            "lending_limit": "15",
            "auth_code_expiry_hours": "4",
            "review_window_days": "10",
        }
        res = self.client.post(self.url, data)
        self.assertEqual(res.status_code, 302)
        self.assertRedirects(res, self.url)

        # Confirm persisted in DB
        cfg = SystemConfig.objects.get(config_key="borrowing_limit")
        self.assertEqual(cfg.config_value, "6")
        self.assertEqual(cfg.updated_by, self.admin)

        # Confirm live selector returns updated value
        self.assertEqual(get_int_config("borrowing_limit", 3), 6)
        self.assertEqual(get_int_config("lending_limit", 10), 15)
        self.assertEqual(get_int_config("auth_code_expiry_hours", 3), 4)

    def test_validation_errors_displayed_on_invalid_data(self) -> None:
        self.client.force_login(self.admin)
        data = {
            "borrowing_limit": "not_an_int",
            "lending_limit": "0",  # min is 1
        }
        res = self.client.post(self.url, data)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Must be a valid integer.")
        self.assertContains(res, "Must be at least 1.")


class PortalAuditLogViewerTests(TestCase):
    """CP-1113 / CP-1106 / TC-115 / TC-116: Audit log viewer portal tests."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-audit-portal@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Admin AuditPortal",
        )
        self.member = make_user(
            "regular-member@iskolarngbayan.pup.edu.ph",
            is_staff=False,
            full_name="Regular Member",
        )
        self.url = reverse("portal-audit-log")

        AdminAccessLog.objects.create(
            admin=self.admin,
            action="suspend_user",
            target_type="user",
            target_id="101",
            details="Suspended user for policy violations",
        )
        AdminAccessLog.objects.create(
            admin=self.admin,
            action="remove_listing",
            target_type="listing",
            target_id="202",
            details="Removed listing with prohibited content",
        )

    def test_anonymous_redirected_to_login(self) -> None:
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_non_staff_redirected(self) -> None:
        self.client.force_login(self.member)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_admin_can_view_audit_log_page(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Admin Action Audit Log")
        self.assertContains(res, "Admin AuditPortal")
        self.assertContains(res, "suspend_user")
        self.assertContains(res, "remove_listing")
        self.assertContains(res, "#101")
        self.assertContains(res, "#202")

    def test_filtering_by_action(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(self.url + "?action=suspend_user")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "#101")
        self.assertNotContains(res, "#202")

    def test_search_audit_logs(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(self.url + "?q=prohibited")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "#202")
        self.assertNotContains(res, "#101")


class PortalReviewQueuesTests(TestCase):
    """CP-1103 / TC-108 / TC-109 / TC-110: Consolidated review queues portal tests."""

    def setUp(self) -> None:
        self.admin = make_user(
            "admin-queues@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Admin Queues",
        )
        self.member = make_user(
            "student-queues@iskolarngbayan.pup.edu.ph",
            is_staff=False,
            full_name="Student Queues",
        )
        self.lender = make_user(
            "lender-queues@iskolarngbayan.pup.edu.ph",
            full_name="Lender Queues",
        )
        self.url = reverse("portal-review-queues")

        # Create pending verification doc
        self.doc = make_document(self.member, status_name="pending")

        # Create open report
        cat = UserReportCategory.objects.create(name="Spam")
        self.report = UserReport.objects.create(
            reporter=self.member,
            target_user=self.lender,
            category=cat,
            description="Posting spam listings repeatedly",
            status="open",
        )

    def test_anonymous_redirected_to_login(self) -> None:
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_non_staff_redirected(self) -> None:
        self.client.force_login(self.member)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("portal-login"), res.url)

    def test_verification_tab_renders_controls(self) -> None:
        self.client.force_login(self.admin)
        res = self.client.get(self.url + "?tab=verification")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Admin Review Queues")
        self.assertContains(res, "Verification Queue")
        self.assertContains(res, "Student Queues")
        self.assertContains(res, "Approve")
        self.assertContains(res, "Reject with Reason")

    def test_tc108_admin_approves_item_from_verification_queue(self) -> None:
        """TC-108: Admin approves item from queue; item removed, resolution recorded."""
        self.client.force_login(self.admin)
        res = self.client.post(
            reverse("portal-verification-review-submit", args=[self.doc.pk]),
            {"action": "approve"},
        )
        self.assertEqual(res.status_code, 302)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status.name, "approved")

        # Check document is no longer in pending queue table
        queue_res = self.client.get(self.url + "?tab=verification")
        self.assertContains(queue_res, "No pending verification documents in queue.")

    def test_tc109_admin_resolves_item_from_reports_queue(self) -> None:
        """TC-109: Admin resolves item from reports queue; report marked resolved."""
        self.client.force_login(self.admin)
        res = self.client.get(self.url + "?tab=reports")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Posting spam listings repeatedly")
        self.assertContains(res, "Mark Resolved")

        # Resolve
        resolve_res = self.client.post(
            reverse("portal-report-resolve", args=["user", self.report.pk])
        )
        self.assertEqual(resolve_res.status_code, 302)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "resolved")

    def test_tc110_admin_resolves_unreturned_case(self) -> None:
        """TC-110: Admin resolves an item from the Unreturned cases queue."""
        from apps.orders.models import (
            Order,
            OrderStatus,
            UnreturnedCase,
            UnreturnedCaseStatus,
        )

        pickup_loc, _ = PickupLocation.objects.get_or_create(name="Campus Main Gate")
        listing_status, _ = ListingStatus.objects.get_or_create(name="active")
        listing = Listing.objects.create(
            lender=self.lender,
            title="Scientific Calculator",
            description="Good condition",
            category=ListingCategory.objects.first()
            or ListingCategory.objects.create(name="Electronics"),
            status=listing_status,
            pickup_location=pickup_loc,
        )
        active_status, _ = OrderStatus.objects.get_or_create(name="active")
        today = timezone.now().date()
        order = Order.objects.create(
            listing=listing,
            borrower=self.member,
            start_date=today,
            end_date=today,
            status=active_status,
        )
        case_status, _ = UnreturnedCaseStatus.objects.get_or_create(name="open")
        case = UnreturnedCase.objects.create(
            order=order,
            status=case_status,
        )

        self.client.force_login(self.admin)
        res = self.client.get(self.url + "?tab=unreturned")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Scientific Calculator")
        self.assertContains(res, "Close: Returned")

        # Resolve case as returned
        resolve_res = self.client.post(
            reverse("portal-unreturned-resolve", args=[case.pk]),
            {
                "status": "returned",
                "resolution_notes": "Item physically returned to OSS desk.",
            },
        )
        self.assertEqual(resolve_res.status_code, 302)
        case.refresh_from_db()
        self.assertEqual(case.status.name, "returned")


class AdminPortalDisputesTests(TestCase):
    """Admin Portal CP-903 damage & missing-item disputes queue and dossier actions."""

    def setUp(self) -> None:
        from datetime import timedelta

        from apps.orders.models import Dispute, Order, OrderStatus

        self.admin = make_user(
            "admin-disputes@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Dispute Admin",
        )
        self.lender = make_user(
            "dispute-lender@iskolarngbayan.pup.edu.ph",
            full_name="Lender One",
        )
        self.borrower = make_user(
            "dispute-borrower@iskolarngbayan.pup.edu.ph",
            full_name="Borrower Two",
        )
        cat = ListingCategory.objects.create(name="Electronics")
        loc = PickupLocation.objects.create(name="North Wing")
        active_st, _ = ListingStatus.objects.get_or_create(name="active")
        listing = Listing.objects.create(
            lender=self.lender,
            title="Graphing Calculator",
            description="Working",
            category=cat,
            pickup_location=loc,
            status=active_st,
        )
        disputed_st, _ = OrderStatus.objects.get_or_create(name="disputed")
        today = timezone.localdate()
        self.order = Order.objects.create(
            listing=listing,
            borrower=self.borrower,
            start_date=today - timedelta(days=3),
            end_date=today - timedelta(days=1),
            status=disputed_st,
        )
        self.dispute = Dispute.objects.create(
            order=self.order,
            raised_by=self.lender,
            description="Missing battery cover",
            status=Dispute.StatusChoices.OPEN,
        )

    def test_disputes_queue_and_dossier_render(self) -> None:
        self.client.force_login(self.admin)
        queue_res = self.client.get(reverse("portal-disputes-queue"))
        self.assertEqual(queue_res.status_code, 200)
        self.assertContains(queue_res, "Graphing Calculator")

        detail_res = self.client.get(
            reverse("portal-dispute-detail", args=[self.dispute.pk])
        )
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, "Missing battery cover")

    def test_portal_dispute_escalate_and_resolve(self) -> None:
        self.client.force_login(self.admin)
        esc_res = self.client.post(
            reverse("portal-dispute-escalate", args=[self.dispute.pk]),
            {"resolution_notes": "Sent to PUP OSS"},
        )
        self.assertEqual(esc_res.status_code, 302)
        self.dispute.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.dispute.status, "escalated")
        self.assertEqual(self.order.status.name, "disputed")

        res_res = self.client.post(
            reverse("portal-dispute-resolve", args=[self.dispute.pk]),
            {"resolution_notes": "Cover replaced"},
        )
        self.assertEqual(res_res.status_code, 302)
        self.dispute.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.dispute.status, "resolved")
        self.assertEqual(self.order.status.name, "completed")


class AdminPortalUnreturnedCasesTests(TestCase):
    """Admin Portal CP-1103 / CP-506 unreturned cases queue and dossier actions."""

    def setUp(self) -> None:
        from datetime import timedelta

        from apps.orders.models import (
            Order,
            OrderStatus,
            UnreturnedCase,
            UnreturnedCaseStatus,
        )

        self.admin = make_user(
            "admin-unret@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Unreturned Admin",
        )
        self.lender = make_user(
            "unret-lender@iskolarngbayan.pup.edu.ph",
            full_name="Lender Unret",
        )
        self.borrower = make_user(
            "unret-borrower@iskolarngbayan.pup.edu.ph",
            full_name="Borrower Unret",
            account_status="suspended",
        )
        cat = ListingCategory.objects.create(name="Tools")
        loc = PickupLocation.objects.create(name="West Gate")
        active_st, _ = ListingStatus.objects.get_or_create(name="active")
        listing = Listing.objects.create(
            lender=self.lender,
            title="Soldering Iron",
            description="Good",
            category=cat,
            pickup_location=loc,
            status=active_st,
        )
        unret_order_st, _ = OrderStatus.objects.get_or_create(name="unreturned")
        today = timezone.localdate()
        self.order = Order.objects.create(
            listing=listing,
            borrower=self.borrower,
            start_date=today - timedelta(days=15),
            end_date=today - timedelta(days=10),
            status=unret_order_st,
        )
        open_uc_st, _ = UnreturnedCaseStatus.objects.get_or_create(name="open")
        self.case = UnreturnedCase.objects.create(order=self.order, status=open_uc_st)

    def test_unreturned_cases_queue_dossier_and_actions(self) -> None:
        self.client.force_login(self.admin)
        queue_res = self.client.get(reverse("portal-unreturned-cases"))
        self.assertEqual(queue_res.status_code, 200)
        self.assertContains(queue_res, "Soldering Iron")

        detail_res = self.client.get(
            reverse("portal-unreturned-case-detail", args=[self.case.pk])
        )
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, "Borrower Unret")

        esc_res = self.client.post(
            reverse("portal-unreturned-case-escalate", args=[self.case.pk]),
            {"resolution_notes": "Sent to PUP OSS"},
        )
        self.assertEqual(esc_res.status_code, 302)
        self.case.refresh_from_db()
        self.assertEqual(self.case.status.name, "escalated")

        close_res = self.client.post(
            reverse("portal-unreturned-case-close", args=[self.case.pk]),
            {"status": "returned", "resolution_notes": "Recovered item"},
        )
        self.assertEqual(close_res.status_code, 302)
        self.case.refresh_from_db()
        self.borrower.refresh_from_db()
        self.assertEqual(self.case.status.name, "returned")
        self.assertEqual(self.borrower.account_status, "active")


class AdminPortalOrdersOverrideTests(TestCase):
    """Admin Portal CP-506 / TC-074 manual order status correction."""

    def setUp(self) -> None:
        from datetime import timedelta

        from apps.orders.models import Order, OrderStatus

        self.admin = make_user(
            "admin-orders@iskolarngbayan.pup.edu.ph",
            is_staff=True,
            full_name="Orders Admin",
        )
        self.lender = make_user(
            "orders-lender@iskolarngbayan.pup.edu.ph",
            full_name="Lender Orders",
        )
        self.borrower = make_user(
            "orders-borrower@iskolarngbayan.pup.edu.ph",
            full_name="Borrower Orders",
        )
        cat = ListingCategory.objects.create(name="Lab Gear")
        loc = PickupLocation.objects.create(name="CEA Lobby")
        active_st, _ = ListingStatus.objects.get_or_create(name="active")
        listing = Listing.objects.create(
            lender=self.lender,
            title="Digital Multimeter",
            description="Good",
            category=cat,
            pickup_location=loc,
            status=active_st,
        )
        confirmed_st, _ = OrderStatus.objects.get_or_create(name="confirmed")
        today = timezone.localdate()
        self.order = Order.objects.create(
            listing=listing,
            borrower=self.borrower,
            start_date=today,
            end_date=today + timedelta(days=2),
            status=confirmed_st,
        )

    def test_orders_list_detail_and_manual_status_override(self) -> None:
        from apps.audit.models import AdminAccessLog
        from apps.orders.models import OrderStatusOverride

        self.client.force_login(self.admin)

        list_res = self.client.get(reverse("portal-orders"))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, "Digital Multimeter")

        detail_res = self.client.get(
            reverse("portal-order-detail", args=[self.order.pk])
        )
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, "Manual Order Status Correction")

        # Blank reason is rejected and keeps original status
        bad_res = self.client.post(
            reverse("portal-order-override", args=[self.order.pk]),
            {"new_status": "completed", "reason": "   "},
        )
        self.assertEqual(bad_res.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status.name, "confirmed")
        self.assertEqual(
            OrderStatusOverride.objects.filter(order=self.order).count(), 0
        )

        # Valid override requires reason and records immutable OrderStatusOverride + audit log
        ok_res = self.client.post(
            reverse("portal-order-override", args=[self.order.pk]),
            {
                "new_status": "completed",
                "reason": "Stuck mid-return; both parties confirmed physical return.",
            },
        )
        self.assertEqual(ok_res.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status.name, "completed")
        override = OrderStatusOverride.objects.get(order=self.order)
        self.assertEqual(override.admin, self.admin)
        self.assertEqual(override.previous_status, "confirmed")
        self.assertEqual(override.new_status, "completed")
        self.assertIn("physical return", override.reason)
        self.assertTrue(AdminAccessLog.objects.filter(admin=self.admin).exists())

    def test_order_override_to_unreturned_and_unresolved_links_queues(self) -> None:
        """BE-BUG-5003 & BE-BUG-5004: Overriding orders to unreturned or unresolved links UnreturnedCase queues."""
        from apps.orders.models import OrderStatusOverride, UnreturnedCase

        self.client.force_login(self.admin)

        # BE-BUG-5004: Overriding Active/Confirmed -> unreturned opens an UnreturnedCase
        unret_res = self.client.post(
            reverse("portal-order-override", args=[self.order.pk]),
            {
                "new_status": "unreturned",
                "reason": "Borrower stopped responding past due window.",
            },
        )
        self.assertEqual(unret_res.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status.name, "unreturned")
        case = UnreturnedCase.objects.get(order=self.order)
        self.assertEqual(case.status.name, "open")

        open_queue = self.client.get(
            reverse("portal-unreturned-cases") + "?status=open"
        )
        self.assertEqual(open_queue.status_code, 200)
        self.assertContains(open_queue, "Digital Multimeter")

        review_queue = self.client.get(
            reverse("portal-review-queues") + "?tab=unreturned"
        )
        self.assertEqual(review_queue.status_code, 200)
        self.assertContains(review_queue, "Digital Multimeter")

        # BE-BUG-5003: Overriding a stuck order -> unresolved puts it in the Unresolved Cases tab
        from apps.listings.models import BlockedDateRange

        BlockedDateRange.objects.get_or_create(
            listing=self.order.listing,
            order=self.order,
            start_date=self.order.start_date,
            end_date=self.order.end_date,
        )
        unres_res = self.client.post(
            reverse("portal-order-override", args=[self.order.pk]),
            {
                "new_status": "unresolved",
                "reason": "Stuck order closed unresolved by administrator.",
            },
        )
        self.assertEqual(unres_res.status_code, 302)
        case.refresh_from_db()
        self.assertEqual(case.status.name, "unresolved")
        self.assertFalse(BlockedDateRange.objects.filter(order=self.order).exists())
        self.assertTrue(
            OrderStatusOverride.objects.filter(
                order=self.order, new_status="unresolved"
            ).exists()
        )

        unresolved_queue = self.client.get(
            reverse("portal-unreturned-cases") + "?status=unresolved"
        )
        self.assertEqual(unresolved_queue.status_code, 200)
        self.assertContains(unresolved_queue, "Digital Multimeter")

    def test_portal_pages_do_not_expose_internal_ticket_or_sprint_ids(self) -> None:
        """BE-BUG-5006: Admin Portal and Django Admin UI omit internal CP-xxx, TC-xxx, FR14, and Sprint tags."""
        self.admin.is_superuser = True
        self.admin.save(update_fields=["is_superuser"])
        self.client.force_login(self.admin)
        urls = [
            reverse("portal-dashboard"),
            reverse("portal-verification-queue"),
            reverse("portal-listing-categories"),
            reverse("portal-pickup-locations"),
            reverse("portal-listings-reviews"),
            reverse("portal-users"),
            reverse("portal-reports-queue"),
            reverse("portal-review-queues"),
            reverse("portal-orders"),
            reverse("portal-order-detail", args=[self.order.pk]),
            reverse("portal-unreturned-cases"),
            reverse("portal-disputes-queue"),
            reverse("portal-system-parameters"),
            reverse("portal-audit-log"),
            "/admin/",
            "/admin/users/user/",
            "/admin/chat/conversation/",
            "/admin/listings/pickuplocation/",
            "/admin/orders/order/",
            "/admin/codes/authcode/",
        ]
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, msg=f"Unexpected status on {url}")
            html = res.content.decode()
            for marker in ("CP-", "TC-", "FR14", "Sprint 1", "Sprint 2", "Sprint 5"):
                self.assertNotIn(marker, html, msg=f"{marker} leaked in {url}")
