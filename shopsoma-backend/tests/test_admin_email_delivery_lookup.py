"""Admin email delivery lookup (Settings > Email delivery).

Brevo is never called for real here: the event report call is replaced with
canned Brevo-shaped events.
"""
import json
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import email_delivery_lookup
from app.services.email_delivery_lookup import MAX_EVENTS, summarise_events
from app.services.email_service import (
    ApiException,
    EmailProviderError,
    EmailProviderUnavailable,
    EmailService,
)

URL = "/api/v1/settings/admin/email-delivery"
CUSTOMER = "shopper@example.com"


def _event(event, message_id="<m1@smtp-relay.mailin.fr>", date="2026-12-14T18:58:44.000+01:00", **extra):
    return {
        "email": CUSTOMER,
        "date": date,
        "subject": extra.pop("subject", "Order Confirmation · SHP-1"),
        "messageId": message_id,
        "event": event,
        **extra,
    }


# --- summarise_events -------------------------------------------------------

def test_sent_then_delivered_is_delivered():
    messages = summarise_events([
        _event("delivered", date="2026-12-14T18:58:46.000+01:00"),
        _event("requests"),
    ])
    assert len(messages) == 1
    message = messages[0]
    assert message.status == "delivered"
    assert message.status_label == "Delivered"
    assert message.subject == "Order Confirmation · SHP-1"
    assert message.message_id == "<m1@smtp-relay.mailin.fr>"
    # Events come back oldest first, whatever order Brevo used.
    assert [e.event for e in message.events] == ["requests", "delivered"]
    assert message.first_event_at.isoformat() == "2026-12-14T18:58:44+01:00"
    assert message.last_event_at.isoformat() == "2026-12-14T18:58:46+01:00"


def test_hard_bounce_beats_everything_and_keeps_reason():
    messages = summarise_events([
        _event("requests"),
        _event("deferred", reason="try again later"),
        _event("hardBounces", reason="550 5.1.1 mailbox unavailable"),
    ])
    assert messages[0].status == "hard_bounced"
    assert messages[0].reason == "550 5.1.1 mailbox unavailable"


@pytest.mark.parametrize(
    "events, expected",
    [
        (["requests"], "sent"),
        (["requests", "deferred"], "deferred"),
        (["requests", "deferred", "softBounces"], "soft_bounced"),
        (["requests", "deferred", "delivered"], "delivered"),
        (["requests", "delivered", "loadedByProxy"], "delivered"),
        (["requests", "loadedByProxy"], "delivered"),
        (["requests", "somethingNewFromBrevo"], "unknown"),
        (["requests", "delivered", "opened", "clicks"], "opened"),
        (["requests", "delivered", "spam"], "spam"),
        (["requests", "blocked"], "blocked"),
        (["requests", "invalid"], "invalid"),
        (["requests", "error"], "error"),
        (["requests", "bounces"], "bounced"),
        (["requests", "delivered", "unsubscribed"], "delivered"),
        (["unsubscribed"], "unknown"),
        (["somethingNewFromBrevo"], "unknown"),
    ],
)
def test_status_ranking(events, expected):
    messages = summarise_events([_event(name) for name in events])
    assert messages[0].status == expected


def test_groups_by_message_and_sorts_newest_first():
    messages = summarise_events([
        _event("requests", message_id="<old>", date="2026-12-10T09:00:00.000+01:00", subject="Old"),
        _event("requests", message_id="<new>", date="2026-12-14T18:58:44.000+01:00", subject="New"),
        _event("delivered", message_id="<old>", date="2026-12-10T09:00:05.000+01:00", subject="Old"),
    ])
    assert [m.subject for m in messages] == ["New", "Old"]
    assert messages[1].status == "delivered"


def test_tolerates_missing_and_odd_fields():
    messages = summarise_events([
        {"event": "requests"},
        {"event": "delivered", "date": "not a date", "messageId": ""},
        {"date": "2026-12-14T17:58:44Z", "messageId": "<z>"},
    ])
    assert len(messages) == 3  # no message id -> each event stands alone
    by_id = {m.message_id: m for m in messages}
    assert by_id["<z>"].first_event_at.isoformat() == "2026-12-14T17:58:44+00:00"
    assert by_id["<z>"].status == "unknown"
    assert all(m.status_label for m in messages)


