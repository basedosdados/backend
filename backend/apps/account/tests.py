# -*- coding: utf-8 -*-
import json
from io import StringIO
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from django.contrib import admin, messages
from django.core.management import call_command
from django.test.client import Client
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from backend.apps.account.admin import AccountAdmin
from backend.apps.account.models import Account


@pytest.mark.django_db
def test_account_create():
    account = Account.objects.create(
        email="john.doe@email.com",
    )
    assert account.is_active is False


@pytest.mark.django_db
@patch("backend.apps.account.signals.EmailMultiAlternatives")
def test_activate_account_signal(mock: MagicMock):
    Account.objects.create(
        email="john.doe@email.com",
    )
    assert mock.call_args[0][0] == "Bem Vindo à Base dos Dados!"
    assert mock.call_args[0][3] == ["john.doe@email.com"]
    assert "activate-account" in mock.mock_calls[1][1][0]


@pytest.mark.django_db
@patch("backend.apps.account.signals.render_to_string")
def test_activate_account_confirmation(mock: MagicMock, client: Client):
    account = Account.objects.create(
        email="john.doe@email.com",
    )
    uid = mock.call_args[0][1]["uid"]
    token = mock.call_args[0][1]["token"]
    #
    url = reverse("activate", args=[uid, token])
    response = client.post(url)
    assert response.status_code == 200
    assert response.json() == {}
    #
    account.refresh_from_db()
    assert account.is_active


@pytest.mark.django_db
@patch("backend.apps.account.views.EmailMultiAlternatives")
def test_password_reset_request(mock: MagicMock, client: Client):
    account = Account.objects.create(
        email="john.doe@email.com",
    )
    uid = urlsafe_base64_encode(force_bytes(account.pk))
    #
    url = reverse("password_reset", args=[uid])
    response = client.post(url)
    assert response.status_code == 200
    assert response.json() == {}
    #
    assert mock.call_args[0][0] == "Base dos Dados: Redefinição de Senha"
    assert mock.call_args[0][3] == ["john.doe@email.com"]
    assert "password-recover" in mock.mock_calls[1][1][0]


@pytest.mark.django_db
@patch("backend.apps.account.views.render_to_string")
@patch("backend.apps.account.signals.render_to_string")
def test_password_reset_confirmation(mock_signal: MagicMock, mock_view: MagicMock, client: Client):
    # Create account
    account = Account.objects.create(
        email="john.doe@email.com",
    )
    password0 = account.password
    uid = mock_signal.call_args[0][1]["uid"]
    token = mock_signal.call_args[0][1]["token"]
    # Request password reset
    url = reverse("password_reset", args=[uid])
    response = client.post(url)
    uid = mock_view.call_args[0][1]["uid"]
    token = mock_view.call_args[0][1]["token"]
    # Execute password reset
    url = reverse("password_reset_confirm", args=[uid, token])
    response = client.post(url, data={"password": "12345678"}, content_type="application/json")
    assert response.status_code == 200
    assert response.json() == {}
    # Verify password reset
    account.refresh_from_db()
    password1 = account.password
    assert password0 != password1


@pytest.mark.django_db
def test_account_phone_normalization():
    account = Account.objects.create(
        email="phone.user@email.com",
        phone=" +55 11 99999-9999 ",
    )
    assert account.phone == "+5511999999999"


@pytest.mark.django_db
def test_account_phone_blank_becomes_null():
    account = Account.objects.create(
        email="blank.phone@email.com",
        phone="",
    )
    assert account.phone is None


@pytest.mark.django_db
def test_create_user_without_username():
    account = Account.objects.create_user(
        email="no.username@email.com",
        password="12345678",
        first_name="Jane",
        last_name="Doe",
    )
    assert account.email == "no.username@email.com"
    assert account.phone is None


MCP_API_KEY = "test-mcp-api-key"


@pytest.fixture
def mcp_subscriber(client: Client, settings):
    """POST an email to the MCP subscriber endpoint, with the right API key by default."""
    settings.MCP_API_KEY = MCP_API_KEY

    def post(body, api_key=MCP_API_KEY):
        return client.post(
            reverse("mcp_subscriber"),
            data=body if isinstance(body, str) else json.dumps(body),
            content_type="application/json",
            headers={} if api_key is None else {"X-API-Key": api_key},
        )

    with patch("backend.apps.account.signals.EmailMultiAlternatives"):
        yield post


@pytest.mark.django_db
@pytest.mark.parametrize("api_key", [None, "wrong-key"], ids=["missing", "wrong"])
def test_mcp_subscriber_requires_the_api_key(mcp_subscriber, api_key):
    response = mcp_subscriber({"email": "user@example.com"}, api_key=api_key)
    assert response.status_code == 401


@pytest.mark.django_db
def test_mcp_subscriber_refuses_everyone_when_no_api_key_is_configured(mcp_subscriber, settings):
    settings.MCP_API_KEY = None
    response = mcp_subscriber({"email": "user@example.com"}, api_key="")
    assert response.status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize("body", ["not json", {}, {"email": ""}, {"email": 1}])
def test_mcp_subscriber_requires_an_email(mcp_subscriber, body):
    assert mcp_subscriber(body).status_code == 400


