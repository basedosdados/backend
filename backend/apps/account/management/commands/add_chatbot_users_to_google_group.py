# -*- coding: utf-8 -*-
from django.core.management.base import BaseCommand

from backend.apps.account.models import Account
from backend.apps.account_payment.webhooks import add_user


class Command(BaseCommand):
    help = (
        "Adiciona ao Google Group do BD Pro todas as contas com acesso ao chatbot, "
        "que passam a consultar as tabelas BD Pro no BigQuery. Roda uma vez, para as "
        "contas que já tinham acesso antes de o grupo acompanhar o has_chatbot_access."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Só lista os e-mails que seriam adicionados, sem mudar o grupo.",
        )

    def handle(self, *args, dry_run: bool = False, **options):
        accounts = Account.objects.filter(has_chatbot_access=True).order_by("email")
        processed = failed = 0

        for account in accounts.iterator():
            email = account.gcp_email or account.email

            if dry_run:
                self.stdout.write(email)
                continue

            # add_user ignores members that are already in the group, and in
            # dev/staging it only adds admins.
            try:
                add_user(email, account=account, event_context="backfill do chatbot")
                processed += 1
            except Exception as e:
                failed += 1
                self.stderr.write(f"Falha ao adicionar {email}: {e}")

        if dry_run:
            self.stdout.write(f"{accounts.count()} contas seriam adicionadas.")
        else:
            self.stdout.write(f"{processed} contas processadas, {failed} falhas.")
