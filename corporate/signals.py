"""Budget alerts: re-check a department's budget whenever one of its payout lines starts counting as spend."""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from base.models import PaymentInstruction

logger = logging.getLogger(__name__)


@receiver(post_save, sender=PaymentInstruction, dispatch_uid="corporate.budget_alerts")
def payout_instruction_saved(sender, instance, created=False, raw=False, **kwargs):
    if raw or not instance.payee_id or instance.status == PaymentInstruction.Status.FAILED:
        return

    def check():
        try:
            from .services import check_budget_alerts_for_instruction

            check_budget_alerts_for_instruction(instance)
        except Exception:  # alerts must never break a payout
            logger.exception("corporate.budget_alert.failed instruction_id=%s", instance.id)

    transaction.on_commit(check)
