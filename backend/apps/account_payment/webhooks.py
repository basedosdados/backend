# -*- coding: utf-8 -*-
from __future__ import annotations

from functools import wraps
from typing import NamedTuple

import stripe
from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.template.loader import render_to_string
from djstripe import webhooks
from djstripe.models import Event
from djstripe.models import Price as DJStripePrice
from djstripe.models import Subscription as DJStripeSubscription
from google.auth.exceptions import RefreshError
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from loguru import logger
from stripe import Customer as StripeCustomer
from stripe import PaymentMethod as StripePaymentMethod

import backend.apps.account_payment.reactivation as reactivation
from backend.apps.account.models import Account, Subscription
from backend.apps.account_payment.regional_pricing import (
    country_to_region,
    resolve_regional_price_id,
)
from backend.apps.account_payment.trials import (
    account_eligible_for_bdpro_stripe_trial,
    account_eligible_for_chatbot_stripe_trial,
    account_has_active_chatbot_stripe_subscription,
    djstripe_subscription_is_chatbot,
)
from backend.custom.client import send_discord_message as send
from backend.custom.environment import get_backend_url, get_frontend_url, is_dev, is_stg

logger = logger.bind(module="payment")

# HTTP statuses from the Google API worth a Stripe retry: credentials/permission
# problems that get fixed by a person, rate limits and server errors.
RETRYABLE_GOOGLE_STATUSES = frozenset({401, 403, 429})


def with_stripe_event_context(handler):
    """Attach the Stripe event to every log line written while handling it.

    The fields land under `record.extra` in the JSON logs, so in Grafana:
    `{app="api-prod"} | json | record_extra_stripe_event_id="evt_..."`.
    """

    @wraps(handler)
    def wrapper(event: Event, **kwargs):
        obj = (event.data or {}).get("object") or {}
        customer = getattr(event, "customer", None)
        with logger.contextualize(
            stripe_event_id=event.id,
            stripe_event_type=event.type,
            stripe_object_id=obj.get("id", ""),
            stripe_status=obj.get("status", ""),
            stripe_customer_id=getattr(customer, "id", "") or "",
            customer_email=getattr(customer, "email", "") or "",
        ):
            return handler(event, **kwargs)

    return wrapper


def is_retryable_google_error(error: Exception) -> bool:
    """Whether a Google Group failure should make Stripe resend the webhook."""
    if isinstance(error, HttpError):
        status = int(getattr(error.resp, "status", 0) or 0)
        return status in RETRYABLE_GOOGLE_STATUSES or status >= 500
    return True


def log_google_group(action: str, result: str, email: str, message: str, level: str = "INFO"):
    """Log a Google Group operation with filterable fields.

    Grafana: `| json | record_extra_google_group_result="error"`.
    """
    logger.bind(
        google_group_action=action,
        google_group_result=result,
        google_group_email=email,
    ).log(level, message)


GOOGLE_CREDENTIALS_ALERT_KEY = "google_group:credentials_alert"
GOOGLE_CREDENTIALS_ALERT_INTERVAL = 60 * 60


def alert_google_credentials(error: Exception, ctx: str = "") -> None:
    """Report an invalid service account key or domain-wide delegation.

    Stripe retries each failed webhook for days, so the Discord alert goes out
    at most once per `GOOGLE_CREDENTIALS_ALERT_INTERVAL`. The error is always
    logged.
    """
    if cache.add(GOOGLE_CREDENTIALS_ALERT_KEY, True, GOOGLE_CREDENTIALS_ALERT_INTERVAL):
        send(
            "Credencial do Google Groups inválida (chave da service account ou delegação "
            f"domain-wide). Ninguém está sendo adicionado ou removido do BD Pro. Erro: {error}"
        )
    logger.bind(google_group_result="credential_error").error(
        f"{ctx}Credencial do Google inválida: {error}"
    )


def _normalize_plus(email: str) -> str:
    """Normalize an email address for comparison and lookup.

    Trims whitespace, lowercases the address, and strips a `+alias` suffix
    from the local part (e.g. `user+test@example.com` -> `user@example.com`)
    so addresses with plus-aliasing still match the canonical account email.

    Args:
        email: Raw email address to normalize.

    Returns:
        The normalized email address.
    """
    email = email.strip().lower()
    local, _, domain = email.partition("@")
    if "+" in local:
        local = local.split("+", 1)[0]
    return f"{local}@{domain}"


def get_subscription(event: Event, event_context: str = None) -> Subscription | None:
    """Get (or lazily create) the internal Subscription mirroring a Stripe event.

    Looks up the DJStripeSubscription referenced by the event, then returns
    the internal `Subscription` model that mirrors it, creating it on first
    use if the Stripe customer has a known subscriber account.

    Args:
        event: Stripe webhook event whose `data.object.id` identifies the
            underlying Stripe subscription.
        event_context: Human-readable context prefixed to log messages.

    Returns:
        The internal `Subscription` instance, or `None` if the event has no
        subscription id, the DJStripeSubscription doesn't exist yet, or the
        Stripe customer has no associated subscriber account.
    """
    ctx = f"[{event_context}] " if event_context else ""
    subscription_id = event.data.get("object", {}).get("id")
    if not subscription_id:
        return None

    logger.info(f"{ctx}Procurando inscrição interna do cliente {event.customer.email}")

    try:
        subscription = DJStripeSubscription.objects.get(id=subscription_id)
    except DJStripeSubscription.DoesNotExist:
        return None

    internal_subscription = Subscription.objects.filter(subscription=subscription).first()

    if internal_subscription:
        logger.info(f"{ctx}Retornando inscrição interna do cliente {event.customer.email}")
        return internal_subscription
    else:
        if getattr(event.customer, "subscriber", None):
            logger.info(f"{ctx}Criando inscrição interna do cliente {event.customer.email}")
            return Subscription.objects.create(
                subscription=subscription,
                admin=event.customer.subscriber,
            )


