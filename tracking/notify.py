"""Customer email notifications — one email for every tracking update.

Whenever a TrackingEvent is created (new shipment, or staff change the
status), the sender and the receiver of the parcel each get a branded
email with the new status, a progress bar, the timeline so far and a
"Track your shipment" button.

Safety rules:
  * Email is sent AFTER the database transaction commits, in a background
    thread, so a slow or broken mail server never slows down or breaks a
    status update in the panel.
  * Every error is caught and logged; nothing is raised to the caller.
  * Internal staff notes and exact locations are NOT included (the public
    tracking page hides them too).
"""
import logging
import re
import threading

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.templatetags.static import static
from django.template.loader import render_to_string
from django.utils import timezone

from .models import Parcel, TrackingEvent

logger = logging.getLogger(__name__)

# Friendly sentence shown under the status headline.
STATUS_MESSAGES = {
    'ORDER_CREATED': "We've received your shipment and created your order. "
                     "We'll email you at every step until it is delivered.",
    'COLLECTED': 'Your parcel has been collected by Courier Spot.',
    'RECEIVED_BRANCH': 'Your parcel has arrived at our Courier Spot branch.',
    'PROCESSED': 'Your shipment has been processed and is being prepared for export.',
    'TRANSFERRED_HUB': 'Your shipment is on its way to our Kathmandu export hub.',
    'EXPORT_CUSTOMS': 'Your shipment is going through export customs clearance in Nepal.',
    'DEPARTED': 'Good news — your shipment has departed from Nepal.',
    'IN_TRANSIT': 'Your shipment is in transit to {country}.',
    'ARRIVED_DEST': 'Your shipment has arrived in {country}.',
    'IMPORT_CUSTOMS': 'Your shipment is clearing import customs in {country}.',
    'TRANSFERRED_LOCAL': 'Your shipment has been handed to the local delivery partner{carrier}.',
    'OUT_FOR_DELIVERY': 'Your shipment is out for delivery. Please keep your phone reachable.',
    'DELIVERED': 'Your shipment has been delivered. Thank you for choosing Courier Spot!',
    'CANCELLED': 'Your shipment has been cancelled. Please contact us if you have any questions.',
}

# Big milestones for the progress bar: (label, index in STATUS_ORDER)
MILESTONES = [
    ('Booked', 'ORDER_CREATED'),
    ('Processed', 'PROCESSED'),
    ('Departed Nepal', 'DEPARTED'),
    ('In Transit', 'IN_TRANSIT'),
    ('Out for Delivery', 'OUT_FOR_DELIVERY'),
    ('Delivered', 'DELIVERED'),
]


def _clean_label(label):
    """'🚚 Out for Delivery' -> 'Out for Delivery' (no emoji in subjects)."""
    return re.sub(r'^[^0-9A-Za-z]+', '', str(label)).strip()


def _recipients(parcel):
    """[(email, name)] for sender and receiver, without blanks or duplicates."""
    seen, out = set(), []
    for email, name in ((parcel.sender_email, parcel.sender_name),
                        (parcel.receiver_email, parcel.receiver_name)):
        email = (email or '').strip()
        if email and email.lower() not in seen:
            seen.add(email.lower())
            out.append((email, name))
    return out


def _context(parcel, event):
    from .views import STATUS_ORDER, build_timeline

    status = event.status
    carrier = parcel.get_carrier_display() if parcel.carrier else ''
    message = STATUS_MESSAGES.get(status, 'There is a new update on your shipment.').format(
        country=parcel.destination_country or 'the destination country',
        carrier=f' ({carrier})' if carrier else '')

    reached = STATUS_ORDER.index(parcel.status) if parcel.status in STATUS_ORDER else -1
    milestones = [{'label': label, 'done': reached >= STATUS_ORDER.index(code)}
                  for label, code in MILESTONES]

    # Timeline: only steps that actually happened, newest first.
    steps = [s for s in build_timeline(parcel) if s['when']]
    steps.sort(key=lambda s: s['when'], reverse=True)
    for s in steps:
        s['label'] = _clean_label(s['label'])

    boxes = parcel.boxes.count() if hasattr(parcel, 'boxes') else 0
    weight = None
    try:
        weight = parcel.invoice.total_weight
    except Exception:
        pass

    branch = parcel.branch
    try:
        logo = settings.SITE_URL + static('courierspotlogowhite.png')
    except Exception:
        logo = ''

    return {
        'parcel': parcel,
        'event': event,
        'status_label': _clean_label(event.get_status_display()),
        'status_code': status,
        'message': message,
        'milestones': milestones,
        'cancelled': status == 'CANCELLED',
        'delivered': status == 'DELIVERED',
        'steps': steps,
        'carrier': carrier,
        'boxes': boxes,
        'weight': weight,
        'track_url': parcel.tracking_url(),
        'site_url': settings.SITE_URL,
        'logo_url': logo,
        'branch': branch,
        'updated_at': timezone.localtime(event.created_at) if event.created_at else timezone.localtime(),
        'year': timezone.localtime().year,
    }


def send_tracking_email(event_id):
    """Send the update email for one TrackingEvent. Never raises."""
    try:
        event = TrackingEvent.objects.select_related('parcel', 'parcel__branch').get(pk=event_id)
        parcel = event.parcel
        if parcel.is_draft:
            return 0
        recipients = _recipients(parcel)
        if not recipients:
            return 0

        ctx = _context(parcel, event)
        subject = f"{ctx['status_label']} — Shipment {parcel.tracking_id} | Courier Spot"
        reply_to = [parcel.branch.email] if getattr(parcel.branch, 'email', '') else None

        sent = 0
        connection = get_connection(fail_silently=False)
        for email, name in recipients:
            c = dict(ctx, name=(name or '').split(' ')[0] or 'there')
            msg = EmailMultiAlternatives(
                subject=subject,
                body=render_to_string('emails/tracking_update.txt', c),
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[email],
                reply_to=reply_to,
                connection=connection,
            )
            msg.attach_alternative(render_to_string('emails/tracking_update.html', c), 'text/html')
            try:
                sent += msg.send()
            except Exception:
                logger.exception('Tracking email to %s for %s failed', email, parcel.tracking_id)
        return sent
    except Exception:
        logger.exception('Tracking email for event %s failed', event_id)
        return 0


def _send_in_background(event_id):
    if getattr(settings, 'TRACKING_EMAIL_SYNC', False):
        send_tracking_email(event_id)
        return
    threading.Thread(target=send_tracking_email, args=(event_id,), daemon=True).start()


@receiver(post_save, sender=TrackingEvent, dispatch_uid='tracking_update_email')
def tracking_event_created(sender, instance, created, **kwargs):
    if not created or not getattr(settings, 'TRACKING_EMAILS_ENABLED', True):
        return
    try:
        transaction.on_commit(lambda: _send_in_background(instance.pk))
    except Exception:
        logger.exception('Could not schedule tracking email for event %s', instance.pk)
