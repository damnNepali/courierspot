from datetime import date
from decimal import Decimal, InvalidOperation
from functools import wraps
from datetime import datetime
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.core.paginator import Paginator

from accounts.forms import StaffCreateForm
from accounts.models import User
from core.models import RateCard, RestrictedItem, ContactEnquiry
from core.terms import TERMS_AND_CONDITIONS
from tracking.models import Parcel, TrackingEvent
from .models import (AuditLog, Box, BoxCharge, BoxItem, Branch, CUSTOMS_TAX,
                     Expense, HubRate, HubRateBook, Invoice, InvoiceItem, log)
import re
from io import BytesIO

# ---------- permissions ----------

def panel_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *a, **kw):
        if not request.user.is_panel_user:
            return HttpResponseForbidden('Staff panel access only.')
        return view(request, *a, **kw)
    return wrapper


def owner_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *a, **kw):
        if not request.user.is_owner:
            return HttpResponseForbidden('Owner access only.')
        return view(request, *a, **kw)
    return wrapper


def branch_scope(qs, user):
    """Owner sees all branches; everyone else only their own."""
    return qs if user.is_owner else qs.filter(branch=user.branch)


# ---------- dashboard ----------

@panel_required
def dashboard(request):
    today = timezone.localdate()
    parcels = branch_scope(Parcel.objects.filter(is_draft=False), request.user)
    invoices = branch_scope(Invoice.objects.all(), request.user)
    drafts = branch_scope(Parcel.objects.filter(is_draft=True), request.user)
    # Pagination for recent parcels
    recent_parcels = parcels.select_related('branch').order_by('-created_at')

    paginator = Paginator(recent_parcels, 15)
    page_number = request.GET.get('page')
    recent = paginator.get_page(page_number)
    ctx = {
        'today_parcels': parcels.filter(created_at__date=today).count(),
        'total_parcels': parcels.count(),
        'in_transit': parcels.filter(status=Parcel.Status.IN_TRANSIT).count(),
        'today_income': invoices.filter(created_at__date=today).aggregate(s=Sum('grand_total'))['s'] or 0,
        'recent': recent,
        'draft_count': drafts.count(),
        'enquiries': ContactEnquiry.objects.filter(is_resolved=False)[:5] if request.user.is_owner else None,
    }
    # Delivered: all-time (current status) + delivered today (status event today)
    ctx['delivered_total'] = parcels.filter(status=Parcel.Status.DELIVERED).count()
    ctx['delivered_today'] = (TrackingEvent.objects
                              .filter(status=Parcel.Status.DELIVERED, created_at__date=today,
                                      parcel__in=parcels)
                              .values('parcel').distinct().count())
    if request.user.is_owner:
        ctx.update(_branch_day_report(request.GET.get('report_date'), today))
    return render(request, 'panel/dashboard.html', ctx)


def _branch_day_report(raw_date, today):
    """Owner dashboard: per branch, parcels/boxes received (booked) and
    delivered on one day. Delivered = a DELIVERED status update that day."""
    from django.db.models import Count
    try:
        day = date.fromisoformat(raw_date) if raw_date else today
    except ValueError:
        day = today
    live = Parcel.objects.filter(is_draft=False)
    booked = {r['branch']: r for r in live.filter(created_at__date=day)
              .values('branch').annotate(p=Count('id', distinct=True), b=Count('boxes'))}
    delivered_ids = (TrackingEvent.objects
                     .filter(status=Parcel.Status.DELIVERED, created_at__date=day, parcel__is_draft=False)
                     .values_list('parcel_id', flat=True).distinct())
    delivered = {r['branch']: r for r in live.filter(id__in=list(delivered_ids))
                 .values('branch').annotate(p=Count('id', distinct=True), b=Count('boxes'))}
    rows, tot = [], {'rp': 0, 'rb': 0, 'dp': 0, 'db': 0}
    for br in Branch.objects.order_by('name'):
        bk, dl = booked.get(br.id, {}), delivered.get(br.id, {})
        row = {'branch': br, 'rp': bk.get('p', 0), 'rb': bk.get('b', 0),
               'dp': dl.get('p', 0), 'db': dl.get('b', 0)}
        if not br.is_active and not any(row[k] for k in tot):
            continue  # hide inactive branches with nothing that day
        for k in tot:
            tot[k] += row[k]
        rows.append(row)
    return {'report_day': day, 'report_is_today': day == today,
            'branch_report': rows, 'branch_total': tot}


# ---------- new shipment (the heart of the SaaS) ----------

def _parse_customs(post):
    """Customs tax: defaults to the standard NPR 1,800 but the field is
    editable, so a special customer can be given a different amount."""
    raw = (post.get('customs_tax') or '').strip()
    if raw == '':
        return CUSTOMS_TAX
    value = Decimal(raw)
    if value < 0:
        raise ValueError('Customs tax cannot be negative.')
    return value.quantize(Decimal('0.01'))


def _parse_boxes(post, lenient=False):
    """Read box/item/charge rows from the form.
    lenient=True (drafts): empty weights/rates become 0 instead of errors."""
    box_indices = sorted({
        int(m.group(1))
        for k in post.keys()
        for m in [re.match(r'box\[(\d+)\]\[weight\]', k)] if m
    })
    boxes_data = []
    for i in box_indices:
        w_raw = (post.get(f'box[{i}][weight]') or '').strip()
        r_raw = (post.get(f'box[{i}][rate]') or '').strip()
        if lenient:
            weight = Decimal(w_raw) if w_raw else Decimal('0')
            rate = Decimal(r_raw) if r_raw else Decimal('0')
        else:
            weight = Decimal(w_raw)
            rate = Decimal(r_raw)

        item_names = post.getlist(f'box[{i}][item_name][]')
        item_qtys = post.getlist(f'box[{i}][item_qty][]')
        items = [(n.strip(), int(q or 1)) for n, q in zip(item_names, item_qtys) if n.strip()]

        charge_names = post.getlist(f'box[{i}][charge_name][]')
        charge_weights = post.getlist(f'box[{i}][charge_weight][]')
        charge_prices = post.getlist(f'box[{i}][charge_price][]')
        charges = [
            (cn.strip(), Decimal(cw) if cw.strip() else None, Decimal(cp))
            for cn, cw, cp in zip(charge_names, charge_weights, charge_prices)
            if cp.strip()
        ]
        boxes_data.append({'weight': weight, 'rate': rate, 'items': items, 'charges': charges})
    return boxes_data


def _save_boxes(parcel, boxes_data):
    parcel.boxes.all().delete()
    for b in boxes_data:
        box = Box.objects.create(parcel=parcel, weight=b['weight'], rate_per_kg=b['rate'])
        BoxItem.objects.bulk_create([BoxItem(box=box, name=n, quantity=q) for n, q in b['items']])
        BoxCharge.objects.bulk_create([BoxCharge(box=box, name=cn, weight=cw, price=cp)
                                       for cn, cw, cp in b['charges']])


def _fill_parcel_fields(parcel, post):
    parcel.sender_name = post.get('sender_name', '').strip()
    parcel.sender_phone = post.get('sender_phone', '').strip()
    parcel.sender_address = post.get('sender_address', '').strip()
    parcel.sender_email = post.get('sender_email', '').strip()
    parcel.receiver_name = post.get('receiver_name', '').strip()
    parcel.receiver_phone = post.get('receiver_phone', '').strip()
    parcel.receiver_email = post.get('receiver_email', '').strip()
    parcel.receiver_address = post.get('receiver_address', '').strip()
    parcel.receiver_email = post.get('receiver_email', '').strip()
    parcel.destination_country = post.get('destination_country', '').strip()


