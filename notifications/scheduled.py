"""Optional customer mail. Dates and reporting boundaries are always Nairobi local time."""
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import holidays
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db.models import Count, Sum
from django.template.loader import render_to_string
from django.utils import timezone

from .models import ScheduledEmail

log = logging.getLogger(__name__)
NAIROBI = ZoneInfo("Africa/Nairobi")
BRAND = "QuickBills"
GREETINGS = {
    "New Year's Day": ("Happy New Year", "May the year ahead bring fresh opportunities and more time for the people you love.", "sunrise"),
    "Good Friday": ("A peaceful Good Friday", "Wishing you a quiet day of reflection and rest.", "quiet"),
    "Easter Monday": ("Happy Easter", "May your Easter weekend end with laughter, good food and time together.", "sunrise"),
    "Labour Day": ("Happy Labour Day", "Today we celebrate the work you do, including the work that often goes unseen.", "flag"),
    "Madaraka Day": ("Happy Madaraka Day", "We celebrate Kenya’s journey to self-government and the future we build together.", "flag"),
    "Mazingira Day": ("Happy Mazingira Day", "Here’s to greener neighbourhoods, clean rivers and the small acts that protect them.", "quiet"),
    "Mashujaa Day": ("Happy Mashujaa Day", "Today we honour Kenya’s heroes and the everyday acts of courage in our communities.", "flag"),
    "Jamhuri Day": ("Happy Jamhuri Day", "Wishing you a joyful celebration of Kenya’s independence and our shared home.", "flag"),
    "Christmas Day": ("Merry Christmas", "May your home be filled with warmth, laughter and good company.", "festive"),
    "Boxing Day": ("Happy Boxing Day", "Wishing you a restful day and a little more time with those you love.", "quiet"),
    "Idd-ul-Fitr": ("Eid Mubarak", "May this Eid bring peace and happiness to you and your family.", "festive"),
}


def greeting(day):
    name = holidays.country_holidays("KE", years=day.year, observed=False, language="en_KE").get(day)
    if not name:
        return None
    name = name.removesuffix(" (estimated)")
    return GREETINGS.get(name, (f"Happy {name}", "Warm wishes to you and your loved ones today.", "quiet"))


def previous_month(day):
    end = datetime(day.year, day.month, 1, tzinfo=NAIROBI)
    return (end - timedelta(days=1)).replace(day=1), end


def recipients(kind):
    from eusers.models import User
    flag = "holiday_emails" if kind == "holiday" else "monthly_reviews"
    return User.objects.filter(is_active=True, email_notifications_enabled=True, **{flag: True}).exclude(
        email="").exclude(account_type=User.AccountType.SUPERADMIN).order_by("pk")


def review(person, start, end):
    from ledger.models import Account, Transaction
    # Personal accounts only. Never mix organization ledgers or currencies.
    rows = Transaction.objects.filter(
        account__user=person, account__owner_type=Account.OwnerType.USER, account__organization__isnull=True,
        created_at__gte=start, created_at__lt=end, status=Transaction.Status.COMPLETED,
    ).values("direction", "currency").annotate(count=Count("pk"), total=Sum("amount_minor")).order_by("currency", "direction")
    labels = {"PAY_IN": "Incoming", "PAY_OUT": "Outgoing", "INTERNAL": "Internal"}
    return [(f"{labels[row['direction']]} ({row['count']})", f"{row['currency']} {row['total'] / 100:,.2f}") for row in rows]


def preferences(person):
    return settings.FRONTEND_BASE_URL.rstrip("/") + "/app/settings?tab=Notifications"


def dispatch(kind):
    if settings.ENV != "production" or not getattr(settings, "SEND_NOTIFICATIONS", True):
        return 0
    day = timezone.localdate(timezone=NAIROBI)
    start, end = previous_month(day)
    if kind == "holiday":
        occasion = greeting(day)
        if not occasion:
            return 0
        title, intro, design = occasion
        edition = f"holiday-{day}"
    elif kind == "monthly":
        title = start.strftime("%B %Y") + " in review"
        intro = "Here’s your account activity for the month."
        design = "review"
        edition = start.strftime("review-%Y-%m")
    else:
        raise ValueError("Unknown scheduled email")
    sent = 0
    for person in recipients(kind).iterator(chunk_size=200):
        email = person.email.strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            continue
        if kind == "monthly" and type(person).objects.filter(email__iexact=email).exclude(pk=person.pk).exists():
            continue  # Do not send personal activity to a shared address.
        name = person.full_name.split()[0] if person.full_name.strip() else ""
        account = person
        claim, created = ScheduledEmail.objects.get_or_create(edition=edition, email=email)
        if not created:
            continue
        try:
            details = review(account, start, end) if kind == "monthly" else []
            if kind == "monthly" and not details:
                claim.status = "skipped"
            elif not recipients(kind).filter(pk=person.pk, email=person.email).exists():
                claim.status = "skipped"
            else:
                link = preferences(person)
                context = dict(logo_url=settings.EMAIL_LOGO_URL, brand=BRAND, name=name, title=title, intro=intro, design=design,
                               details=details, preferences=link)
                html = render_to_string("notifications/email/scheduled.html", context)
                text = "\n".join([title, intro, *(f"{k}: {v}" for k, v in details), BRAND, f"Email preferences: {link}"])
                message = EmailMultiAlternatives(f"{title} · {BRAND}", text, to=[email])
                message.attach_alternative(html, "text/html")
                if not message.send():
                    raise RuntimeError("Email was not accepted")
                claim.status = "accepted"
                sent += 1
        except Exception as exc:
            # A timeout can mean Notify saved the email. Never blindly resend.
            claim.status = "failed"
            log.warning("Scheduled mail %s record %s failed (%s)", edition, claim.pk, type(exc).__name__)
        claim.save(update_fields=["status"])
    return sent