def get_product_slug(subscription_model=None, event=None, event_context: str = None) -> str:
    """Resolve the Stripe product `code` metadata for a subscription.

    Walks from an internal `Subscription` (or, failing that, from the
    event's underlying DJStripeSubscription) through its plan/price to the
    Stripe Product, returning the `code` value from the product's metadata.
    Used to distinguish products (e.g. "chatbot" vs "bd_pro") for
    entitlement routing.

    Args:
        subscription_model: Internal `Subscription` instance to resolve the
            product from, if available.
        event: Stripe webhook event to fall back to when `subscription_model`
            has no linked DJStripeSubscription.
        event_context: Human-readable context prefixed to log messages.

    Returns:
        The product's `code` metadata value, or `""` if it can't be resolved.
    """
    ctx = f"[{event_context}] " if event_context else ""
    try:
        djstripe_sub = None
        if subscription_model and getattr(subscription_model, "subscription", None):
            djstripe_sub = subscription_model.subscription
        elif event:
            sub_id = event.data.get("object", {}).get("id")
            if sub_id:
                djstripe_sub = DJStripeSubscription.objects.filter(id=sub_id).first()

        if djstripe_sub:
            if getattr(djstripe_sub, "plan", None) and getattr(djstripe_sub.plan, "product", None):
                return djstripe_sub.plan.product.metadata.get("code", "")
            elif hasattr(djstripe_sub, "items") and djstripe_sub.items.first():
                item = djstripe_sub.items.first()
                if getattr(item, "price", None) and getattr(item.price, "product", None):
                    return item.price.product.metadata.get("code", "")
    except Exception as e:
        logger.error(f"{ctx}Erro ao recuperar product slug da assinatura: {e}")
    return ""


class WebhookContext(NamedTuple):
    """Common context validated once per Stripe event.

    Bundles the event, a human-readable description, the formatted log
    prefix, and the customer's email so handlers don't need to re-derive or
    re-validate them.

    Attributes:
        event: The Stripe webhook event being processed.
        event_context: Human-readable description of the event (type + id).
        ctx: `event_context` formatted as a log-line prefix, e.g. `"[...] "`.
        customer_email: The Stripe customer's email address.
    """

    event: Event
    event_context: str
    ctx: str
    customer_email: str


def require_webhook_customer_context(
    event: Event,
    *,
    log_if_invalid: bool = False,
) -> WebhookContext | None:
    """Validate that an event has a Stripe customer with an email.

    Centralizes the customer/email guard that every subscription handler
    needs before doing any work, and builds the shared `WebhookContext` used
    for logging and entitlement routing.

    Args:
        event: The Stripe webhook event to validate.
        log_if_invalid: Whether to emit a warning log when the customer or
            email is missing.

    Returns:
        A populated `WebhookContext`, or `None` if the event has no customer
        or the customer has no email.
    """
    customer = getattr(event, "customer", None)
    email = getattr(customer, "email", None) if customer else None
    if not customer or not email:
        if log_if_invalid:
            logger.warning(f"Webhook {event.type} abortado: cliente ou e-mail ausente.")
        return None
    event_context = f"Webhook: {event.type} | Event ID: {event.id}"
    ctx = f"[{event_context}] "
    return WebhookContext(
        event=event,
        event_context=event_context,
        ctx=ctx,
        customer_email=email,
    )


def get_account_for_stripe_customer(event: Event) -> Account | None:
    """Look up the internal Account matching an event's Stripe customer.

    Prefers the dj-stripe link (`customer.subscriber`), which survives email
    changes on either side. Falls back to a case-insensitive email match.

    Args:
        event: Stripe webhook event whose customer identifies the account.

    Returns:
        The matching `Account`, or `None` if none is found.
    """
    customer = event.customer
    account = getattr(customer, "subscriber", None)
    if account:
        return account
    return Account.objects.filter(email__iexact=(customer.email or "").strip()).first()


def subscription_product_is_chatbot(
    subscription: Subscription | None,
    event: Event,
    event_context: str,
) -> bool:
    """Check whether a subscription's product is the chatbot product.

    Args:
        subscription: Internal `Subscription` instance, if available.
        event: Stripe webhook event to fall back to for product resolution.
        event_context: Human-readable context prefixed to log messages.

    Returns:
        `True` if the resolved product slug is exactly `"chatbot"`.
    """
    return get_product_slug(subscription, event, event_context=event_context) == "chatbot"


def _djstripe_subscription_is_chatbot(dj_sub: DJStripeSubscription) -> bool:
    return djstripe_subscription_is_chatbot(dj_sub)


def _account_has_other_active_chatbot_subscription(
    account: Account,
    exclude_stripe_subscription_id: str | None,
) -> bool:
    """True if the customer still has another active/trialing Stripe sub for the chatbot product."""
    return account_has_active_chatbot_stripe_subscription(
        account,
        exclude_stripe_subscription_id=exclude_stripe_subscription_id,
    )


