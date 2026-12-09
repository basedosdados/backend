# -*- coding: utf-8 -*-
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from backend.apps.account.models import Account
from backend.apps.account_payment.webhooks import (
    WebhookContext,
    _set_account_chatbot_access,
    remove_user,
)


@pytest.fixture
def service():
    """Patch the Google Directory API client used by the Google Group helpers."""
    with patch("backend.apps.account_payment.webhooks.get_service") as get_service:
        get_service.return_value = MagicMock()
        yield get_service.return_value


@pytest.mark.django_db
def test_remove_user_keeps_accounts_with_chatbot_access(service):
    Account.objects.create(email="user@example.com", has_chatbot_access=True)

    remove_user("user@example.com")

    service.members.return_value.delete.assert_not_called()


@pytest.mark.django_db
def test_remove_user_keeps_bd_pro_subscribers(service):
    Account.objects.create(email="user@example.com")

    with patch.object(Account, "is_subscriber", new_callable=PropertyMock, return_value=True):
        remove_user("user@example.com")

    service.members.return_value.delete.assert_not_called()


@pytest.mark.django_db
def test_remove_user_removes_accounts_without_access(service):
    Account.objects.create(email="user@example.com", gcp_email="user@gmail.com")

    remove_user("user@gmail.com")

    service.members.return_value.delete.assert_called_once_with(
        groupKey=None, memberKey="user@gmail.com"
    )


@pytest.fixture
def set_chatbot_access():
    """Grant or revoke chatbot access as the Stripe webhooks do, with the group calls patched."""
    wc = WebhookContext(
        event=MagicMock(), event_context="evt_test", ctx="[evt_test] ", customer_email=""
    )

    with (
        patch("backend.apps.account_payment.webhooks.add_user") as add_user,
        patch("backend.apps.account_payment.webhooks.remove_user") as remove_user,
    ):

        def set_access(account: Account, enabled: bool):
            _set_account_chatbot_access(account, enabled, wc, "test")

        set_access.add_user = add_user
        set_access.remove_user = remove_user
        yield set_access


@pytest.mark.django_db
def test_granting_chatbot_access_adds_the_google_account_to_the_group(set_chatbot_access):
    account = Account.objects.create(email="user@example.com", gcp_email="user@gmail.com")

    set_chatbot_access(account, True)

    account.refresh_from_db()
    assert account.has_chatbot_access is True
    set_chatbot_access.add_user.assert_called_once_with(
        "user@gmail.com", account=account, event_context="evt_test"
    )


@pytest.mark.django_db
def test_revoking_chatbot_access_removes_the_account_from_the_group(set_chatbot_access):
    account = Account.objects.create(email="user@example.com", has_chatbot_access=True)

    set_chatbot_access(account, False)

    account.refresh_from_db()
    assert account.has_chatbot_access is False
    set_chatbot_access.remove_user.assert_called_once_with(
        "user@example.com", event_context="evt_test"
    )


@pytest.mark.django_db
def test_admins_keep_chatbot_access_and_their_group_membership(set_chatbot_access):
    account = Account.objects.create(
        email="admin@example.com", has_chatbot_access=True, is_admin=True
    )

    set_chatbot_access(account, False)

    account.refresh_from_db()
    assert account.has_chatbot_access is True
    set_chatbot_access.remove_user.assert_not_called()
