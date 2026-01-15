import logging
import os
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from django.db import transaction

from automation.models import IGAccount, InteractionTask

logger = logging.getLogger(__name__)


def _truthy_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


# Máximo de cuentas a probar por task (incluye la cuenta original).
POOL_MAX_ACCOUNTS = int(os.getenv("POOL_MAX_ACCOUNTS", "5"))

# Por defecto: fallback SOLO en errores recuperables (session/checkpoint/rate).
# Si pones POOL_FALLBACK_ANY_FAILURE=1, probará otra cuenta ante cualquier fallo.
POOL_FALLBACK_ANY_FAILURE = _truthy_env("POOL_FALLBACK_ANY_FAILURE", default=False)

SESSION_TOKENS = ("cookie", "session", "sessionid", "session_id", "login")
CHECKPOINT_TOKENS = ("checkpoint", "challenge", "feedback")
RATE_TOKENS = ("rate", "throttle", "too many")


@dataclass(frozen=True)
class PoolResult:
    result: Dict[str, Optional[str]]
    account_used: Optional[IGAccount]
    attempts: int


class BotPoolManager:
    """
    Orquestador de fallback entre cuentas (capa de servicio).
    Buenas prácticas:
    - FastInteractionBot queda "puro" (1 cuenta = 1 bot).
    - El fallback vive en worker/servicio.
    - Rota automáticamente solo en errores recuperables,
      salvo POOL_FALLBACK_ANY_FAILURE=1.
    """

    def __init__(self, agency, max_accounts: int = POOL_MAX_ACCOUNTS) -> None:
        self.agency = agency
        self.max_accounts = max(1, int(max_accounts))

    @staticmethod
    def _is_session_error(error_code: str, message: str) -> bool:
        msg = (message or "").lower()
        return (error_code or "").upper() in {"LOGIN", "LOGIN_REQUIRED", "SESSION_ERROR"} or any(
            t in msg for t in SESSION_TOKENS
        )

    @staticmethod
    def _is_checkpoint_error(error_code: str, message: str) -> bool:
        msg = (message or "").lower()
        return (error_code or "").upper() in {"CHECKPOINT", "CHALLENGE", "FEEDBACK_REQUIRED"} or any(
            t in msg for t in CHECKPOINT_TOKENS
        )

    @staticmethod
    def _is_rate_error(error_code: str, message: str) -> bool:
        msg = (message or "").lower()
        return (error_code or "").upper() in {"RATE_LIMIT"} or any(t in msg for t in RATE_TOKENS)

    def _should_fallback(self, result: Dict[str, Optional[str]]) -> bool:
        if result.get("success"):
            return False

        code = (result.get("error_code") or "").strip()
        msg = (result.get("message") or "").strip()

        if self._is_session_error(code, msg) or self._is_checkpoint_error(code, msg) or self._is_rate_error(code, msg):
            return True

        return POOL_FALLBACK_ANY_FAILURE

    def _candidate_accounts(self, task: InteractionTask) -> List[IGAccount]:
        """
        Candidatos del mismo agency, evitando repetir cuentas ya usadas para
        el mismo objetivo dentro de la campaña. Incluye la cuenta original primero.
        """
        campaign = task.campaign
        original = task.ig_account

        used_ids = list(
            InteractionTask.objects.filter(
                campaign=campaign,
                action=task.action,
                post_url=task.post_url,
            ).values_list("ig_account_id", flat=True)
        )

        used_ids_without_original = [i for i in used_ids if original and i != original.id]

        qs = (
            IGAccount.objects.filter(agency=self.agency, status="ACTIVE")
            .exclude(session_id__isnull=True)
            .exclude(session_id="")
            .exclude(id__in=used_ids_without_original)
        )

        candidates = list(qs[: self.max_accounts])

        # Forzar original primero si existe
        if original and all(a.id != original.id for a in candidates):
            candidates.insert(0, original)
        elif original:
            candidates = [original] + [a for a in candidates if a.id != original.id]

        return candidates[: self.max_accounts]

    def mark_session_expired(self, account: IGAccount) -> None:
        """Marca la cuenta como SESSION_EXPIRED y limpia session_id."""
        try:
            account.status = "SESSION_EXPIRED"
            account.session_id = None
            account.save(update_fields=["status", "session_id"])
            logger.warning("[POOL][ACCOUNT] SESSION_EXPIRED account=@%s", account.username)
        except Exception as exc:
            logger.error("[POOL] Error marcando SESSION_EXPIRED @%s: %s", account.username, exc)

    def mark_checkpoint(self, account: IGAccount) -> None:
        """Marca la cuenta como CHECKPOINT."""
        try:
            account.status = "CHECKPOINT"
            account.save(update_fields=["status"])
            logger.warning("[POOL][ACCOUNT] CHECKPOINT account=@%s", account.username)
        except Exception as exc:
            logger.error("[POOL] Error marcando CHECKPOINT @%s: %s", account.username, exc)

    def execute_task_with_fallback(
        self,
        task: InteractionTask,
        executor: Callable[[InteractionTask], Dict[str, Optional[str]]],
    ) -> PoolResult:
        """
        Ejecuta una task probando varias cuentas:
        - Ejecuta con la cuenta asignada
        - Si falla con error recuperable, prueba con otras cuentas
        - Si una alternativa funciona, persiste el ig_account en la task (auditoría)
        """
        candidates = self._candidate_accounts(task)
        if not candidates:
            return PoolResult(
                result={"success": False, "error_code": "LOGIN", "message": "No hay cuentas disponibles"},
                account_used=None,
                attempts=0,
            )

        original_account = task.ig_account
        last_result: Dict[str, Optional[str]] = {"success": False, "error_code": "UNKNOWN", "message": ""}

        for idx, account in enumerate(candidates, start=1):
            task.ig_account = account

            logger.info(
                "[POOL] attempt=%s/%s task=%s action=%s target=%s using=@%s",
                idx,
                len(candidates),
                task.id,
                task.action,
                task.post_url,
                account.username,
            )

            try:
                result = executor(task)
            except Exception as exc:
                result = {"success": False, "error_code": "UNKNOWN", "message": str(exc)}

            last_result = result

            if result.get("success"):
                # Si hubo fallback, persistimos la cuenta usada para auditoría
                if original_account and account.id != original_account.id:
                    with transaction.atomic():
                        InteractionTask.objects.filter(id=task.id).update(ig_account=account)
                        prefix = (
                            f"Pool fallback: @{getattr(original_account, 'username', 'unknown')} -> @{account.username}. "
                        )
                        # No pisamos tu mensaje: lo “prefijamos”
                        InteractionTask.objects.filter(id=task.id).update(
                            result_message=(prefix + (task.result_message or "")).strip()
                        )

                return PoolResult(result=result, account_used=account, attempts=idx)

            # Si no conviene fallback, cortamos.
            if not self._should_fallback(result):
                break

            # Marcamos cuenta como expirado/checkpoint si corresponde.
            code = (result.get("error_code") or "").strip()
            msg = (result.get("message") or "").strip()

            if self._is_session_error(code, msg):
                self.mark_session_expired(account)
            elif self._is_checkpoint_error(code, msg):
                self.mark_checkpoint(account)

        # Restaurar original en memoria (por limpieza)
        if original_account:
            task.ig_account = original_account

        return PoolResult(result=last_result, account_used=None, attempts=len(candidates))