def _account_has_active_non_chatbot_subscription(account: Account) -> bool:
    """Check if an account has an active/trialing non-chatbot subscription.

    Used by `remove_user` to decide whether an account should keep its
    Google Group membership: chatbot subscriptions don't grant Google Group
    access, so only non-chatbot (e.g. bd_pro) subscriptions should block
    removal.

    Args:
        account: The account whose Stripe subscriptions to check.

    Returns:
        `True` if at least one active/trialing non-chatbot subscription
        exists for the account's Stripe customer.
    """
    qs = DJStripeSubscription.objects.filter(
        customer__subscriber=account,
        status__in=["active", "trialing"],
    )
    return any(not _djstripe_subscription_is_chatbot(s) for s in qs.iterator(chunk_size=20))


def _price_is_chatbot(price_id: str) -> bool | None:
    """Check whether a Stripe Price belongs to the chatbot product.

    Args:
        price_id: Stripe price id (or dj-stripe internal id, as a fallback)
            to look up.

    Returns:
        `True`/`False` depending on whether the price's product `code`
        metadata contains `"chatbot"`, or `None` if the price (or its
        product) can't be found.
    """
    price = (
        DJStripePrice.objects.filter(id=price_id).first()
        or DJStripePrice.objects.filter(djstripe_id=price_id).first()
    )
    if not price or not getattr(price, "product", None):
        return None
    return "chatbot" in price.product.metadata.get("code", "").lower()


def _customer_has_active_subscription_of_type(customer, is_chatbot: bool) -> bool:
    """Check if a Stripe customer already has an active sub of a given type.

    Used by `setup_intent_succeeded` to avoid creating a duplicate
    subscription for the same product type (chatbot or bd_pro) while still
    allowing the customer to hold one of each.

    Args:
        customer: The dj-stripe `Customer` instance to check.
        is_chatbot: Whether to match chatbot subscriptions (`True`) or
            non-chatbot subscriptions (`False`).

    Returns:
        `True` if an active/trialing subscription of the requested type
        already exists for the customer.
    """
    qs = DJStripeSubscription.objects.filter(
        customer=customer,
        status__in=["active", "trialing"],
    )
    return any(
        _djstripe_subscription_is_chatbot(s) == is_chatbot for s in qs.iterator(chunk_size=20)
    )


def _set_account_chatbot_access(
    account: Account,
    enabled: bool,
    wc: WebhookContext,
    log_message: str,
) -> None:
    """Grant or revoke an account's chatbot access, protecting admins.

    Admin accounts are never automatically stripped of chatbot access by a
    webhook; a revocation attempt for an admin is logged and skipped.

    Args:
        account: The account to update.
        enabled: `True` to grant chatbot access, `False` to revoke it.
        wc: Context for the originating webhook event, used for logging.
        log_message: Message to log when the change is applied.
    """
    try:
        if not enabled and account.is_admin:
            logger.warning(
                f"{wc.ctx}Bloqueado: {account.email} é admin. Acesso ao chatbot não removido."
            )
            return
        logger.info(f"{wc.ctx}{log_message}")
        account.has_chatbot_access = enabled
        account.save(update_fields=["has_chatbot_access"])
    except Exception as e:
        logger.error(f"{wc.ctx}{e}")


def get_credentials(scopes: list[str] = None, impersonate: str = None):
    """Build Google service-account credentials.

    Args:
        scopes: OAuth scopes to request, if any.
        impersonate: Subject (user email) to impersonate via domain-wide
            delegation, if any.

    Returns:
        A `google.oauth2.service_account.Credentials` instance.
    """
    cred = Credentials.from_service_account_file(
        settings.GOOGLE_APPLICATION_CREDENTIALS,
    )
    if scopes:
        cred = cred.with_scopes(scopes)
    if impersonate:
        cred = cred.with_subject(impersonate)
    return cred


def get_service() -> Resource:
    """Build an authenticated Google Workspace Directory API client.

    Returns:
        A `Resource` for the `admin` `directory_v1` API, scoped and
        impersonating the subject configured in settings.
    """
    credentials = get_credentials(
        settings.GOOGLE_DIRECTORY_SCOPES,
        settings.GOOGLE_DIRECTORY_SUBJECT,
    )
    return build("admin", "directory_v1", credentials=credentials)


def add_user(
    email: str,
    account: Account = None,
    group_key: str = None,
    role: str = "MEMBER",
    event_context: str = None,
):
    """Add a user to the Google Group used to gate BD Pro access.

    In dev/staging environments, only admin accounts are actually added, to
    avoid polluting the real Google Group from test events.

    Args:
        email: Email address to add to the group; normalized before use.
        account: Account associated with `email`, if already known. If not
            given, it's looked up by `email` (with +alias normalization)
            when running in dev/staging.
        group_key: Google Group key to add the member to. Defaults to
            `settings.GOOGLE_DIRECTORY_GROUP_KEY`.
        role: Google Group member role to assign.
        event_context: Human-readable context prefixed to log messages.

    Raises:
        HttpError: If the Google API call fails for a reason other than the
            member already existing (HTTP 409).
    """
    ctx = f"[{event_context}] " if event_context else ""
    if is_dev() or is_stg():
        if account is None:
            normalized_email = _normalize_plus(email)
            account = Account.objects.filter(
                Q(email__iexact=email) | Q(email__iexact=normalized_email)
            ).first()

        if not (account and account.is_admin):
            log_google_group(
                "add",
                "skipped_env",
                email,
                f"{ctx}Ignorando adição do usuário '{email}' "
                "em ambiente de dev/staging pois não é admin.",
            )
            return

    if not group_key:
        group_key = settings.GOOGLE_DIRECTORY_GROUP_KEY
    email = _normalize_plus(email)
    try:
        service = get_service()
        service.members().insert(
            groupKey=group_key,
            body={"email": email, "role": role},
        ).execute()
    except RefreshError as e:
        alert_google_credentials(e, ctx)
        raise
    except HttpError as e:
        if e.resp.status == 409:
            log_google_group(
                "add", "already_member", email, f"{ctx}{email} já está no Google Group"
            )
            return
        send(f"Verifique o erro ao adicionar '{email}' ao Google Groups: {e}")
        log_google_group(
            "add", "error", email, f"{ctx}Erro ao adicionar {email} ao Google Group: {e}", "ERROR"
        )
        raise
    log_google_group("add", "added", email, f"{ctx}{email} adicionado ao Google Group")


