from unittest.mock import patch

from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings

from .services import NotificationDispatchError


@override_settings(EMAIL_BACKEND="notifications.email.NotifyBackend",
                   NOTIFY_URL="https://notify.test/api/core/send-notification/", NOTIFY_API_KEY="test")
class NotifyMailTests(SimpleTestCase):
    @patch("notifications.services.requests.post")
    def test_report(self, post):
        post.return_value.status_code = 200
        post.return_value.text = '{"notification_id":"n1"}'
        message = EmailMessage("Report", "Attached", to=["owner@example.com"])
        message.attach("report.pdf", b"pdf", "application/pdf")
        self.assertEqual(message.send(), 1)
        self.assertEqual(post.call_args.kwargs["json"]["context"]["attachments"][0]["contentBytes"], "cGRm")
        self.assertEqual(post.call_args.kwargs["headers"]["X-API-KEY"], "test")

    @override_settings(NOTIFY_API_KEY="")
    @patch("notifications.services.requests.post")
    def test_missing_key(self, post):
        with self.assertRaises(NotificationDispatchError):
            EmailMessage("Report", "Attached", to=["owner@example.com"]).send()
        post.assert_not_called()
