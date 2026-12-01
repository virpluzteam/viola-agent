"""viola.notify: 24-hour window, template choice, 422, idempotency."""

from __future__ import annotations

import time

import pytest
import pytest_asyncio

from viola import notify
from viola.infra.redis import set_redis
from viola.infra.redis.guards import GuardUnavailableError
from viola.notify import store, window
from viola.notify.catalog import load_catalogue, map_key

NUMBER = "+85212345678"


# --- window ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("whatsapp:+85212345678", NUMBER),
        ("wa:+85212345678", NUMBER),
        ("85212345678", NUMBER),
        ("+852 1234 5678", NUMBER),
        ("123", None),
        ("", None),
    ],
)
def test_normalize_number(raw: str, expected: str | None) -> None:
    assert window.normalize_number(raw) == expected


async def test_window_closed_without_inbound() -> None:
    assert await window.window_open(NUMBER) is False


async def test_window_open_after_inbound_any_format() -> None:
    await window.record_inbound("whatsapp:+85212345678")
    assert await window.window_open("wa:+85212345678") is True
    assert await window.window_open("+85299999999") is False


async def test_window_closes_after_24_hours() -> None:
    now = time.time()
    await window.record_inbound(NUMBER, now=now - 24 * 3600 + 3600)
    assert await window.window_open(NUMBER, now=now) is True
    assert await window.window_open(NUMBER, now=now + 3600) is False


@pytest_asyncio.fixture
async def fake_redis():
    fakeredis = pytest.importorskip("fakeredis")
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    set_redis(client)
    yield client
    await client.aclose()


async def test_window_in_redis_has_24h_ttl(fake_redis) -> None:
    await window.record_inbound(NUMBER)
    keys = [k async for k in fake_redis.scan_iter("*last_inbound*")]
    assert len(keys) == 1 and keys[0].endswith(f"last_inbound:{NUMBER}")
    assert 24 * 3600 - 5 <= await fake_redis.ttl(keys[0]) <= 24 * 3600
    assert await window.window_open(NUMBER) is True


class _BrokenRedis:
    async def set(self, *_a, **_kw):
        raise ConnectionError("down")

    async def get(self, *_a, **_kw):
        raise ConnectionError("down")


