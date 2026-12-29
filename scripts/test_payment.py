#!/usr/bin/env python3
"""Fire one test collection or payout at the payment gateway.

    PAYMENT_SERVICE_URL=https://stage-payment.tanzira.co.ke PAYMENT_MICROSERVICE_API_KEY=... \
        python scripts/test_payment.py collection 254700000000 10.00
"""

import os
import sys
import uuid

import requests

operation = sys.argv[1] if len(sys.argv) > 1 else "collection"
phone_number = sys.argv[2] if len(sys.argv) > 2 else "254700000000"
amount = sys.argv[3] if len(sys.argv) > 3 else "10.00"
channel = "MPESA"
reference = f"TEST-{uuid.uuid4().hex[:12].upper()}"

base = (os.environ.get("PAYMENT_SERVICE_URL") or "https://stage-payment.tanzira.co.ke").rstrip("/")
api_key = os.environ.get("PAYMENT_MICROSERVICE_API_KEY") or os.environ.get("PESAWAY_API_KEY", "")
if not api_key:
    sys.exit("Set PAYMENT_MICROSERVICE_API_KEY (never hard-code it here).")
system_slug = os.getenv("PESAWAY_SYSTEM_SLUG", "qb")

config = {
    "collection": {
        "event_slug": os.getenv("PESAWAY_COLLECTION_EVENT_SLUG", "load-wallet"),
        "path": "inbound-payments",
        "reason": "Wallet top-up",
    },
    "payout": {
        "event_slug": os.getenv("PESAWAY_B2C_EVENT_SLUG", "b2c"),
        "path": "outbound-transfers",
        "reason": "Test payout",
    },
}

payment = config[operation]
url = f"{base}/api/v1/core/{payment['path']}/{system_slug}/{payment['event_slug']}/initiate/"

payload = {
    "amount": amount,
    "idempotency_key": reference,
    "external_reference": reference,
    "provider_payload": {
        "phone_number": phone_number,
        "channel": channel,
        "reason": payment["reason"],
    },
}

response = requests.post(url, headers={"X-Api-Key": api_key}, json=payload, timeout=30)

print(response.status_code)
print(response.text)