def remove_user(email: str, group_key: str = None, event_context: str = None) -> None:
    """Remove a user from the Google Group used to gate BD Pro access.

    Never removes anyone in dev/staging environments: they may point at the
    real Google Group, and `add_user` only adds admins there anyway, who are
    never removed. Refuses to remove admin accounts, and refuses to remove any account that
    still has an active subscriber flag or an active non-chatbot
    subscription (chatbot subscriptions don't grant Google Group access, so
    they don't block removal here).

    Args:
        email: Email address to remove; matched against the account's email
            or gcp_email (raw and +alias-normalized).
        group_key: Google Group key to remove the member from. Defaults to
            `settings.GOOGLE_DIRECTORY_GROUP_KEY`.
        event_context: Human-readable context prefixed to log messages.

    Raises:
        HttpError: If the Google API call fails for a reason other than the
            member not being found (HTTP 404/400).
        Exception: Any other unexpected error during removal.
    """
    ctx = f"[{event_context}] " if event_context else ""
    if not email or "@" not in email:
        log_google_group(
            "remove", "invalid_email", str(email), f"{ctx}E-mail inválido: {email!r}", "ERROR"
        )
        return

    if is_dev() or is_stg():
        log_google_group(
            "remove",
            "skipped_env",
            _normalize_plus(email),
            f"{ctx}Ignorando remoção do usuário '{email}' em ambiente de dev/staging.",
        )
        return

    raw_email = email.strip().lower()
    base_email = _normalize_plus(raw_email)

    user = Account.objects.filter(
        Q(email__iexact=raw_email)
        | Q(email__iexact=base_email)
        | Q(gcp_email__iexact=raw_email)
        | Q(gcp_email__iexact=base_email)
    ).first()

    if not user:
        logger.warning(
            f"{ctx}Usuário {raw_email} não encontrado no banco. "
            "Tentando remoção direta do Google Group."
        )

    if user:
        if user.is_admin:
            log_google_group(
                "remove",
                "blocked_admin",
                base_email,
                f"{ctx}Bloqueado: {raw_email} é admin. Não removido do Google Group.",
                "WARNING",
            )
            return

        has_active_sub = getattr(
            user, "is_subscriber", False
        ) or _account_has_active_non_chatbot_subscription(user)

        if has_active_sub:
            log_google_group(
                "remove",
                "blocked_active_subscription",
                base_email,
                f"{ctx}Bloqueado: {raw_email} possui uma assinatura ativa. "
                "Não removido do Google Group.",
                "WARNING",
            )
            return

    group_key = group_key or settings.GOOGLE_DIRECTORY_GROUP_KEY

    try:
        service = get_service()
        service.members().delete(
            groupKey=group_key,
            memberKey=base_email,
        ).execute()
    except RefreshError as e:
        alert_google_credentials(e, ctx)
        raise
    except HttpError as e:
        try:
            status_code = int(getattr(e.resp, "status", None) or 0)
        except Exception:
            status_code = 0

        if status_code == 404 or status_code == 400:
            log_google_group(
                "remove",
                "not_member",
                base_email,
                f"{ctx}{base_email} não está no Google Group (já removido ou chave inválida)",
                "WARNING",
            )
            return

        send(f"Verifique o erro ao remover '{base_email}' do Google Groups: {e}")
        log_google_group(
            "remove",
            "error",
            base_email,
            f"{ctx}Erro ao remover {base_email} do Google Group: {e}",
            "ERROR",
        )
        raise
    except Exception as e:
        logger.exception(f"{ctx}Erro inesperado ao remover {base_email} do Google Groups: {e}")
        raise
    log_google_group("remove", "removed", base_email, f"{ctx}{base_email} removido do Google Group")


def chatbot_trial_just_ended(event: Event) -> bool:
    """True if the subscription ended while it was still in trial."""
    data = event.data or {}
    previous_status = (data.get("previous_attributes") or {}).get("status")
    if previous_status == "trialing":
        return True

    obj = data.get("object") or {}
    trial_end = obj.get("trial_end")
    ended_at = obj.get("canceled_at") or obj.get("ended_at")
    if not trial_end or not ended_at:
        return False
    return int(ended_at) <= int(trial_end) + 3600


def maybe_send_chatbot_trial_ended_email(
    wc: WebhookContext,
    subscription: Subscription | None,
    account: Account | None,
    *,
    had_chatbot_access: bool,
) -> None:
    """Send the trial-ended email if chatbot access was just revoked for a trial."""
    if not account or not chatbot_trial_just_ended(wc.event):
        return
    if not had_chatbot_access or account.has_chatbot_access:
        return
    if not subscription_product_is_chatbot(subscription, wc.event, wc.event_context):
        return
    send_chatbot_trial_ended_email(account, event_context=wc.event_context)


