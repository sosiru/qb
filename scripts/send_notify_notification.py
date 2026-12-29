#!/usr/bin/env python3
"""Send one test notification through the Notification Bus.

    NOTIFY_SERVICE_URL=https://stage-notify.tanzira.co.ke NOTIFY_API_KEY=... \
        python scripts/send_notify_notification.py you@example.com email
"""

import os
import sys
import uuid

import requests

base = (os.environ.get("NOTIFY_SERVICE_URL") or "https://stage-notify.tanzira.co.ke").rstrip("/")
NOTIFY_URL = os.environ.get("NOTIFY_URL") or f"{base}/api/core/send-notification/"
api_key = os.environ.get("NOTIFY_API_KEY", "")
if not api_key:
    sys.exit("Set NOTIFY_API_KEY (never hard-code it here).")

recipient = sys.argv[1] if len(sys.argv) > 1 else "test@example.com"
notification_type = (sys.argv[2] if len(sys.argv) > 2 else "email").lower()
message = "test"

context = {"message": message}
if notification_type == "email":
    context["subject"] = "test email notification"

payload = {
    "notification_type": notification_type,
    "template": f"{notification_type}_default",
    "unique_identifier": str(uuid.uuid4()),
    "recipients": [recipient],
    "context": context,
}

response = requests.post(NOTIFY_URL, headers={"X-API-KEY": api_key}, json=payload, timeout=30)

print(response.status_code)
print(response.text)