@pytest.mark.django_db
def test_mcp_subscriber_matches_chatbot_access_by_gcp_email(mcp_subscriber):
    Account.objects.create(
        email="user@example.com", gcp_email="User.Data@example.org", has_chatbot_access=True
    )

    response = mcp_subscriber({"email": "user.data@EXAMPLE.org"})

    assert response.json() == {"is_subscriber": True}


@pytest.mark.django_db
def test_mcp_subscriber_matches_bd_pro_by_email(mcp_subscriber):
    Account.objects.create(email="user@example.com")

    with patch.object(Account, "is_subscriber", new_callable=PropertyMock) as is_pro:
        is_pro.return_value = True
        response = mcp_subscriber({"email": "USER@example.com"})

    assert response.json() == {"is_subscriber": True}


@pytest.mark.django_db
@pytest.mark.parametrize("email", ["user@example.com", "unknown@example.com"])
def test_mcp_subscriber_refuses_accounts_without_access(mcp_subscriber, email):
    Account.objects.create(email="user@example.com")

    response = mcp_subscriber({"email": email})

    assert response.json() == {"is_subscriber": False}


@pytest.mark.django_db
def test_mcp_subscriber_refuses_the_email_of_an_account_with_a_gcp_email(mcp_subscriber):
    # Only the GCP email is in the BD Pro Google Group, so BigQuery would refuse the
    # other address on BD Pro tables.
    Account.objects.create(
        email="user@example.com", gcp_email="user.data@example.org", has_chatbot_access=True
    )

    response = mcp_subscriber({"email": "user@example.com"})

    assert response.json() == {"is_subscriber": False}


@pytest.mark.django_db
def test_mcp_subscriber_matches_the_email_when_the_gcp_email_is_blank(mcp_subscriber):
    Account.objects.create(email="user@example.com", gcp_email="", has_chatbot_access=True)

    response = mcp_subscriber({"email": "user@example.com"})

    assert response.json() == {"is_subscriber": True}


@pytest.fixture
def save_in_admin():
    """Save an account through the Django admin, with the Google Group calls patched."""
    account_admin = AccountAdmin(Account, admin.site)
    request = MagicMock()

    with (
        patch("backend.apps.account.admin.add_user") as add_user,
        patch("backend.apps.account.admin.remove_user") as remove_user,
        patch.object(AccountAdmin, "message_user") as message_user,
    ):

        def save(account: Account, changed_data: list[str]):
            account_admin.save_model(
                request, account, MagicMock(changed_data=changed_data), change=True
            )

        save.add_user = add_user
        save.remove_user = remove_user
        save.message_user = message_user
        yield save


@pytest.mark.django_db
def test_admin_granting_chatbot_access_adds_the_google_account_to_the_group(save_in_admin):
    account = Account.objects.create(email="user@example.com", gcp_email="user@gmail.com")
    account.has_chatbot_access = True

    save_in_admin(account, ["has_chatbot_access"])

    save_in_admin.add_user.assert_called_once_with(
        "user@gmail.com", account=account, event_context="admin"
    )
    save_in_admin.remove_user.assert_not_called()


@pytest.mark.django_db
def test_admin_revoking_chatbot_access_removes_the_account_from_the_group(save_in_admin):
    account = Account.objects.create(email="user@example.com", has_chatbot_access=True)
    account.has_chatbot_access = False

    save_in_admin(account, ["has_chatbot_access"])

    save_in_admin.remove_user.assert_called_once_with("user@example.com", event_context="admin")
    save_in_admin.add_user.assert_not_called()


@pytest.mark.django_db
def test_admin_saves_that_keep_chatbot_access_leave_the_group_alone(save_in_admin):
    account = Account.objects.create(email="user@example.com", has_chatbot_access=True)
    account.first_name = "User"

    save_in_admin(account, ["first_name"])

    save_in_admin.add_user.assert_not_called()
    save_in_admin.remove_user.assert_not_called()


@pytest.mark.django_db
def test_admin_warns_when_the_google_group_fails_and_keeps_the_save(save_in_admin):
    save_in_admin.add_user.side_effect = RuntimeError("Google API down")
    account = Account.objects.create(email="user@example.com")
    account.has_chatbot_access = True

    save_in_admin(account, ["has_chatbot_access"])

    account.refresh_from_db()
    assert account.has_chatbot_access is True
    assert save_in_admin.message_user.call_args.kwargs["level"] == messages.WARNING


@pytest.mark.django_db
def test_backfill_adds_every_chatbot_user_to_the_group():
    chatbot = Account.objects.create(
        email="chatbot@example.com", gcp_email="chatbot@gmail.com", has_chatbot_access=True
    )
    Account.objects.create(email="free@example.com")

    with patch(
        "backend.apps.account.management.commands.add_chatbot_users_to_google_group.add_user"
    ) as add_user:
        call_command("add_chatbot_users_to_google_group", stdout=StringIO())

    add_user.assert_called_once_with(
        "chatbot@gmail.com", account=chatbot, event_context="backfill do chatbot"
    )


@pytest.mark.django_db
def test_backfill_dry_run_only_lists_the_emails():
    Account.objects.create(email="chatbot@example.com", has_chatbot_access=True)
    stdout = StringIO()

    with patch(
        "backend.apps.account.management.commands.add_chatbot_users_to_google_group.add_user"
    ) as add_user:
        call_command("add_chatbot_users_to_google_group", "--dry-run", stdout=stdout)

    add_user.assert_not_called()
    assert "chatbot@example.com" in stdout.getvalue()
