"""Admin email delivery lookup.

Reads the email provider's (Brevo) transactional event log for one address and
turns it into one row per email with a plain-language delivery status, so the
admin team can answer "did this customer get our email?" without opening Brevo.

Nothing is stored: every lookup is a live, read-only call to Brevo.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import anyio

from app.schemas.email_delivery import (
    EmailDeliveryEvent,
    EmailDeliveryLookupResponse,
    EmailDeliveryMessage,
)
from app.services import email_service as email_service_module
from app.services.email_service import EmailService

logger = logging.getLogger(__name__)

# Brevo keeps transactional logs for about 30 days, so a longer window adds nothing.
MAX_LOOKUP_DAYS = 30
DEFAULT_LOOKUP_DAYS = 30
# Brevo's per-request maximum is 5000; one customer never gets close to this.
MAX_EVENTS = 1000

EVENT_LABELS: Dict[str, str] = {
    "requests": "Sent to the email provider",
    "delivered": "Delivered to the inbox provider",
    "opened": "Opened",
    "loadedByProxy": "Images loaded by a mail privacy proxy (not proof it was read)",
    "clicks": "Link clicked",
    "deferred": "Delivery delayed, provider retrying",
    "softBounces": "Soft bounce (temporary failure)",
    "hardBounces": "Hard bounce (address rejected)",
    "bounces": "Bounced",
    "blocked": "Blocked by the email provider",
    "invalid": "Invalid address",
    "error": "Sending error",
    "spam": "Marked as spam by the recipient",
    "unsubscribed": "Unsubscribed",
}

# (status, label, detail) per status; order here is worst-to-best and decides
# which status wins when one email has several events.
STATUS_INFO: List[Tuple[str, str, str]] = [
    ("hard_bounced", "Bounced", "The recipient's mail server rejected the address. The email was not delivered."),
    ("blocked", "Blocked", "The email provider did not send it, usually because the address bounced or complained before."),
    ("invalid", "Invalid address", "The address is not a valid email address. The email was not sent."),
    ("bounced", "Bounced", "The recipient's mail server refused the email. See the provider's reason below."),
    ("error", "Not sent", "The email provider hit an error and did not send the email."),
    ("spam", "Marked as spam", "The email was delivered, and the recipient marked it as spam."),
    ("opened", "Opened", "The email was delivered and opened. Some work email systems open links and images automatically to scan them."),
    ("delivered", "Delivered", "The recipient's mail server accepted the email. If they can't see it, it may be in spam, junk or another folder."),
    ("soft_bounced", "Not delivered (temporary)", "The recipient's mail server refused it for now, for example a full mailbox, and retries ran out."),
    ("deferred", "Delayed", "The recipient's mail server asked to try later. The email provider keeps retrying for a while."),
    ("unknown", "Unknown", "The email provider reported an event this page doesn't recognise. See the timeline below."),
    ("sent", "Sent, no delivery report yet", "Our site handed the email to the provider, but no delivery report has come back yet."),
]
_STATUS_RANK = {status: rank for rank, (status, _, _) in enumerate(STATUS_INFO)}
_STATUS_TEXT = {status: (label, detail) for status, label, detail in STATUS_INFO}

EVENT_TO_STATUS: Dict[str, str] = {
    "hardBounces": "hard_bounced",
    "bounces": "bounced",
    "blocked": "blocked",
    "invalid": "invalid",
    "error": "error",
    "spam": "spam",
    "opened": "opened",
    # Apple Mail Privacy Protection and similar proxies fetch images on their own,
    # so this proves delivery, not that a person opened the email.
    "loadedByProxy": "delivered",
    "clicks": "opened",
    "delivered": "delivered",
    "softBounces": "soft_bounced",
    "deferred": "deferred",
    "requests": "sent",
}

# Events that never change the delivery status on their own.
_NEUTRAL_EVENTS = {"unsubscribed"}


def _parse_event_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    # Brevo sends an offset (e.g. +01:00); treat a bare timestamp as UTC just in case.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _clean(value: Any, max_length: int = 500) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:max_length]


def _sort_key(event_time: Optional[datetime]) -> datetime:
    return event_time or datetime.min.replace(tzinfo=timezone.utc)


def summarise_events(raw_events: Iterable[Dict[str, Any]]) -> List[EmailDeliveryMessage]:
    """Group raw Brevo events by message and work out each email's status."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for index, raw in enumerate(raw_events):
        message_id = _clean(raw.get("messageId"), 300)
        key = message_id or f"__no_message_id__{index}"
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(raw)

    messages: List[EmailDeliveryMessage] = []
    for key in order:
        raw_list = grouped[key]
        events: List[EmailDeliveryEvent] = []
        subject: Optional[str] = None
        best_status: Optional[str] = None
        status_reason: Optional[str] = None
        for raw in raw_list:
            name = _clean(raw.get("event"), 50) or "unknown"
            occurred_at = _parse_event_time(raw.get("date"))
            reason = _clean(raw.get("reason"))
            subject = subject or _clean(raw.get("subject"), 300)
            events.append(
                EmailDeliveryEvent(
                    event=name,
                    label=EVENT_LABELS.get(name, name),
                    occurred_at=occurred_at,
                    reason=reason,
                )
            )
            if name in _NEUTRAL_EVENTS:
                continue
            status = EVENT_TO_STATUS.get(name, "unknown")
            if best_status is None or _STATUS_RANK[status] < _STATUS_RANK[best_status]:
                best_status = status
                status_reason = reason
            elif status == best_status and not status_reason and reason:
                status_reason = reason

        events.sort(key=lambda item: _sort_key(item.occurred_at))
        times = [item.occurred_at for item in events if item.occurred_at is not None]
        final_status = best_status or "unknown"
        label, detail = _STATUS_TEXT[final_status]
        messages.append(
            EmailDeliveryMessage(
                message_id=None if key.startswith("__no_message_id__") else key,
                subject=subject,
                status=final_status,
                status_label=label,
                status_detail=detail,
                reason=status_reason,
                first_event_at=min(times) if times else None,
                last_event_at=max(times) if times else None,
                events=events,
            )
        )

    messages.sort(key=lambda message: _sort_key(message.first_event_at), reverse=True)
    return messages


async def lookup_email_delivery(
    email: str,
    days: int = DEFAULT_LOOKUP_DAYS,
    *,
    email_service: Optional[EmailService] = None,
) -> EmailDeliveryLookupResponse:
    """Live lookup of one address in the provider's log (read-only).

    Raises EmailProviderUnavailable / EmailProviderError from the email service.
    """
    # Trim only: ShopSoma keeps addresses as customers typed them, so keep the case.
    normalized = email.strip()
    days = max(1, min(int(days), MAX_LOOKUP_DAYS))
    service = email_service or email_service_module.email_service
    raw_events = await anyio.to_thread.run_sync(
        service.fetch_email_events, normalized, days, MAX_EVENTS
    )
    messages = summarise_events(raw_events)
    return EmailDeliveryLookupResponse(
        email=normalized,
        days=days,
        checked_at=datetime.now(timezone.utc),
        messages=messages,
        total_events=len(raw_events),
        truncated=len(raw_events) >= MAX_EVENTS,
    )


def mask_email(address: str) -> str:
    """Shorten an address for logs: shopper@example.com -> s***@example.com."""
    local, sep, domain = (address or "").partition("@")
    if not sep:
        return "***"
    return f"{local[:1]}***@{domain}"
