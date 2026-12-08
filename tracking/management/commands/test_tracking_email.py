"""Send a sample tracking-update email to check the mail setup.

    python manage.py test_tracking_email you@example.com
    python manage.py test_tracking_email you@example.com CSP250703A8K9P2

Uses the latest update of the given (or newest) shipment, but sends ONLY
to the address you type — customers are not emailed. Nothing is saved.
"""
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand, CommandError
from django.template.loader import render_to_string

from tracking.models import Parcel
from tracking.notify import _context


class Command(BaseCommand):
    help = 'Send a sample tracking-update email to one address (customers are not emailed).'

    def add_arguments(self, parser):
        parser.add_argument('to')
        parser.add_argument('tracking_id', nargs='?')

    def handle(self, to, tracking_id=None, **opts):
        qs = Parcel.objects.filter(is_draft=False)
        parcel = (qs.filter(tracking_id__iexact=tracking_id).first() if tracking_id
                  else qs.filter(events__isnull=False).order_by('-created_at').first())
        if not parcel:
            raise CommandError('No shipment found.')
        event = parcel.events.order_by('-created_at').first()
        if not event:
            raise CommandError(f'{parcel.tracking_id} has no tracking updates yet.')
        ctx = dict(_context(parcel, event), name=(parcel.receiver_name or 'there').split(' ')[0])
        msg = EmailMultiAlternatives(
            subject=f"[TEST] {ctx['status_label']} — Shipment {parcel.tracking_id} | Courier Spot",
            body=render_to_string('emails/tracking_update.txt', ctx),
            from_email=settings.DEFAULT_FROM_EMAIL, to=[to])
        msg.attach_alternative(render_to_string('emails/tracking_update.html', ctx), 'text/html')
        msg.send(fail_silently=False)
        self.stdout.write(self.style.SUCCESS(
            f'Sent test email for {parcel.tracking_id} to {to} via {settings.EMAIL_BACKEND}'))