def test_unknown_event_label_falls_back_to_name():
    message = summarise_events([_event("brandNewEvent")])[0]
    assert message.events[0].label == "brandNewEvent"


# --- EmailService.fetch_email_events -----------------------------------------

class _FakeApi:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get_email_event_report(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def _service_with(api, monkeypatch, key="test-key"):
    monkeypatch.setattr(settings, "BREVO_API_KEY", key)
    service = EmailService()
    service.enabled = True
    service._events_api_instance = api
    return service


def test_fetch_reads_raw_json_including_unknown_event_names(monkeypatch):
    body = {"events": [_event("requests"), _event("brandNewEvent"), "garbage"]}
    api = _FakeApi(response=SimpleNamespace(data=json.dumps(body).encode()))
    service = _service_with(api, monkeypatch)

    events = service.fetch_email_events(CUSTOMER, 30, 1000)

    assert [e["event"] for e in events] == ["requests", "brandNewEvent"]
    call = api.calls[0]
    assert call["email"] == CUSTOMER
    assert call["days"] == 30
    assert call["limit"] == 1000
    assert call["_preload_content"] is False
    assert call["_request_timeout"] == (5, 20)


def test_fetch_with_no_events_returns_empty(monkeypatch):
    api = _FakeApi(response=SimpleNamespace(data=b"{}"))
    assert _service_with(api, monkeypatch).fetch_email_events(CUSTOMER, 7, 10) == []


def test_fetch_without_key_is_unavailable(monkeypatch):
    service = _service_with(_FakeApi(), monkeypatch, key="")
    with pytest.raises(EmailProviderUnavailable):
        service.fetch_email_events(CUSTOMER, 30, 10)


def test_fetch_maps_brevo_error_without_body(monkeypatch):
    error = ApiException(status=401, reason="Unauthorized")
    error.body = '{"message": "secret detail"}'
    service = _service_with(_FakeApi(error=error), monkeypatch)
    with pytest.raises(EmailProviderError) as raised:
        service.fetch_email_events(CUSTOMER, 30, 10)
    assert raised.value.status_code == 401
    assert "secret detail" not in str(raised.value)


def test_fetch_maps_unreadable_json(monkeypatch):
    api = _FakeApi(response=SimpleNamespace(data=b"<html>oops</html>"))
    with pytest.raises(EmailProviderError):
        _service_with(api, monkeypatch).fetch_email_events(CUSTOMER, 30, 10)


def test_fetch_maps_network_error(monkeypatch):
    api = _FakeApi(error=ConnectionError("down"))
    with pytest.raises(EmailProviderError):
        _service_with(api, monkeypatch).fetch_email_events(CUSTOMER, 30, 10)


# --- POST /settings/admin/email-delivery ---------------------------------------

@pytest.fixture
def fake_brevo(monkeypatch):
    calls = []
    state = {"events": [], "error": None}

    def fake_fetch(self, email, days, limit):
        calls.append({"email": email, "days": days, "limit": limit})
        if state["error"]:
            raise state["error"]
        return state["events"]

    monkeypatch.setattr(EmailService, "fetch_email_events", fake_fetch)
    return SimpleNamespace(calls=calls, state=state)


async def test_requires_login(client, fake_brevo):
    response = await client.post(URL, json={"email": CUSTOMER})
    assert response.status_code in (401, 403)
    assert fake_brevo.calls == []


async def test_customer_cannot_look_up(client, customer_user, fake_brevo):
    response = await client.post(URL, json={"email": CUSTOMER}, headers=customer_user["headers"])
    assert response.status_code == 403
    assert fake_brevo.calls == []


async def test_vendor_cannot_look_up(client, vendor_user, fake_brevo):
    response = await client.post(URL, json={"email": CUSTOMER}, headers=vendor_user["headers"])
    assert response.status_code == 403
    assert fake_brevo.calls == []


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"email": CUSTOMER, "days": "lots"},
        {"email": "not-an-email"},
        {"email": CUSTOMER, "days": 0},
        {"email": CUSTOMER, "days": 31},
    ],
)
async def test_rejects_bad_input(client, admin_user, fake_brevo, params):
    response = await client.post(URL, json=params, headers=admin_user["headers"])
    assert response.status_code == 422
    assert fake_brevo.calls == []