def send_chatbot_trial_ended_email(account: Account, event_context: str = None) -> None:
    """Send the "your chatbot trial ended" email.

    Best-effort: logs and swallows any error instead of failing the webhook,
    since the entitlement revocation that triggers this must still succeed
    even if the email can't be sent.

    Args:
        account: The account whose chatbot trial just ended.
        event_context: Human-readable context prefixed to log messages.
    """
    ctx = f"[{event_context}] " if event_context else ""
    if not account or not account.email:
        return
    try:
        content = render_to_string(
            "account/end_trial_chatbot.html",
            {
                "name": account.get_full_name(),
                "domain": get_frontend_url(),
            },
        )
        msg = EmailMultiAlternatives(
            "Seu período de teste do chatbot chegou ao fim. Vamos continuar?",
            "",
            settings.EMAIL_HOST_USER,
            [account.email],
        )
        msg.attach_alternative(content, "text/html")
        msg.send()
        logger.info(f"{ctx}E-mail de fim de trial do chatbot enviado para {account.email}")
    except Exception as e:
        logger.error(
            f"{ctx}Erro ao enviar e-mail de fim de trial do chatbot para {account.email}: {e}"
        )


# Previous statuses from which reaching `active` means the person just
# subscribed: the checkout payment cleared or the trial was paid. Others
# (past_due, unpaid, paused) are recoveries of an existing subscription.
WELCOME_EMAIL_FROM_STATUSES = frozenset({"incomplete", "trialing"})
# Stripe retries an event for up to 3 days; the key stops a duplicate email.
WELCOME_EMAIL_DEDUP_TTL = 60 * 60 * 24 * 3

WELCOME_EMAILS = {
    True: (
        "account/welcome_chatbot.html",
        "Boas-vindas ao Chatbot da BD!",
    ),
    False: (
        "account/welcome_bd_pro.html",
        "Boas-vindas à BD Pro!",
    ),
}


def subscription_just_became_active(event: Event) -> bool:
    """True if the event is the moment a subscription started being paid.

    That is a `customer.subscription.created` already `active`, or an update
    from `incomplete` (checkout) or `trialing` (trial converted) to `active`.
    Renewals and other updates of an active subscription don't count.
    """
    data = event.data or {}
    if (data.get("object") or {}).get("status") != "active":
        return False
    if event.type == "customer.subscription.created":
        return True
    previous_status = (data.get("previous_attributes") or {}).get("status")
    return previous_status in WELCOME_EMAIL_FROM_STATUSES


def maybe_send_subscription_welcome_email(
    wc: WebhookContext,
    subscription: Subscription | None,
    account: Account | None,
) -> None:
    """Send the product's welcome email when a subscription becomes active."""
    if not subscription_just_became_active(wc.event):
        return

    stripe_subscription_id = (wc.event.data.get("object") or {}).get("id")
    dedup_key = f"welcome_email:{stripe_subscription_id}"
    if not cache.add(dedup_key, True, WELCOME_EMAIL_DEDUP_TTL):
        logger.info(f"{wc.ctx}E-mail de boas-vindas já enviado para {stripe_subscription_id}")
        return

    is_chat = subscription_product_is_chatbot(subscription, wc.event, wc.event_context)
    sent = send_subscription_welcome_email(
        email=account.email if account and account.email else wc.customer_email,
        name=account.get_full_name() if account else "",
        is_chatbot=is_chat,
        event_context=wc.event_context,
    )
    if not sent:
        cache.delete(dedup_key)


def send_subscription_welcome_email(
    email: str,
    name: str,
    is_chatbot: bool,
    event_context: str = None,
) -> bool:
    """Send the BD Pro or chatbot welcome email.

    Best-effort, like the trial-ended email: errors are logged and swallowed
    so the webhook still succeeds.

    Returns:
        `True` if the email was sent.
    """
    ctx = f"[{event_context}] " if event_context else ""
    if not email:
        return False
    template, subject = WELCOME_EMAILS[is_chatbot]
    product = "chatbot" if is_chatbot else "BD Pro"
    try:
        content = render_to_string(
            template,
            {
                "name": name,
                "domain": get_frontend_url(),
            },
        )
        msg = EmailMultiAlternatives(subject, "", settings.EMAIL_HOST_USER, [email])
        msg.attach_alternative(content, "text/html")
        msg.send()
        logger.info(f"{ctx}E-mail de boas-vindas do {product} enviado para {email}")
        return True
    except Exception as e:
        logger.error(f"{ctx}Erro ao enviar e-mail de boas-vindas do {product} para {email}: {e}")
        return False


def _handle_google_group_failure(wc: WebhookContext, error: Exception) -> None:
    """Re-raise Google Group failures that a retry can fix.

    dj-stripe answers 500 when a handler raises, and Stripe resends the event
    for up to 3 days. Without this, a failed call left the internal
    subscription active and the user out of the group for good. Permanent
    errors (e.g. invalid email) are only logged; the audit catches them.
    """
    logger.error(f"{wc.ctx}Falha no Google Group: {error!r}")
    if is_retryable_google_error(error):
        raise error


