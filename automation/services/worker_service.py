from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Dict, Optional

from django.db import models, transaction
from django.utils import timezone

from automation.adapters.interaction_adapter import execute_task
from automation.models import IGAccount, InteractionCampaign, InteractionTask
from automation.services.bot_pool_manager import BotPoolManager

logger = logging.getLogger(__name__)

BACKOFF_SCHEDULE = [
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
]

MAX_ATTEMPTS = 3

CRITICAL_ERRORS = {"SESSION_ERROR", "CHECKPOINT", "CHALLENGE", "LOGIN_REQUIRED", "FEEDBACK_REQUIRED", "LOGIN"}
SESSION_ERRORS = {"SESSION_ERROR", "LOGIN", "LOGIN_REQUIRED"}
CHECKPOINT_ERRORS = {"CHECKPOINT", "CHALLENGE", "FEEDBACK_REQUIRED"}

SESSION_TOKENS = ("cookie", "session", "sessionid", "session_id", "login")
CHECKPOINT_TOKENS = ("checkpoint", "challenge", "feedback")


@dataclass(frozen=True)
class TaskContext:
    task_id: str
    campaign_id: str
    action: str
    target: str
    account: str

    def to_log(self) -> str:
        return (
            f"task_id={self.task_id} campaign_id={self.campaign_id} "
            f"action={self.action} target={self.target} account=@{self.account}"
        )