@panel_required
def shipment_create(request, pk=None):
    """Create a shipment OR continue editing a saved draft (pk given).

    Two save buttons:
      action=draft -> saves everything as a draft (no invoice, no tracking,
                      hidden from the public site) — can be edited freely.
      action=final -> full validation, then parcel + invoice + boxes + QR
                      are created together and pricing is LOCKED forever.
    """
    rates = RateCard.objects.filter(is_active=True)
    draft = None
    if pk is not None:
        draft = get_object_or_404(
            branch_scope(Parcel.objects.filter(is_draft=True), request.user), pk=pk)

    if request.method == 'POST':
        action = request.POST.get('action', 'final')
        try:
            customs = _parse_customs(request.POST)

            if action == 'draft':
                boxes_data = _parse_boxes(request.POST, lenient=True)
                if not request.POST.get('sender_name', '').strip() and \
                   not request.POST.get('sender_phone', '').strip():
                    raise ValueError('Enter at least the sender name or phone to save a draft.')
                with transaction.atomic():
                    parcel = draft or Parcel(
                        tracking_id=Parcel.next_tracking_id(),
                        branch=request.user.branch or Branch.objects.filter(is_active=True).first(),
                        created_by=request.user, is_draft=True)
                    _fill_parcel_fields(parcel, request.POST)
                    parcel.is_draft = True
                    parcel.draft_customs_tax = customs
                    parcel.save()
                    _save_boxes(parcel, boxes_data)
                    log(request.user, f'Draft saved: {parcel.tracking_id} ({parcel.sender_name or parcel.sender_phone})')
                messages.success(request, f'Draft {parcel.tracking_id} saved — finish it any time from the Drafts page.')
                return redirect('drafts')

            # ----- final save -----
            country = request.POST['destination_country']
            rates.get(country=country)  # validates the destination has a rate card
            boxes_data = _parse_boxes(request.POST, lenient=False)
            if not boxes_data:
                raise ValueError('Add at least one box.')
            if not any(b['items'] for b in boxes_data):
                raise ValueError('Add at least one item.')

            total_weight = sum(b['weight'] for b in boxes_data)
            weight_charge = sum((b['weight'] * b['rate']).quantize(Decimal('0.01')) for b in boxes_data)
            additional_charges_total = sum(
                (c[2] for b in boxes_data for c in b['charges']), Decimal('0.00'))
            grand_total = weight_charge + additional_charges_total + customs

            branch = request.user.branch or Branch.objects.filter(is_active=True).first()

            with transaction.atomic():  # all-or-nothing
                parcel = draft or Parcel(
                    tracking_id=Parcel.next_tracking_id(), branch=branch,
                    created_by=request.user)
                _fill_parcel_fields(parcel, request.POST)
                parcel.is_draft = False
                parcel.draft_customs_tax = None
                if not parcel.qr_code:
                    parcel.generate_qr()
                parcel.save()
                _save_boxes(parcel, boxes_data)

                seq_year = timezone.now().year
                last = Invoice.objects.filter(invoice_no__startswith=f'INV-{seq_year}-').order_by('-id').first()
                seq = int(last.invoice_no.split('-')[-1]) + 1 if last else 1
                invoice = Invoice.objects.create(
                    parcel=parcel, invoice_no=f'INV-{seq_year}-{seq:06d}', branch=parcel.branch,
                    total_weight=total_weight, weight_charge=weight_charge,
                    additional_charges_total=additional_charges_total,
                    customs_tax=customs, grand_total=grand_total, created_by=request.user)
                TrackingEvent.objects.create(
                    parcel=parcel, status=Parcel.Status.ORDER_CREATED,
                    location=parcel.branch.location, note='Parcel registered at branch',
                    created_by=request.user)
                log(request.user, f'Created shipment {parcel.tracking_id} / {invoice.invoice_no} '
                                  f'(NPR {grand_total}, customs NPR {customs}) at {parcel.branch.name}')
            messages.success(request, f'Shipment {parcel.tracking_id} created.')
            return redirect('invoice_print', invoice.id)
        except (KeyError, ValueError, InvalidOperation, RateCard.DoesNotExist) as e:
            messages.error(request, f'Could not save shipment: {e}')

    # Prefill data when reopening a draft
    draft_json = None
    if draft:
        draft_json = {
            'boxes': [{
                'weight': str(b.weight), 'rate': str(b.rate_per_kg),
                'items': [{'name': i.name, 'qty': i.quantity} for i in b.items.all()],
                'charges': [{'name': c.name, 'weight': str(c.weight) if c.weight is not None else '',
                             'price': str(c.price)} for c in b.charges.all()],
            } for b in draft.boxes.all()],
        }
    return render(request, 'panel/shipment_form.html', {
        'rates': rates, 'customs_tax': CUSTOMS_TAX,
        'draft': draft, 'draft_json': draft_json,
    })


@panel_required
def drafts(request):
    """All unfinished shipments for this branch (owner sees every branch)."""
    items = branch_scope(Parcel.objects.filter(is_draft=True).select_related('branch'),
                         request.user)
    return render(request, 'panel/drafts.html', {'drafts': items})


@panel_required
def draft_delete(request, pk):
    draft = get_object_or_404(
        branch_scope(Parcel.objects.filter(is_draft=True), request.user), pk=pk)
    if request.method == 'POST':
        tid = draft.tracking_id
        draft.delete()  # safe: drafts never have an invoice
        log(request.user, f'Draft deleted: {tid}')
        messages.success(request, f'Draft {tid} deleted.')
    return redirect('drafts')


@panel_required
def sender_lookup(request):
    """Auto-fill: if this phone has shipped before, return their details."""
    phone = request.GET.get('phone', '').strip()
    p = Parcel.objects.filter(sender_phone=phone).order_by('-created_at').first() if phone else None
    if not p:
        return JsonResponse({'found': False})
    return JsonResponse({'found': True, 'name': p.sender_name,
                         'address': p.sender_address, 'email': p.sender_email})
@panel_required
def receiver_lookup(request):
    """Auto-fill: if this phone has received before, return their details."""

    phone = request.GET.get('phone', '').strip()

    p = (
        Parcel.objects
        .filter(receiver_phone=phone)
        .order_by('-created_at')
        .first()
        if phone else None
    )

    if not p:
        return JsonResponse({
            'found': False
        })

    return JsonResponse({
        'found': True,
        'name': p.receiver_name,
        'address': p.receiver_address,
        'email': p.receiver_email,
    })

# ---------- parcels ----------

# @panel_required
# def parcel_list(request):
#     q = request.GET.get('q', '').strip()
#     parcels = branch_scope(Parcel.objects.filter(is_draft=False)
#                            .select_related('branch', 'invoice'), request.user)
#     if q:
#         parcels = parcels.filter(
#             Q(tracking_id__icontains=q) | Q(sender_phone__icontains=q) |
#             Q(sender_name__icontains=q) | Q(receiver_name__icontains=q) |
#             Q(invoice__invoice_no__icontains=q))
#     return render(request, 'panel/parcel_list.html', {'parcels': parcels[:100], 'q': q})

@panel_required
def parcel_list(request):

    q = request.GET.get('q', '').strip()

    parcels = branch_scope(
        Parcel.objects
        .filter(is_draft=False)
        .select_related('branch', 'invoice'),
        request.user
    )

    # Search
    if q:
        parcels = parcels.filter(
            Q(tracking_id__icontains=q)
            | Q(sender_phone__icontains=q)
            | Q(sender_name__icontains=q)
            | Q(receiver_name__icontains=q)
            | Q(invoice__invoice_no__icontains=q)
        )

    # Newest parcels first
    parcels = parcels.order_by('-created_at')

    # Pagination - 20 parcels per page
    paginator = Paginator(parcels, 100)

    page_number = request.GET.get('page')

    page_obj = paginator.get_page(page_number)

    return render(
        request,
        'panel/parcel_list.html',
        {
            'parcels': page_obj,
            'q': q,
        }
    )