def apply_active_subscription_entitlements(
    wc: WebhookContext,
    subscription: Subscription | None,
    account: Account | None,
    *,
    chatbot_grant_message: str | None = None,
) -> None:
    """Grant entitlements for an active, trialing, or resumed subscription.

    Routes the grant based on the subscription's product: chatbot
    subscriptions set `account.has_chatbot_access`, other products add the
    customer to the Google Group. If there's no matching internal account
    and the product isn't chatbot, the Google Group is granted by email
    alone.

    Args:
        wc: Context for the originating webhook event.
        subscription: Internal `Subscription` instance, used to resolve the
            product type.
        account: Account to grant entitlements to, if one exists for the
            Stripe customer.
        chatbot_grant_message: Log message to use when granting chatbot
            access. Defaults to a generic "Liberando acesso..." message.
    """
    is_chat = subscription_product_is_chatbot(subscription, wc.event, wc.event_context)
    grant_msg = (
        chatbot_grant_message or f"Liberando acesso ao chatbot para o cliente {wc.customer_email}"
    )
    if account:
        if is_chat:
            _set_account_chatbot_access(account, True, wc, grant_msg)
        else:
            try:
                add_user(
                    account.gcp_email or account.email,
                    account=account,
                    event_context=wc.event_context,
                )
            except Exception as e:
                _handle_google_group_failure(wc, e)
    elif not is_chat:
        logger.warning(
            f"{wc.ctx}Nenhuma conta encontrada para o cliente {wc.customer_email}; "
            "adicionando ao Google Group pelo e-mail do Stripe."
        )
        try:
            add_user(
                wc.customer_email,
                account=None,
                event_context=wc.event_context,
            )
        except Exception as e:
            _handle_google_group_failure(wc, e)


def apply_inactive_subscription_entitlements(
    wc: WebhookContext,
    subscription: Subscription | None,
    account: Account | None,
    *,
    chatbot_revoke_message: str | None = None,
) -> None:
    """Revoke entitlements for an inactive, deleted, or paused subscription.

    Routes the revocation based on the subscription's product: for chatbot
    subscriptions, access is only revoked if the account has no other
    active/trialing chatbot subscription; for other products, the customer
    is removed from the Google Group.

    Args:
        wc: Context for the originating webhook event.
        subscription: Internal `Subscription` instance, used to resolve the
            product type.
        account: Account to revoke entitlements from, if one exists for the
            Stripe customer.
        chatbot_revoke_message: Log message to use when revoking chatbot
            access. Defaults to a generic "Removendo acesso..." message.
    """
    is_chat = subscription_product_is_chatbot(subscription, wc.event, wc.event_context)
    revoke_msg = (
        chatbot_revoke_message or f"Removendo acesso ao chatbot para o cliente {wc.customer_email}"
    )
    if is_chat and account:
        ev_sub_id = wc.event.data.get("object", {}).get("id")
        if _account_has_other_active_chatbot_subscription(account, ev_sub_id):
            logger.info(
                f"{wc.ctx}Acesso ao chatbot mantido para {wc.customer_email}: "
                f"outra assinatura ativa/trial do chatbot no cliente Stripe "
                f"(evento trata da assinatura {ev_sub_id})."
            )
        else:
            _set_account_chatbot_access(account, False, wc, revoke_msg)
    elif not is_chat:
        try:
            if account:
                remove_user(
                    account.gcp_email or account.email,
                    event_context=wc.event_context,
                )
            else:
                remove_user(wc.customer_email, event_context=wc.event_context)
        except Exception as e:
            _handle_google_group_failure(wc, e)


def list_user(group_key: str = None):
    """List members of a Google Group.

    Args:
        group_key: Google Group key to list. Defaults to
            `settings.GOOGLE_DIRECTORY_GROUP_KEY`.

    Returns:
        The Google Directory API response listing the group's members.

    Raises:
        Exception: If the Google API call fails.
    """
    if not group_key:
        group_key = settings.GOOGLE_DIRECTORY_GROUP_KEY
    try:
        service = get_service()
        return service.members().list(groupKey=group_key).execute()
    except Exception as e:
        logger.error(e)
        raise e


def is_email_in_group(email: str, group_key: str = None) -> bool:
    """Check whether an email address is a member of a Google Group.

    Args:
        email: Email address to check; normalized before lookup.
        group_key: Google Group key to check. Defaults to
            `settings.GOOGLE_DIRECTORY_GROUP_KEY`.

    Returns:
        `True` if the email is a member of the group. `False` if it isn't a
        member or the lookup fails with an HTTP error.

    Raises:
        Exception: If an unexpected (non-HTTP) error occurs during lookup.
    """
    if not group_key:
        group_key = settings.GOOGLE_DIRECTORY_GROUP_KEY

    email = _normalize_plus(email)

    try:
        service = get_service()
        response = (
            service.members()
            .get(
                groupKey=group_key,
                memberKey=email.lower(),
            )
            .execute()
        )

        member_email = response.get("email")
        if not member_email:
            return False

        return member_email.lower() == email.lower()
    except HttpError as e:
        logger.error(f"Erro ao verificar o usuário {email} no grupo {group_key}: {e}")
        return False
    except Exception as e:
        logger.error(f"Erro inesperado ao verificar o usuário {email}: {e}")
        raise e