async def test_admin_sees_summarised_messages(client, admin_user, fake_brevo):
    fake_brevo.state["events"] = [
        _event("delivered", message_id="<receipt>", subject="Payment Receipt · SHP-1", date="2026-12-14T18:58:45.000+01:00"),
        _event("requests", message_id="<receipt>", subject="Payment Receipt · SHP-1"),
        _event("requests", message_id="<confirm>", date="2026-12-14T18:58:44.900+01:00"),
        _event("hardBounces", message_id="<confirm>", date="2026-12-14T18:58:47.000+01:00", reason="550 5.1.1 user unknown"),
    ]

    response = await client.post(
        URL, json={"email": "  Shopper@Example.com", "days": 14}, headers=admin_user["headers"]
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["email"] == "Shopper@example.com"  # domain normalised, local part kept
    assert body["days"] == 14
    assert body["total_events"] == 4
    assert body["truncated"] is False
    assert fake_brevo.calls == [{"email": "Shopper@example.com", "days": 14, "limit": MAX_EVENTS}]
    statuses = {m["message_id"]: (m["status"], m["reason"]) for m in body["messages"]}
    assert statuses == {"<receipt>": ("delivered", None), "<confirm>": ("hard_bounced", "550 5.1.1 user unknown")}
    assert body["messages"][0]["message_id"] == "<confirm>"  # newest first


async def test_admin_lookup_defaults_to_30_days(client, admin_user, fake_brevo):
    response = await client.post(URL, json={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 200
    assert response.json()["messages"] == []
    assert fake_brevo.calls[0]["days"] == 30


async def test_truncated_flag_when_limit_reached(client, admin_user, fake_brevo, monkeypatch):
    monkeypatch.setattr(email_delivery_lookup, "MAX_EVENTS", 2)
    fake_brevo.state["events"] = [_event("requests", message_id=f"<m{i}>") for i in range(2)]
    response = await client.post(URL, json={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 200
    assert response.json()["truncated"] is True


async def test_unconfigured_provider_returns_503(client, admin_user, fake_brevo):
    fake_brevo.state["error"] = EmailProviderUnavailable("no key")
    response = await client.post(URL, json={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 503
    assert "isn't set up" in response.json()["detail"]


async def test_real_service_without_key_returns_503(client, admin_user, monkeypatch):
    monkeypatch.setattr(settings, "BREVO_API_KEY", "")
    response = await client.post(URL, json={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 503


@pytest.mark.parametrize(
    "status_code, phrase",
    [(401, "API key"), (403, "API key"), (500, "try again"), (None, "try again")],
)
async def test_provider_errors_return_502(client, admin_user, fake_brevo, status_code, phrase):
    fake_brevo.state["error"] = EmailProviderError(status_code)
    response = await client.post(URL, json={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 502
    assert phrase in response.json()["detail"]


def test_proxy_load_is_labelled_as_not_proof_of_reading():
    message = summarise_events([_event("requests"), _event("loadedByProxy")])[0]
    assert message.status_label == "Delivered"
    assert "not proof" in message.events[-1].label


def test_mask_email():
    from app.services.email_delivery_lookup import mask_email
    assert mask_email("shopper@example.com") == "s***@example.com"
    assert mask_email("nope") == "***"


async def test_lookup_log_masks_customer_address(client, admin_user, fake_brevo, caplog):
    import logging
    with caplog.at_level(logging.INFO):
        response = await client.post(URL, json={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 200
    assert CUSTOMER not in caplog.text
    assert "shopper%40example.com" not in caplog.text
    assert "s***@example.com" in caplog.text


def test_events_client_never_retries_and_follows_sending_host(monkeypatch):
    monkeypatch.setattr(settings, "BREVO_API_KEY", "test-key")
    service = EmailService()
    service.api_instance.api_client.configuration.host = "http://127.0.0.1:9/v3"
    api = service._events_api()
    assert api.api_client.rest_client.pool_manager.connection_pool_kw["retries"] is False
    assert api.api_client.configuration.host == "http://127.0.0.1:9/v3"
    assert service._events_api() is api  # built once
    # The sending client keeps its default retry behaviour.
    assert "retries" not in service.api_instance.api_client.rest_client.pool_manager.connection_pool_kw


async def test_get_is_not_allowed(client, admin_user, fake_brevo):
    """The address must travel in the body, never in the URL."""
    response = await client.get(URL, params={"email": CUSTOMER}, headers=admin_user["headers"])
    assert response.status_code == 405
    assert fake_brevo.calls == []
