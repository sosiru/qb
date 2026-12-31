"""Deliver Django statement and scheduled report emails through Notify."""
import base64

from django.core.mail.backends.base import BaseEmailBackend

from .services import NotificationDispatchError, NotificationInterface, notifications_dispatch_enabled


class NotifyBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages:
            if not message.to:
                continue
            try:
                if not notifications_dispatch_enabled():
                    raise NotificationDispatchError("Notify URL and API key are required.")
                NotificationInterface().send_email(
                    message.body, message.to, subject=message.subject,
                    attachments=[
                        {"name": name, "contentType": mime, "contentBytes": base64.b64encode(
                            data.encode() if isinstance(data, str) else data
                        ).decode("ascii")}
                        for name, data, mime in message.attachments
                    ],
                )
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return sent