@webhooks.handler("customer.updated")
@with_stripe_event_context
def update_customer(event: Event, **kwargs):
    """Propagate a Stripe customer's email change to the internal Account.

    Args:
        event: The `customer.updated` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    if not getattr(event, "customer", None):
        return

    account = event.customer.subscriber
    new_email = event.data.get("object", {}).get("email")
    if account and new_email and account.email != new_email:
        logger.info(
            f"[Webhook: {event.type} | Event ID: {event.id}] "
            f"Atualizando o email do cliente {event.customer.email}"
        )
        account.email = new_email
        account.save(update_fields=["email"])


def handle_subscription(event: Event):
    """Sync the internal Subscription and entitlements for a status change.

    Shared by `subscription_updated` and `subscribe`. Updates the internal
    `Subscription.is_active` flag to match the Stripe subscription status,
    then grants or revokes entitlements accordingly:

    - `trialing`/`active`: grants entitlements.
    - `incomplete`: checkout still in progress; only the internal record is
      updated, entitlements are left untouched.
    - any other status: revokes entitlements.

    Args:
        event: The Stripe subscription webhook event to handle.
    """
    wc = require_webhook_customer_context(event, log_if_invalid=True)
    if not wc:
        return

    subscription = get_subscription(event, event_context=wc.event_context)
    account = get_account_for_stripe_customer(event)

    status = (event.data.get("object") or {}).get("status")

    if status in ["trialing", "active"]:
        if subscription:
            logger.info(f"{wc.ctx}Adicionando a inscrição do cliente {wc.customer_email}")
            subscription.is_active = True
            subscription.save()

        apply_active_subscription_entitlements(wc, subscription, account)
        maybe_send_subscription_welcome_email(wc, subscription, account)
    elif status == "incomplete":
        if subscription:
            logger.info(
                f"{wc.ctx}Assinatura incompleta (checkout em andamento) para "
                f"{wc.customer_email}; atualizando apenas o registro interno."
            )
            subscription.is_active = False
            subscription.save()
        return
    else:
        if subscription:
            logger.info(
                f"{wc.ctx}Removendo a inscrição do cliente {wc.customer_email} "
                f"(Status via Stripe: {status})"
            )
            subscription.is_active = False
            subscription.save()

        had_chatbot_access = bool(account and account.has_chatbot_access)
        apply_inactive_subscription_entitlements(wc, subscription, account)
        maybe_send_chatbot_trial_ended_email(
            wc, subscription, account, had_chatbot_access=had_chatbot_access
        )


@webhooks.handler("customer.subscription.updated")
@with_stripe_event_context
def subscription_updated(event: Event, **kwargs):
    """Handle a Stripe subscription status update.

    Args:
        event: The `customer.subscription.updated` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    handle_subscription(event)


@webhooks.handler("customer.subscription.created")
@with_stripe_event_context
def subscribe(event: Event, **kwargs):
    """Grant entitlements for a newly created Stripe subscription.

    Args:
        event: The `customer.subscription.created` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    handle_subscription(event)


@webhooks.handler("customer.subscription.deleted")
@with_stripe_event_context
def unsubscribe(event: Event, **kwargs):
    """Revoke entitlements for a deleted Stripe subscription.

    Also sends the chatbot trial-ended email if the subscription was still in trial.

    Args:
        event: The `customer.subscription.deleted` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    wc = require_webhook_customer_context(event, log_if_invalid=False)
    if not wc:
        return

    subscription = get_subscription(event, event_context=wc.event_context)
    if subscription:
        logger.info(f"{wc.ctx}Removendo a inscrição do cliente {wc.customer_email}")
        subscription.is_active = False
        subscription.save()

    account = get_account_for_stripe_customer(event)
    had_chatbot_access = bool(account and account.has_chatbot_access)
    apply_inactive_subscription_entitlements(wc, subscription, account)
    maybe_send_chatbot_trial_ended_email(
        wc, subscription, account, had_chatbot_access=had_chatbot_access
    )


@webhooks.handler("customer.subscription.paused")
@with_stripe_event_context
def pause_subscription(event: Event, **kwargs):
    """Revoke entitlements for a paused Stripe subscription.

    Args:
        event: The `customer.subscription.paused` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    wc = require_webhook_customer_context(event, log_if_invalid=False)
    if not wc:
        return

    account = get_account_for_stripe_customer(event)

    subscription = get_subscription(event, event_context=wc.event_context)
    if subscription:
        logger.info(f"{wc.ctx}Pausando a inscrição do cliente {wc.customer_email}")
        subscription.is_active = False
        subscription.save()

    apply_inactive_subscription_entitlements(
        wc,
        subscription,
        account,
        chatbot_revoke_message=(
            f"Removendo acesso ao chatbot para o cliente {wc.customer_email} (Pausado)"
        ),
    )


@webhooks.handler("customer.subscription.resumed")
@with_stripe_event_context
def resume_subscription(event: Event, **kwargs):
    """Grant entitlements for a resumed Stripe subscription.

    Args:
        event: The `customer.subscription.resumed` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    wc = require_webhook_customer_context(event, log_if_invalid=False)
    if not wc:
        return

    account = get_account_for_stripe_customer(event)

    subscription = get_subscription(event, event_context=wc.event_context)
    if subscription:
        logger.info(f"{wc.ctx}Resumindo a inscrição do cliente {wc.customer_email}")
        subscription.is_active = True
        subscription.save()

    apply_active_subscription_entitlements(
        wc,
        subscription,
        account,
        chatbot_grant_message=(
            f"Liberando acesso ao chatbot para o cliente {wc.customer_email} (Resumido)"
        ),
    )


def _card_country(payment_method_id: str) -> str | None:
    """Return the ISO country of the card behind a Stripe PaymentMethod.

    Args:
        payment_method_id: The `pm_...` id attached to the checkout.

    Returns:
        The card's two-letter country code, or `None` if the payment method has
        no card (e.g. a non-card method) or Stripe omits the country.
    """
    payment_method = StripePaymentMethod.retrieve(payment_method_id)
    card = payment_method.get("card") or {}
    return card.get("country")