@panel_required
def parcel_detail(request, pk):
    parcel = get_object_or_404(branch_scope(Parcel.objects.all(), request.user), pk=pk)
    if parcel.is_draft:
        return redirect('draft_edit', pk=parcel.pk)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'status':
            new = request.POST['status']
            old = parcel.status
            if new != old:
                parcel.status = new
                parcel.save()
                TrackingEvent.objects.create(
                    parcel=parcel, status=new,
                    location=request.POST.get('location') or parcel.branch.location,
                    note=request.POST.get('note', ''), created_by=request.user)
                log(request.user, f'{parcel.tracking_id}: status {old} → {new}')
                messages.success(request, 'Status updated.')
        elif action == 'carrier':
            parcel.carrier = request.POST['carrier']
            parcel.carrier_tracking_no = request.POST.get('carrier_tracking_no', '')
            parcel.save()
            log(request.user, f'{parcel.tracking_id}: handed to {parcel.get_carrier_display()} '
                              f'({parcel.carrier_tracking_no})')
            messages.success(request, 'Carrier handover saved.')
        elif action == 'customs':
            # Owner-only: adjust customs tax for a special customer.
            # Weight/items/rates stay locked — ONLY customs and the grand
            # total change, and the change is written to the audit log.
            if not request.user.is_owner:
                return HttpResponseForbidden('Only the owner can adjust customs tax.')
            try:
                new_customs = Decimal(request.POST['customs_tax'])
                if new_customs < 0:
                    raise InvalidOperation
            except (KeyError, InvalidOperation):
                messages.error(request, 'Enter a valid customs amount.')
                return redirect('parcel_detail', pk=pk)
            inv = parcel.invoice
            old_customs = inv.customs_tax
            inv.customs_tax = new_customs.quantize(Decimal('0.01'))
            inv.grand_total = inv.weight_charge + inv.additional_charges_total + inv.customs_tax
            inv.save()
            log(request.user, f'{parcel.tracking_id}: customs tax NPR {old_customs} → '
                              f'NPR {inv.customs_tax} (grand total NPR {inv.grand_total})')
            messages.success(request, f'Customs tax updated to NPR {inv.customs_tax}.')
        return redirect('parcel_detail', pk=pk)
    
    return render(request, 'panel/parcel_detail.html',
                  {'parcel': parcel, 'statuses': Parcel.Status.choices, 'carriers': Parcel.CARRIERS})


@panel_required
def parcel_edit(request, pk):
    """Edit ONLY names, addresses and contact details after a shipment is
    saved. Items, weights, rates and charges are permanently locked."""
    parcel = get_object_or_404(
        branch_scope(Parcel.objects.filter(is_draft=False), request.user), pk=pk)
    if request.method == 'POST':
        before = (f'{parcel.sender_name}/{parcel.sender_phone} → '
                  f'{parcel.receiver_name}/{parcel.receiver_phone}')
        parcel.sender_name = request.POST.get('sender_name', parcel.sender_name).strip()
        parcel.sender_phone = request.POST.get('sender_phone', parcel.sender_phone).strip()
        parcel.sender_address = request.POST.get('sender_address', parcel.sender_address).strip()
        parcel.sender_email = request.POST.get('sender_email', parcel.sender_email).strip()
        parcel.receiver_name = request.POST.get('receiver_name', parcel.receiver_name).strip()
        parcel.receiver_phone = request.POST.get('receiver_phone', parcel.receiver_phone).strip()
        parcel.receiver_address = request.POST.get('receiver_address', parcel.receiver_address).strip()
        parcel.receiver_email = request.POST.get('receiver_email', parcel.receiver_email).strip()

        parcel.save()
        log(request.user, f'{parcel.tracking_id}: contact details edited (was {before})')
        messages.success(request, 'Contact details updated. Items and pricing are unchanged (locked).')
        return redirect('parcel_detail', pk=pk)
    return render(request, 'panel/parcel_edit.html', {'parcel': parcel})


@panel_required
def parcel_items_edit(request, pk):
    """Edit ONLY the item list of each box after a shipment is saved:
    item names and quantities, add or remove items. Box weights, rates,
    charges, declared USD values and invoice totals are NOT touched."""
    parcel = get_object_or_404(
        branch_scope(Parcel.objects.filter(is_draft=False), request.user), pk=pk)
    boxes = list(parcel.boxes.order_by('id').prefetch_related('items'))
    if request.method == 'POST':
        errors, plan = [], []   # plan: (box_no, box, kept/changed items, new items, deleted)
        for bi, box in enumerate(boxes, 1):
            keep, deleted = [], []
            for item in box.items.order_by('id'):
                if request.POST.get(f'del_{item.id}'):
                    deleted.append(item)
                    continue
                name = request.POST.get(f'name_{item.id}', item.name).strip()
                qty = request.POST.get(f'qty_{item.id}', str(item.quantity)).strip()
                if not name:
                    errors.append(f'Box {bi}: item name cannot be empty.')
                if not qty.isdigit() or int(qty) < 1:
                    errors.append(f'Box {bi}: quantity for "{name or item.name}" must be 1 or more.')
                    qty = '1'
                keep.append((item, name, int(qty)))
            new = []
            for name, qty in zip(request.POST.getlist(f'new_name_{box.id}'),
                                 request.POST.getlist(f'new_qty_{box.id}')):
                name, qty = name.strip(), qty.strip()
                if not name and not qty:
                    continue
                if not name:
                    errors.append(f'Box {bi}: new item name cannot be empty.')
                if not qty.isdigit() or int(qty) < 1:
                    errors.append(f'Box {bi}: quantity for new item "{name}" must be 1 or more.')
                    qty = '1'
                new.append((name, int(qty)))
            if not keep and not new:
                errors.append(f'Box {bi} must keep at least one item.')
            plan.append((bi, box, keep, new, deleted))
        if errors:
            for e in dict.fromkeys(errors):
                messages.error(request, e)
            return redirect('parcel_items_edit', pk=pk)
        changes = []
        with transaction.atomic():
            for bi, box, keep, new, deleted in plan:
                for item in deleted:
                    changes.append(f'Box {bi}: removed {item.name} ×{item.quantity}')
                    item.delete()
                for item, name, qty in keep:
                    if name != item.name or qty != item.quantity:
                        changes.append(f'Box {bi}: {item.name} ×{item.quantity} → {name} ×{qty}')
                        item.name, item.quantity = name, qty
                        item.save(update_fields=['name', 'quantity'])
                for name, qty in new:
                    BoxItem.objects.create(box=box, name=name, quantity=qty)
                    changes.append(f'Box {bi}: added {name} ×{qty}')
        if changes:
            log(request.user, f'{parcel.tracking_id}: items edited — ' + '; '.join(changes))
            messages.success(request, f'Items updated ({len(changes)} change'
                                      f'{"s" if len(changes) != 1 else ""}). Weights and prices unchanged.')
        else:
            messages.info(request, 'No item changes.')
        return redirect('parcel_detail', pk=pk)
    return render(request, 'panel/parcel_items_edit.html', {'parcel': parcel, 'boxes': boxes})


@panel_required
def invoice_print(request, pk):
    invoice = get_object_or_404(branch_scope(Invoice.objects.select_related('parcel', 'branch'),
                                             request.user), pk=pk)
    return render(request, 'panel/invoice_print.html',
                  {'inv': invoice, 'terms': TERMS_AND_CONDITIONS})


# ---------- HUB commercial invoice (Excel download) ----------
# ---------- HUB commercial invoice (Excel download) ----------
# Drop this in place of your existing hub_invoice_excel / hub_excel functions.
# It matches your urls.py entry:
#   path('panel/invoices/<int:pk>/hub-excel/', ops.hub_invoice_excel, name='hub_invoice_excel'),
# i.e. `pk` here is the INVOICE pk (not the parcel pk).

_ONES = ['', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN', 'EIGHT', 'NINE',
         'TEN', 'ELEVEN', 'TWELVE', 'THIRTEEN', 'FOURTEEN', 'FIFTEEN', 'SIXTEEN',
         'SEVENTEEN', 'EIGHTEEN', 'NINETEEN']
_TENS = ['', '', 'TWENTY', 'THIRTY', 'FORTY', 'FIFTY', 'SIXTY', 'SEVENTY', 'EIGHTY', 'NINETY']


