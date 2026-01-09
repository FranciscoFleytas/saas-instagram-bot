from django.test import TestCase

from automation.models import Agency, IGAccount, InteractionCampaign, InteractionTask
from automation.services.worker_service import WorkerService


class WorkerServiceTests(TestCase):
    def setUp(self):
        self.service = WorkerService()
        self.agency = Agency.objects.create(name="Agency")

    def _create_account(self, username: str, status: str = "ACTIVE", session_id: str = "sess"):
        return IGAccount.objects.create(
            agency=self.agency,
            username=username,
            status=status,
            session_id=session_id,
        )

    def _create_campaign(self, bot_count: int = 1, action: str = "FOLLOW"):
        return InteractionCampaign.objects.create(
            agency=self.agency,
            name="Campaign",
            action=action,
            status="RUNNING",
            target_url="target",
            bot_count=bot_count,
            post_urls=["target"],
        )

    def test_campaign_not_done_when_success_below_bot_count(self):
        campaign = self._create_campaign(bot_count=2)
        account = self._create_account("acc1")

        InteractionTask.objects.create(
            agency=self.agency,
            campaign=campaign,
            ig_account=account,
            action="FOLLOW",
            post_url="target",
            status="SUCCESS",
        )
        InteractionTask.objects.create(
            agency=self.agency,
            campaign=campaign,
            ig_account=account,
            action="FOLLOW",
            post_url="target2",
            status="ERROR",
        )

        self.service.update_campaign_status(campaign)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, "FAILED")

    def test_session_expired_on_login_error(self):
        campaign = self._create_campaign()
        account = self._create_account("acc1", session_id="session123")
        task = InteractionTask.objects.create(
            agency=self.agency,
            campaign=campaign,
            ig_account=account,
            action="FOLLOW",
            post_url="target",
            status="IN_PROGRESS",
            attempts=1,
        )

        self.service.finalize_task(
            task,
            {"success": False, "error_code": "LOGIN", "message": "Login required"},
        )

        account.refresh_from_db()
        self.assertEqual(account.status, "SESSION_EXPIRED")
        self.assertIsNone(account.session_id)

    def test_no_replacement_when_target_reached(self):
        campaign = self._create_campaign(bot_count=1)
        account_1 = self._create_account("acc1")
        account_2 = self._create_account("acc2")

        InteractionTask.objects.create(
            agency=self.agency,
            campaign=campaign,
            ig_account=account_1,
            action="FOLLOW",
            post_url="target",
            status="SUCCESS",
        )

        failing_task = InteractionTask.objects.create(
            agency=self.agency,
            campaign=campaign,
            ig_account=account_2,
            action="FOLLOW",
            post_url="target",
            status="IN_PROGRESS",
            attempts=1,
        )

        before_count = InteractionTask.objects.count()
        self.service.finalize_task(
            failing_task,
            {"success": False, "error_code": "LOGIN", "message": "Login required"},
        )
        after_count = InteractionTask.objects.count()

        self.assertEqual(before_count, after_count)

    def test_replacement_excludes_used_accounts(self):
        campaign = self._create_campaign(bot_count=2)
        account_1 = self._create_account("acc1")
        account_2 = self._create_account("acc2")

        failing_task = InteractionTask.objects.create(
            agency=self.agency,
            campaign=campaign,
            ig_account=account_1,
            action="FOLLOW",
            post_url="target",
            status="IN_PROGRESS",
            attempts=1,
        )

        self.service.finalize_task(
            failing_task,
            {"success": False, "error_code": "SESSION_ERROR", "message": "session error"},
        )

        replacement = InteractionTask.objects.filter(
            ig_account=account_2,
            action="FOLLOW",
            post_url="target",
        )
        self.assertEqual(replacement.count(), 1)
