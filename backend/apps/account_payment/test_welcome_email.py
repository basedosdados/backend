# -*- coding: utf-8 -*-
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.template.loader import render_to_string

from backend.apps.account_payment import webhooks


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


def _event(event_type, status="active", previous_status=None, sub_id="sub_1"):
    event = MagicMock(id="evt_1", type=event_type)
    event.data = {"object": {"id": sub_id, "status": status}}
    if previous_status is not None:
        event.data["previous_attributes"] = {"status": previous_status}
    return event


def _wc(event):
    return webhooks.WebhookContext(
        event=event,
        event_context=f"Webhook: {event.type} | Event ID: {event.id}",
        ctx=f"[Webhook: {event.type} | Event ID: {event.id}] ",
        customer_email="stripe@email.com",
    )


def _account():
    account = MagicMock(email="cliente@email.com")
    account.get_full_name.return_value = "Fulano da Silva"
    return account


class TestSubscriptionJustBecameActive:
    def test_created_active(self):
        assert webhooks.subscription_just_became_active(_event("customer.subscription.created"))

    def test_created_trialing_is_not_active(self):
        event = _event("customer.subscription.created", status="trialing")
        assert not webhooks.subscription_just_became_active(event)

    @pytest.mark.parametrize("previous", ["incomplete", "trialing"])
    def test_updated_to_active(self, previous):
        event = _event("customer.subscription.updated", previous_status=previous)
        assert webhooks.subscription_just_became_active(event)

    @pytest.mark.parametrize("previous", ["past_due", "unpaid", "paused", "active"])
    def test_recovery_is_not_a_new_subscription(self, previous):
        event = _event("customer.subscription.updated", previous_status=previous)
        assert not webhooks.subscription_just_became_active(event)

    def test_update_without_status_change(self):
        # Renewals and cancel_at_period_end changes don't touch the status.
        event = _event("customer.subscription.updated")
        assert not webhooks.subscription_just_became_active(event)

    def test_update_to_trialing(self):
        event = _event(
            "customer.subscription.updated", status="trialing", previous_status="incomplete"
        )
        assert not webhooks.subscription_just_became_active(event)


@patch.object(webhooks, "send_subscription_welcome_email", return_value=True)
class TestMaybeSendWelcomeEmail:
    @pytest.mark.parametrize("is_chat", [True, False])
    def test_sends_product_email(self, send, is_chat):
        event = _event("customer.subscription.updated", previous_status="trialing")
        with patch.object(webhooks, "subscription_product_is_chatbot", return_value=is_chat):
            webhooks.maybe_send_subscription_welcome_email(_wc(event), MagicMock(), _account())

        send.assert_called_once_with(
            email="cliente@email.com",
            name="Fulano da Silva",
            is_chatbot=is_chat,
            event_context=_wc(event).event_context,
        )

    @patch.object(webhooks, "subscription_product_is_chatbot", return_value=False)
    def test_without_account_uses_stripe_email(self, _, send):
        event = _event("customer.subscription.created")
        webhooks.maybe_send_subscription_welcome_email(_wc(event), None, None)

        assert send.call_args.kwargs["email"] == "stripe@email.com"
        assert send.call_args.kwargs["name"] == ""

    @patch.object(webhooks, "subscription_product_is_chatbot", return_value=False)
    def test_retried_event_sends_once(self, _, send):
        event = _event("customer.subscription.created")
        webhooks.maybe_send_subscription_welcome_email(_wc(event), None, _account())
        webhooks.maybe_send_subscription_welcome_email(_wc(event), None, _account())

        send.assert_called_once()

    @patch.object(webhooks, "subscription_product_is_chatbot", return_value=False)
    def test_failed_send_allows_retry(self, _, send):
        send.return_value = False
        event = _event("customer.subscription.created")
        webhooks.maybe_send_subscription_welcome_email(_wc(event), None, _account())
        webhooks.maybe_send_subscription_welcome_email(_wc(event), None, _account())

        assert send.call_count == 2

    @patch.object(webhooks, "subscription_product_is_chatbot", return_value=False)
    def test_each_subscription_gets_its_email(self, _, send):
        for sub_id in ("sub_1", "sub_2"):
            event = _event("customer.subscription.created", sub_id=sub_id)
            webhooks.maybe_send_subscription_welcome_email(_wc(event), None, _account())

        assert send.call_count == 2

    def test_not_active_does_not_send(self, send):
        event = _event("customer.subscription.created", status="trialing")
        webhooks.maybe_send_subscription_welcome_email(_wc(event), None, _account())

        send.assert_not_called()


class TestSendWelcomeEmail:
    @pytest.mark.parametrize(
        "is_chat,template,subject",
        [
            (True, "account/welcome_chatbot.html", "Boas-vindas ao Chatbot da BD!"),
            (False, "account/welcome_bd_pro.html", "Boas-vindas à BD Pro!"),
        ],
    )
    @patch.object(webhooks, "EmailMultiAlternatives")
    @patch.object(webhooks, "render_to_string", return_value="<html></html>")
    def test_uses_product_template(self, render, email_cls, is_chat, template, subject):
        assert webhooks.send_subscription_welcome_email("cliente@email.com", "Fulano", is_chat)

        assert render.call_args.args[0] == template
        assert email_cls.call_args.args[0] == subject
        assert email_cls.call_args.args[3] == ["cliente@email.com"]
        email_cls.return_value.send.assert_called_once()

    @patch.object(webhooks, "EmailMultiAlternatives")
    def test_send_error_is_swallowed(self, email_cls):
        email_cls.return_value.send.side_effect = Exception("smtp fora do ar")
        assert not webhooks.send_subscription_welcome_email("cliente@email.com", "", False)

    def test_without_email_does_not_send(self):
        assert not webhooks.send_subscription_welcome_email("", "Fulano", False)


class TestHandleSubscription:
    @patch.object(webhooks, "maybe_send_subscription_welcome_email")
    @patch.object(webhooks, "apply_active_subscription_entitlements")
    @patch.object(webhooks, "get_account_for_stripe_customer")
    @patch.object(webhooks, "get_subscription", return_value=None)
    def test_active_status_tries_welcome_email(self, _sub, _acc, entitlements, maybe_send):
        event = _event("customer.subscription.updated", previous_status="trialing")
        event.customer.email = "stripe@email.com"
        webhooks.handle_subscription(event)

        entitlements.assert_called_once()
        maybe_send.assert_called_once()

    @patch.object(webhooks, "maybe_send_subscription_welcome_email")
    @patch.object(
        webhooks, "apply_active_subscription_entitlements", side_effect=RuntimeError("google")
    )
    @patch.object(webhooks, "get_account_for_stripe_customer")
    @patch.object(webhooks, "get_subscription", return_value=None)
    def test_entitlement_failure_skips_email_until_retry(self, _s, _a, _e, maybe_send):
        event = _event("customer.subscription.created")
        event.customer.email = "stripe@email.com"
        with pytest.raises(RuntimeError):
            webhooks.handle_subscription(event)

        maybe_send.assert_not_called()


@pytest.mark.parametrize(
    "template", ["account/welcome_bd_pro.html", "account/welcome_chatbot.html"]
)
@pytest.mark.parametrize("name,greeting", [("Fulano", "Olá, Fulano!"), ("", "Olá!")])
def test_templates_render(template, name, greeting):
    content = render_to_string(template, {"name": name, "domain": "basedosdados.org"})
    assert greeting in content
    assert "suporte.bdpro@basedosdados.org" in content
    assert "{{" not in content