def _words_below_1000(n):
    parts = []
    if n >= 100:
        parts.append(_ONES[n // 100] + ' HUNDRED')
        n %= 100
    if n >= 20:
        parts.append(_TENS[n // 10] + (' ' + _ONES[n % 10] if n % 10 else ''))
    elif n:
        parts.append(_ONES[n])
    return ' '.join(parts)


def amount_in_words_usd(amount):
    """e.g. Decimal('150') -> 'ONE HUNDRED FIFTY ONLY'."""
    n = int(amount)
    if n == 0:
        return 'ZERO ONLY'
    parts = []
    for div, name in ((1_000_000, 'MILLION'), (1_000, 'THOUSAND')):
        if n >= div:
            parts.append(_words_below_1000(n // div) + f' {name}')
            n %= div
    if n:
        parts.append(_words_below_1000(n))
    return ' '.join(parts) + ' ONLY'


def _update_invoice(parcel, data, user):
    """Recalculate an existing invoice in place after a shipment edit.
    Same invoice number, same tracking ID — only the figures change.
    Payments are NOT touched here (there is no payment record on edits)."""
    inv = parcel.invoice
    old_total = inv.grand_total
    inv.total_weight = sum(b['weight'] for b in data['boxes'])
    inv.weight_charge = sum((b['weight'] * b['rate']).quantize(Decimal('0.01')) for b in data['boxes'])
    inv.additional_charges_total = sum(
        (c[2] for b in data['boxes'] for c in b['charges']), Decimal('0.00'))
    inv.customs_tax = data['customs_tax']
    inv.grand_total = inv.weight_charge + inv.additional_charges_total + inv.customs_tax
    inv.save()
    log(user, f'{parcel.tracking_id}: shipment edited — invoice {inv.invoice_no} '
              f'NPR {old_total} → NPR {inv.grand_total}')
    return inv


@panel_required
def hub_invoice_excel(request, pk):
    """Download the HUB commercial invoice as an editable Excel file.
    `pk` is the Invoice pk (matches urls.py: panel/invoices/<pk>/hub-excel/).
    Subtotals and totals are real formulas — edit qty/value after download
    and everything recalculates."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.properties import PageSetupProperties
    except ImportError:
        messages.error(request, 'openpyxl is not installed — run: pip install openpyxl')
        return redirect('hub_print', pk=pk)

    invoice = get_object_or_404(branch_scope(
        Invoice.objects.select_related('parcel', 'parcel__branch'), request.user), pk=pk)
    parcel = invoice.parcel
    boxes = list(parcel.boxes.prefetch_related('items').all())
    invoice_no = invoice.invoice_no

    wb = Workbook()
    ws = wb.active
    ws.title = 'HUB Invoice'

    # ---- styles ----
    yellow = PatternFill('solid', start_color='FFFF00')
    orange = PatternFill('solid', start_color='F4B183')
    thin = Side(style='thin', color='000000')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    left = Alignment(horizontal='left', vertical='center', wrap_text=True)

    widths = {'A': 5, 'B': 42, 'C': 9, 'D': 16, 'E': 12, 'F': 13, 'G': 12}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w

    def cell(ref, value='', bold=False, fill=None, align=left, size=12):
        c = ws[ref]
        c.value = value
        c.font = Font(name='Times New Roman', size=size, bold=bold)
        if fill:
            c.fill = fill
        c.alignment = align
        return c

    def border_range(ref):
        for row in ws[ref]:
            for c in row:
                c.border = border

    # ---- FROM / INVOICE header ----
    ws.merge_cells('A1:C1'); cell('A1', 'FROM', bold=True, fill=yellow)
    ws.merge_cells('D1:G2'); cell('D1', 'INVOICE', bold=True, fill=yellow, align=center, size=24)
    ws.merge_cells('B2:C2'); cell('A2', 'Name:-', bold=True); cell('B2', parcel.sender_name)
    ws.merge_cells('B3:C3'); cell('A3', 'Company', bold=True); cell('B3', 'COURIER SPOT PVT. LTD.')
    cell('D3', 'INVOICE NO', bold=True, fill=yellow)
    ws.merge_cells('E3:G3'); cell('E3', invoice_no, bold=True)
    ws.merge_cells('B4:C4'); cell('A4', 'Address:-', bold=True); cell('B4', parcel.branch.address)
    cell('D4', 'DATE :', bold=True, fill=yellow)
    ws.merge_cells('E4:G4'); cell('E4', timezone.localtime(invoice.created_at).strftime('%d.%m.%Y'))
    ws.merge_cells('B5:C5'); cell('A5', 'City & Postal code', bold=True); cell('B5', parcel.branch.location)
    cell('D5', 'TOTAL  WEIGHT:', bold=True, fill=yellow)
    cell('E5', float(invoice.total_weight), align=center)
    cell('F5', 'SIZE', bold=True, align=center); cell('G5', '')
    ws.merge_cells('B6:C6'); cell('A6', 'Country:-', bold=True); cell('B6', 'NEPAL')
    cell('D6', 'HAWB', bold=True, fill=yellow)
    ws.merge_cells('E6:G6'); cell('E6', parcel.carrier_tracking_no or '')
    ws.merge_cells('B7:C7'); cell('A7', 'Tel:-', bold=True); cell('B7', parcel.branch.phone)
    cell('D7', 'TOTAL BOX:-', bold=True, fill=yellow)
    ws.merge_cells('E7:G7'); cell('E7', len(boxes))

    # ---- TO ----
    ws.merge_cells('A8:C8'); cell('A8', 'TO', bold=True, fill=yellow)
    cell('D8', 'CARRIER', bold=True, fill=yellow)
    ws.merge_cells('E8:G8')
    cell('E8', parcel.get_carrier_display().upper() if parcel.carrier else 'COURIER',
         bold=True, align=center)
    ws.merge_cells('B9:C9');  cell('A9', 'Name:-', bold=True);  cell('B9', parcel.receiver_name)
    ws.merge_cells('B10:C10'); cell('A10', 'Company', bold=True); cell('B10', parcel.receiver_name)
    ws.merge_cells('B11:C11'); cell('A11', 'Address:-', bold=True); cell('B11', parcel.receiver_address)
    ws.merge_cells('B12:C12'); cell('A12', 'Country:-', bold=True); cell('B12', parcel.destination_country.upper())
    ws.merge_cells('B13:C13'); cell('A13', 'Tel:-', bold=True); cell('B13', parcel.receiver_phone)
    ws.merge_cells('B14:C14'); cell('A14', 'Email:-', bold=True); cell('B14', parcel.receiver_email)
    
    border_range('A1:G14')

    # ---- goods table ----
    hdr = 15
    for col, text in zip('ABCDEFG', ['SN', 'Description of goods', 'KG', 'COUNTRY OF\nORIGIN',
                                     'PKT BOX\nPCS', 'UNIT VALUE\n(IN USD)', 'SUB\nTOTAL']):
        cell(f'{col}{hdr}', text, bold=True, fill=yellow, align=center)
    ws.row_dimensions[hdr].height = 34

    r = hdr + 1
    item_rows = []
    for bi, box in enumerate(boxes, 1):
        ws.merge_cells(f'A{r}:G{r}')
        cell(f'A{r}', f'BOX-{bi:02d}', bold=True, fill=orange, align=center)
        r += 1
        for si, item in enumerate(box.items.all(), 1):
            cell(f'A{r}', si, align=center)
            cell(f'B{r}', item.name, bold=True)
            if si == 1:
                cell(f'C{r}', float(box.weight), align=center)
            cell(f'D{r}', 'NEPAL', bold=True, align=center)
            cell(f'E{r}', item.quantity, bold=True, align=center)
            cell(f'F{r}', float(item.unit_value_usd), bold=True, align=center)
            cell(f'G{r}', f'=E{r}*F{r}', bold=True, align=center)  # live formula
            item_rows.append(r)
            r += 1

    # a few blank rows so more items can be added by hand after download
    for _ in range(4):
        for col in 'ABCDEFG':
            cell(f'{col}{r}', '')
        cell(f'G{r}', f'=IF(E{r}*F{r}=0,"",E{r}*F{r})', align=center)
        r += 1

    first, last = hdr + 1, r - 1
    cell(f'D{r}', 'TOTAL QTY', bold=True, fill=yellow, align=center)
    cell(f'E{r}', f'=SUM(E{first}:E{last})', bold=True, fill=yellow, align=center)
    cell(f'F{r}', 'TOTAL VALUE', bold=True, fill=yellow, align=center)
    cell(f'G{r}', f'=SUM(G{first}:G{last})', bold=True, fill=yellow, align=center)
    border_range(f'A{hdr}:G{r}')
    r += 1

    # ---- declarations ----
    total_value = sum((i.subtotal_usd for b in boxes for i in b.items.all()), Decimal('0.00'))
    ws.merge_cells(f'A{r}:G{r}')
    cell(f'A{r}', f'IN WORDS (USD): {amount_in_words_usd(total_value)}', bold=True); r += 1
    for line in ['REASON FOR EXPORT: I DECLARE THAT ABOVE GOODS ARE FOR GIFT PURPOSE AND PERSONAL USE',
                 'DECLARED GOODS VALUE IS ONLY FOR CUSTOMS PURPOSE',
                 'TERMS OF DELIVERY : PREPAID']:
        ws.merge_cells(f'A{r}:G{r}')
        cell(f'A{r}', line, bold=True)
        border_range(f'A{r}:G{r}')
        r += 1

    # ---- signature block ----
    r += 1
    cell(f'D{r}', 'Name', bold=True); ws.merge_cells(f'E{r}:G{r}')
    cell(f'E{r}', parcel.sender_name.upper(), bold=True); border_range(f'D{r}:G{r}'); r += 1
    cell(f'D{r}', 'Date', bold=True); ws.merge_cells(f'E{r}:G{r}')
    cell(f'E{r}', timezone.localdate().strftime('%d.%m.%Y')); border_range(f'D{r}:G{r}'); r += 2
    cell(f'D{r}', 'SIGNATURE:', bold=True); ws.merge_cells(f'E{r}:G{r}'); cell(f'E{r}', '')
    border_range(f'D{r}:G{r}')

    # ---- print setup: fit to one page wide when printed from Excel ----
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.print_area = f'A1:G{r}'

    # ---- respond as download ----
    buf = BytesIO()
    wb.save(buf)
    safe_name = re.sub(r'[^\w\s-]', '', parcel.receiver_name).strip() or 'HUB'
    filename = f"{safe_name} {invoice_no}.xlsx"
    resp = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    log(request.user, f'{parcel.tracking_id}: HUB Excel invoice downloaded')
    return resp


# ---------- NEPAL POST commercial invoice (print / PDF + Excel) ----------
NEPAL_POST_SHIPPER = {
    'name': 'COURIER SPOT PVT. LTD.',
    'pan': '623653526',
    'exim': '6236535260160NP',
    'phone': '014975477',
    # Fixed head-office address — same on every branch's Nepal Post invoice.
    'address': 'BASUNDHARA',
    'city': 'KATHMANDU, NEPAL',
}
NEPAL_POST_MAX_TOTAL_USD = Decimal('149.00')
NEPAL_POST_DEFAULT_RATE_USD = Decimal('1.00')  # used when an item has no USD value (0)


def _np_rate(value):
    """Declared USD rate for the Nepal Post invoice — 0/blank becomes $1."""
    return value if value and value > 0 else NEPAL_POST_DEFAULT_RATE_USD


def _words_title(n):
    """Integer -> 'Sixty-One' style words (title case, hyphenated tens)."""
    if n == 0:
        return 'Zero'
    words = amount_in_words_usd(n)[:-len(' ONLY')]
    words = re.sub(r'\b(TWENTY|THIRTY|FORTY|FIFTY|SIXTY|SEVENTY|EIGHTY|NINETY) '
                   r'(ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE)\b', r'\1-\2', words)
    return words.title()


def usd_in_words(amount):
    """Decimal('51.40') -> 'USD Fifty-One And 40/100 Only.'"""
    amount = Decimal(amount).quantize(Decimal('0.01'))
    dollars = int(amount)
    cents = int((amount - dollars) * 100)
    text = f'USD {_words_title(dollars)}'
    if cents:
        text += f' And {cents:02d}/100'
    return text + ' Only.'


def _np_box_no(request):
    try:
        return max(1, int(request.GET.get('box', 1)))
    except (TypeError, ValueError):
        return 1


def _nepal_post_context(invoice, box_no=1):
    """One Nepal Post invoice per BOX. Multi-box parcels get one invoice for
    each box (chosen with ?box=N); a single-box parcel works as before."""
    parcel = invoice.parcel
    all_boxes = list(parcel.boxes.prefetch_related('items').order_by('id'))
    box_count = len(all_boxes)
    box_no = min(box_no, box_count) if box_count else 1
    box = all_boxes[box_no - 1] if box_count else None
    rows = []
    if box:
        for ii, item in enumerate(box.items.all()):
            rate = _np_rate(item.unit_value_usd)
            rows.append({
                'id': item.id, 'sn': ii + 1, 'box_no': box_no, 'first_in_box': ii == 0,
                'name': item.name.upper(), 'qty': item.quantity, 'rate': rate,
                'amount': (rate * item.quantity).quantize(Decimal('0.01')),
                'box_weight': box.weight,
            })
    total_qty = sum(r['qty'] for r in rows)
    total_amount = sum((r['amount'] for r in rows), Decimal('0.00'))
    multi = box_count > 1
    return {
        'inv': invoice, 'parcel': parcel, 'shipper': NEPAL_POST_SHIPPER,
        'rows': rows, 'multi_box': False,
        'box': box, 'box_no': box_no, 'box_count': box_count, 'multi': multi,
        'box_nums': range(1, box_count + 1),
        'invoice_no': f'{invoice.invoice_no}-B{box_no}' if multi else invoice.invoice_no,
        'weight': box.weight if box else invoice.total_weight, 'pcs': 1,
        'total_qty': total_qty, 'total_amount': total_amount,
        'qty_words': f'{_words_title(total_qty)} Only.',
        'amount_words': usd_in_words(total_amount),
        'max_total': NEPAL_POST_MAX_TOTAL_USD,
    }


@panel_required
def nepal_post_invoice(request, pk):
    """Printable Nepal Post commercial invoice. `pk` is the Invoice pk.
    Use the browser's Print dialog to print or 'Save as PDF'."""
    invoice = get_object_or_404(branch_scope(
        Invoice.objects.select_related('parcel', 'parcel__branch'), request.user), pk=pk)
    box_no = _np_box_no(request)
    back = f"{reverse('nepal_post_invoice', args=[pk])}?box={box_no}"
    if request.method == 'POST':
        # Owner-only: edit declared USD rates of THIS box. Box total must stay <= $149.
        if not request.user.is_owner:
            return HttpResponseForbidden('Only the owner can edit invoice rates.')
        box = _nepal_post_context(invoice, box_no)['box']
        items = list(box.items.all()) if box else []
        new_rates = {}
        try:
            for item in items:
                raw = request.POST.get(f'rate_{item.id}')
                if raw is None:
                    continue
                rate = _np_rate(Decimal(raw.strip() or '0')).quantize(Decimal('0.01'))
                if rate < 0:
                    raise InvalidOperation
                new_rates[item.id] = rate
        except InvalidOperation:
            messages.error(request, 'Enter valid rates (numbers, 0 or more).')
            return redirect(back)
        total = sum((new_rates.get(i.id, _np_rate(i.unit_value_usd)) * i.quantity for i in items),
                    Decimal('0.00'))
        if total > NEPAL_POST_MAX_TOTAL_USD:
            messages.error(request, f'Total would be USD {total} — it cannot be more than '
                                    f'USD {NEPAL_POST_MAX_TOTAL_USD}. Nothing was saved.')
            return redirect(back)
        changes = []
        for item in items:
            if item.id in new_rates and new_rates[item.id] != item.unit_value_usd:
                changes.append(f'{item.name} {item.unit_value_usd} → {new_rates[item.id]}')
                item.unit_value_usd = new_rates[item.id]
                item.save(update_fields=['unit_value_usd'])
        if changes:
            log(request.user, f'{invoice.parcel.tracking_id} box {box_no}: invoice USD rates edited '
                              f'({"; ".join(changes)}), total USD {total}')
            messages.success(request, f'Rates saved. Total value: USD {total}.')
        else:
            messages.info(request, 'No rate changes.')
        return redirect(back)
    return render(request, 'panel/nepal_post_invoice.html', _nepal_post_context(invoice, box_no))


@panel_required
def nepal_post_invoice_excel(request, pk):
    """Same Nepal Post invoice as an editable Excel file (live formulas)."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, Border, Side
        from openpyxl.worksheet.properties import PageSetupProperties
    except ImportError:
        messages.error(request, 'openpyxl is not installed — run: pip install openpyxl')
        return redirect('nepal_post_invoice', pk=pk)

    invoice = get_object_or_404(branch_scope(
        Invoice.objects.select_related('parcel', 'parcel__branch'), request.user), pk=pk)
    ctx = _nepal_post_context(invoice, _np_box_no(request))
    parcel, sh = ctx['parcel'], ctx['shipper']

    wb = Workbook()
    ws = wb.active
    ws.title = 'Nepal Post Invoice'
    thin = Side(style='thin', color='000000')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    left = Alignment(horizontal='left', vertical='center', wrap_text=True)
    for col, w in {'A': 6, 'B': 40, 'C': 8, 'D': 10, 'E': 11, 'F': 13, 'G': 12}.items():
        ws.column_dimensions[col].width = w

    def cell(ref, value='', bold=False, align=left, size=11):
        c = ws[ref]
        c.value = value
        c.font = Font(name='Calibri', size=size, bold=bold)
        c.alignment = align
        return c

    def box(ref):
        for row in ws[ref]:
            for c in row:
                c.border = border

    ws.merge_cells('A1:G1'); cell('A1', 'INVOICE', bold=True, align=center, size=16)

    shipper = ['SHIPPER', sh['name'], sh['address'], sh['city'],
               f"EXIM CODE: {sh['exim']}", f"PAN NUMBER: {sh['pan']}", f"PHONE: {sh['phone']}"]
    info = [f"DATE: {timezone.localtime(invoice.created_at):%Y-%m-%d}",
            f"Invoice No: {ctx['invoice_no']}", 'Currency: USD',
            'MODE OF SHIPMENT: BY AIR (NEPAL POST)',
            f"T/WEIGHT KG: {ctx['weight']}", f"T/PCS: {ctx['pcs']}",
            'Country of Origin: NEPAL']
    for i in range(max(len(shipper), len(info))):
        r = 2 + i
        ws.merge_cells(f'A{r}:C{r}'); ws.merge_cells(f'E{r}:G{r}')
        if i < len(shipper):
            cell(f'A{r}', shipper[i], bold=i < 2)
        if i < len(info):
            cell(f'E{r}', info[i])
    box(f'A2:C{1 + len(shipper)}'); box(f'E2:G{1 + len(info)}')

    r = 3 + max(len(shipper), len(info))
    consignee = ['CONSIGNEE', parcel.receiver_name.upper(), parcel.receiver_address.upper(),
                 parcel.destination_country.upper(), f'Phone: {parcel.receiver_phone}']
    if parcel.receiver_email:
        consignee.append(f'Email: {parcel.receiver_email}')
    start = r
    for i, line in enumerate(consignee):
        ws.merge_cells(f'A{r}:D{r}'); cell(f'A{r}', line, bold=i < 2); r += 1
    box(f'A{start}:D{r - 1}')

    r += 1
    hdr = r
    for col, text in zip('ABCDEFG', ['S.N.', 'Description', 'Qty', 'Qty Code',
                                     'Rate (USD)', 'Amount (USD)', 'Weight (KG)']):
        cell(f'{col}{hdr}', text, bold=True, align=center)
    r += 1
    for row in ctx['rows']:
        if ctx['multi_box'] and row['first_in_box']:
            ws.merge_cells(f'A{r}:G{r}')
            cell(f'A{r}', f"BOX {row['box_no']:02d}", bold=True, align=center); r += 1
        cell(f'A{r}', row['sn'], align=center)
        cell(f'B{r}', row['name'])
        cell(f'C{r}', row['qty'], align=center)
        cell(f'D{r}', 'Piece', align=center)
        cell(f'E{r}', float(row['rate']), align=center)
        cell(f'F{r}', f'=C{r}*E{r}', align=center)
        cell(f'G{r}', float(row['box_weight']) if row['first_in_box'] else '', align=center)
        r += 1
    for _ in range(3):  # spare rows for hand-added items
        cell(f'F{r}', f'=IF(C{r}*E{r}=0,"",C{r}*E{r})', align=center)
        r += 1
    first, last = hdr + 1, r - 1
    cell(f'B{r}', 'TOTAL', bold=True)
    cell(f'C{r}', f'=SUM(C{first}:C{last})', bold=True, align=center)
    cell(f'F{r}', f'=SUM(F{first}:F{last})', bold=True, align=center)
    cell(f'G{r}', float(ctx['weight']), bold=True, align=center)
    box(f'A{hdr}:G{r}')
    r += 1
    ws.merge_cells(f'A{r}:G{r}')
    cell(f'A{r}', f"Total Quantity in Words (PCS): {ctx['qty_words']}", bold=True); r += 1
    ws.merge_cells(f'A{r}:G{r}')
    cell(f'A{r}', f"Total Amount in Words: {ctx['amount_words']}", bold=True); r += 2
    cell(f'A{r}', 'Declaration:', bold=True); r += 1
    ws.merge_cells(f'A{r}:D{r + 2}')
    cell(f'A{r}', 'We declare that this invoice shows the actual price of the goods described '
                  'and that all particulars are true and correct. Above goods are only for '
                  'gifts and sample, not for commercial. Value is only for custom purpose.')
    ws.merge_cells(f'E{r + 2}:G{r + 2}')
    cell(f'E{r + 2}', 'Signature & Stamp', bold=True, align=center)
    ws[f'E{r + 2}'].border = Border(top=thin)
    r += 2

    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.print_area = f'A1:G{r}'

    buf = BytesIO()
    wb.save(buf)
    safe_name = re.sub(r'[^\w\s-]', '', parcel.receiver_name).strip() or 'NepalPost'
    resp = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    np_invoice_no = ctx['invoice_no']
    resp['Content-Disposition'] = (f'attachment; filename="{safe_name} {np_invoice_no} '
                                   f'Nepal Post.xlsx"')
    log(request.user, f'{parcel.tracking_id}: Nepal Post Excel invoice downloaded')
    return resp

# ---------- expenses ----------

@panel_required
def expenses(request):
    if request.method == 'POST':
        Expense.objects.create(
            branch=request.user.branch or Branch.objects.first(),
            description=request.POST['description'], category=request.POST['category'],
            amount=Decimal(request.POST['amount']), date=request.POST['date'] or date.today(),
            bill_image=request.FILES.get('bill_image'), created_by=request.user)
        log(request.user, f"Expense added: {request.POST['description']} NPR {request.POST['amount']}")
        messages.success(request, 'Expense recorded.')
        return redirect('expenses')
    items = branch_scope(Expense.objects.select_related('branch'), request.user)[:100]
    total = branch_scope(Expense.objects.all(), request.user).aggregate(s=Sum('amount'))['s'] or 0
    return render(request, 'panel/expenses.html',
                  {'expenses': items, 'total': total, 'categories': Expense.CATEGORIES})


# ---------- owner-only: finance, branches, staff, rates ----------

@owner_required
def finance(request):
    """Income and expenses per branch with optional date/time filtering.
    ONLY the owner can access this page.
    """

    # Get filter values from URL
    start_value = request.GET.get('start')
    end_value = request.GET.get('end')

    start_datetime = None
    end_datetime = None

    # Convert datetime-local values into timezone-aware datetimes
    if start_value:
        try:
            start_datetime = datetime.fromisoformat(start_value)

            if timezone.is_naive(start_datetime):
                start_datetime = timezone.make_aware(start_datetime)

        except ValueError:
            start_datetime = None

    if end_value:
        try:
            end_datetime = datetime.fromisoformat(end_value)

            if timezone.is_naive(end_datetime):
                end_datetime = timezone.make_aware(end_datetime)

        except ValueError:
            end_datetime = None

    rows = []

    for b in Branch.objects.all():

        # -----------------------------------------
        # INCOME
        # -----------------------------------------

        invoices = b.invoices.all()

        if start_datetime:
            invoices = invoices.filter(
                created_at__gte=start_datetime
            )

        if end_datetime:
            invoices = invoices.filter(
                created_at__lte=end_datetime
            )

        income = (
            invoices.aggregate(s=Sum('grand_total'))['s']
            or Decimal('0')
        )

        # -----------------------------------------
        # EXPENSES
        # -----------------------------------------

        expenses = b.expenses.all()

        if start_datetime:
            expenses = expenses.filter(
                created_at__gte=start_datetime
            )

        if end_datetime:
            expenses = expenses.filter(
                created_at__lte=end_datetime
            )

        spent = (
            expenses.aggregate(s=Sum('amount'))['s']
            or Decimal('0')
        )

        # -----------------------------------------
        # BALANCE
        # -----------------------------------------

        balance = income - spent

        rows.append({
            'branch': b,
            'income': income,
            'spent': spent,
            'balance': balance,
        })

    # -----------------------------------------
    # GRAND TOTALS
    # -----------------------------------------

    totals = {
        'income': sum(
            r['income'] for r in rows
        ),
        'spent': sum(
            r['spent'] for r in rows
        ),
        'balance': sum(
            r['balance'] for r in rows
        ),
    }

    # -----------------------------------------
    # AUDIT LOG
    # -----------------------------------------

    audit = AuditLog.objects.select_related('user')

    if start_datetime:
        audit = audit.filter(
            created_at__gte=start_datetime
        )

    if end_datetime:
        audit = audit.filter(
            created_at__lte=end_datetime
        )

    audit = audit[:30]

    return render(
        request,
        'panel/finance.html',
        {
            'rows': rows,
            'totals': totals,
            'audit': audit,
            'start_value': start_value or '',
            'end_value': end_value or '',
        }
    )
@owner_required
def branches(request):
    if request.method == 'POST':
        Branch.objects.create(
            name=request.POST['name'], location=request.POST['location'],
            address=request.POST['address'], phone=request.POST['phone'],
            email=request.POST.get('email', ''))
        log(request.user, f"Branch created: {request.POST['name']}")
        messages.success(request, 'Branch created.')
        return redirect('branches')
    return render(request, 'panel/branches.html',
                  {'branches': Branch.objects.all(), 'staff': User.objects.exclude(role='CUSTOMER')})


# ---------- owner-only: HUB calculation per branch ----------
# Columns (same as the owner's Google sheet):
#   A Date | B Sender | C Receiver | D Country | E Weight | F Total Income |
#   G Per Kg Rate | H Custom + Insurance | I Additional Charges |
#   J Remaining Charge | K Hub Payment = E*G+H+I | L Profit = F-K |
#   M Spot Commission = 0.3*L | N Branch Profit = 0.7*L | O Payment to hub = K+M

SPOT_SHARE = Decimal('0.3')
BRANCH_SHARE = Decimal('0.7')
_TWO = Decimal('0.01')


def _dec(raw, default):
    """Parse a user-typed number; fall back to default when blank/invalid."""
    try:
        raw = (raw or '').strip().replace(',', '')
        return Decimal(raw) if raw else default
    except InvalidOperation:
        return default


def _hub_invoices(branch, from_pk, to_pk, include_cancelled=False):
    """Invoices of ONE branch only, between two invoices (inclusive)."""
    lo, hi = sorted([int(from_pk), int(to_pk)])
    qs = (Invoice.objects.filter(branch=branch, pk__gte=lo, pk__lte=hi)
          .select_related('parcel').order_by('pk'))
    if not include_cancelled:
        qs = qs.exclude(parcel__status=Parcel.Status.CANCELLED)
    return qs


def _dec_or_none(raw):
    """Blank → None (means: fall back to the default row)."""
    raw = (raw or '').strip().replace(',', '')
    if not raw:
        return None
    try:
        v = Decimal(raw)
    except InvalidOperation:
        return None
    return v if v >= 0 else None


def _hub_rate_table(branch):
    """Rows for the rate editor: Default first, then every country from the
    rate card + any country this branch has shipped to or has a rate for."""
    saved = {r.country: r for r in branch.hub_rates.all()}
    countries = set(RateCard.objects.values_list('country', flat=True))
    countries |= set(Parcel.objects.filter(branch=branch, is_draft=False)
                     .values_list('destination_country', flat=True))
    countries |= {c for c in saved if c}
    countries = sorted({c.strip() for c in countries if c and c.strip()}, key=str.lower)
    return [{'country': c, 'rate': saved.get(c)} for c in [''] + countries]


def _hub_rows(invoices, book, overrides=None):
    """Build one calculation row per invoice. `overrides` is a dict-like
    (request.POST/GET) that may hold rate_<pk>, custom_<pk>, remaining_<pk>."""
    overrides = overrides or {}
    rows = []
    for inv in invoices:
        p = inv.parcel
        weight = inv.total_weight or Decimal('0')
        rate = _dec(overrides.get(f'rate_{inv.pk}'), book.rate_for(p.destination_country, weight))
        custom = _dec(overrides.get(f'custom_{inv.pk}'), book.custom_for(p.destination_country))
        remaining = _dec(overrides.get(f'remaining_{inv.pk}'), Decimal('0'))
        additional = _dec(overrides.get(f'additional_{inv.pk}'),inv.additional_charges_total or Decimal('0'))
        income = inv.grand_total or Decimal('0')
        hub_payment = (weight * rate + custom + additional).quantize(_TWO)
        profit = income - hub_payment
        spot = (profit * SPOT_SHARE).quantize(_TWO)
        branch_profit = (profit * BRANCH_SHARE).quantize(_TWO)
        rows.append({
            'inv': inv, 'date': timezone.localtime(inv.created_at).date(),
            'sender': p.sender_name, 'receiver': p.receiver_name,
            'country': p.destination_country, 'weight': weight, 'income': income,
            'rate': rate, 'custom': custom, 'additional': additional,
            'remaining': remaining, 'hub_payment': hub_payment, 'profit': profit,
            'spot': spot, 'branch_profit': branch_profit,
            'payment_to_hub': hub_payment + spot,
            'cancelled': p.status == Parcel.Status.CANCELLED,
        })
    return rows


def _hub_totals(rows):
    keys = ['weight', 'income', 'custom', 'additional', 'remaining', 'hub_payment',
            'profit', 'spot', 'branch_profit', 'payment_to_hub']
    return {k: sum((r[k] for r in rows), Decimal('0')) for k in keys}


@owner_required
def hub_calculation(request):
    """Pick a branch → set its HUB per-kg slabs per country → pick an
    invoice range → preview & adjust per-row rates → download Excel."""
    branches = Branch.objects.all().order_by('name')
    branch = None
    branch_id = request.POST.get('branch') or request.GET.get('branch')
    if branch_id:
        branch = get_object_or_404(Branch, pk=branch_id)

    # ---- save the branch's per-country slab rates ----
    if request.method == 'POST' and request.POST.get('action') == 'save_rates' and branch:
        changes = []
        with transaction.atomic():
            for i in range(int(request.POST.get('rate_rows') or 0)):
                country = (request.POST.get(f'country_{i}') or '').strip()
                vals = {
                    'rate_below_10': _dec_or_none(request.POST.get(f'below10_{i}')),
                    'rate_10_to_20': _dec_or_none(request.POST.get(f'mid_{i}')),
                    'rate_20_plus': _dec_or_none(request.POST.get(f'plus20_{i}')),
                    'custom_insurance': _dec_or_none(request.POST.get(f'custom_{i}')),
                }
                existing = HubRate.objects.filter(branch=branch, country=country).first()
                if all(v is None for v in vals.values()):
                    if existing:
                        existing.delete()
                        changes.append(f'{country or "Default"}: cleared')
                    continue
                if existing and all(getattr(existing, k) == v for k, v in vals.items()):
                    continue
                HubRate.objects.update_or_create(branch=branch, country=country, defaults=vals)
                changes.append(f'{country or "Default"}: <10kg {vals["rate_below_10"]}, '
                               f'10–19.5kg {vals["rate_10_to_20"]}, 20kg+ {vals["rate_20_plus"]}, '
                               f'custom {vals["custom_insurance"]}')
        if changes:
            log(request.user, f'HUB rates for {branch.name} — ' + '; '.join(changes))
        messages.success(request, f'HUB rates saved for {branch.name}.')
        url = f"{request.path}?branch={branch.pk}"
        if request.POST.get('from') and request.POST.get('to'):
            url += f"&from={request.POST['from']}&to={request.POST['to']}"
            if request.POST.get('include_cancelled'):
                url += '&include_cancelled=1'
        return redirect(url)

    branch_invoices = []
    rows, totals = [], None
    from_pk, to_pk = request.GET.get('from'), request.GET.get('to')
    include_cancelled = bool(request.GET.get('include_cancelled'))
    if branch:
        branch_invoices = (Invoice.objects.filter(branch=branch)
                           .select_related('parcel').order_by('pk'))
        if from_pk and to_pk:
            try:
                rows = _hub_rows(_hub_invoices(branch, from_pk, to_pk, include_cancelled),
                                 HubRateBook(branch))
                totals = _hub_totals(rows)
            except ValueError:
                messages.error(request, 'Choose a valid invoice range.')

    return render(request, 'panel/hub_calculation.html', {
        'branches': branches, 'branch': branch,
        'rate_table': _hub_rate_table(branch) if branch else [],
        'branch_invoices': branch_invoices, 'rows': rows, 'totals': totals,
        'from_pk': from_pk or '', 'to_pk': to_pk or '',
        'include_cancelled': include_cancelled,
    })


@owner_required
def hub_calculation_excel(request):
    """Excel download of the calculation. Uses the per-row rate / custom /
    remaining values the owner adjusted on screen. Formulas are live, so the
    file still recalculates if a number is changed in Excel."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.properties import PageSetupProperties

    if request.method != 'POST':
        return redirect('hub_calculation')
    branch = get_object_or_404(Branch, pk=request.POST.get('branch'))
    try:
        invoices = _hub_invoices(branch, request.POST['from'], request.POST['to'],
                                 bool(request.POST.get('include_cancelled')))
    except (KeyError, ValueError):
        messages.error(request, 'Choose a valid invoice range.')
        return redirect(f"{reverse('hub_calculation')}?branch={branch.pk}")
    rows = _hub_rows(invoices, HubRateBook(branch), request.POST)
    if not rows:
        messages.error(request, 'No invoices of this branch in that range.')
        return redirect(f"{reverse('hub_calculation')}?branch={branch.pk}")

    wb = Workbook()
    ws = wb.active
    ws.title = 'Hub Calculation'

    thin = Side(style='thin', color='000000')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    bold = Font(name='Arial', size=10, bold=True)
    normal = Font(name='Arial', size=10)
    head_fill = PatternFill('solid', start_color='D9E1F2')
    total_fill = PatternFill('solid', start_color='FFF2CC')
    money = '#,##0.00'

    headers = ['Date', 'Sender Name', 'Receiver Name', 'Country', 'Weight', 'Total Income',
               'Per Kg Rate', 'Custom + Insurance', 'Additional Charges', 'Remaining Charge',
               'Hub Payment', 'Profit', 'Spot Commission', 'Branch Profit', 'Payment to hub',
               'Invoice No']
    widths = [18, 22, 24, 15, 9, 13, 11, 12, 12, 12, 13, 13, 13, 13, 14, 18]
    for i, (h, w) in enumerate(zip(headers, widths), 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font, c.fill, c.border = bold, head_fill, border
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.column_dimensions[c.column_letter].width = w
    ws.row_dimensions[1].height = 30

    for r, row in enumerate(rows, start=2):
        values = [
            row['date'], row['sender'], row['receiver'], row['country'],
            float(row['weight']), float(row['income']), float(row['rate']),
            float(row['custom']), float(row['additional']), float(row['remaining']),
            f'=E{r}*G{r}+H{r}+I{r}',      # K Hub Payment
            f'=F{r}-K{r}',                # L Profit
            f'=0.3*L{r}',                 # M Spot Commission
            f'=0.7*L{r}',                 # N Branch Profit
            f'=K{r}+M{r}',                # O Payment to hub
            row['inv'].invoice_no,
        ]
        for col, v in enumerate(values, 1):
            c = ws.cell(row=r, column=col, value=v)
            c.font, c.border = normal, border
            if col == 1:
                c.number_format = 'd mmmm yyyy'
                c.alignment = Alignment(horizontal='right')
            elif 6 <= col <= 15:
                c.number_format = money

    last = len(rows) + 1
    t = last + 1
    ws.cell(row=t, column=1, value='TOTAL')
    for col in [5, 6, 8, 9, 10, 11, 12, 13, 14, 15]:
        L = ws.cell(row=1, column=col).column_letter
        ws.cell(row=t, column=col, value=f'=SUM({L}2:{L}{last})')
    for col in range(1, 17):
        c = ws.cell(row=t, column=col)
        c.font, c.fill, c.border = bold, total_fill, border
        if 6 <= col <= 15:
            c.number_format = money

    ws.freeze_panes = 'A2'
    first_no, last_no = rows[0]['inv'].invoice_no, rows[-1]['inv'].invoice_no
    title = f'{branch.name} — HUB calculation — {first_no} to {last_no}'

    # print setup: landscape, one page wide, branch + range on every page
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = '1:1'
    ws.print_area = f'A1:P{t}'
    ws.oddHeader.center.text = title.replace('&', '&&')
    ws.oddFooter.right.text = 'Page &P of &N'

    # second sheet: what was used to make this calculation
    info = wb.create_sheet('Info')
    for i, (k, v) in enumerate([
        ('Branch', branch.name),
        ('Invoice range', f'{first_no} to {last_no}'),
        ('Invoices included', len(rows)),
        ('Spot commission', '30% of profit'),
        ('Branch profit', '70% of profit'),
        ('Generated by', request.user.get_full_name() or request.user.username),
        ('Generated at', timezone.localtime().strftime('%d %b %Y %H:%M')),
    ], start=1):
        info.cell(row=i, column=1, value=k).font = bold
        info.cell(row=i, column=2, value=v)

    # saved HUB rate table for this branch (blank cells use the Default row)
    r0 = i + 2
    info.cell(row=r0, column=1, value='HUB rates (per kg)').font = bold
    for col, h in enumerate(['Country', 'Below 10 kg', '10–19.5 kg', '20 kg +',
                             'Custom + Insurance'], 1):
        c = info.cell(row=r0 + 1, column=col, value=h)
        c.font, c.fill, c.border = bold, head_fill, border
    rr = r0 + 2
    for hr in branch.hub_rates.all():
        vals = [hr.country or 'Default (all other countries)', hr.rate_below_10,
                hr.rate_10_to_20, hr.rate_20_plus, hr.custom_insurance]
        for col, v in enumerate(vals, 1):
            c = info.cell(row=rr, column=col,
                          value=float(v) if isinstance(v, Decimal) else (v if v is not None else '—'))
            c.border = border
        rr += 1
    info.column_dimensions['A'].width = 30
    info.column_dimensions['B'].width = 40
    for L in 'CDE':
        info.column_dimensions[L].width = 18

    buf = BytesIO()
    wb.save(buf)
    safe_branch = re.sub(r'[^\w\s-]', '', branch.name).strip() or 'Branch'
    filename = f'HUB {safe_branch} {first_no} to {last_no}.xlsx'
    resp = HttpResponse(buf.getvalue(),
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    log(request.user, f'HUB calculation Excel downloaded: {branch.name} {first_no} → {last_no} '
                      f'({len(rows)} invoices)')
    return resp


@owner_required
def staff_create(request):
    form = StaffCreateForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        u = form.save()
        log(request.user, f'Panel account created: {u.username} ({u.get_role_display()})')
        messages.success(request, f'Account for {u.username} created.')
        return redirect('branches')
    return render(request, 'panel/staff_form.html', {'form': form})


@owner_required
def rates_manage(request):
    if request.method == 'POST':
        RateCard.objects.update_or_create(
            country=request.POST['country'],
            defaults={'rate_per_kg': Decimal(request.POST['rate_per_kg']),
                      'delivery_days': request.POST['delivery_days'],
                      'carriers': request.POST['carriers'],
                      'flag': request.POST.get('flag', '')})
        log(request.user, f"Rate saved: {request.POST['country']} NPR {request.POST['rate_per_kg']}/kg")
        messages.success(request, 'Rate saved — public website updated instantly.')
        return redirect('rates_manage')
    return render(request, 'panel/rates.html',
                  {'rates': RateCard.objects.all(), 'restricted': RestrictedItem.objects.all()})


@owner_required
def restricted_add(request):
    if request.method == 'POST':
        RestrictedItem.objects.create(country=request.POST['country'],
                                      item=request.POST['item'],
                                      note=request.POST.get('note', ''))
        messages.success(request, 'Restricted item added.')
    return redirect('rates_manage')
