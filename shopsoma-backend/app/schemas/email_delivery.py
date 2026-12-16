"""Schemas for the admin email delivery lookup (Brevo transactional events)."""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

# Final status of one email, worst-to-best. See app/services/email_delivery_lookup.py.
EmailDeliveryStatus = Literal[
    "hard_bounced",
    "blocked",
    "invalid",
    "bounced",
    "error",
    "spam",
    "opened",
    "delivered",
    "soft_bounced",
    "deferred",
    "sent",
    "unknown",
]


class EmailDeliveryEvent(BaseModel):
    """One event Brevo recorded for an email (sent, delivered, opened, bounced...)."""

    event: str = Field(..., description="Brevo event name, e.g. requests, delivered, hardBounces")
    label: str = Field(..., description="Plain-language label for the event")
    occurred_at: Optional[datetime] = None
    reason: Optional[str] = None


class EmailDeliveryMessage(BaseModel):
    """All events for one email, with its overall delivery status."""

    message_id: Optional[str] = None
    subject: Optional[str] = None
    status: EmailDeliveryStatus
    status_label: str
    status_detail: str
    reason: Optional[str] = None
    first_event_at: Optional[datetime] = None
    last_event_at: Optional[datetime] = None
    events: List[EmailDeliveryEvent] = Field(default_factory=list)


class EmailDeliveryLookupResponse(BaseModel):
    """Result of looking up one address in the email provider's delivery log."""

    email: str
    days: int
    checked_at: datetime
    messages: List[EmailDeliveryMessage] = Field(default_factory=list)
    total_events: int = 0
    truncated: bool = Field(
        False,
        description="True when the provider returned the maximum number of events, so older ones may be missing",
    )