class WorkerService:
    def __init__(self, sleep_range=(3, 8)):
        self.sleep_range = sleep_range

    def run_forever(self) -> None:
        while True:
            task = self.pick_and_mark_task()
            if not task:
                time.sleep(5)
                continue

            result = self.execute_single_task(task)
            self.finalize_task(task, result)
            self.update_campaign_status(task.campaign)

            time.sleep(random.uniform(*self.sleep_range))

    def pick_and_mark_task(self) -> Optional[InteractionTask]:
        now = timezone.now()
        with transaction.atomic():
            task_qs = (
                InteractionTask.objects.select_related("campaign", "ig_account")
                .select_for_update(skip_locked=True)
                .filter(status__in=["PENDING", "RETRY"])
                .filter(models.Q(next_retry_at__isnull=True) | models.Q(next_retry_at__lte=now))
                .order_by(models.F("next_retry_at").asc(nulls_first=True), "created_at")
            )
            task = task_qs.first()

            if not task:
                return None

            task.status = "IN_PROGRESS"
            task.started_at = now
            task.attempts = task.attempts + 1
            task.save(update_fields=["status", "started_at", "attempts"])

            campaign = task.campaign
            if campaign.status == "QUEUED":
                campaign.status = "RUNNING"
                if not campaign.started_at:
                    campaign.started_at = now
                campaign.save(update_fields=["status", "started_at"])

            return task

    def task_context(self, task: InteractionTask) -> TaskContext:
        acc = getattr(task, "ig_account", None)
        acc_user = getattr(acc, "username", None) or "NO_ACCOUNT"
        action = getattr(task, "action", None) or getattr(task, "task_type", None) or "UNKNOWN"
        target = (
            getattr(task, "target_username", None)
            or getattr(task, "target", None)
            or getattr(task, "post_url", None)
            or getattr(task, "target_url", None)
            or "UNKNOWN"
        )
        return TaskContext(
            task_id=str(task.id),
            campaign_id=str(getattr(task, "campaign_id", "")),
            action=str(action),
            target=str(target),
            account=str(acc_user),
        )

    def execute_single_task(self, task: InteractionTask) -> Dict[str, Optional[str]]:
        ctx = self.task_context(task)
        logger.info("[TASK] START %s attempt=%s", ctx.to_log(), task.attempts)

        try:
            # Pool por agency (fallback solo en errores recuperables)
            pool = BotPoolManager(agency=task.campaign.agency)
            pool_result = pool.execute_task_with_fallback(task, executor=execute_task)
            result = pool_result.result
        except Exception as exc:
            logger.exception("[TASK] EXCEPTION %s err=%s", ctx.to_log(), exc)
            return {"success": False, "error_code": "UNKNOWN", "message": str(exc)}

        ok = bool(result.get("success"))
        if ok:
            logger.info("[TASK] RESULT_OK %s msg=%s", ctx.to_log(), result.get("message", ""))
        else:
            logger.warning(
                "[TASK] RESULT_FAIL %s code=%s msg=%s",
                ctx.to_log(),
                result.get("error_code", ""),
                result.get("message", ""),
            )

        return result

    def finalize_task(self, task: InteractionTask, result: Dict[str, Optional[str]]) -> None:
        now = timezone.now()
        success = bool(result.get("success"))
        error_code = (result.get("error_code") or "").strip()
        message = (result.get("message") or "").strip()

        if success:
            task.status = "SUCCESS"
            task.finished_at = now
            task.next_retry_at = None
        else:
            is_critical = self._is_critical_error(error_code, message)

            if is_critical:
                task.status = "ERROR"
                task.finished_at = now
                task.next_retry_at = None
                task.result_message = f"Fallo critico: {message}" if message else "Fallo critico."

                if self._is_session_error(error_code, message):
                    self._mark_account_session_expired(task)
                elif self._is_checkpoint_error(error_code, message):
                    self._mark_account_checkpoint(task)

                self.spawn_replacement_task(task)

            elif task.attempts < MAX_ATTEMPTS:
                task.status = "RETRY"
                delay_index = min(task.attempts - 1, len(BACKOFF_SCHEDULE) - 1)
                task.next_retry_at = now + BACKOFF_SCHEDULE[delay_index]
            else:
                task.status = "ERROR"
                task.finished_at = now
                task.next_retry_at = None
                task.result_message = f"Agotados intentos. Ultimo error: {message}" if message else "Agotados intentos."
                self.spawn_replacement_task(task)

        task.error_code = error_code
        if not task.result_message:
            task.result_message = message

        task.save(
            update_fields=[
                "status",
                "finished_at",
                "next_retry_at",
                "error_code",
                "result_message",
            ]
        )

        ctx = self.task_context(task)
        if task.status == "SUCCESS":
            logger.info("[TASK] OK %s attempts=%s msg=%s", ctx.to_log(), task.attempts, task.result_message)
        elif task.status == "RETRY":
            logger.warning(
                "[TASK] RETRY %s attempts=%s next_retry_at=%s code=%s msg=%s",
                ctx.to_log(),
                task.attempts,
                task.next_retry_at,
                task.error_code,
                task.result_message,
            )
        else:
            logger.warning(
                "[TASK] FAIL %s attempts=%s code=%s msg=%s",
                ctx.to_log(),
                task.attempts,
                task.error_code,
                task.result_message,
            )

    def spawn_replacement_task(self, failed_task: InteractionTask) -> None:
        campaign = failed_task.campaign
        if self._campaign_target_reached(campaign):
            logger.info(
                "[REPLACEMENT] Skipped campaign=%s target reached (bot_count=%s)",
                campaign.id,
                campaign.bot_count,
            )
            return

        used_accounts_ids = (
            InteractionTask.objects.filter(
                campaign=campaign,
                action=failed_task.action,
                post_url=failed_task.post_url,
            ).values_list("ig_account_id", flat=True)
        )

        candidate_qs = (
            IGAccount.objects.filter(
                agency=campaign.agency,
                status="ACTIVE",
            )
            .exclude(session_id__isnull=True)
            .exclude(session_id="")
            .exclude(id__in=used_accounts_ids)
        )

        candidate_ids = list(candidate_qs.values_list("id", flat=True))
        if not candidate_ids:
            logger.warning(
                "[REPLACEMENT] No hay mas cuentas disponibles para reemplazar task=%s campaign=%s",
                failed_task.id,
                campaign.id,
            )
            return

        replacement_id = random.choice(candidate_ids)
        replacement_account = IGAccount.objects.get(id=replacement_id)

        logger.info(
            "[REPLACEMENT] Rotando task=%s from=@%s to=@%s action=%s",
            failed_task.id,
            getattr(failed_task.ig_account, "username", "NO_ACCOUNT"),
            replacement_account.username,
            failed_task.action,
        )
        InteractionTask.objects.create(
            campaign=campaign,
            agency=campaign.agency,
            ig_account=replacement_account,
            action=failed_task.action,
            post_url=failed_task.post_url,
            comment_text=failed_task.comment_text or "",
            status="PENDING",
        )

    def update_campaign_status(self, campaign: InteractionCampaign) -> None:
        pending_states = ["PENDING", "IN_PROGRESS", "RETRY"]
        qs = campaign.interactiontask_set.all()
        if qs.filter(status__in=pending_states).exists():
            return

        success_count = qs.filter(status="SUCCESS").count()
        target = campaign.bot_count if campaign.bot_count is not None else 0

        campaign.status = "DONE" if success_count >= target else "FAILED"
        campaign.finished_at = timezone.now()
        campaign.save(update_fields=["status", "finished_at"])

        self.log_campaign_summary(campaign)

    def log_campaign_summary(self, campaign: InteractionCampaign) -> None:
        qs = campaign.interactiontask_set.select_related("ig_account").all()

        total = qs.count()
        ok = qs.filter(status="SUCCESS").count()
        err = qs.filter(status="ERROR").count()
        retry = qs.filter(status="RETRY").count()
        pending = qs.filter(status__in=["PENDING", "IN_PROGRESS"]).count()

        per_account = {
            row["ig_account__username"] or "NO_ACCOUNT": row["total"]
            for row in qs.values("ig_account__username").annotate(total=models.Count("id"))
        }
        per_error_code = {
            row["error_code"] or "NONE": row["total"]
            for row in qs.values("error_code").annotate(total=models.Count("id"))
        }

        logger.info(
            "[CAMPAIGN] SUMMARY campaign_id=%s status=%s bot_count=%s tasks_total=%s "
            "success=%s error=%s retry=%s pending_like=%s per_account=%s per_error_code=%s",
            campaign.id,
            campaign.status,
            campaign.bot_count,
            total,
            ok,
            err,
            retry,
            pending,
            per_account,
            per_error_code,
        )

    def _campaign_target_reached(self, campaign: InteractionCampaign) -> bool:
        target = campaign.bot_count if campaign.bot_count is not None else 0
        if target <= 0:
            return False
        return campaign.interactiontask_set.filter(status="SUCCESS").count() >= target

    def _is_critical_error(self, error_code: str, message: str) -> bool:
        msg = message.lower()
        return (
            error_code in CRITICAL_ERRORS
            or any(token in msg for token in SESSION_TOKENS)
            or any(token in msg for token in CHECKPOINT_TOKENS)
        )

    def _is_session_error(self, error_code: str, message: str) -> bool:
        msg = message.lower()
        return error_code in SESSION_ERRORS or any(token in msg for token in SESSION_TOKENS)

    def _is_checkpoint_error(self, error_code: str, message: str) -> bool:
        msg = message.lower()
        return error_code in CHECKPOINT_ERRORS or any(token in msg for token in CHECKPOINT_TOKENS)

    def _mark_account_session_expired(self, task: InteractionTask) -> None:
        try:
            account = task.ig_account
            if account:
                account.status = "SESSION_EXPIRED"
                account.session_id = None
                account.save(update_fields=["status", "session_id"])
                logger.warning(
                    "[ACCOUNT] SESSION_EXPIRED account=@%s task=%s campaign=%s",
                    account.username,
                    task.id,
                    task.campaign_id,
                )
        except Exception as exc:
            logger.error("Error actualizando estado de cuenta a SESSION_EXPIRED: %s", exc)

    def _mark_account_checkpoint(self, task: InteractionTask) -> None:
        try:
            account = task.ig_account
            if account:
                account.status = "CHECKPOINT"
                account.save(update_fields=["status"])
                logger.warning(
                    "[ACCOUNT] CHECKPOINT account=@%s task=%s campaign=%s",
                    account.username,
                    task.id,
                    task.campaign_id,
                )
        except Exception as exc:
            logger.error("Error actualizando estado de cuenta a CHECKPOINT: %s", exc)