def _regional_price_id(original_price_id: str, payment_method, ctx: str) -> str:
    """Swap in the region-correct price for the card's country (arbitrage guard).

    Reads the country of the card attached to the checkout and, when a price for
    that region exists for the same product and interval, returns it in place of
    `original_price_id`. Any failure — no card on the intent, a Stripe lookup
    error, or no regional sibling — leaves `original_price_id` untouched, so this
    never blocks a subscription from being created.

    Args:
        original_price_id: The Stripe price id encoded in the SetupIntent.
        payment_method: The `pm_...` id from the SetupIntent, or a falsy value.
        ctx: Logging prefix identifying the webhook event.

    Returns:
        The Stripe price id to charge.
    """
    if not payment_method:
        return original_price_id

    try:
        country = _card_country(payment_method)
    except Exception as e:  # noqa: BLE001 — never block checkout on a Stripe/network error.
        logger.opt(exception=e).warning(
            f"{ctx}Could not read card country for {payment_method!r}; "
            "charging the price as checked out."
        )
        return original_price_id

    region = country_to_region(country)
    chosen = resolve_regional_price_id(DJStripePrice.objects.all(), original_price_id, region)
    if chosen != original_price_id:
        logger.info(
            f"{ctx}Card country {country!r} maps to region {region!r}; "
            f"charging {chosen} instead of {original_price_id}."
        )
    return chosen


@webhooks.handler("setup_intent.succeeded")
@with_stripe_event_context
def setup_intent_succeeded(event: Event, **kwargs):
    """Finish checkout: save the payment method and start the subscription.

    Triggered after a customer confirms a SetupIntent during checkout. Sets
    the confirmed payment method as the customer's default, then creates a
    trialing subscription for the price encoded in the SetupIntent's
    metadata — unless the customer already has an active/trialing
    subscription of the same product type (chatbot or bd_pro), in which
    case no new subscription is created.

    With `metadata.action == "reactivate"`, reactivates the existing
    subscription instead of creating one.

    Ignores SetupIntents whose `backend_url` metadata doesn't match this
    backend's URL (e.g. events from another environment sharing the same
    Stripe account).

    Args:
        event: The `setup_intent.succeeded` Stripe webhook event.
        **kwargs: Unused; accepted for compatibility with the djstripe
            webhook handler signature.
    """
    if not getattr(event, "customer", None):
        return

    ctx = f"[Webhook: {event.type} | Event ID: {event.id}] "
    logger.info(f"{ctx}Setup intent updated {event.customer.email}")

    customer = event.customer
    setup_intent = event.data.get("object", {})
    metadata = setup_intent.get("metadata", {})
    price_id = metadata.get("price_id")
    promotion_code = metadata.get("promotion_code")
    backend_url = metadata.get("backend_url")

    if not backend_url == get_backend_url():
        return logger.info(f"{ctx}Ignore setup intent from {backend_url}")

    payment_method = setup_intent.get("payment_method")
    if payment_method:
        StripeCustomer.modify(
            customer.id,
            invoice_settings={"default_payment_method": payment_method},
        )

    if metadata.get("action") == reactivation.REACTIVATE_ACTION:
        subscription_id = metadata.get("subscription_id")
        logger.info(f"{ctx}Reativando assinatura {subscription_id} de {event.customer.email}")
        try:
            updated = reactivation.reactivate_stripe_subscription(
                subscription_id,
                payment_method=payment_method,
                price_id=price_id or None,
                promotion_code=promotion_code or None,
            )
        except stripe.error.StripeError as e:
            return logger.error(
                f"{ctx}Falha ao reativar a assinatura {subscription_id}: {e}. "
                "Cartão salvo, assinatura não alterada."
            )
        if updated is None:
            logger.warning(
                f"{ctx}Assinatura {subscription_id} não estava mais reativável; "
                "cartão salvo, nenhuma alteração feita na assinatura."
            )
        return

    if not price_id:
        return

    # Arbitrage guard: charge in the currency of the card's country, not the
    # currency of the storefront the customer happened to check out from. Swaps
    # to the region-matching price when one exists, and keeps the original on any
    # uncertainty (see _regional_price_id). The product type is preserved, so the
    # chatbot/bd_pro logic below is unaffected by the swap.
    price_id = _regional_price_id(price_id, payment_method, ctx)

    is_chatbot_price = _price_is_chatbot(price_id)
    if is_chatbot_price is None:
        logger.warning(f"{ctx}Price {price_id!r} não encontrado; assinatura não criada.")
        return

    if _customer_has_active_subscription_of_type(customer, is_chatbot_price):
        product_label = "chatbot" if is_chatbot_price else "bd_pro"
        return logger.info(
            f"{ctx}Cliente {event.customer.email} já possui assinatura ativa/trial "
            f"do tipo {product_label}; assinatura não criada."
        )

    if promotion_code:
        discounts = [{"promotion_code": promotion_code}]
    else:
        discounts = []

    account = getattr(customer, "subscriber", None) or get_account_for_stripe_customer(event)
    subscribe_kwargs = {"price": price_id, "discounts": discounts}

    skip_trial = False
    if is_chatbot_price:
        skip_trial = bool(account and not account_eligible_for_chatbot_stripe_trial(account))
    else:
        skip_trial = bool(account and not account_eligible_for_bdpro_stripe_trial(account))

    if not skip_trial:
        subscribe_kwargs["trial_period_days"] = 7

    if skip_trial:
        product_label = "chatbot" if is_chatbot_price else "bd_pro"
        logger.info(
            f"{ctx}Cliente {event.customer.email} não elegível a trial do {product_label}; "
            "assinatura criada sem período de trial."
        )
    else:
        logger.info(f"{ctx}Add subscription to user {event.customer.email}")

    customer.subscribe(**subscribe_kwargs)


# Reference
# https://developers.google.com/admin-sdk/directory/v1/guides/troubleshoot-error-codes
# https://developers.google.com/admin-sdk/reseller/v1/support/directory_api_common_errors