async def test_window_refuses_on_redis_error_in_production(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    set_redis(_BrokenRedis())
    with pytest.raises(GuardUnavailableError):
        await window.record_inbound(NUMBER)
    with pytest.raises(GuardUnavailableError):
        await window.window_open(NUMBER)


async def test_window_reads_closed_on_redis_error_in_development() -> None:
    set_redis(_BrokenRedis())
    await window.record_inbound(NUMBER)  # logged, not raised
    assert await window.window_open(NUMBER) is False


# --- catalogue ---------------------------------------------------------------


def test_packaged_catalogue_has_generic_templates_with_fixed_text() -> None:
    catalogue = load_catalogue()
    assert {"welcome_message", "reminder", "follow_up", "generic_notification"} <= set(catalogue)
    for template in catalogue.values():
        assert set(template.locales) == {"en", "zh_HK"}
        for loc in template.locales.values():
            fixed = window_text = loc.body
            for index in template.variable_indexes():
                assert f"{{{{{index}}}}}" in loc.body
                fixed = fixed.replace(f"{{{{{index}}}}}", "")
            assert len(fixed.strip()) >= 15, window_text
            assert not loc.body.startswith("{{") and not loc.body.endswith("}}")


def test_catalogue_override_in_data_dir(notify_env) -> None:
    (notify_env / "templates.yaml").write_text(
        "templates:\n  - template_id: custom\n    locales:\n"
        "      en: { friendly_name: custom_en, body: 'Hello there, {{1}} is ready.' }\n"
        "    variables: [ { index: '1', name: thing } ]\n",
        encoding="utf-8",
    )
    assert set(load_catalogue()) == {"custom"}


# --- send: window rule ------------------------------------------------------


async def test_inside_window_sends_text(twilio) -> None:
    await window.record_inbound(NUMBER)
    result = await notify.send(
        NUMBER, template_id="reminder", variables={"1": "call"}, fallback_text="Call at 3pm",
        idempotency_key="k1",
    )
    assert result.status == notify.SENT and result.http_status == 200
    assert result.mode == "text"
    assert twilio.texts == [(f"whatsapp:{NUMBER}", "Call at 3pm")]
    assert twilio.templates == []
    assert result.message_sids == ["SM1"]


async def test_outside_window_sends_approved_template(twilio, approved_templates) -> None:
    result = await notify.send(
        NUMBER, template_id="reminder", variables={"reminder_text": "call\nat 3pm"},
        fallback_text="Call at 3pm", idempotency_key="k1",
    )
    assert result.status == notify.SENT
    assert result.mode == "template"
    assert result.content_sid == approved_templates["reminder:en"]["sid"]
    assert twilio.templates == [
        (approved_templates["reminder:en"]["sid"], {"1": "call at 3pm"}, f"whatsapp:{NUMBER}")
    ]
    assert twilio.texts == []
    assert result.rendered == "Reminder: call at 3pm. Reply to this message if you have any questions."


async def test_outside_window_falls_back_to_english_template(twilio, approved_templates) -> None:
    result = await notify.send(
        NUMBER, template_id="reminder", variables={"1": "x"}, locale="zh_HK",
        idempotency_key="k1",
    )
    assert result.status == notify.SENT and result.locale == "en"


async def test_outside_window_without_template_is_422(twilio) -> None:
    result = await notify.send(NUMBER, fallback_text="hello", idempotency_key="k1")
    assert result.status == notify.TEMPLATE_REQUIRED and result.http_status == 422
    assert "window is closed" in (result.reason or "")
    assert twilio.calls == 0


@pytest.mark.parametrize("template_id", ["follow_up", "generic_notification"])
async def test_outside_window_unapproved_template_is_422(
    twilio, approved_templates, template_id
) -> None:
    result = await notify.send(
        NUMBER, template_id=template_id, variables={"1": "a", "2": "b"}, fallback_text="hi",
        idempotency_key="k1",
    )
    assert result.status == notify.TEMPLATE_REQUIRED
    assert twilio.calls == 0
    expected = "rejected" if template_id == "follow_up" else "templates sync"
    assert expected in (result.reason or "")


async def test_twilio_failure_is_502(twilio) -> None:
    await window.record_inbound(NUMBER)
    twilio.fail = True
    result = await notify.send(NUMBER, fallback_text="hi", idempotency_key="k1")
    assert result.status == notify.TWILIO_ERROR and result.http_status == 502
    assert store.get("k1").status == store.FAILED


@pytest.mark.parametrize(
    "kwargs",
    [
        {"to": NUMBER, "fallback_text": "hi", "idempotency_key": ""},
        {"to": "nope", "fallback_text": "hi", "idempotency_key": "k"},
        {"to": NUMBER, "idempotency_key": "k"},
        {"to": NUMBER, "template_id": "missing", "idempotency_key": "k"},
        {"to": NUMBER, "template_id": "follow_up", "variables": {"1": "a"}, "idempotency_key": "k"},
    ],
)
async def test_bad_requests_raise(twilio, kwargs) -> None:
    with pytest.raises(notify.NotifyRequestError):
        await notify.send(**kwargs)
    assert twilio.calls == 0


# --- idempotency ------------------------------------------------------------


async def test_same_key_returns_first_result_without_second_send(twilio) -> None:
    await window.record_inbound(NUMBER)
    first = await notify.send(NUMBER, fallback_text="hi", idempotency_key="same")
    second = await notify.send(NUMBER, fallback_text="hi", idempotency_key="same")
    assert twilio.calls == 1
    assert second.status == notify.SENT and second.replayed is True
    assert second.message_sids == first.message_sids
    record = store.get("same")
    assert record.status == store.SENT and record.message_sids == first.message_sids


async def test_same_key_different_body_is_409(twilio) -> None:
    await window.record_inbound(NUMBER)
    await notify.send(NUMBER, fallback_text="hi", idempotency_key="same")
    result = await notify.send(NUMBER, fallback_text="different", idempotency_key="same")
    assert result.status == notify.CONFLICT and result.http_status == 409
    assert twilio.calls == 1


async def test_key_in_flight_is_409_in_progress(twilio) -> None:
    from viola.notify.service import _body_hash

    store.claim("busy", _body_hash(NUMBER, None, None, "en", "hi"))
    result = await notify.send(NUMBER, fallback_text="hi", idempotency_key="busy")
    assert result.status == notify.IN_PROGRESS
    assert result.http_status == 409
    assert twilio.calls == 0


async def test_failed_send_can_be_retried_with_same_key(twilio) -> None:
    first = await notify.send(NUMBER, fallback_text="hi", idempotency_key="k")
    assert first.status == notify.TEMPLATE_REQUIRED
    await window.record_inbound(NUMBER)
    second = await notify.send(NUMBER, fallback_text="hi", idempotency_key="k")
    assert second.status == notify.SENT and not second.replayed
    third = await notify.send(NUMBER, fallback_text="hi", idempotency_key="k")
    assert third.replayed and twilio.calls == 1


async def test_keys_expire_after_7_days(twilio, monkeypatch) -> None:
    await window.record_inbound(NUMBER)
    await notify.send(NUMBER, fallback_text="hi", idempotency_key="old")
    assert twilio.calls == 1

    eight_days = time.time() + 8 * 24 * 3600
    monkeypatch.setattr(store.time, "time", lambda: eight_days)
    store.purge_expired()
    assert store.get("old") is None

    monkeypatch.setattr(window.time, "time", lambda: eight_days)
    await window.record_inbound(NUMBER)
    again = await notify.send(NUMBER, fallback_text="hi", idempotency_key="old")
    assert again.status == notify.SENT and not again.replayed
    assert twilio.calls == 2


async def test_key_kept_within_7_days(twilio) -> None:
    await window.record_inbound(NUMBER)
    await notify.send(NUMBER, fallback_text="hi", idempotency_key="k")
    assert store.purge_expired(time.time() + 6 * 24 * 3600) == 0
    assert store.get("k") is not None


async def test_idempotency_db_lives_in_data_dir(twilio, notify_env) -> None:
    await notify.send(NUMBER, fallback_text="hi", idempotency_key="k")
    assert (notify_env / "viola.db").is_file()


def test_map_key_format() -> None:
    assert map_key("reminder", "zh_HK") == "reminder:zh_HK"
