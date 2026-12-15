from apps.products.compliance import supply_error, prescription_required, is_medicine
from django.conf import settings
from django.db import transaction
from django.db import models
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import TruncDate, Coalesce
from django.http import HttpResponse, FileResponse
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from decimal import Decimal, InvalidOperation
from datetime import timedelta
import logging
import secrets
import re
from urllib.parse import urlencode
from rest_framework import generics, permissions, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import Address, User
from apps.accounts.bot_protection import enforce_checkout_risk
from apps.accounts.permissions import IsAdminOrPPBInspector, IsPharmacistAdminOrPPBInspector, IsAdminUser, IsPharmacistOrAdmin
from apps.accounts.utils import log_admin_action
from apps.notifications.utils import create_notification, get_notification_preferences, notify_order_status, order_status_message
from apps.consultations.views import apply_consultation_paybill_confirmation, validate_consultation_paybill_payload
from apps.prescriptions.models import Prescription
from apps.products.models import Product, Variant, annotate_product_inventory
from apps.products.pos import refresh_pos_inventory_for_products, refresh_pos_inventory_for_variants
from avapharmacy.security import verify_hmac_signature

from .models import Cart, CartItem, Coupon, DeliveryAudit, Order, OrderEvent, OrderItem, OrderNote, OutboundOrderPush, PaymentIntent, ReturnRequest, ShippingMethod
from .integrations import push_order_to_pos
from .flutterwave import FlutterwaveAPIError, FlutterwaveClient, FlutterwaveConfigurationError
from .mpesa import MpesaAPIError, MpesaClient, MpesaConfigurationError, parse_mpesa_callback
from .payment_helpers import (
    build_paybill_account_reference,
    get_paybill_account_label,
    get_paybill_instructions,
    get_paybill_number,
    resolve_order_number_from_paybill_reference,
)
from .serializers import (
    AdminInvoiceSerializer,
    AdminPaybillReconcileSerializer,
    AdminOrderSerializer,
    AdminOrderUpdateSerializer,
    CartSerializer,
    CheckoutSerializer,
    CouponApplySerializer,
    DeliveryAuditSerializer,
    OrderNoteCreateSerializer,
    OrderTrackingLookupSerializer,
    OrderSerializer,
    PaybillWebhookSerializer,
    MpesaC2BRegisterSerializer,
    FlutterwaveInitiateSerializer,
    FlutterwaveStatusSerializer,
    OrderStatusWebhookSerializer,
    OutboundOrderPushSerializer,
    PaymentIntentCreateSerializer,
    PaymentIntentSerializer,
    PaymentWebhookSerializer,
    ReturnRequestAdminUpdateSerializer,
    ReturnRequestCreateSerializer,
    ReturnRequestSerializer,
    ShippingMethodSerializer,
)
from .stock import commit_order_inventory, release_order_inventory
from .utils import queue_order_confirmation_email, queue_order_status_email

payments_logger = logging.getLogger('payments')


class CheckoutRateThrottle(UserRateThrottle):
    scope = 'checkout'


def _truncate_event_message(message, limit=255):
    text = (message or '').strip()
    if len(text) <= limit:
        return text
    return f'{text[: max(0, limit - 1)].rstrip()}…'


def get_or_create_cart(user):
    cart, _ = Cart.objects.get_or_create(user=user)
    return cart


def create_order_event(order, event_type, message, actor=None, metadata=None):
    return OrderEvent.objects.create(
        order=order,
        actor=actor if getattr(actor, 'is_authenticated', False) else None,
        event_type=event_type,
        message=_truncate_event_message(message),
        metadata=metadata or {},
    )


TRACKING_STATUS_LABELS = {
    Order.STATUS_DRAFT: 'Order received',
    Order.STATUS_PENDING: 'Order confirmed',
    Order.STATUS_PAID: 'Payment received',
    Order.STATUS_PROCESSING: 'Being prepared',
    Order.STATUS_SHIPPED: 'On the way',
    Order.STATUS_DELIVERED: 'Delivered',
    Order.STATUS_CANCELLED: 'Cancelled',
    Order.STATUS_REFUNDED: 'Refunded',
}

TRACKING_STATUS_PROGRESS_INDEX = {
    Order.STATUS_DRAFT: 0,
    Order.STATUS_PENDING: 0,
    Order.STATUS_PAID: 0,
    Order.STATUS_PROCESSING: 1,
    Order.STATUS_SHIPPED: 2,
    Order.STATUS_DELIVERED: 3,
}

TRACKING_BASE_STEPS = [
    (Order.STATUS_PENDING, 'Order confirmed'),
    (Order.STATUS_PROCESSING, 'Being prepared'),
    (Order.STATUS_SHIPPED, 'On the way'),
    (Order.STATUS_DELIVERED, 'Delivered'),
]

ORDER_STATUS_TO_PRESCRIPTION_DISPATCH = {
    Order.STATUS_PENDING: Prescription.DISPATCH_QUEUED,
    Order.STATUS_PAID: Prescription.DISPATCH_QUEUED,
    Order.STATUS_PROCESSING: Prescription.DISPATCH_PACKED,
    Order.STATUS_SHIPPED: Prescription.DISPATCH_DISPATCHED,
    Order.STATUS_DELIVERED: Prescription.DISPATCH_DELIVERED,
}


def _sync_prescription_dispatch_for_order(order, actor=None):
    dispatch_status = ORDER_STATUS_TO_PRESCRIPTION_DISPATCH.get(order.status)
    if not dispatch_status:
        return
    prescription_ids = order.items.exclude(prescription_id=None).values_list('prescription_id', flat=True).distinct()
    from apps.prescriptions.models import PrescriptionAuditLog
    for prescription in Prescription.objects.filter(id__in=prescription_ids).exclude(dispatch_status=dispatch_status):
        previous = prescription.dispatch_status
        prescription.dispatch_status = dispatch_status
        prescription.save(update_fields=['dispatch_status', 'updated_at'])
        PrescriptionAuditLog.objects.create(prescription=prescription,
            action=f'Dispatch changed from {previous} to {dispatch_status}',
            notes=f'Order {order.order_number}: {order.status}', performed_by=actor)



def _remove_paid_order_items_from_cart(order):
    if not order.customer_id:
        return 0

    cart = Cart.objects.filter(user=order.customer).first()
    if not cart:
        return 0

    filters = Q()
    for item in order.items.all():
        if not item.variant_id:
            continue

        item_filter = Q(variant_id=item.variant_id, selected_inventory_id=item.selected_inventory_id)
        if item.prescription_item_id:
            item_filter &= Q(prescription_item_id=item.prescription_item_id)
        elif item.prescription_id:
            item_filter &= Q(prescription_id=item.prescription_id)
        elif item.prescription_reference:
            item_filter &= Q(prescription_reference=item.prescription_reference)
        else:
            item_filter &= Q(prescription__isnull=True, prescription_item__isnull=True)

        filters |= item_filter

    if not filters:
        return 0

    deleted_count, _ = CartItem.objects.filter(cart=cart).filter(filters).delete()
    return deleted_count


def _normalized_phone_tail(value):
    digits = re.sub(r'\D+', '', value or '')
    return digits[-9:] if len(digits) >= 9 else digits


def _tracking_queryset():
    return Order.objects.select_related('customer', 'shipping_method').prefetch_related('events', 'items')


def _order_tracking_contact_matches(order, contact_type, contact_value):
    if contact_type == 'email':
        return (order.shipping_email or '').strip().lower() == contact_value
    return _normalized_phone_tail(order.shipping_phone) == contact_value


def _build_tracking_steps(order):
    if order.status in (Order.STATUS_CANCELLED, Order.STATUS_REFUNDED):
        return [
            {
                'status': Order.STATUS_PENDING,
                'label': 'Order confirmed',
                'completed_at': str(order.created_at),
                'is_done': True,
                'is_current': False,
            },
            {
                'status': order.status,
                'label': TRACKING_STATUS_LABELS.get(order.status, order.get_status_display()),
                'completed_at': str(order.updated_at),
                'is_done': True,
                'is_current': True,
            },
        ]

    current_index = TRACKING_STATUS_PROGRESS_INDEX.get(order.status, 0)
    events_by_status = {event.event_type: event.created_at for event in order.events.all()}
    tracking_steps = []
    for index, (step_status, label) in enumerate(TRACKING_BASE_STEPS):
        completed_at = None
        if index <= current_index:
            completed_at = str(events_by_status.get(f'status_{step_status}', order.created_at))
        tracking_steps.append({
            'status': step_status,
            'label': label,
            'completed_at': completed_at,
            'is_done': index < current_index or (index == current_index and order.status == Order.STATUS_DELIVERED),
            'is_current': index == current_index and order.status != Order.STATUS_DELIVERED,
        })
    if order.status == Order.STATUS_DELIVERED and tracking_steps:
        tracking_steps[-1]['is_done'] = True
        tracking_steps[-1]['is_current'] = False
    return tracking_steps


def _serialize_tracking_order(order, *, include_details=True):
    payload = {
        'order_id': order.order_number,
        'order_number': order.order_number,
        'current_status': order.status,
        'current_status_label': TRACKING_STATUS_LABELS.get(order.status, order.get_status_display()),
        'estimated_delivery': getattr(order.shipping_method, 'estimated_delivery_window', '') or None,
        'tracking_steps': _build_tracking_steps(order),
        'events': [
            {
                'id': event.id,
                'event_type': event.event_type,
                'message': event.message,
                'metadata': event.metadata,
                'created_at': event.created_at,
            }
            for event in order.events.all().order_by('-created_at')
        ],
        'order': {
            'id': order.id,
            'order_number': order.order_number,
            'status': order.status,
            'status_label': TRACKING_STATUS_LABELS.get(order.status, order.get_status_display()),
            'payment_method': order.payment_method,
            'payment_method_label': order.get_payment_method_display(),
            'payment_status': order.payment_status,
            'payment_status_label': order.get_payment_status_display(),
            'delivery_method': order.delivery_method,
            'delivery_notes': order.delivery_notes,
            'subtotal': str(order.subtotal),
            'shipping_fee': str(order.shipping_fee),
            'total': str(order.total),
            'placed_at': order.placed_at or order.created_at,
            'updated_at': order.updated_at,
            'shipping_first_name': order.shipping_first_name,
            'shipping_last_name': order.shipping_last_name,
            'shipping_email': order.shipping_email,
            'shipping_phone': order.shipping_phone,
            'shipping_address': order.shipping_address,
            'items': [
                {
                    'id': item.id,
                    'product_name': item.product_name,
                    'variant_name': item.variant_name,
                    'quantity': item.quantity,
                    'subtotal': str(item.subtotal),
                }
                for item in order.items.all()
            ],
        },
    }

    payload['can_view_details'] = include_details
    if not include_details:
        payload['order'] = {key: payload['order'][key] for key in
                            ['order_number', 'status', 'status_label', 'delivery_method', 'placed_at', 'updated_at']}
        payload['events'] = [
            {'id': event['id'], 'event_type': event['event_type'],
             'message': TRACKING_STATUS_LABELS.get(event['event_type'].removeprefix('status_'), 'Order status updated.'),
             'created_at': event['created_at'], 'metadata': {}}
            for event in payload['events'] if event['event_type'].startswith('status_')
        ]
    return payload


def _product_availability_error(product, requested_quantity, *, allow_pos_refresh=False):
    if isinstance(product, Variant):
        error = supply_error(product)
        if error:
            return error
        if is_medicine(product):
            from apps.products.compliance import medicine_inventory_rows
            rows = medicine_inventory_rows(product, list(product.inventories.all()))
            usable = sum(row.stock_quantity for row in rows if row.effective_status not in {'damaged', 'expired'})
            if usable < requested_quantity:
                return 'Verified, unexpired medicine batches with supplier and lot traceability are required before purchase.'
    if not product.is_active or (isinstance(product, Variant) and not product.product.is_active):
        return f'{product.name} is no longer active.'
    if isinstance(product, Product) and product.uses_variant_inventory:
        return f'Select a product variant for {product.name} before adding it to cart.'
    if hasattr(product, '_get_inventory_values'):
        inventory_values = product._get_inventory_values()
        stock_quantity = inventory_values.get('stock_quantity', 0)
        allow_backorder = inventory_values.get('allow_backorder', False)
        available_quantity = product.available_quantity
    else:
        stock_quantity = product.stock_quantity
        allow_backorder = product.allow_backorder
        available_quantity = product.available_quantity

    if requested_quantity <= stock_quantity:
        return None
    if allow_backorder and requested_quantity <= available_quantity:
        return None
    if allow_pos_refresh:
        if isinstance(product, Product):
            refresh_pos_inventory_for_products([product], force=True)
        elif isinstance(product, Variant):
            refresh_pos_inventory_for_variants([product], force=True)
        if hasattr(product, '_get_inventory_values'):
            inventory_values = product._get_inventory_values()
            stock_quantity = inventory_values.get('stock_quantity', 0)
            allow_backorder = inventory_values.get('allow_backorder', False)
            available_quantity = product.available_quantity
        else:
            stock_quantity = product.stock_quantity
            allow_backorder = product.allow_backorder
            available_quantity = product.available_quantity
        if requested_quantity <= stock_quantity:
            return None
        if allow_backorder and requested_quantity <= available_quantity:
            return None
    if stock_quantity == 0 and not allow_backorder:
        return f'{product.name} is out of stock.'
    return f'{product.name} only has {available_quantity} unit(s) available.'


def _cart_inventory_object(item):
    return item.variant or item.product


def _get_prescription_product_match(user, prescription_reference, product, prescription=None, prescription_item=None):
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    from apps.prescriptions.models import PrescriptionItem, Prescription

    queryset = PrescriptionItem.objects.select_related('prescription', 'product').filter(
        prescription__patient=user,
        prescription__status=Prescription.STATUS_APPROVED,
        product=product,
    )
    if prescription_item is not None:
        return queryset.filter(pk=prescription_item.pk).first()
    if prescription is not None:
        return queryset.filter(prescription=prescription).first()
    if not prescription_reference:
        return None
    return queryset.filter(prescription__reference=prescription_reference).first()


def _prescription_cart_error(user, product, prescription_reference, requested_quantity, *, prescription=None, prescription_item=None, variant=None):
    if not any([prescription_reference, prescription, prescription_item]):
        return f'{product.name} requires an approved prescription before it can be added to cart.'
    match = _get_prescription_product_match(
        user,
        prescription_reference,
        product,
        prescription=prescription,
        prescription_item=prescription_item,
    )
    if not match:
        return f'{product.name} is not linked to an approved prescription for this account.'
    from apps.prescriptions.dispensing import dispensing_error
    return dispensing_error(match, variant, requested_quantity)


OTC_SCREENING_REQUIRED_FIELDS = {
    'intended_user',
    'age_group',
    'symptoms_or_reason',
    'allergies',
    'current_medicines',
    'pregnant_or_breastfeeding',
    'counseling_acknowledged',
}


def _as_payload_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            import json
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _variant_requires_otc_screening(variant):
    return bool(variant and variant.prescription_classification == 'otc')


def _otc_screening_error(variant, screening):
    if not _variant_requires_otc_screening(variant):
        return None
    payload = _as_payload_dict(screening)
    missing = [
        key for key in OTC_SCREENING_REQUIRED_FIELDS
        if payload.get(key) in (None, '', [])
    ]
    if missing:
        return (
            f'{variant.product.name} requires OTC pharmacist-screening details before checkout: '
            f'{", ".join(missing)}.'
        )
    for key in OTC_SCREENING_REQUIRED_FIELDS - {'counseling_acknowledged'}:
        if not isinstance(payload.get(key), str) or not payload[key].strip() or len(payload[key]) > 3000:
            return f'OTC screening field {key} must contain clear text of at most 3000 characters.'
    if payload.get('counseling_acknowledged') is not True:
        return f'{variant.product.name} requires confirmation that medicine counseling information was provided.'
    return None


def validate_cart_items(items):
    errors = []
    for item in items:
        inventory_object = _cart_inventory_object(item)
        from apps.support.compliance import assessment_error, medicine_frequency_risk
        assessment = assessment_error(item) or medicine_frequency_risk(item)
        if assessment:
            errors.append(assessment)
        error = _product_availability_error(inventory_object, item.quantity, allow_pos_refresh=True)
        if error:
            errors.append(error)
        if item.variant and (prescription_required(item.variant) or item.prescription_id or item.prescription_item_id):
            prescription_error = _prescription_cart_error(
                getattr(item.cart, 'user', None),
                item.product,
                item.prescription_reference,
                item.quantity,
                prescription=item.prescription,
                prescription_item=item.prescription_item,
                variant=item.variant,
            )
            if prescription_error:
                errors.append(prescription_error)
        elif item.variant:
            otc_error = _otc_screening_error(item.variant, item.otc_screening)
            if otc_error:
                errors.append(otc_error)
    return errors


def load_checkout_items(cart, prescription_reference='', *, lock_variants=False):
    items = list(
        cart.items.select_related('variant', 'variant__product', 'variant__product__brand')
        .order_by('id')
    )
    if prescription_reference:
        items = [item for item in items if item.prescription_reference == prescription_reference]
    if lock_variants and items:
        variants = {
            variant.id: variant
            for variant in Variant.objects.select_for_update().filter(
                id__in=[item.variant_id for item in items if item.variant_id]
            )
        }
        from apps.prescriptions.models import PrescriptionItem
        list(PrescriptionItem.objects.select_for_update().filter(
            pk__in=[item.prescription_item_id for item in items if item.prescription_item_id]
        ).order_by('pk'))
        for item in items:
            if item.variant_id:
                item.variant = variants.get(item.variant_id)
    return items


def build_order_totals(cart, shipping_method=None, items=None, delivery_method=None):
    if items is None:
        subtotal = cart.total
        discount_total = cart.discount_total
    else:
        items = list(items)
        pricing_subtotal = sum(item.variant.price * item.quantity for item in items)
        for item in items:
            item._pricing_subtotal = pricing_subtotal
        subtotal = sum(item.subtotal for item in items)
        discount_total = Decimal('0.00')
        if cart.coupon and cart.coupon.is_available(cart.user):
            discount_total = cart.coupon.calculate_discount(sum((row.subtotal for row in items if not prescription_required(row.variant)), Decimal('0.00')))
    discounted_subtotal = subtotal - discount_total
    if delivery_method == 'store_pickup':
        shipping_fee = Decimal('0.00')
    elif shipping_method:
        shipping_fee = shipping_method.calculate_fee(discounted_subtotal)
    else:
        shipping_fee = (Decimal('0.00') if not subtotal or discounted_subtotal >= Decimal(str(settings.FREE_SHIPPING_THRESHOLD))
                        else Decimal(str(settings.SHIPPING_FEE)))
    total = discounted_subtotal + shipping_fee
    return subtotal, discount_total, shipping_fee, total


def resolve_mpesa_stk_amount(order_total):
    if str(getattr(settings, 'MPESA_ENVIRONMENT', 'sandbox')).lower() != 'sandbox':
        return order_total
    raw_override = str(getattr(settings, 'MPESA_STK_PUSH_AMOUNT_OVERRIDE', '') or '').strip()
    if not raw_override:
        return order_total
    try:
        override = Decimal(raw_override)
    except (InvalidOperation, TypeError, ValueError):
        return order_total
    return override if override > 0 else order_total


def snapshot_cart_to_order(order, cart_items):
    from apps.support.compliance import matching_assessment
    order.items.all().delete()
    for item in cart_items:
        assessment = matching_assessment(item) if item.variant.prescription_classification == 'otc' else None
        OrderItem.objects.create(
            order=order, variant=item.variant, product_name=item.product.name,
            selected_inventory_id=item.selected_inventory_id,
            product_sku=item.product.get_display_sku(), quantity=item.quantity,
            variant_name=item.variant.name, variant_sku=item.variant.sku,
            unit_price=item.unit_price, prescription_reference=item.prescription_reference,
            prescription=item.prescription, prescription_item=item.prescription_item,
            otc_screening=item.otc_screening or {}, medicine_assessment=assessment,
        )
    _sync_prescription_dispatch_for_order(order)


def persist_checkout_address(user, data):
    existing_address = data.get('saved_address')
    save_requested = bool(data.get('save_address'))
    set_default = bool(data.get('set_default_address'))

    if existing_address:
        if set_default and not existing_address.is_default:
            Address.objects.filter(user=user).exclude(pk=existing_address.pk).update(is_default=False)
            existing_address.is_default = True
            existing_address.save(update_fields=['is_default'])
        return existing_address

    if not save_requested:
        return None

    set_default = set_default or not Address.objects.filter(user=user).exists()
    if set_default:
        Address.objects.filter(user=user).update(is_default=False)

    return Address.objects.create(
        user=user,
        label=data.get('address_label') or 'Home',
        street=data['street'],
        city=data['city'],
        county=data['county'],
        is_default=set_default,
    )


def notify_order_update(order, title=None, message=None, *, send_email=None, send_sms=None):
    if not order.customer:
        return
    try:
        preferences = get_notification_preferences(order.customer)
        email_enabled = bool(preferences and preferences.order_updates_email) if send_email is None else bool(send_email)
        status_message = order_status_message(order)
        create_notification(
            recipient=order.customer,
            notification_type='order_status',
            title=title or status_message,
            message=message or status_message,
            data={'url': f'/account/orders/{order.id}', 'reference': order.order_number, 'status': order.get_status_display()},
            send_email=False,
            send_sms=bool(preferences and preferences.order_updates_sms) if send_sms is None else bool(send_sms),
        )
        if email_enabled:
            queue_order_status_email(
                order,
                subject=title or status_message,
                heading=title or status_message,
                intro=message or status_message,
            )
    except Exception:
        return


def _save_order_push_result(order, action):
    result = push_order_to_pos(order, action)
    if result is None:
        return
    create_order_event(
        order,
        event_type='order_push_succeeded' if result['ok'] else 'order_push_failed',
        message=f'Order push {action} {"succeeded" if result["ok"] else "failed"}.',
        metadata={'action': action, **result},
    )


def _record_payment_error(intent, stage, message, *, metadata=None, event_type='payment_error'):
    safe_message = (message or 'Payment failed.').strip()
    payload = dict(intent.payload or {})
    error_logs = list(payload.get('error_logs') or [])
    entry = {
        'timestamp': timezone.now().isoformat(),
        'stage': stage,
        'provider': intent.provider,
        'status': intent.status,
        'message': safe_message,
    }
    if metadata:
        entry['metadata'] = metadata

    last_entry = error_logs[-1] if error_logs else None
    is_duplicate = (
        last_entry
        and last_entry.get('stage') == entry['stage']
        and last_entry.get('message') == entry['message']
        and last_entry.get('status') == entry['status']
    )

    if not is_duplicate:
        error_logs.append(entry)
        payload['error_logs'] = error_logs[-20:]
        intent.payload = payload
        intent.last_error = safe_message[:255]
        intent.save(update_fields=['payload', 'last_error', 'updated_at'])
        create_order_event(
            intent.order,
            event_type,
            safe_message,
            metadata={'intent_reference': intent.reference, 'stage': stage, **(metadata or {})},
        )

    payments_logger.error(
        'Payment error [%s] order=%s intent=%s provider=%s status=%s message=%s metadata=%s',
        stage,
        intent.order.order_number,
        intent.reference,
        intent.provider,
        intent.status,
        safe_message,
        metadata or {},
    )


def _record_payment_notice(intent, stage, message, *, metadata=None, event_type='payment_notice'):
    safe_message = (message or '').strip()
    payload = dict(intent.payload or {})
    error_logs = list(payload.get('error_logs') or [])
    entry = {
        'timestamp': timezone.now().isoformat(),
        'stage': stage,
        'provider': intent.provider,
        'status': intent.status,
        'message': safe_message,
        'severity': 'warning',
    }
    if metadata:
        entry['metadata'] = metadata

    last_entry = error_logs[-1] if error_logs else None
    is_duplicate = (
        last_entry
        and last_entry.get('stage') == entry['stage']
        and last_entry.get('message') == entry['message']
        and last_entry.get('status') == entry['status']
    )
    if not is_duplicate:
        error_logs.append(entry)
        payload['error_logs'] = error_logs[-20:]
        intent.payload = payload
        intent.save(update_fields=['payload', 'updated_at'])
        create_order_event(
            intent.order,
            event_type,
            safe_message,
            metadata={'intent_reference': intent.reference, 'stage': stage, **(metadata or {})},
        )

    payments_logger.warning(
        'Payment notice [%s] order=%s intent=%s provider=%s status=%s message=%s metadata=%s',
        stage,
        intent.order.order_number,
        intent.reference,
        intent.provider,
        intent.status,
        safe_message,
        metadata or {},
    )


def _mark_order_paid(order, intent, message, notify_message):
    if order.payment_status in [Order.PAYMENT_STATUS_PAID, Order.PAYMENT_STATUS_REFUNDED]:
        return
    order.payment_status = Order.PAYMENT_STATUS_PAID
    order.payment_reference = intent.provider_reference or intent.reference
    if order.status == Order.STATUS_DRAFT:
        order.status = Order.STATUS_PAID
    if not order.placed_at:
        order.placed_at = timezone.now()
    order.save(update_fields=['payment_status', 'payment_reference', 'status', 'placed_at', 'updated_at'])
    _sync_prescription_dispatch_for_order(order)
    _remove_paid_order_items_from_cart(order)
    create_order_event(
        order,
        'payment_succeeded',
        message,
        metadata={'intent_reference': intent.reference, 'provider_reference': intent.provider_reference},
    )
    notify_order_update(
        order,
        title=f'Payment received for {order.order_number}',
        message=notify_message,
    )
    _save_order_push_result(order, 'paid')


def _mark_order_payment_failed(order, intent, message):
    if order.payment_status in [Order.PAYMENT_STATUS_PAID, Order.PAYMENT_STATUS_REFUNDED]:
        return
    order.payment_status = Order.PAYMENT_STATUS_FAILED
    order.save(update_fields=['payment_status', 'updated_at'])
    _record_payment_error(
        intent,
        'payment_failed',
        message or 'Payment failed.',
        metadata={'provider_reference': intent.provider_reference},
        event_type='payment_failed',
    )


def _apply_order_status_transition(order, next_status, *, actor=None, message='', metadata=None):
    previous_status = order.status
    if previous_status == next_status:
        return
    validator = AdminOrderUpdateSerializer(order, data={'status': next_status}, partial=True)
    validator.is_valid(raise_exception=True)
    if next_status == Order.STATUS_CANCELLED and order.inventory_committed:
        release_order_inventory(order)
    order.status = next_status
    order.save(update_fields=['status', 'updated_at'])
    _sync_prescription_dispatch_for_order(order)
    create_order_event(
        order,
        f'status_{next_status}',
        message or f'Order status changed from {previous_status} to {next_status}.',
        actor=actor,
        metadata={'previous_status': previous_status, **(metadata or {})},
    )
    notify_order_status(order)
    _save_order_push_result(order, 'updated')


def _build_flutterwave_redirect_url(request, order, intent, fallback=''):
    frontend_target = fallback or getattr(settings, 'FLUTTERWAVE_REDIRECT_URL', '') or f'{settings.FRONTEND_BASE_URL}/checkout'
    public_base = str(getattr(settings, 'PAYMENT_PUBLIC_CALLBACK_BASE_URL', '') or '').rstrip('/')
    if public_base and not public_base.startswith('https://'):
        raise FlutterwaveConfigurationError('The public payment callback base must use HTTPS.')
    callback_url = (public_base + '/api/orders/payments/flutterwave/redirect/' if public_base
                    else request.build_absolute_uri(reverse('orders-payment-flutterwave-redirect')))
    query = urlencode({
        'order_id': order.id,
        'intent_id': intent.id,
        'return_url': frontend_target,
    })
    return f'{callback_url}?{query}'


def _append_query_params(base_url, params):
    separator = '&' if '?' in base_url else '?'
    return f'{base_url}{separator}{urlencode(params)}'


def _get_order_for_payment_request(request, order_id):
    try:
        order = Order.objects.select_related('customer').prefetch_related('payment_intents').get(pk=order_id)
    except Order.DoesNotExist:
        return None, Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

    if not request.user.is_authenticated:
        return None, Response({'detail': 'Authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)
    if order.customer_id != request.user.id and request.user.role != 'admin':
        return None, Response({'detail': 'You do not have permission to access this order.'}, status=status.HTTP_403_FORBIDDEN)
    return order, None


def _upsert_flutterwave_card_intent(request, order, *, return_url=''):
    existing_success = (
        order.payment_intents
        .filter(provider=PaymentIntent.PROVIDER_CARD, status=PaymentIntent.STATUS_SUCCEEDED)
        .order_by('-created_at')
        .first()
    )
    if existing_success:
        return existing_success

    existing_active = (
        order.payment_intents
        .filter(provider=PaymentIntent.PROVIDER_CARD, status__in=[PaymentIntent.STATUS_PENDING, PaymentIntent.STATUS_REQUIRES_ACTION])
        .order_by('-created_at')
        .first()
    )
    intent = existing_active or PaymentIntent.objects.create(
        order=order,
        initiated_by=request.user,
        provider=PaymentIntent.PROVIDER_CARD,
        status=PaymentIntent.STATUS_REQUIRES_ACTION,
        amount=order.total,
        payload={'instructions': 'Redirect customer to hosted card checkout.'},
    )

    redirect_url = _build_flutterwave_redirect_url(request, order, intent, return_url)
    response_payload = FlutterwaveClient().create_card_checkout(
        payment_intent=intent,
        order=order,
        customer=request.user,
        redirect_url=redirect_url,
    )
    response_data = response_payload.get('data') or {}
    tx_ref = str(response_data.get('tx_ref') or intent.reference)

    intent.initiated_by = request.user
    intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
    intent.external_reference = tx_ref
    intent.client_secret = response_data.get('link', '')
    intent.payload = response_payload
    intent.last_error = ''
    intent.processed_at = None
    intent.save(update_fields=[
        'initiated_by', 'status', 'external_reference', 'client_secret',
        'payload', 'last_error', 'processed_at', 'updated_at',
    ])

    order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
    order.flutterwave_tx_ref = tx_ref
    order.save(update_fields=['payment_status', 'flutterwave_tx_ref', 'updated_at'])
    create_order_event(
        order,
        'payment_intent_created',
        'Card checkout link created.',
        actor=request.user,
        metadata={'intent_reference': intent.reference, 'tx_ref': tx_ref, 'checkout_url': response_data.get('link', '')},
    )
    return intent


def _merge_intent_payload(intent, extra_payload):
    payload = dict(intent.payload or {})
    payload.update(extra_payload or {})
    intent.payload = payload


def _upsert_paybill_intent(intent, *, phone, reference_code, account_reference, metadata=None):
    submitted_at = timezone.now()
    _merge_intent_payload(intent, {
        'channel': 'mpesa_paybill',
        'submitted_reference': reference_code,
        'submitted_phone': phone,
        'submitted_at': submitted_at.isoformat(),
        'paybill_number': get_paybill_number(),
        'paybill_account_label': get_paybill_account_label(),
        'paybill_instructions': get_paybill_instructions(),
        **({'metadata': metadata} if metadata else {}),
    })
    intent.phone_number = phone
    intent.external_reference = account_reference
    intent.provider_reference = reference_code
    intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
    intent.last_error = ''
    intent.processed_at = None
    intent.save(update_fields=[
        'payload', 'initiated_by', 'phone_number', 'external_reference', 'provider_reference',
        'status', 'last_error', 'processed_at', 'updated_at',
    ])
    intent.order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
    intent.order.save(update_fields=['payment_status', 'updated_at'])
    create_order_event(
        intent.order,
        'paybill_reference_submitted',
        'M-Pesa paybill transaction reference submitted for confirmation.',
        actor=intent.initiated_by,
        metadata={
            'intent_reference': intent.reference,
            'provider_reference': reference_code,
            'account_reference': account_reference,
        },
    )
    return intent


def _parse_payment_amount(value):
    if value in [None, '']:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _amount_matches_order_total(amount, order_total):
    if amount is None:
        return False
    try:
        return amount.quantize(Decimal('0.01')) == Decimal(str(order_total)).quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return False


def _is_mpesa_processing_response(payload):
    result_desc = str((payload or {}).get('ResultDesc', '') or '').strip().lower()
    if not result_desc:
        return False
    processing_markers = (
        'still under processing',
        'being processed',
        'processing',
        'pending',
        'queued',
    )
    return any(marker in result_desc for marker in processing_markers)


def _get_mpesa_sync_meta(intent):
    return dict((intent.payload or {}).get('status_sync') or {})


def _set_mpesa_sync_meta(intent, **extra):
    payload = dict(intent.payload or {})
    sync_meta = dict(payload.get('status_sync') or {})
    sync_meta.update(extra)
    payload['status_sync'] = sync_meta
    intent.payload = payload


def _parse_sync_datetime(value):
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _mpesa_sync_retry_after_seconds(message):
    text = str(message or '').lower()
    if 'rate limit' in text or '429' in text or 'spikearrest' in text:
        return max(1, int(getattr(settings, 'MPESA_STATUS_SYNC_RETRY_AFTER_429_SECONDS', 65)))
    if 'blocked by safaricom edge protection' in text or 'incapsula' in text or '403' in text:
        return max(1, int(getattr(settings, 'MPESA_STATUS_SYNC_RETRY_AFTER_403_SECONDS', 180)))
    return 0


def _mpesa_sync_next_allowed_at(intent):
    now = timezone.now()
    min_interval = max(0, int(getattr(settings, 'MPESA_STATUS_SYNC_MIN_INTERVAL_SECONDS', 15)))
    sync_meta = _get_mpesa_sync_meta(intent)
    next_allowed_at = _parse_sync_datetime(sync_meta.get('next_allowed_at'))
    if next_allowed_at and next_allowed_at > now:
        return next_allowed_at

    last_attempt_at = _parse_sync_datetime(sync_meta.get('last_attempt_at'))
    if last_attempt_at and min_interval:
        candidate = last_attempt_at + timedelta(seconds=min_interval)
        if candidate > now:
            return candidate
    return None


def _resolve_paybill_order(*, order_number='', account_reference=''):
    candidates = []
    if order_number:
        candidates.append(str(order_number).strip())
    if account_reference:
        resolved = resolve_order_number_from_paybill_reference(account_reference)
        if resolved and resolved not in candidates:
            candidates.append(resolved)

    for candidate in candidates:
        order = Order.objects.select_for_update().filter(order_number=candidate).first()
        if order is not None:
            return order

    if account_reference:
        intent = PaymentIntent.objects.select_for_update().select_related('order').filter(
            provider=PaymentIntent.PROVIDER_PAYBILL,
            external_reference=str(account_reference).strip(),
        ).order_by('-created_at').first()
        if intent is not None:
            return intent.order
    return None


def _current_paybill_shortcode():
    return str(getattr(settings, 'MPESA_C2B_SHORTCODE', '') or '').strip() or get_paybill_number()


def _validate_paybill_order_for_c2b(order, *, amount=None, business_shortcode=''):
    expected_shortcode = _current_paybill_shortcode()
    if business_shortcode and expected_shortcode and str(business_shortcode).strip() != expected_shortcode:
        return 'Invalid business shortcode.'
    if order.payment_method != Order.PAYMENT_MPESA_PAYBILL:
        return 'This order is not configured for M-Pesa paybill.'
    if order.payment_status == Order.PAYMENT_STATUS_PAID:
        return 'This order is already paid.'
    if order.status not in [Order.STATUS_DRAFT, Order.STATUS_PENDING]:
        return 'This order is not payable in its current state.'
    if amount is None:
        return 'Invalid payment amount.'
    if not _amount_matches_order_total(amount, order.total):
        return f'Expected KES {order.total} for this order.'
    return None


def _build_paybill_callback_metadata(payload, *, source):
    return {
        'source': source,
        'transaction_type': str(payload.get('TransactionType') or '').strip(),
        'transaction_reference': str(payload.get('TransID') or '').strip(),
        'transaction_time': str(payload.get('TransTime') or '').strip(),
        'amount': str(payload.get('TransAmount') or '').strip(),
        'business_shortcode': str(payload.get('BusinessShortCode') or '').strip(),
        'account_reference': str(payload.get('BillRefNumber') or '').strip(),
        'invoice_number': str(payload.get('InvoiceNumber') or '').strip(),
        'third_party_trans_id': str(payload.get('ThirdPartyTransID') or '').strip(),
        'phone_number': str(payload.get('MSISDN') or '').strip(),
        'first_name': str(payload.get('FirstName') or '').strip(),
        'middle_name': str(payload.get('MiddleName') or '').strip(),
        'last_name': str(payload.get('LastName') or '').strip(),
    }


def _apply_paybill_confirmation(order, *, raw_payload, source):
    account_reference = str(raw_payload.get('BillRefNumber') or '').strip()
    provider_reference = str(raw_payload.get('TransID') or '').strip()
    phone_number = str(raw_payload.get('MSISDN') or '').strip()
    amount = _parse_payment_amount(raw_payload.get('TransAmount'))
    callback_metadata = _build_paybill_callback_metadata(raw_payload, source=source)

    intent = PaymentIntent.objects.select_for_update().filter(
        order=order,
        provider=PaymentIntent.PROVIDER_PAYBILL,
    ).order_by('-created_at').first()
    if intent is None:
        intent = PaymentIntent.objects.create(
            order=order,
            provider=PaymentIntent.PROVIDER_PAYBILL,
            status=PaymentIntent.STATUS_PENDING,
            amount=order.total,
            external_reference=account_reference or build_paybill_account_reference(order),
            provider_reference=provider_reference,
            phone_number=phone_number,
            payload={'channel': 'mpesa_paybill', 'source': source},
        )

    intent.callback_payload = raw_payload
    _merge_intent_payload(intent, {
        'channel': 'mpesa_paybill',
        'callback': callback_metadata,
        'paybill_number': get_paybill_number(),
        'paybill_account_label': get_paybill_account_label(),
        'paybill_instructions': get_paybill_instructions(),
    })
    intent.external_reference = account_reference or intent.external_reference or build_paybill_account_reference(order)
    intent.provider_reference = provider_reference or intent.provider_reference
    intent.phone_number = phone_number or intent.phone_number
    intent.processed_at = timezone.now()

    already_paid = order.payment_status == Order.PAYMENT_STATUS_PAID and intent.status == PaymentIntent.STATUS_SUCCEEDED
    mismatch_message = _validate_paybill_order_for_c2b(
        order,
        amount=amount,
        business_shortcode=raw_payload.get('BusinessShortCode', ''),
    )
    if mismatch_message == 'This order is already paid.':
        mismatch_message = ''

    if mismatch_message:
        intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
        intent.last_error = mismatch_message
        intent.save(update_fields=[
            'payload', 'callback_payload', 'external_reference', 'provider_reference',
            'phone_number', 'processed_at', 'status', 'last_error', 'updated_at',
        ])
        if order.payment_status != Order.PAYMENT_STATUS_PAID:
            order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
            order.save(update_fields=['payment_status', 'updated_at'])
        create_order_event(
            order,
            'paybill_confirmation_review',
            mismatch_message,
            metadata={'intent_reference': intent.reference, **callback_metadata},
        )
        return intent, False

    intent.status = PaymentIntent.STATUS_SUCCEEDED
    intent.last_error = ''
    intent.save(update_fields=[
        'payload', 'callback_payload', 'external_reference', 'provider_reference',
        'phone_number', 'processed_at', 'status', 'last_error', 'updated_at',
    ])
    if not already_paid:
        _mark_order_paid(
            order,
            intent,
            f'M-Pesa paybill payment confirmed automatically via {source}.',
            'Your M-Pesa paybill payment was confirmed successfully.',
        )
    return intent, True


def _flutterwave_transaction_id_for_reference(intent):
    response = FlutterwaveClient().verify_transaction_by_reference(intent.reference)
    data = response.get('data') or {}
    if str(response.get('status', '')).lower() != 'success' or data.get('tx_ref') != intent.reference or not data.get('id'):
        raise FlutterwaveAPIError('No verified transaction matches this payment reference yet.')
    return str(data['id'])


def _sync_flutterwave_intent(intent, transaction_id):
    if intent.status == PaymentIntent.STATUS_SUCCEEDED:
        return
    expected_references = {intent.reference, intent.external_reference} - {'', None}
    response = FlutterwaveClient().verify_transaction(transaction_id)
    data = response.get('data') or {}
    status_value = str(data.get('status', '')).lower()
    amount = data.get('amount')
    currency = str(data.get('currency') or '')
    tx_ref = str(data.get('tx_ref') or '')
    tx_id = str(data.get('id') or '')

    intent.payload = {**intent.payload, 'verification': response}
    intent.callback_payload = data
    intent.processed_at = timezone.now()
    intent.provider_reference = str(data.get('flw_ref') or data.get('id') or intent.provider_reference)

    try:
        verified_amount = Decimal(str(amount))
    except (InvalidOperation, TypeError):
        verified_amount = None

    if (
        str(response.get('status', '')).lower() == 'success'
        and status_value == 'successful'
        and currency.upper() == intent.currency.upper()
        and tx_ref in expected_references
        and tx_id == str(transaction_id)
        and verified_amount is not None
        and verified_amount.is_finite()
        and verified_amount == intent.amount
    ):
        intent.status = PaymentIntent.STATUS_SUCCEEDED
        intent.last_error = ''
    else:
        intent.status = PaymentIntent.STATUS_FAILED
        intent.last_error = response.get('message') or data.get('processor_response') or 'Card payment verification failed.'
    intent.save(update_fields=[
        'payload', 'callback_payload', 'processed_at', 'provider_reference',
        'external_reference', 'status', 'last_error', 'updated_at',
    ])
    order = intent.order
    order.flutterwave_tx_ref = tx_ref
    order.flutterwave_tx_id = tx_id
    order.save(update_fields=['flutterwave_tx_ref', 'flutterwave_tx_id', 'updated_at'])
    return response


class CartView(generics.RetrieveAPIView):
    serializer_class = CartSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return get_or_create_cart(self.request.user)


class CartItemCreateView(generics.CreateAPIView):
    serializer_class = CartSerializer
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request, *args, **kwargs):
        cart = get_or_create_cart(request.user)
        product_id = request.data.get('product_id')
        variant_id = request.data.get('variant_id')
        quantity = request.data.get('quantity', 1)
        prescription_reference = request.data.get('prescription_reference') or request.data.get('prescription_id')
        prescription_pk = request.data.get('prescription')
        prescription_item_pk = request.data.get('prescription_item')
        otc_screening = _as_payload_dict(request.data.get('otc_screening'))

        try:
            if isinstance(quantity, bool) or not re.fullmatch(r'[0-9]+', str(quantity)):
                raise ValueError('Quantity must be a whole number')
            quantity = int(quantity)
            if quantity < 1:
                return Response({'quantity': 'Must be at least 1.'}, status=status.HTTP_400_BAD_REQUEST)
        except (TypeError, ValueError):
            return Response({'quantity': 'Invalid quantity.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            product = Product.objects.select_related('brand').get(pk=product_id, is_active=True)
        except Product.DoesNotExist:
            return Response({'detail': 'Product not found.'}, status=status.HTTP_404_NOT_FOUND)

        variant = None
        if variant_id:
            try:
                variant = Variant.objects.get(pk=variant_id, product=product, is_active=True)
            except Variant.DoesNotExist:
                return Response({'detail': 'Variant not found for this product.'}, status=status.HTTP_404_NOT_FOUND)
        elif product.uses_variant_inventory:
            return Response(
                {'detail': f'Select a product variant for {product.name} before adding it to cart.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        prescription = None
        prescription_item = None
        if prescription_pk or prescription_item_pk:
            from apps.prescriptions.models import Prescription, PrescriptionItem

            if prescription_pk:
                try:
                    prescription = Prescription.objects.get(
                        pk=prescription_pk,
                        patient=request.user,
                        status=Prescription.STATUS_APPROVED,
                    )
                except Prescription.DoesNotExist:
                    return Response({'detail': 'Approved prescription not found.'}, status=status.HTTP_400_BAD_REQUEST)

            if prescription_item_pk:
                prescription_item = (
                    PrescriptionItem.objects.select_related('prescription', 'product')
                    .filter(
                        pk=prescription_item_pk,
                        prescription__patient=request.user,
                        prescription__status=Prescription.STATUS_APPROVED,
                    )
                    .first()
                )
                if not prescription_item:
                    return Response({'detail': 'Approved prescription item not found.'}, status=status.HTTP_400_BAD_REQUEST)
                prescription = prescription_item.prescription
                prescription_reference = prescription.reference
        elif prescription_reference:
            from apps.prescriptions.models import Prescription, PrescriptionItem

            prescription = Prescription.objects.filter(
                reference=prescription_reference,
                patient=request.user,
                status=Prescription.STATUS_APPROVED,
            ).first()
            if prescription:
                prescription_item = PrescriptionItem.objects.select_related('prescription', 'product').filter(
                    prescription=prescription,
                    product=product,
                ).first()

        selected_inventory_id = (prescription_item.selected_inventory_id if prescription_item else request.data.get('selected_inventory_id'))
        from apps.products.medication_locations import validate_inventory_selection
        try:
            validate_inventory_selection(variant, selected_inventory_id, quantity)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        existing_item_filters = {
            'cart': cart,
            'variant': variant,
            'selected_inventory_id': selected_inventory_id,
        }
        if prescription or prescription_item:
            existing_item_filters.update({
                'prescription': prescription,
                'prescription_item': prescription_item,
            })
        else:
            existing_item_filters['prescription_reference'] = prescription_reference

        existing_item = CartItem.objects.filter(**existing_item_filters).first()
        requested_total = quantity + (existing_item.quantity if existing_item else 0)
        try:
            validate_inventory_selection(variant, selected_inventory_id, requested_total)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if variant and (prescription_required(variant) or prescription or prescription_item):
            prescription_error = _prescription_cart_error(
                request.user,
                product,
                prescription_reference,
                requested_total,
                prescription=prescription,
                prescription_item=prescription_item,
                variant=variant,
            )
            if prescription_error:
                return Response({'detail': prescription_error}, status=status.HTTP_400_BAD_REQUEST)
        elif variant:
            otc_error = _otc_screening_error(variant, otc_screening)
            if otc_error:
                return Response({'detail': otc_error}, status=status.HTTP_400_BAD_REQUEST)
        inventory_object = variant or product
        error = _product_availability_error(inventory_object, requested_total, allow_pos_refresh=True)
        if error:
            return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)

        if existing_item:
            existing_item.quantity = requested_total
            if otc_screening:
                existing_item.otc_screening = otc_screening
                existing_item.save(update_fields=['quantity', 'otc_screening'])
            else:
                existing_item.save(update_fields=['quantity'])
        else:
            CartItem.objects.create(
                cart=cart,
                variant=variant,
                quantity=quantity,
                prescription_reference=prescription_reference,
                prescription=prescription,
                prescription_item=prescription_item,
                otc_screening=otc_screening,
                selected_inventory_id=selected_inventory_id,
            )

        return Response(CartSerializer(cart).data, status=status.HTTP_201_CREATED)


class CartItemUpdateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        cart = get_or_create_cart(request.user)
        try:
            item = CartItem.objects.select_related('variant', 'variant__product').get(pk=pk, cart=cart)
        except CartItem.DoesNotExist:
            return Response({'detail': 'Item not found.'}, status=status.HTTP_404_NOT_FOUND)

        quantity = request.data.get('quantity')
        try:
            if isinstance(quantity, bool) or not re.fullmatch(r'[0-9]+', str(quantity)):
                raise ValueError('Quantity must be a whole number')
            quantity = int(quantity)
            if quantity < 1:
                return Response({'quantity': 'Must be at least 1.'}, status=status.HTTP_400_BAD_REQUEST)
        except (TypeError, ValueError):
            return Response({'quantity': 'Invalid quantity.'}, status=status.HTTP_400_BAD_REQUEST)

        if item.variant and (prescription_required(item.variant) or item.prescription_id or item.prescription_item_id):
            prescription_error = _prescription_cart_error(
                request.user,
                item.product,
                item.prescription_reference,
                quantity,
                prescription=item.prescription,
                prescription_item=item.prescription_item,
                variant=item.variant,
            )
            if prescription_error:
                return Response({'detail': prescription_error}, status=status.HTTP_400_BAD_REQUEST)
        elif item.variant:
            next_screening = _as_payload_dict(request.data.get('otc_screening')) or item.otc_screening
            otc_error = _otc_screening_error(item.variant, next_screening)
            if otc_error:
                return Response({'detail': otc_error}, status=status.HTTP_400_BAD_REQUEST)
            item.otc_screening = next_screening

        from apps.products.medication_locations import validate_inventory_selection
        try:
            validate_inventory_selection(item.variant, item.selected_inventory_id, quantity)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        error = _product_availability_error(_cart_inventory_object(item), quantity, allow_pos_refresh=True)
        if error:
            return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)

        item.quantity = quantity
        item.save(update_fields=['quantity', 'otc_screening'])
        return Response(CartSerializer(cart).data)


class CartItemDeleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, pk):
        cart = get_or_create_cart(request.user)
        try:
            item = CartItem.objects.get(pk=pk, cart=cart)
        except CartItem.DoesNotExist:
            return Response({'detail': 'Item not found.'}, status=status.HTTP_404_NOT_FOUND)
        item.delete()
        return Response(CartSerializer(cart).data)


class CartClearView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        cart = get_or_create_cart(request.user)
        cart.items.all().delete()
        cart.coupon = None
        cart.save(update_fields=['coupon', 'updated_at'])
        return Response({'detail': 'Cart cleared.'})


class CartApplyCouponView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if not getattr(settings, 'CHECKOUT_COUPONS_ENABLED', False):
            return Response({'detail': 'Coupon codes are currently unavailable.'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = CouponApplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        cart = get_or_create_cart(request.user)
        try:
            coupon = Coupon.objects.get(code=serializer.validated_data['code'].upper())
        except Coupon.DoesNotExist:
            return Response({'detail': 'Coupon not found.'}, status=status.HTTP_404_NOT_FOUND)

        if not coupon.is_available(request.user):
            return Response({'detail': 'Coupon is not available.'}, status=status.HTTP_400_BAD_REQUEST)
        from apps.products.compliance import prescription_required
        eligible_subtotal = sum((item.subtotal for item in cart.items.select_related('variant') if not prescription_required(item.variant)), Decimal('0.00'))
        if eligible_subtotal <= 0:
            return Response({'detail': 'This coupon does not apply to the items in your cart.'}, status=status.HTTP_400_BAD_REQUEST)
        if eligible_subtotal < coupon.minimum_subtotal:
            return Response({'detail': 'Eligible items do not meet the coupon minimum spend.'}, status=status.HTTP_400_BAD_REQUEST)

        cart.coupon = coupon
        cart.save(update_fields=['coupon', 'updated_at'])
        return Response(CartSerializer(cart).data)


class CartRemoveCouponView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        cart = get_or_create_cart(request.user)
        cart.coupon = None
        cart.save(update_fields=['coupon', 'updated_at'])
        return Response(CartSerializer(cart).data)


class CheckoutDraftView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [CheckoutRateThrottle]

    def post(self, request):
        serializer = CheckoutSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        cart = get_or_create_cart(request.user)
        prescription_reference = data.get('prescription_reference', '')
        risk_items = load_checkout_items(cart, prescription_reference)
        if not risk_items:
            detail = (
                f'No cart items found for prescription {prescription_reference}.'
                if prescription_reference else 'Cart is empty.'
            )
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        errors = validate_cart_items(risk_items)
        if errors:
            return Response({'detail': errors}, status=status.HTTP_400_BAD_REQUEST)
        enforce_checkout_risk(request, risk_items, checkout_phone=data.get('phone', ''))

        with transaction.atomic():
            cart = get_or_create_cart(request.user)
            items = load_checkout_items(cart, prescription_reference, lock_variants=True)
            if not items:
                detail = (
                    f'No cart items found for prescription {prescription_reference}.'
                    if prescription_reference else 'Cart is empty.'
                )
                return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

            errors = validate_cart_items(items)
            if errors:
                return Response({'detail': errors}, status=status.HTTP_400_BAD_REQUEST)

            shipping_method = None
            shipping_method_id = data.get('shipping_method_id')
            if shipping_method_id:
                try:
                    shipping_method = ShippingMethod.objects.get(pk=shipping_method_id, is_active=True)
                except ShippingMethod.DoesNotExist:
                    return Response({'detail': 'Shipping method not found.'}, status=status.HTTP_404_NOT_FOUND)
            else:
                shipping_method = ShippingMethod.objects.filter(code=data.get('delivery_method', 'standard'), is_active=True).first()

            subtotal, discount_total, shipping_fee, total = build_order_totals(cart, shipping_method=shipping_method, items=items, delivery_method=data.get('delivery_method'))
            order = Order.objects.create(
                customer=request.user,
                coupon=cart.coupon if cart.coupon and cart.coupon.is_available(request.user) else None,
                coupon_code=cart.coupon.code if cart.coupon and cart.coupon.is_available(request.user) else '',
                payment_method=data['payment_method'],
                payment_status=Order.PAYMENT_STATUS_PENDING,
                delivery_method=data.get('delivery_method', 'standard'),
                delivery_notes=data.get('delivery_notes', ''),
                shipping_method=shipping_method,
                shipping_first_name=data['first_name'],
                shipping_last_name=data['last_name'],
                shipping_email=data['email'],
                shipping_phone=data['phone'],
                shipping_street=data['street'],
                shipping_city=data['city'],
                shipping_county=data['county'],
                subtotal=subtotal,
                discount_total=discount_total,
                shipping_fee=shipping_fee,
                total=total,
            )
            persist_checkout_address(request.user, data)
            snapshot_cart_to_order(order, items)
            create_order_event(
                order,
                event_type='draft_created',
                message='Checkout draft created.',
                actor=request.user,
                metadata={
                    'item_count': len(items),
                    'payment_method': order.payment_method,
                    'shipping_method': shipping_method.code if shipping_method else order.delivery_method,
                },
            )
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)


class PaymentIntentCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        serializer = PaymentIntentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            order = Order.objects.select_for_update().get(pk=data['order_id'], customer=request.user)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.payment_method not in [Order.PAYMENT_MPESA_STK, Order.PAYMENT_MPESA_PAYBILL]:
            return Response({'detail': 'Only M-Pesa orders can accept new payments.'}, status=status.HTTP_400_BAD_REQUEST)

        if order.status not in [Order.STATUS_DRAFT, Order.STATUS_PENDING]:
            return Response(
                {
                    'detail': (
                        'This order is no longer awaiting payment. '
                        'If you have already paid, refresh the page to see the updated status. '
                        'If this order was completed or cancelled, start a new checkout to make another payment.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_success = order.payment_intents.filter(
            provider=data['provider'],
            status=PaymentIntent.STATUS_SUCCEEDED,
        ).order_by('-created_at').first()
        if existing_success:
            return Response(PaymentIntentSerializer(existing_success).data)
        if order.payment_status == Order.PAYMENT_STATUS_PAID:
            return Response({'detail': 'This order has already been paid.'}, status=status.HTTP_400_BAD_REQUEST)

        provider = data['provider']
        if provider == PaymentIntent.PROVIDER_MANUAL and request.user.role != User.ADMIN:
            return Response({'detail': 'Only an administrator can record a manual payment.'}, status=status.HTTP_403_FORBIDDEN)
        existing_active = order.payment_intents.filter(
            provider=provider,
            status__in=[PaymentIntent.STATUS_PENDING, PaymentIntent.STATUS_REQUIRES_ACTION],
        ).order_by('-created_at').first()
        if existing_active and provider != PaymentIntent.PROVIDER_PAYBILL:
            return Response(PaymentIntentSerializer(existing_active).data)

        payload = {}
        client_secret = ''
        status_value = PaymentIntent.STATUS_REQUIRES_ACTION

        if provider == PaymentIntent.PROVIDER_MANUAL:
            status_value = PaymentIntent.STATUS_SUCCEEDED
        elif provider == PaymentIntent.PROVIDER_PAYBILL:
            if not get_paybill_number():
                return Response({'detail': 'M-Pesa paybill is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            if not getattr(settings, 'MPESA_C2B_URLS_REGISTERED', False):
                return Response(
                    {
                        'detail': (
                            'M-Pesa paybill callbacks are not registered yet. '
                            'Register the Daraja validation and confirmation URLs, then set '
                            'MPESA_C2B_URLS_REGISTERED=true in .env.'
                        )
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            try:
                MpesaClient().validate_c2b_configuration()
            except MpesaConfigurationError as exc:
                return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            payload = {
                'channel': 'mpesa_paybill',
                'paybill_number': get_paybill_number(),
                'paybill_account_label': get_paybill_account_label(),
                'paybill_instructions': get_paybill_instructions(),
            }
        elif provider == PaymentIntent.PROVIDER_MPESA:
            payload = {'phone': data.get('phone', ''), 'instructions': 'Await M-Pesa confirmation.'}
        elif provider == PaymentIntent.PROVIDER_CARD:
            payload = {'instructions': 'Redirect customer to hosted card checkout.'}

        intent_amount = resolve_mpesa_stk_amount(order.total) if provider == PaymentIntent.PROVIDER_MPESA else order.total

        intent = existing_active if provider == PaymentIntent.PROVIDER_PAYBILL and existing_active else PaymentIntent.objects.create(
            order=order,
            initiated_by=request.user,
            provider=provider,
            status=status_value,
            amount=intent_amount,
            client_secret=client_secret,
            payload=payload,
            phone_number=data.get('phone', ''),
        )

        if provider == PaymentIntent.PROVIDER_MANUAL:
            order.payment_status = Order.PAYMENT_STATUS_PAID
            order.payment_reference = intent.reference
            order.save(update_fields=['payment_status', 'payment_reference', 'updated_at'])
            _sync_prescription_dispatch_for_order(order)
            _remove_paid_order_items_from_cart(order)
            create_order_event(order, 'payment_captured', 'Manual payment marked as paid.', actor=request.user)
        elif provider == PaymentIntent.PROVIDER_PAYBILL:
            if order.payment_method != Order.PAYMENT_MPESA_PAYBILL:
                return Response({'detail': 'This order is not configured for M-Pesa paybill.'}, status=status.HTTP_400_BAD_REQUEST)
            intent.initiated_by = request.user
            account_reference = build_paybill_account_reference(order)
            reference_code = data.get('reference_code', '').strip()
            phone_number = data.get('phone', '').strip()
            if reference_code:
                _upsert_paybill_intent(
                    intent,
                    phone=phone_number,
                    reference_code=reference_code,
                    account_reference=account_reference,
                    metadata=data.get('metadata') or {},
                )
            else:
                _merge_intent_payload(intent, {
                    'channel': 'mpesa_paybill',
                    'paybill_number': get_paybill_number(),
                    'paybill_account_label': get_paybill_account_label(),
                    'paybill_instructions': get_paybill_instructions(),
                    **({'metadata': data.get('metadata') or {}} if data.get('metadata') else {}),
                })
                intent.external_reference = account_reference
                intent.phone_number = phone_number
                intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
                intent.last_error = ''
                intent.processed_at = None
                intent.save(update_fields=[
                    'initiated_by', 'payload', 'external_reference', 'phone_number',
                    'status', 'last_error', 'processed_at', 'updated_at',
                ])
                order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
                order.save(update_fields=['payment_status', 'updated_at'])
                create_order_event(
                    order,
                    'payment_intent_created',
                    'M-Pesa paybill initiated. Awaiting Safaricom confirmation callback.',
                    actor=request.user,
                    metadata={'intent_reference': intent.reference, 'account_reference': account_reference},
                )
        elif provider == PaymentIntent.PROVIDER_MPESA:
            try:
                mpesa_client = MpesaClient()
                normalized_phone, response_payload = mpesa_client.initiate_stk_push(
                    payment_intent=intent,
                    phone=data.get('phone', ''),
                    account_reference=order.order_number,
                    description=f'Pay {order.order_number}',
                )
            except MpesaConfigurationError as exc:
                intent.status = PaymentIntent.STATUS_FAILED
                intent.save(update_fields=['status', 'updated_at'])
                _record_payment_error(intent, 'mpesa_initiate_configuration', str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except MpesaAPIError as exc:
                intent.status = PaymentIntent.STATUS_FAILED
                intent.save(update_fields=['status', 'updated_at'])
                _mark_order_payment_failed(order, intent, str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            intent.phone_number = normalized_phone
            intent.external_reference = order.order_number
            intent.client_secret = response_payload.get('CustomerMessage', '')
            # ResponseCode acknowledges the request; it is not a payment receipt.
            intent.provider_reference = ''
            intent.merchant_request_id = response_payload.get('MerchantRequestID', '')
            intent.checkout_request_id = response_payload.get('CheckoutRequestID', '')
            intent.payload = response_payload
            intent.save(update_fields=[
                'phone_number', 'external_reference', 'client_secret', 'provider_reference',
                'merchant_request_id', 'checkout_request_id', 'payload', 'updated_at'
            ])

            order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
            order.save(update_fields=['payment_status', 'updated_at'])
            create_order_event(
                order,
                'payment_intent_created',
                'M-Pesa prompt initiated.',
                actor=request.user,
                metadata={'intent_reference': intent.reference, 'phone_number': normalized_phone},
            )
        elif provider == PaymentIntent.PROVIDER_CARD:
            try:
                intent = _upsert_flutterwave_card_intent(
                    request,
                    order,
                    return_url=data.get('return_url', ''),
                )
            except FlutterwaveConfigurationError as exc:
                intent.status = PaymentIntent.STATUS_FAILED
                intent.save(update_fields=['status', 'updated_at'])
                _record_payment_error(intent, 'card_checkout_configuration', str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except FlutterwaveAPIError as exc:
                intent.status = PaymentIntent.STATUS_FAILED
                intent.save(update_fields=['status', 'updated_at'])
                _mark_order_payment_failed(order, intent, str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        else:
            order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
            order.save(update_fields=['payment_status', 'updated_at'])
            create_order_event(
                order,
                'payment_intent_created',
                f'Payment intent created via {provider}.',
                actor=request.user,
                metadata={'intent_reference': intent.reference},
            )

        return Response(PaymentIntentSerializer(intent).data, status=status.HTTP_201_CREATED)


class FlutterwaveInitiateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        return Response({'detail': 'Card payments are disabled. Use M-Pesa STK or Paybill.'}, status=status.HTTP_410_GONE)


class FlutterwaveRedirectView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def get(self, request):
        tx_ref = str(request.query_params.get('tx_ref') or '').strip()
        transaction_id = str(request.query_params.get('transaction_id') or '').strip()
        return_url = str(
            request.query_params.get('return_url')
            or getattr(settings, 'FLUTTERWAVE_REDIRECT_URL', '')
            or f'{settings.FRONTEND_BASE_URL}/checkout'
        ).strip()

        # Some hosted checkout returns preserve our intent ID but omit tx_ref/id.
        # Recover only from our own intent, then query the provider by its reference.
        if not tx_ref and request.query_params.get('intent_id'):
            try:
                recovered = PaymentIntent.objects.select_for_update().get(
                    pk=request.query_params['intent_id'], provider=PaymentIntent.PROVIDER_CARD)
                if request.query_params.get('order_id') and str(recovered.order_id) != str(request.query_params['order_id']):
                    recovered = None
                if recovered:
                    tx_ref = recovered.reference
            except (PaymentIntent.DoesNotExist, ValueError, TypeError):
                pass

        if not tx_ref:
            return HttpResponseRedirect(_append_query_params(return_url, {'status': 'failed', 'error': 'missing_tx_ref'}))

        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(
                provider=PaymentIntent.PROVIDER_CARD,
                reference=tx_ref,
            )
        except PaymentIntent.DoesNotExist:
            return HttpResponseRedirect(_append_query_params(return_url, {'tx_ref': tx_ref, 'status': 'failed', 'error': 'payment_intent_not_found'}))

        if transaction_id or request.query_params.get('intent_id'):
            try:
                transaction_id = transaction_id or _flutterwave_transaction_id_for_reference(intent)
                _sync_flutterwave_intent(intent, transaction_id)
            except (FlutterwaveConfigurationError, FlutterwaveAPIError) as exc:
                _record_payment_error(intent, 'card_redirect_sync', str(exc))
                redirect_status = 'failed'
                redirect_params = {
                    'order_id': intent.order_id,
                    'intent_id': intent.id,
                    'tx_ref': tx_ref,
                    'transaction_id': transaction_id,
                    'status': redirect_status,
                    'error': 'verification_failed',
                }
                return HttpResponseRedirect(_append_query_params(return_url, redirect_params))

            if intent.status == PaymentIntent.STATUS_SUCCEEDED:
                _mark_order_paid(intent.order, intent, 'Card payment confirmed by redirect verification.', 'Your card payment was confirmed successfully.')
                redirect_status = 'successful'
            else:
                _mark_order_payment_failed(intent.order, intent, intent.last_error)
                redirect_status = 'failed'
        else:
            redirect_status = 'cancelled'
            if intent.status not in [PaymentIntent.STATUS_SUCCEEDED, PaymentIntent.STATUS_FAILED, PaymentIntent.STATUS_CANCELLED]:
                intent.status = PaymentIntent.STATUS_CANCELLED
                intent.last_error = 'Card checkout was closed before payment confirmation.'
                intent.processed_at = timezone.now()
                intent.save(update_fields=['status', 'last_error', 'processed_at', 'updated_at'])
                _mark_order_payment_failed(intent.order, intent, intent.last_error)

        redirect_params = {
            'order_id': intent.order_id,
            'intent_id': intent.id,
            'tx_ref': tx_ref,
            'status': redirect_status,
        }
        if transaction_id:
            redirect_params['transaction_id'] = transaction_id
        return HttpResponseRedirect(_append_query_params(return_url, redirect_params))


class FlutterwaveStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def get(self, request, tx_ref):
        serializer = FlutterwaveStatusSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        transaction_id = serializer.validated_data.get('transaction_id', '').strip()

        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(
                provider=PaymentIntent.PROVIDER_CARD,
                reference=tx_ref,
            )
        except PaymentIntent.DoesNotExist:
            return Response({'detail': 'Payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

        if intent.order.customer_id != request.user.id and request.user.role != 'admin':
            return Response({'detail': 'You do not have permission to access this payment.'}, status=status.HTTP_403_FORBIDDEN)

        transaction_id = transaction_id or intent.order.flutterwave_tx_id
        if intent.status not in [PaymentIntent.STATUS_SUCCEEDED, PaymentIntent.STATUS_FAILED, PaymentIntent.STATUS_CANCELLED]:
            try:
                transaction_id = transaction_id or _flutterwave_transaction_id_for_reference(intent)
                _sync_flutterwave_intent(intent, transaction_id)
            except (FlutterwaveConfigurationError, FlutterwaveAPIError) as exc:
                _record_payment_error(intent, 'card_status_poll', str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            if intent.status == PaymentIntent.STATUS_SUCCEEDED:
                _mark_order_paid(intent.order, intent, 'Card payment verified successfully.', 'Your card payment was confirmed successfully.')
            elif intent.status == PaymentIntent.STATUS_FAILED:
                _mark_order_payment_failed(intent.order, intent, intent.last_error)

        response_status = status.HTTP_202_ACCEPTED if intent.status == PaymentIntent.STATUS_REQUIRES_ACTION else status.HTTP_200_OK
        return Response(PaymentIntentSerializer(intent).data, status=response_status)


class FlutterwaveCallbackView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        client = FlutterwaveClient()
        raw_body = request.body or b''
        if not client.verify_signature(raw_body, request.headers):
            return Response({'detail': 'Invalid Flutterwave webhook signature.'}, status=status.HTTP_403_FORBIDDEN)

        event_data = request.data.get('data') or {}
        tx_ref = str(event_data.get('tx_ref') or '').strip()
        transaction_id = str(event_data.get('id') or '').strip()
        if not tx_ref or not transaction_id:
            return Response({'detail': 'Invalid Flutterwave webhook payload.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(
                provider=PaymentIntent.PROVIDER_CARD,
                reference=tx_ref,
            )
        except PaymentIntent.DoesNotExist:
            return Response({'detail': 'Payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

        try:
            _sync_flutterwave_intent(intent, transaction_id)
        except (FlutterwaveConfigurationError, FlutterwaveAPIError) as exc:
            _record_payment_error(intent, 'card_webhook_sync', str(exc))
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if intent.status == PaymentIntent.STATUS_SUCCEEDED:
            _mark_order_paid(intent.order, intent, 'Card payment confirmed by webhook.', 'Your card payment was confirmed successfully.')
        else:
            _mark_order_payment_failed(intent.order, intent, intent.last_error)
        return Response({'detail': 'Flutterwave webhook processed.'})


def _trusted_mpesa_callback(request):
    expected = getattr(settings, 'MPESA_CALLBACK_SECRET', '')
    supplied = request.headers.get('X-Ava-Mpesa-Secret') or request.query_params.get('token', '')
    return bool(expected and supplied and secrets.compare_digest(str(expected), str(supplied)))


class MpesaCallbackView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        if not _trusted_mpesa_callback(request):
            return Response({'detail': 'Invalid M-Pesa callback authentication.'}, status=status.HTTP_403_FORBIDDEN)
        callback = parse_mpesa_callback(request.data)
        checkout_request_id = callback['checkout_request_id']
        merchant_request_id = callback['merchant_request_id']

        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(
                provider=PaymentIntent.PROVIDER_MPESA,
                checkout_request_id=checkout_request_id,
                merchant_request_id=merchant_request_id,
            )
        except PaymentIntent.DoesNotExist:
            return Response({'ResultCode': 1, 'ResultDesc': 'Payment intent not found.'})

        if intent.status == PaymentIntent.STATUS_SUCCEEDED:
            return Response({'ResultCode': 0, 'ResultDesc': 'Already confirmed'})

        intent.callback_payload = request.data
        intent.processed_at = timezone.now()
        intent.provider_reference = callback['metadata'].get('MpesaReceiptNumber', intent.provider_reference)

        order = intent.order
        if callback['result_code'] == '0':
            intent.status = PaymentIntent.STATUS_SUCCEEDED
            intent.last_error = ''
            _mark_order_paid(order, intent, 'M-Pesa payment confirmed.', 'Your M-Pesa payment was confirmed successfully.')
        else:
            intent.status = PaymentIntent.STATUS_FAILED
            intent.last_error = callback['result_desc']
            _mark_order_payment_failed(order, intent, callback['result_desc'] or 'M-Pesa payment failed.')
        intent.save(update_fields=['callback_payload', 'processed_at', 'provider_reference', 'status', 'last_error', 'updated_at'])
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


class PaymentIntentStatusSyncView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(pk=pk, order__customer=request.user)
        except PaymentIntent.DoesNotExist:
            return Response({'detail': 'Payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

        if (
            intent.provider == PaymentIntent.PROVIDER_MPESA
            and intent.order.payment_status == Order.PAYMENT_STATUS_PAID
            and intent.status != PaymentIntent.STATUS_SUCCEEDED
        ):
            intent.status = PaymentIntent.STATUS_SUCCEEDED
            intent.last_error = ''
            if not intent.processed_at:
                intent.processed_at = timezone.now()
            if not intent.provider_reference:
                intent.provider_reference = intent.order.payment_reference
            intent.save(update_fields=['status', 'last_error', 'processed_at', 'provider_reference', 'updated_at'])
            return Response(PaymentIntentSerializer(intent).data)

        if intent.status in [
            PaymentIntent.STATUS_SUCCEEDED,
            PaymentIntent.STATUS_FAILED,
            PaymentIntent.STATUS_CANCELLED,
        ]:
            return Response(PaymentIntentSerializer(intent).data)

        if intent.provider == PaymentIntent.PROVIDER_MPESA:
            next_allowed_at = _mpesa_sync_next_allowed_at(intent)
            if next_allowed_at:
                _set_mpesa_sync_meta(
                    intent,
                    deferred_until=next_allowed_at.isoformat(),
                )
                intent.save(update_fields=['payload', 'updated_at'])
                return Response(PaymentIntentSerializer(intent).data, status=status.HTTP_202_ACCEPTED)

            _set_mpesa_sync_meta(intent, last_attempt_at=timezone.now().isoformat())
            intent.save(update_fields=['payload', 'updated_at'])
            try:
                mpesa_response = MpesaClient().query_stk_status(intent)
            except MpesaConfigurationError as exc:
                _record_payment_error(intent, 'mpesa_status_sync_configuration', str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except MpesaAPIError as exc:
                retry_after_seconds = _mpesa_sync_retry_after_seconds(str(exc))
                if retry_after_seconds:
                    next_allowed_at = timezone.now() + timedelta(seconds=retry_after_seconds)
                    _set_mpesa_sync_meta(
                        intent,
                        next_allowed_at=next_allowed_at.isoformat(),
                        last_transient_error=str(exc),
                    )
                    intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
                    intent.save(update_fields=['payload', 'status', 'updated_at'])
                    _record_payment_notice(
                        intent,
                        'mpesa_status_sync_deferred',
                        str(exc),
                        metadata={'retry_after_seconds': retry_after_seconds},
                    )
                    return Response(PaymentIntentSerializer(intent).data, status=status.HTTP_202_ACCEPTED)
                _record_payment_error(intent, 'mpesa_status_sync', str(exc))
                response_status = (
                    status.HTTP_202_ACCEPTED
                    if intent.status == PaymentIntent.STATUS_REQUIRES_ACTION
                    else status.HTTP_400_BAD_REQUEST
                )
                return Response(PaymentIntentSerializer(intent).data, status=response_status)

            intent.payload = {**intent.payload, 'status_query': mpesa_response}
            result_code = str(mpesa_response.get('ResultCode', ''))
            if result_code == '0':
                intent.status = PaymentIntent.STATUS_SUCCEEDED
                intent.last_error = ''
                _set_mpesa_sync_meta(intent, next_allowed_at='', last_transient_error='')
                intent.provider_reference = mpesa_response.get('MpesaReceiptNumber', intent.provider_reference)
                intent.processed_at = timezone.now()
                intent.save(update_fields=['payload', 'status', 'last_error', 'provider_reference', 'processed_at', 'updated_at'])
                _mark_order_paid(intent.order, intent, 'M-Pesa payment confirmed via status sync.', 'Your M-Pesa payment was confirmed successfully.')
            elif _is_mpesa_processing_response(mpesa_response):
                intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
                intent.last_error = ''
                min_interval = max(1, int(getattr(settings, 'MPESA_STATUS_SYNC_MIN_INTERVAL_SECONDS', 15)))
                _set_mpesa_sync_meta(intent, next_allowed_at=(timezone.now() + timedelta(seconds=min_interval)).isoformat())
                intent.save(update_fields=['payload', 'status', 'last_error', 'updated_at'])
                return Response(PaymentIntentSerializer(intent).data, status=status.HTTP_202_ACCEPTED)
            else:
                intent.status = PaymentIntent.STATUS_FAILED
                intent.last_error = mpesa_response.get('ResultDesc', '')
                intent.processed_at = timezone.now()
                intent.save(update_fields=['payload', 'status', 'last_error', 'processed_at', 'updated_at'])
                _mark_order_payment_failed(intent.order, intent, intent.last_error)
        elif intent.provider == PaymentIntent.PROVIDER_CARD:
            transaction_id = (
                request.data.get('transaction_id')
                or request.query_params.get('transaction_id')
                or intent.order.flutterwave_tx_id
            )
            if not transaction_id:
                return Response({'detail': 'transaction_id is required to verify this card payment.'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                _sync_flutterwave_intent(intent, transaction_id)
            except (FlutterwaveConfigurationError, FlutterwaveAPIError) as exc:
                _record_payment_error(intent, 'card_status_sync', str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            if intent.status == PaymentIntent.STATUS_SUCCEEDED:
                _mark_order_paid(intent.order, intent, 'Card payment verified successfully.', 'Your card payment was confirmed successfully.')
            else:
                _mark_order_payment_failed(intent.order, intent, intent.last_error)
        elif intent.provider == PaymentIntent.PROVIDER_PAYBILL:
            response_status = (
                status.HTTP_202_ACCEPTED
                if intent.status in [PaymentIntent.STATUS_PENDING, PaymentIntent.STATUS_REQUIRES_ACTION]
                else status.HTTP_200_OK
            )
            return Response(PaymentIntentSerializer(intent).data, status=response_status)
        else:
            return Response({'detail': 'Unsupported payment provider for sync.'}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PaymentIntentSerializer(intent).data)


class PaymentIntentCancelView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(pk=pk, order__customer=request.user)
        except PaymentIntent.DoesNotExist:
            return Response({'detail': 'Payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

        if intent.status == PaymentIntent.STATUS_SUCCEEDED or intent.order.payment_status == Order.PAYMENT_STATUS_PAID:
            return Response({'detail': 'This payment has already been confirmed and cannot be cancelled.'}, status=status.HTTP_400_BAD_REQUEST)

        if intent.status == PaymentIntent.STATUS_CANCELLED:
            return Response(PaymentIntentSerializer(intent).data)

        if intent.status == PaymentIntent.STATUS_FAILED:
            intent.status = PaymentIntent.STATUS_CANCELLED
            intent.last_error = intent.last_error or 'Payment cancelled by customer.'
            if not intent.processed_at:
                intent.processed_at = timezone.now()
            intent.save(update_fields=['status', 'last_error', 'processed_at', 'updated_at'])
            return Response(PaymentIntentSerializer(intent).data)

        intent.status = PaymentIntent.STATUS_CANCELLED
        intent.last_error = 'Payment cancelled by customer.'
        intent.processed_at = timezone.now()
        intent.save(update_fields=['status', 'last_error', 'processed_at', 'updated_at'])

        order = intent.order
        if order.payment_status != Order.PAYMENT_STATUS_PAID:
            order.payment_status = Order.PAYMENT_STATUS_PENDING
            order.save(update_fields=['payment_status', 'updated_at'])

        create_order_event(
            order,
            'payment_cancelled',
            'Payment cancelled by customer.',
            actor=request.user,
            metadata={'intent_reference': intent.reference, 'provider': intent.provider},
        )
        return Response(PaymentIntentSerializer(intent).data)


class MpesaPaybillValidationView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        if not _trusted_mpesa_callback(request):
            return Response({'detail': 'Invalid M-Pesa callback authentication.'}, status=status.HTTP_403_FORBIDDEN)
        raw_payload = request.data or {}
        account_reference = str(raw_payload.get('BillRefNumber') or '').strip()
        amount = _parse_payment_amount(raw_payload.get('TransAmount'))
        order = _resolve_paybill_order(account_reference=account_reference)

        if order is None:
            consultation_result = validate_consultation_paybill_payload(raw_payload)
            if consultation_result is not None:
                accepted, message = consultation_result
                return Response({
                    'ResultCode': 0 if accepted else 1,
                    'ResultDesc': message,
                })
            payments_logger.warning(
                'Unmatched M-Pesa paybill validation callback account_reference=%s payload=%s',
                account_reference,
                raw_payload,
            )
            return Response({'ResultCode': 1, 'ResultDesc': 'Invalid account reference.'})

        rejection_message = _validate_paybill_order_for_c2b(
            order,
            amount=amount,
            business_shortcode=raw_payload.get('BusinessShortCode', ''),
        )
        if rejection_message:
            create_order_event(
                order,
                'paybill_validation_rejected',
                rejection_message,
                metadata=_build_paybill_callback_metadata(raw_payload, source='daraja_validation'),
            )
            return Response({'ResultCode': 1, 'ResultDesc': rejection_message})

        create_order_event(
            order,
            'paybill_validation_accepted',
            'Safaricom paybill validation accepted.',
            metadata=_build_paybill_callback_metadata(raw_payload, source='daraja_validation'),
        )
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


class MpesaPaybillConfirmationView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        if not _trusted_mpesa_callback(request):
            return Response({'detail': 'Invalid M-Pesa callback authentication.'}, status=status.HTTP_403_FORBIDDEN)
        raw_payload = request.data or {}
        account_reference = str(raw_payload.get('BillRefNumber') or '').strip()
        provider_reference = str(raw_payload.get('TransID') or '').strip()
        order = _resolve_paybill_order(account_reference=account_reference)

        if order is None:
            consultation_result = apply_consultation_paybill_confirmation(raw_payload, source='daraja_confirmation')
            if consultation_result is not None:
                return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})
            payments_logger.error(
                'Unmatched M-Pesa paybill confirmation account_reference=%s provider_reference=%s payload=%s',
                account_reference,
                provider_reference,
                raw_payload,
            )
            return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        intent, confirmed = _apply_paybill_confirmation(
            order,
            raw_payload=raw_payload,
            source='daraja_confirmation',
        )
        if not confirmed:
            payments_logger.warning(
                'M-Pesa paybill confirmation requires review order=%s intent=%s provider_reference=%s last_error=%s',
                order.order_number,
                intent.reference,
                intent.provider_reference,
                intent.last_error,
            )
        return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


class PaymentWebhookView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        flutterwave_signature = request.headers.get('flutterwave-signature') or request.headers.get('verif-hash')
        if flutterwave_signature:
            client = FlutterwaveClient()
            raw_body = request.body or b''
            if not client.verify_signature(raw_body, request.headers):
                return Response({'detail': 'Invalid Flutterwave webhook signature.'}, status=status.HTTP_403_FORBIDDEN)

            event_data = request.data.get('data') or {}
            tx_ref = event_data.get('tx_ref')
            transaction_id = event_data.get('id')
            if not tx_ref or not transaction_id:
                return Response({'detail': 'Invalid Flutterwave webhook payload.'}, status=status.HTTP_400_BAD_REQUEST)

            try:
                intent = PaymentIntent.objects.select_for_update().select_related('order').get(
                    provider=PaymentIntent.PROVIDER_CARD,
                    reference=tx_ref,
                )
            except PaymentIntent.DoesNotExist:
                return Response({'detail': 'Payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

            try:
                _sync_flutterwave_intent(intent, transaction_id)
            except (FlutterwaveConfigurationError, FlutterwaveAPIError) as exc:
                _record_payment_error(intent, 'card_webhook_sync', str(exc))
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            if intent.status == PaymentIntent.STATUS_SUCCEEDED:
                _mark_order_paid(intent.order, intent, 'Card payment confirmed by webhook.', 'Your card payment was confirmed successfully.')
            else:
                _mark_order_payment_failed(intent.order, intent, intent.last_error)
            return Response({'detail': 'Flutterwave webhook processed.'})

        expected_secret = getattr(settings, 'PAYMENT_WEBHOOK_SECRET', '')
        if not expected_secret or request.headers.get('X-Ava-Webhook-Secret') != expected_secret:
            return Response({'detail': 'Invalid webhook signature.'}, status=status.HTTP_403_FORBIDDEN)

        serializer = PaymentWebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(reference=data['reference'])
        except PaymentIntent.DoesNotExist:
            return Response({'detail': 'Payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

        if intent.status == PaymentIntent.STATUS_SUCCEEDED:
            return Response({'detail': 'Payment already confirmed.'})

        intent.status = data['status']
        intent.provider_reference = data.get('provider_reference', '')
        intent.payload = data.get('payload', intent.payload)
        intent.last_error = '' if data['status'] == PaymentIntent.STATUS_SUCCEEDED else data.get('message', '')
        intent.processed_at = timezone.now()
        intent.save()

        order = intent.order
        if intent.status == PaymentIntent.STATUS_SUCCEEDED:
            _mark_order_paid(order, intent, 'Payment confirmed by webhook.', 'Your payment was confirmed successfully.')
        elif intent.status in [PaymentIntent.STATUS_FAILED, PaymentIntent.STATUS_CANCELLED]:
            _mark_order_payment_failed(order, intent, data.get('message') or 'Payment failed.')

        return Response({'detail': 'Webhook processed.'})


class PaybillWebhookView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        expected_secret = getattr(settings, 'PAYMENT_WEBHOOK_SECRET', '')
        if not expected_secret or request.headers.get('X-Ava-Webhook-Secret') != expected_secret:
            return Response({'detail': 'Invalid webhook signature.'}, status=status.HTTP_403_FORBIDDEN)

        serializer = PaybillWebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        transaction_reference = data['transaction_reference'].strip()

        account_reference = (data.get('account_reference') or '').strip()
        order = _resolve_paybill_order(
            order_number=(data.get('order_number') or '').strip(),
            account_reference=account_reference,
        )

        if order is None:
            return Response({'detail': 'Order not found for paybill reconciliation.'}, status=status.HTTP_404_NOT_FOUND)

        status_value = data['status']
        if status_value == PaymentIntent.STATUS_SUCCEEDED:
            intent, _ = _apply_paybill_confirmation(
                order,
                raw_payload={
                    **(data.get('payload') or request.data),
                    'BillRefNumber': account_reference or build_paybill_account_reference(order),
                    'TransID': transaction_reference,
                    'MSISDN': (data.get('phone') or '').strip(),
                    'TransAmount': str(data.get('amount') or order.total),
                },
                source='legacy_paybill_webhook',
            )
        elif status_value in [PaymentIntent.STATUS_FAILED, PaymentIntent.STATUS_CANCELLED]:
            intent = PaymentIntent.objects.select_for_update().filter(
                order=order,
                provider=PaymentIntent.PROVIDER_PAYBILL,
            ).order_by('-created_at').first()
            if intent is None:
                intent = PaymentIntent.objects.create(
                    order=order,
                    provider=PaymentIntent.PROVIDER_PAYBILL,
                    status=PaymentIntent.STATUS_PENDING,
                    amount=order.total,
                    external_reference=account_reference or build_paybill_account_reference(order),
                    provider_reference=transaction_reference,
                    phone_number=(data.get('phone') or '').strip(),
                    payload={'channel': 'mpesa_paybill', 'source': 'legacy_paybill_webhook'},
                )
            intent.callback_payload = data.get('payload') or request.data
            _merge_intent_payload(intent, {
                'channel': 'mpesa_paybill',
                'paybill_number': get_paybill_number(),
                'paybill_account_label': get_paybill_account_label(),
                'paybill_instructions': get_paybill_instructions(),
            })
            intent.external_reference = account_reference or intent.external_reference or build_paybill_account_reference(order)
            intent.provider_reference = transaction_reference
            intent.phone_number = (data.get('phone') or intent.phone_number or '').strip()
            intent.processed_at = timezone.now()
            intent.status = PaymentIntent.STATUS_FAILED
            intent.last_error = data.get('message') or 'Paybill payment was not confirmed.'
            intent.save(update_fields=[
                'payload', 'callback_payload', 'external_reference', 'provider_reference',
                'phone_number', 'processed_at', 'status', 'last_error', 'updated_at',
            ])
            _mark_order_payment_failed(order, intent, intent.last_error)
        else:
            intent = PaymentIntent.objects.select_for_update().filter(
                order=order,
                provider=PaymentIntent.PROVIDER_PAYBILL,
            ).order_by('-created_at').first()
            if intent is None:
                intent = PaymentIntent.objects.create(
                    order=order,
                    provider=PaymentIntent.PROVIDER_PAYBILL,
                    status=PaymentIntent.STATUS_PENDING,
                    amount=order.total,
                    external_reference=account_reference or build_paybill_account_reference(order),
                    provider_reference=transaction_reference,
                    phone_number=(data.get('phone') or '').strip(),
                    payload={'channel': 'mpesa_paybill', 'source': 'legacy_paybill_webhook'},
                )
            intent.callback_payload = data.get('payload') or request.data
            _merge_intent_payload(intent, {
                'channel': 'mpesa_paybill',
                'paybill_number': get_paybill_number(),
                'paybill_account_label': get_paybill_account_label(),
                'paybill_instructions': get_paybill_instructions(),
            })
            intent.external_reference = account_reference or intent.external_reference or build_paybill_account_reference(order)
            intent.provider_reference = transaction_reference
            intent.phone_number = (data.get('phone') or intent.phone_number or '').strip()
            intent.processed_at = timezone.now()
            intent.status = PaymentIntent.STATUS_REQUIRES_ACTION
            intent.last_error = ''
            intent.save(update_fields=[
                'payload', 'callback_payload', 'external_reference', 'provider_reference',
                'phone_number', 'processed_at', 'status', 'last_error', 'updated_at',
            ])
            order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
            order.save(update_fields=['payment_status', 'updated_at'])
            create_order_event(
                order,
                'paybill_reconciliation_pending',
                'Paybill payment received and is awaiting final reconciliation.',
                metadata={'intent_reference': intent.reference, 'provider_reference': transaction_reference},
            )

        return Response(PaymentIntentSerializer(intent).data)


class AdminPaybillReconcileView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, pk):
        try:
            intent = PaymentIntent.objects.select_for_update().select_related('order').get(
                pk=pk,
                provider=PaymentIntent.PROVIDER_PAYBILL,
            )
        except PaymentIntent.DoesNotExist:
            return Response({'detail': 'Paybill payment intent not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = AdminPaybillReconcileSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        provider_reference = data.get('provider_reference', '').strip() or intent.provider_reference
        message = data.get('message', '').strip()
        intent.provider_reference = provider_reference
        _merge_intent_payload(intent, {
            'admin_reconciliation': {
                'actor_id': request.user.id,
                'actor_name': getattr(request.user, 'full_name', '') or getattr(request.user, 'email', ''),
                'status': data['status'],
                'message': message,
                'timestamp': timezone.now().isoformat(),
                'payload': data.get('payload') or {},
            },
        })
        intent.processed_at = timezone.now()

        if data['status'] == PaymentIntent.STATUS_SUCCEEDED:
            intent.status = PaymentIntent.STATUS_SUCCEEDED
            intent.last_error = ''
            intent.save(update_fields=['provider_reference', 'payload', 'processed_at', 'status', 'last_error', 'updated_at'])
            _mark_order_paid(
                intent.order,
                intent,
                message or 'M-Pesa paybill payment confirmed by admin.',
                'Your M-Pesa paybill payment was confirmed successfully.',
            )
        else:
            intent.status = PaymentIntent.STATUS_FAILED
            intent.last_error = message or 'Paybill payment was not confirmed.'
            intent.save(update_fields=['provider_reference', 'payload', 'processed_at', 'status', 'last_error', 'updated_at'])
            _mark_order_payment_failed(intent.order, intent, intent.last_error)

        log_admin_action(
            request.user,
            action='paybill_payment_reconciled',
            entity_type='payment_intent',
            entity_id=intent.id,
            message=f'Paybill intent {intent.reference} reconciled as {intent.status}',
            metadata={'order_number': intent.order.order_number, 'provider_reference': provider_reference},
        )
        return Response(PaymentIntentSerializer(intent).data)


class AdminMpesaPaybillRegisterUrlsView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request):
        serializer = MpesaC2BRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            client = MpesaClient()
            if serializer.validated_data.get('response_type'):
                client.c2b_response_type = serializer.validated_data['response_type']
            response_payload = client.register_c2b_urls()
        except MpesaConfigurationError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except MpesaAPIError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        log_admin_action(
            request.user,
            action='mpesa_paybill_urls_registered',
            entity_type='payment_gateway',
            entity_id=0,
            message='Registered M-Pesa paybill validation and confirmation URLs.',
            metadata={
                'response_type': client.c2b_response_type,
                'shortcode': client.c2b_shortcode,
                'validation_url': client.c2b_validation_url,
                'confirmation_url': client.c2b_confirmation_url,
                'provider_response': response_payload,
            },
        )
        return Response({
            'detail': 'M-Pesa paybill callback URLs registered successfully.',
            'next_step': 'Set MPESA_C2B_URLS_REGISTERED=true in .env and restart Django.',
            'shortcode': client.c2b_shortcode,
            'response_type': client.c2b_response_type,
            'validation_url': client.c2b_validation_url,
            'confirmation_url': client.c2b_confirmation_url,
            'provider_response': response_payload,
        })


class CheckoutFinalizeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        try:
            order = Order.objects.select_for_update().prefetch_related('items').get(pk=pk, customer=request.user)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.payment_method not in [Order.PAYMENT_MPESA_STK, Order.PAYMENT_MPESA_PAYBILL]:
            return Response({'detail': 'Only M-Pesa orders can be finalized.'}, status=status.HTTP_400_BAD_REQUEST)

        if order.status not in [Order.STATUS_DRAFT, Order.STATUS_PENDING, Order.STATUS_PAID]:
            return Response({'detail': 'Order cannot be finalized in its current state.'}, status=status.HTTP_400_BAD_REQUEST)

        if order.payment_method != Order.PAYMENT_COD and order.payment_status != Order.PAYMENT_STATUS_PAID:
            return Response({'detail': 'Payment must be confirmed before finalizing this order.'}, status=status.HTTP_400_BAD_REQUEST)

        # A retry must not revalidate consumed stock, clear a newer cart,
        # resend fulfillment work or append another finalization event.
        if order.inventory_committed:
            return Response(OrderSerializer(order, context={'request': request}).data)

        variant_ids = [item.variant_id for item in order.items.all() if item.variant_id]
        locked_variants = {
            variant.id: variant
            for variant in Variant.objects.select_for_update().filter(id__in=variant_ids)
        }

        errors = []
        for item in order.items.all():
            inventory_object = locked_variants.get(item.variant_id)
            if not inventory_object:
                errors.append(f'{item.product_name} is no longer available.')
                continue
            error = _product_availability_error(inventory_object, item.quantity, allow_pos_refresh=True)
            if error:
                errors.append(error)
        if errors:
            return Response({'detail': errors}, status=status.HTTP_400_BAD_REQUEST)

        try:
            commit_order_inventory(order)
        except ValueError as exc:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'detail': str(exc)})
        should_send_confirmation_email = order.status == Order.STATUS_DRAFT and not order.placed_at

        order.status = Order.STATUS_PENDING if order.payment_method == Order.PAYMENT_COD else Order.STATUS_PAID
        if order.payment_method == Order.PAYMENT_COD:
            order.payment_status = Order.PAYMENT_STATUS_PENDING
        order.inventory_committed = True
        if not order.placed_at:
            order.placed_at = timezone.now()
        order.save(update_fields=['status', 'payment_status', 'inventory_committed', 'placed_at', 'updated_at'])
        _sync_prescription_dispatch_for_order(order, actor=request.user)

        cart = get_or_create_cart(request.user)
        if order.payment_method == Order.PAYMENT_COD:
            _remove_paid_order_items_from_cart(order)
        if cart.coupon_id == order.coupon_id:
            cart.coupon = None
            cart.save(update_fields=['coupon', 'updated_at'])

        create_order_event(order, 'order_finalized', 'Order finalized and stock committed.', actor=request.user)
        notify_order_update(
            order,
            title=f'Order {order.order_number} placed',
            message=f'Your order total is KSh {order.total}.',
            send_email=False,
        )
        if should_send_confirmation_email:
            queue_order_confirmation_email(order)
        _save_order_push_result(order, 'created')
        return Response(OrderSerializer(order).data)


class OrderListView(generics.ListAPIView):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(customer=self.request.user).prefetch_related(
            'items', 'items__variant', 'notes', 'events', 'payment_intents', 'return_requests'
        ).select_related('coupon', 'shipping_method')


class OrderDetailView(generics.RetrieveAPIView):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(customer=self.request.user).prefetch_related(
            'items', 'items__variant', 'notes', 'events', 'payment_intents', 'return_requests'
        ).select_related('coupon', 'shipping_method')


class OrderCancelView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        try:
            order = Order.objects.select_for_update().get(pk=pk, customer=request.user)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.status not in [Order.STATUS_DRAFT, Order.STATUS_PENDING, Order.STATUS_PAID]:
            return Response(
                {'detail': f'Cannot cancel an order with status "{order.status}".'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if order.inventory_committed:
            release_order_inventory(order)

        order.status = Order.STATUS_CANCELLED
        order.save(update_fields=['status', 'updated_at'])
        create_order_event(order, 'order_cancelled', 'Order cancelled by customer.', actor=request.user)
        notify_order_update(order, title=f'Order {order.order_number} cancelled', message='Your order was cancelled.')
        _save_order_push_result(order, 'cancelled')
        return Response({'detail': 'Order cancelled successfully.'})


class ReturnRequestListCreateView(generics.ListCreateAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return ReturnRequest.objects.filter(customer=self.request.user).select_related('order', 'order_item')

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return ReturnRequestCreateSerializer
        return ReturnRequestSerializer

    def perform_create(self, serializer):
        order_id = self.kwargs.get('pk') or self.request.data.get('order_id')
        try:
            order = Order.objects.get(pk=order_id, customer=self.request.user)
        except Order.DoesNotExist as exc:
            raise serializers.ValidationError({'order_id': 'Order not found.'}) from exc

        if order.status != Order.STATUS_DELIVERED:
            raise serializers.ValidationError({'order_id': 'Only delivered orders are eligible for a return request.'})
        requested_amount = serializer.validated_data.get('requested_refund_amount', Decimal('0'))
        if requested_amount < 0 or requested_amount > order.total:
            raise serializers.ValidationError({'requested_refund_amount': 'Amount must be between zero and the order total.'})

        order_item = serializer.validated_data.get('order_item')
        if order_item and order_item.order_id != order.id:
            raise serializers.ValidationError({'order_item': 'Order item does not belong to the selected order.'})

        return_request = serializer.save(order=order, customer=self.request.user)
        create_order_event(order, 'return_requested', 'Customer requested a return.', actor=self.request.user)
        return return_request


class ReturnEvidenceDownloadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk, kind):
        from django.shortcuts import get_object_or_404
        queryset = ReturnRequest.objects.all()
        if request.user.role != 'admin':
            queryset = queryset.filter(customer=request.user)
        return_request = get_object_or_404(queryset, pk=pk)
        if kind not in ('product_photo', 'receipt'):
            return Response({'detail': 'Evidence not found.'}, status=404)
        file = getattr(return_request, kind)
        if not file:
            return Response({'detail': 'No file attached.'}, status=404)
        try:
            response = FileResponse(file.open('rb'), as_attachment=True, filename=file.name.rsplit('/', 1)[-1])
        except FileNotFoundError:
            return Response({'detail': 'The stored file is unavailable.'}, status=404)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class ShippingMethodListView(generics.ListAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = ShippingMethodSerializer
    queryset = ShippingMethod.objects.filter(is_active=True)


class AdminShippingMethodListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = ShippingMethodSerializer
    queryset = ShippingMethod.objects.all()
    filterset_fields = ['is_active']
    search_fields = ['code', 'name']

    def perform_create(self, serializer):
        shipping_method = serializer.save()
        log_admin_action(
            self.request.user,
            action='shipping_method_created',
            entity_type='shipping_method',
            entity_id=shipping_method.id,
            message=f'Created shipping method {shipping_method.code}',
        )


class AdminShippingMethodDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = ShippingMethodSerializer
    queryset = ShippingMethod.objects.all()

    def perform_update(self, serializer):
        shipping_method = serializer.save()
        log_admin_action(
            self.request.user,
            action='shipping_method_updated',
            entity_type='shipping_method',
            entity_id=shipping_method.id,
            message=f'Updated shipping method {shipping_method.code}',
        )


class AdminOrderListView(generics.ListAPIView):
    permission_classes = [IsPharmacistAdminOrPPBInspector]
    serializer_class = AdminOrderSerializer
    filterset_fields = ['status', 'payment_status', 'payment_method', 'delivery_method']
    search_fields = ['order_number', 'shipping_email', 'customer__email']
    ordering_fields = ['created_at', 'total']
    ordering = ['-created_at']

    def get_queryset(self):
        return Order.objects.all().select_related('customer', 'coupon', 'shipping_method').prefetch_related(
            'items', 'items__variant', 'notes', 'events', 'payment_intents', 'return_requests', 'delivery_audits'
        )


class AdminOrderDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsPharmacistAdminOrPPBInspector]
    queryset = Order.objects.all().select_related('customer', 'coupon', 'shipping_method').prefetch_related(
        'items', 'items__variant', 'notes', 'events', 'payment_intents', 'return_requests', 'delivery_audits'
    )

    def get_serializer_class(self):
        if self.request.method in ['PUT', 'PATCH']:
            return AdminOrderUpdateSerializer
        return AdminOrderSerializer

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', True)
        instance = self.get_object()
        instance = Order.objects.select_for_update().get(pk=instance.pk)
        prev_status = instance.status
        prev_payment_status = instance.payment_status
        if request.user.role != User.PHARMACIST and request.data.get('status') in (Order.STATUS_PROCESSING, Order.STATUS_SHIPPED, Order.STATUS_DELIVERED) and request.data.get('status') != instance.status:
            raise PermissionDenied('Pharmacists process and fulfil orders. Administrators can oversee the order and add notes.')
        if request.user.role == User.PHARMACIST:
            allowed_fields = {'status', 'delivery_method', 'delivery_notes'}
            provided_fields = set(request.data.keys())
            disallowed = provided_fields - allowed_fields
            if disallowed:
                return Response(
                    {'detail': 'Pharmacists can only update order status and delivery notes.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            next_status = request.data.get('status')
            if next_status and next_status not in [Order.STATUS_PROCESSING, Order.STATUS_SHIPPED, Order.STATUS_DELIVERED]:
                return Response(
                    {'detail': 'Pharmacists can only move orders to processing, shipped, or delivered.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        order = serializer.save()

        if order.status != prev_status:
            if order.status == Order.STATUS_CANCELLED and order.inventory_committed:
                release_order_inventory(order)
            _sync_prescription_dispatch_for_order(order, actor=request.user)
            create_order_event(
                order,
                f'status_{order.status}',
                f'Order status changed from {prev_status} to {order.status}.',
                actor=request.user,
                metadata={'previous_status': prev_status},
            )
            notify_order_status(order)
            _save_order_push_result(order, 'updated')
        if order.payment_status != prev_payment_status:
            create_order_event(
                order,
                'payment_status_changed',
                f'Payment status changed from {prev_payment_status} to {order.payment_status}.',
                actor=request.user,
            )
            _save_order_push_result(order, 'updated')

        log_admin_action(
            request.user,
            action='order_updated',
            entity_type='order',
            entity_id=order.id,
            message=f'Updated order {order.order_number}',
            metadata={'status': order.status, 'payment_status': order.payment_status},
        )
        return Response(AdminOrderSerializer(order).data)


class AdminOrderNoteView(APIView):
    permission_classes = [IsPharmacistOrAdmin]

    def post(self, request, pk):
        try:
            order = Order.objects.get(pk=pk)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
        serializer = OrderNoteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        OrderNote.objects.create(
            order=order,
            content=serializer.validated_data['content'],
            created_by=request.user
        )
        actor_label = 'Pharmacist' if request.user.role == User.PHARMACIST else 'Admin'
        create_order_event(order, 'note_added', f'{actor_label} note added to order.', actor=request.user)
        return Response(AdminOrderSerializer(order).data)


class AdminOrderRefundView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, pk):
        try:
            order = Order.objects.select_for_update().prefetch_related('items').get(pk=pk)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.payment_status == Order.PAYMENT_STATUS_REFUNDED:
            return Response(AdminOrderSerializer(order).data)

        if order.payment_status != Order.PAYMENT_STATUS_PAID:
            return Response({'detail': 'Only paid orders can be refunded.'}, status=status.HTTP_400_BAD_REQUEST)

        # Dispatched medicines must remain outside saleable stock on refund.
        # Their return is handled through quarantine/non-resale disposition.
        if order.inventory_committed and order.status not in [Order.STATUS_SHIPPED, Order.STATUS_DELIVERED]:
            release_order_inventory(order)

        reason = str(request.data.get('reason', '') or '').strip()
        if reason:
            OrderNote.objects.create(order=order, content=f'External refund record: {reason}', created_by=request.user)

        order.payment_status = Order.PAYMENT_STATUS_REFUNDED
        order.status = Order.STATUS_REFUNDED
        order.save(update_fields=['payment_status', 'status', 'updated_at'])
        create_order_event(order, 'refunded', 'External refund recorded by admin; this action does not transfer funds.', actor=request.user)
        log_admin_action(
            request.user,
            action='order_refunded',
            entity_type='order',
            entity_id=order.id,
            message=f'Refunded order {order.order_number}',
        )
        notify_order_update(order, title=f'Order {order.order_number} refunded', message='An administrator recorded your refund. Contact support for the payment reference.')
        _save_order_push_result(order, 'refunded')
        return Response(AdminOrderSerializer(order).data)


class AdminPaymentIntentListView(generics.ListAPIView):
    """Finance menu transaction list across M-Pesa, Paybill, card, and manual payments."""

    permission_classes = [IsAdminUser]
    serializer_class = PaymentIntentSerializer
    filterset_fields = ['provider', 'status', 'currency']
    search_fields = [
        'reference', 'provider_reference', 'external_reference',
        'phone_number', 'order__order_number', 'order__shipping_email',
    ]
    ordering_fields = ['created_at', 'updated_at', 'amount', 'processed_at']
    ordering = ['-created_at']

    def get_queryset(self):
        return PaymentIntent.objects.select_related('order', 'initiated_by').order_by('-created_at')


class AdminPaymentIntentDetailView(generics.RetrieveAPIView):
    """Finance menu payment-intent detail for reconciliation and audit review."""

    permission_classes = [IsAdminUser]
    serializer_class = PaymentIntentSerializer
    queryset = PaymentIntent.objects.select_related('order', 'initiated_by')


class AdminOrderPushListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = OutboundOrderPushSerializer

    def get_queryset(self):
        return OutboundOrderPush.objects.select_related('order').filter(
            status=OutboundOrderPush.STATUS_EXHAUSTED
        ).order_by('-updated_at')


class AdminOrderPushRetryView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, pk):
        try:
            push_record = OutboundOrderPush.objects.select_for_update().select_related('order').get(pk=pk)
        except OutboundOrderPush.DoesNotExist:
            return Response({'detail': 'Order push record not found.'}, status=status.HTTP_404_NOT_FOUND)

        result = push_order_to_pos(
            push_record.order,
            push_record.action,
            queue_record=push_record,
            persist_failure=True,
            max_attempts=max(1, push_record.max_attempts or settings.EXTERNAL_ORDER_MAX_ATTEMPTS),
        )
        refreshed = OutboundOrderPush.objects.get(pk=push_record.pk)
        payload = OutboundOrderPushSerializer(refreshed).data
        payload['result'] = result
        return Response(payload)


class OrderStatusWebhookView(APIView):
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        signature = request.headers.get('X-Sync-Signature', '')
        if not verify_hmac_signature(request.body, signature, settings.ORDER_STATUS_WEBHOOK_SECRET):
            return Response({'detail': 'Invalid order status signature.'}, status=status.HTTP_403_FORBIDDEN)

        serializer = OrderStatusWebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            order = Order.objects.select_for_update().get(order_number=data['order_number'])
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        _apply_order_status_transition(
            order,
            data['status'],
            message=data.get('message', '').strip() or f'Order updated to {data["status"]} by fulfillment webhook.',
            metadata={'webhook': data.get('payload', {})},
        )
        return Response(OrderSerializer(order).data)


class AdminReturnRequestListView(generics.ListAPIView):
    permission_classes = [IsAdminOrPPBInspector]
    serializer_class = ReturnRequestSerializer
    filterset_fields = ['status']
    search_fields = ['order__order_number', 'customer__email']
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']
    queryset = ReturnRequest.objects.all().select_related('order', 'customer')


class AdminReturnRequestDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAdminOrPPBInspector]
    queryset = ReturnRequest.objects.all().select_related('order', 'customer')

    def get_serializer_class(self):
        if self.request.method in ['PUT', 'PATCH']:
            return ReturnRequestAdminUpdateSerializer
        return ReturnRequestSerializer

    def perform_update(self, serializer):
        return_request = serializer.save(handled_by=self.request.user)
        create_order_event(
            return_request.order,
            'return_updated',
            f'Return request marked as {return_request.status}.',
            actor=self.request.user,
        )
        log_admin_action(
            self.request.user,
            action='return_request_updated',
            entity_type='return_request',
            entity_id=return_request.id,
            message=f'Updated return request {return_request.id}',
            metadata={'status': return_request.status},
        )


class AdminReportsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        from apps.accounts.models import User
        from apps.prescriptions.models import Prescription
        from apps.lab.models import LabRequest
        from apps.consultations.models import Consultation
        from apps.payouts.models import Payout
        from apps.support.models import SupportTicket

        range_days = max(1, int(request.query_params.get('range', 30)))
        today = timezone.now().date()
        range_start = today - timedelta(days=range_days - 1)
        prev_range_start = range_start - timedelta(days=range_days)
        prev_range_end = range_start - timedelta(days=1)
        month_start = today.replace(day=1)

        paid_orders = Order.objects.filter(payment_status=Order.PAYMENT_STATUS_PAID)
        revenue = paid_orders.aggregate(
            revenue_total=Sum('total'),
            revenue_monthly=Sum('total', filter=Q(created_at__date__gte=month_start)),
            revenue_range=Sum('total', filter=Q(created_at__date__gte=range_start)),
        )

        prev_revenue = paid_orders.filter(
            created_at__date__gte=prev_range_start,
            created_at__date__lte=prev_range_end,
        ).aggregate(t=Sum('total'))['t'] or 0

        range_orders_qs = Order.objects.exclude(status=Order.STATUS_DRAFT).filter(
            created_at__date__gte=range_start
        )
        range_orders_count = range_orders_qs.count()

        prev_orders_count = Order.objects.exclude(status=Order.STATUS_DRAFT).filter(
            created_at__date__gte=prev_range_start,
            created_at__date__lte=prev_range_end,
        ).count()

        range_revenue_val = float(revenue['revenue_range'] or 0)
        avg_order_value = range_revenue_val / range_orders_count if range_orders_count > 0 else 0
        prev_avg_order_value = float(prev_revenue) / prev_orders_count if prev_orders_count > 0 else 0

        daily_revenue = list(
            paid_orders.filter(created_at__date__gte=range_start)
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(revenue=Sum('total'), orders=Count('id'))
            .order_by('day')
        )

        top_products = list(
            OrderItem.objects.filter(order__created_at__date__gte=range_start)
            .values('product_name', 'product_sku')
            .annotate(
                quantity_sold=Sum('quantity'),
                revenue=Sum(F('unit_price') * F('quantity')),
            )
            .order_by('-revenue')[:10]
        )

        top_customers_qs = list(
            Order.objects.filter(
                payment_status=Order.PAYMENT_STATUS_PAID,
                created_at__date__gte=range_start,
                customer__isnull=False,
            )
            .values('customer__id', 'customer__first_name', 'customer__last_name', 'customer__email')
            .annotate(order_count=Count('id'), total_spend=Sum('total'))
            .order_by('-total_spend')[:10]
        )

        orders_by_county = list(
            Order.objects.exclude(status=Order.STATUS_DRAFT)
            .filter(created_at__date__gte=range_start)
            .values('shipping_county')
            .annotate(count=Count('id'), revenue=Sum('total'))
            .order_by('-count')[:8]
        )

        orders_by_shipping = list(
            Order.objects.exclude(status=Order.STATUS_DRAFT)
            .filter(created_at__date__gte=range_start)
            .values('shipping_method__name')
            .annotate(count=Count('id'))
            .order_by('-count')
        )

        new_customers_range = User.objects.filter(
            role=User.CUSTOMER, date_joined__date__gte=range_start
        ).count()

        returning_customers_range = (
            Order.objects.filter(
                payment_status=Order.PAYMENT_STATUS_PAID,
                created_at__date__gte=range_start,
                customer__isnull=False,
            )
            .values('customer')
            .annotate(c=Count('id'))
            .filter(c__gt=1)
            .count()
        )

        rx_by_status = list(Prescription.objects.values('status').annotate(count=Count('id')))
        lab_by_status = list(LabRequest.objects.values('status').annotate(count=Count('id')))

        payout_pending = Payout.objects.filter(status='pending')
        payout_paid_month = Payout.objects.filter(status='paid', paid_at__date__gte=month_start)
        payout_paid_range = Payout.objects.filter(status='paid', paid_at__date__gte=range_start)
        payouts_by_role = list(
            Payout.objects.values('role')
            .annotate(
                count=Count('id'),
                total_amount=Sum('amount'),
                pending_count=Count('id', filter=Q(status='pending')),
                pending_amount=Sum('amount', filter=Q(status='pending')),
            )
            .order_by('-total_amount')
        )

        range_paid_orders = paid_orders.filter(created_at__date__gte=range_start)
        range_order_items = OrderItem.objects.filter(order__in=range_paid_orders)
        inventory_cost = range_order_items.aggregate(
            total=Sum(
                models.ExpressionWrapper(
                    Coalesce(F('variant__cost_price'), Decimal('0.00')) * F('quantity'),
                    output_field=models.DecimalField(max_digits=12, decimal_places=2),
                )
            ),
            costed_items=Count('id', filter=Q(variant__cost_price__isnull=False)),
        )
        delivery_cost_estimate = range_paid_orders.aggregate(total=Sum('shipping_fee'))['total'] or Decimal('0.00')
        discounts_given = range_paid_orders.aggregate(total=Sum('discount_total'))['total'] or Decimal('0.00')
        refunds_processed = ReturnRequest.objects.filter(
            status__in=[
                ReturnRequest.STATUS_APPROVED,
                ReturnRequest.STATUS_RECEIVED,
                ReturnRequest.STATUS_REFUNDED,
            ],
            updated_at__date__gte=range_start,
        ).aggregate(total=Sum('requested_refund_amount'))['total'] or Decimal('0.00')
        paid_payouts_total = payout_paid_range.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        stock_cost_total = inventory_cost['total'] or Decimal('0.00')
        total_expenses = (
            stock_cost_total
            + delivery_cost_estimate
            + discounts_given
            + refunds_processed
            + paid_payouts_total
        )
        net_cash = Decimal(str(range_revenue_val)) - total_expenses
        gross_margin = Decimal(str(range_revenue_val)) - stock_cost_total
        gross_margin_percent = (
            (gross_margin / Decimal(str(range_revenue_val))) * Decimal('100')
            if range_revenue_val > 0
            else Decimal('0.00')
        )

        support_closed_range = SupportTicket.objects.filter(
            status='resolved', updated_at__date__gte=range_start
        ).count()

        return Response({
            'range_days': range_days,
            'total_orders': Order.objects.exclude(status=Order.STATUS_DRAFT).count(),
            'draft_orders': Order.objects.filter(status=Order.STATUS_DRAFT).count(),
            'range_orders': range_orders_count,
            'prev_range_orders': prev_orders_count,
            'total_revenue': float(revenue['revenue_total'] or 0),
            'monthly_revenue': float(revenue['revenue_monthly'] or 0),
            'range_revenue': range_revenue_val,
            'prev_range_revenue': float(prev_revenue),
            'avg_order_value': avg_order_value,
            'prev_avg_order_value': prev_avg_order_value,
            'total_customers': User.objects.filter(role=User.CUSTOMER).count(),
            'new_customers_month': User.objects.filter(role=User.CUSTOMER, date_joined__date__gte=month_start).count(),
            'new_customers_range': new_customers_range,
            'returning_customers_range': returning_customers_range,
            'pending_orders': Order.objects.filter(status=Order.STATUS_PENDING).count(),
            'today_orders': Order.objects.filter(created_at__date=today).count(),
            'refund_requests': ReturnRequest.objects.filter(status=ReturnRequest.STATUS_REQUESTED).count(),
            'orders_by_status': list(Order.objects.values('status').annotate(count=Count('id'))),
            'orders_by_payment': list(Order.objects.values('payment_method').annotate(count=Count('id'))),
            'orders_by_shipping': [
                {'name': s['shipping_method__name'] or 'Standard', 'count': s['count']}
                for s in orders_by_shipping
            ],
            'orders_by_county': [
                {
                    'county': c['shipping_county'] or 'Unknown',
                    'count': c['count'],
                    'revenue': float(c['revenue'] or 0),
                }
                for c in orders_by_county
            ],
            'top_products': [
                {
                    'product_name': p['product_name'],
                    'product_sku': p['product_sku'],
                    'quantity_sold': p['quantity_sold'],
                    'revenue': float(p['revenue'] or 0),
                }
                for p in top_products
            ],
            'top_customers': [
                {
                    'id': c['customer__id'],
                    'name': f"{c['customer__first_name']} {c['customer__last_name']}".strip(),
                    'email': c['customer__email'],
                    'order_count': c['order_count'],
                    'total_spend': float(c['total_spend'] or 0),
                }
                for c in top_customers_qs
            ],
            'low_stock_products': annotate_product_inventory(Product.objects.filter(is_active=True)).filter(
                total_stock_quantity__gt=0,
                total_stock_quantity__lte=models.F('total_low_stock_threshold'),
            ).count(),
            'out_of_stock_products': annotate_product_inventory(Product.objects.filter(is_active=True)).filter(
                total_stock_quantity=0,
            ).count(),
            'daily_revenue': [
                {'date': str(d['day']), 'revenue': float(d['revenue'] or 0), 'orders': d['orders']}
                for d in daily_revenue
            ],
            'expenses': {
                'total': float(total_expenses),
                'net_cash': float(net_cash),
                'gross_margin': float(gross_margin),
                'gross_margin_percent': float(gross_margin_percent),
                'items_costed_count': inventory_cost['costed_items'],
                'items_total_count': range_order_items.count(),
                'breakdown': [
                    {
                        'key': 'stock_cost',
                        'label': 'Stock cost sold',
                        'amount': float(stock_cost_total),
                        'note': 'Based on variant cost prices captured in inventory.',
                    },
                    {
                        'key': 'delivery_fulfilment',
                        'label': 'Delivery fulfilment estimate',
                        'amount': float(delivery_cost_estimate),
                        'note': 'Uses shipping fees as the fulfilment cost estimate.',
                    },
                    {
                        'key': 'discounts',
                        'label': 'Discounts given',
                        'amount': float(discounts_given),
                        'note': 'Coupon and item discounts on paid orders.',
                    },
                    {
                        'key': 'refunds',
                        'label': 'Approved refunds/returns',
                        'amount': float(refunds_processed),
                        'note': 'Approved, received, and refunded return requests.',
                    },
                    {
                        'key': 'paid_payouts',
                        'label': 'Paid clinician/partner payouts',
                        'amount': float(paid_payouts_total),
                        'note': 'Payouts marked paid in this period.',
                    },
                ],
            },
            'prescriptions': {
                'by_status': rx_by_status,
                'total': Prescription.objects.count(),
                'pending': Prescription.objects.filter(status='pending').count(),
                'approved': Prescription.objects.filter(status='approved').count(),
                'clarification': Prescription.objects.filter(status='clarification').count(),
                'rejected': Prescription.objects.filter(status='rejected').count(),
            },
            'lab': {
                'by_status': lab_by_status,
                'total': LabRequest.objects.count(),
                'awaiting': LabRequest.objects.filter(status='awaiting_sample').count(),
                'processing': LabRequest.objects.filter(status__in=['collected', 'processing']).count(),
                'results_ready': LabRequest.objects.filter(status='result_ready').count(),
                'completed': LabRequest.objects.filter(status='completed').count(),
            },
            'consultations': {
                'total': Consultation.objects.count(),
                'waiting': Consultation.objects.filter(status='waiting').count(),
                'in_progress': Consultation.objects.filter(status='in_progress').count(),
                'completed': Consultation.objects.filter(status='completed').count(),
                'completed_range': Consultation.objects.filter(
                    status='completed', updated_at__date__gte=range_start
                ).count(),
            },
            'payouts': {
                'pending_count': payout_pending.count(),
                'pending_amount': float(payout_pending.aggregate(t=Sum('amount'))['t'] or 0),
                'paid_month_amount': float(payout_paid_month.aggregate(t=Sum('amount'))['t'] or 0),
                'paid_month_count': payout_paid_month.count(),
                'paid_range_amount': float(paid_payouts_total),
                'paid_range_count': payout_paid_range.count(),
                'failed_count': Payout.objects.filter(status='failed').count(),
                'by_role': [
                    {
                        'role': r['role'],
                        'count': r['count'],
                        'total_amount': float(r['total_amount'] or 0),
                        'pending_count': r['pending_count'],
                        'pending_amount': float(r['pending_amount'] or 0),
                    }
                    for r in payouts_by_role
                ],
            },
            'support': {
                'open': SupportTicket.objects.filter(status='open').count(),
                'in_progress': SupportTicket.objects.filter(status='in_progress').count(),
                'closed_range': support_closed_range,
            },
        })


class AdminFinanceDashboardView(AdminReportsView):
    """Finance menu dashboard backed by the same ecommerce reporting flow."""


class AdminActivityFeedView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        from apps.support.models import SupportTicket
        from apps.prescriptions.models import Prescription

        feed = []

        events = list(
            OrderEvent.objects
            .select_related('order')
            .order_by('-created_at')[:20]
        )
        for e in events:
            feed.append({
                'type': e.event_type,
                'message': e.message,
                'timestamp': e.created_at.isoformat(),
                'link': f'/admin/orders/{e.order_id}' if e.order_id else None,
            })

        tickets = list(SupportTicket.objects.order_by('-created_at')[:5])
        for t in tickets:
            feed.append({
                'type': 'support_ticket',
                'message': f'New support ticket: {t.subject[:80]}',
                'timestamp': t.created_at.isoformat(),
                'link': '/admin/support',
            })

        prescriptions = list(
            Prescription.objects.filter(status='pending').order_by('-submitted_at')[:5]
        )
        for rx in prescriptions:
            feed.append({
                'type': 'prescription_pending',
                'message': f'Prescription awaiting review',
                'timestamp': rx.submitted_at.isoformat(),
                'link': '/admin/prescriptions',
            })

        feed.sort(key=lambda x: x['timestamp'], reverse=True)
        return Response(feed[:12])


class AdminInvoiceListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminInvoiceSerializer
    filterset_fields = ['status', 'payment_status', 'payment_method']
    search_fields = ['order_number', 'shipping_email', 'shipping_first_name', 'shipping_last_name', 'customer__email']
    ordering_fields = ['created_at', 'total', 'placed_at']
    ordering = ['-created_at']

    def get_queryset(self):
        return (
            Order.objects.exclude(status=Order.STATUS_DRAFT)
            .select_related('customer', 'coupon', 'shipping_method')
            .prefetch_related('items', 'items__variant', 'payment_intents')
        )


class AdminInvoiceDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminInvoiceSerializer

    def get_queryset(self):
        return (
            Order.objects.exclude(status=Order.STATUS_DRAFT)
            .select_related('customer', 'coupon', 'shipping_method')
            .prefetch_related('items', 'items__variant', 'payment_intents')
        )


class AdminDownloadReportView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        import csv
        from io import StringIO

        report_type = request.query_params.get('type', 'orders')
        range_days = max(1, int(request.query_params.get('range', 30)))
        today = timezone.now().date()
        range_start = today - timedelta(days=range_days - 1)

        output = StringIO()

        if report_type == 'orders':
            writer = csv.writer(output)
            writer.writerow([
                'Order #', 'Customer', 'Email', 'Phone', 'Status',
                'Payment Status', 'Payment Method', 'Subtotal (KSh)',
                'Discount (KSh)', 'Shipping (KSh)', 'Total (KSh)', 'Date',
            ])
            orders = (
                Order.objects.exclude(status=Order.STATUS_DRAFT)
                .filter(created_at__date__gte=range_start)
                .select_related('customer')
                .order_by('-created_at')
            )
            for order in orders:
                if order.customer:
                    name = order.customer.full_name
                else:
                    name = f"{order.shipping_first_name} {order.shipping_last_name}".strip()
                writer.writerow([
                    order.order_number, name, order.shipping_email, order.shipping_phone,
                    order.status, order.payment_status, order.payment_method,
                    order.subtotal, order.discount_total, order.shipping_fee, order.total,
                    order.created_at.strftime('%Y-%m-%d %H:%M'),
                ])

        elif report_type == 'revenue':
            writer = csv.writer(output)
            writer.writerow(['Date', 'Orders', 'Revenue (KSh)'])
            daily = (
                Order.objects.filter(payment_status=Order.PAYMENT_STATUS_PAID, created_at__date__gte=range_start)
                .annotate(day=TruncDate('created_at'))
                .values('day')
                .annotate(orders=Count('id'), revenue=Sum('total'))
                .order_by('day')
            )
            for d in daily:
                writer.writerow([str(d['day']), d['orders'], float(d['revenue'] or 0)])

        elif report_type == 'products':
            writer = csv.writer(output)
            writer.writerow(['Product', 'SKU', 'Qty Sold', 'Revenue (KSh)'])
            items = (
                OrderItem.objects.filter(order__created_at__date__gte=range_start)
                .values('product_name', 'product_sku')
                .annotate(
                    quantity_sold=Sum('quantity'),
                    revenue=Sum(F('unit_price') * F('quantity')),
                )
                .order_by('-revenue')
            )
            for item in items:
                writer.writerow([
                    item['product_name'], item['product_sku'],
                    item['quantity_sold'], float(item['revenue'] or 0),
                ])

        else:
            return Response({'detail': 'Unknown report type.'}, status=status.HTTP_400_BAD_REQUEST)

        filename = f'avapharmacy_{report_type}_last{range_days}d_{today}.csv'
        response = HttpResponse(output.getvalue(), content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


class AdminOrderDeliveryAuditListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsPharmacistAdminOrPPBInspector]
    serializer_class = DeliveryAuditSerializer

    def get_queryset(self):
        return DeliveryAudit.objects.filter(order_id=self.kwargs['pk']).select_related('order', 'recorded_by')

    def perform_create(self, serializer):
        order = Order.objects.get(pk=self.kwargs['pk'])
        audit = serializer.save(order=order, recorded_by=self.request.user)
        create_order_event(
            order,
            event_type=f'delivery_{audit.event_type}',
            message=f'Delivery audit recorded: {audit.get_event_type_display()}.',
            actor=self.request.user,
            metadata={
                'delivery_audit_id': audit.id,
                'tracking_reference': audit.tracking_reference,
                'recipient_verified': audit.recipient_verified,
                'cold_chain_intact': audit.cold_chain_intact,
            },
        )


# ─── Cart Merge ────────────────────────────────────────────────────────────────

class CartMergeView(APIView):
    """Validate the complete guest cart before changing the server cart."""

    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        cart = get_or_create_cart(request.user)
        cart = Cart.objects.select_for_update().get(pk=cart.pk)
        items_data = request.data.get('items', [])
        if not isinstance(items_data, list):
            return Response({'detail': 'Cart items must be a list.'}, status=400)
        planned = {}
        for item_data in items_data:
            if not isinstance(item_data, dict):
                return Response({'detail': 'Invalid cart item.'}, status=400)
            raw_quantity = item_data.get('quantity', 1)
            if isinstance(raw_quantity, bool) or not re.fullmatch(r'[0-9]+', str(raw_quantity)) or int(raw_quantity) < 1:
                return Response({'detail': 'Cart quantities must be positive whole numbers.'}, status=400)
            quantity = int(raw_quantity)
            try:
                product = Product.objects.get(pk=item_data.get('product_id'), is_active=True)
            except (Product.DoesNotExist, TypeError, ValueError):
                return Response({'detail': 'A guest cart product is no longer available.'}, status=400)
            variant_id = item_data.get('variant_id')
            variant = Variant.objects.filter(pk=variant_id, product=product, is_active=True).first() if variant_id else None
            if variant is None and not product.uses_variant_inventory and not variant_id:
                variant = product.get_representative_variant()
            if variant is None:
                return Response({'detail': f'Select an available variant for {product.name}.'}, status=400)
            if prescription_required(variant):
                return Response({'detail': 'Add prescription medicines from your approved prescription after signing in.'}, status=400)
            screening = _as_payload_dict(item_data.get('otc_screening'))
            error = _otc_screening_error(variant, screening)
            if error:
                return Response({'detail': error}, status=400)
            if variant.pk not in planned:
                existing = CartItem.objects.filter(cart=cart, variant=variant, prescription__isnull=True, prescription_item__isnull=True).first()
                planned[variant.pk] = {'variant': variant, 'item': existing,
                                       'quantity': existing.quantity if existing else 0, 'screening': screening}
            entry = planned[variant.pk]
            entry['quantity'] += quantity
            error = _product_availability_error(variant, entry['quantity'], allow_pos_refresh=True)
            if error:
                return Response({'detail': error}, status=400)
        for entry in planned.values():
            item = entry['item'] or CartItem(cart=cart, variant=entry['variant'])
            item.quantity = entry['quantity']
            item.otc_screening = entry['screening']
            item.save()
        return Response(CartSerializer(cart).data)


# ─── Simplified One-Step Order Creation ───────────────────────────────────────

class OrderCreateView(APIView):
    """Create an order from the cart in a single request (draft + finalize combined)."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [CheckoutRateThrottle]

    def post(self, request):
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        cart = get_or_create_cart(request.user)
        risk_items = load_checkout_items(cart)
        if not risk_items:
            return Response(
                {'error': {'code': 'cart_empty', 'message': 'Cart is empty.'}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        errors = validate_cart_items(risk_items)
        if errors:
            return Response(
                {'error': {'code': 'validation_error', 'message': errors[0] if errors else 'Cart validation failed.', 'details': errors}},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        enforce_checkout_risk(request, risk_items, checkout_phone=data.get('phone', ''))

        with transaction.atomic():
            cart = get_or_create_cart(request.user)
            items = load_checkout_items(cart, lock_variants=True)
            if not items:
                return Response(
                    {'error': {'code': 'cart_empty', 'message': 'Cart is empty.'}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            errors = validate_cart_items(items)
            if errors:
                return Response(
                    {'error': {'code': 'validation_error', 'message': errors[0] if errors else 'Cart validation failed.', 'details': errors}},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            shipping_method = None
            shipping_method_id = data.get('shipping_method_id')
            if shipping_method_id:
                try:
                    shipping_method = ShippingMethod.objects.get(pk=shipping_method_id, is_active=True)
                except ShippingMethod.DoesNotExist:
                    pass
            if not shipping_method:
                shipping_method = ShippingMethod.objects.filter(
                    code=data.get('delivery_method', 'standard'), is_active=True
                ).first()

            subtotal, discount_total, shipping_fee, total = build_order_totals(cart, shipping_method=shipping_method, delivery_method=data.get('delivery_method'))
            payment_method = data['payment_method']

            order = Order.objects.create(
                customer=request.user,
                coupon=cart.coupon if cart.coupon and cart.coupon.is_available(request.user) else None,
                coupon_code=cart.coupon.code if cart.coupon and cart.coupon.is_available(request.user) else '',
                payment_method=payment_method,
                payment_status=Order.PAYMENT_STATUS_PENDING,
                delivery_method=data.get('delivery_method', 'standard'),
                delivery_notes=data.get('delivery_notes', ''),
                shipping_method=shipping_method,
                shipping_first_name=data['first_name'],
                shipping_last_name=data['last_name'],
                shipping_email=data['email'],
                shipping_phone=data['phone'],
                shipping_street=data['street'],
                shipping_city=data['city'],
                shipping_county=data['county'],
                subtotal=subtotal,
                discount_total=discount_total,
                shipping_fee=shipping_fee,
                total=total,
                status=Order.STATUS_PENDING,
                placed_at=timezone.now(),
            )
            snapshot_cart_to_order(order, items)
            create_order_event(order, 'order_created', 'Order placed.', actor=request.user)

            # For COD: mark inventory immediately
            if payment_method == Order.PAYMENT_COD:
                commit_order_inventory(order)
                order.inventory_committed = True
                order.save(update_fields=['inventory_committed', 'updated_at'])

            # Clear cart
            cart.items.all().delete()
            if cart.coupon:
                cart.coupon = None
                cart.save(update_fields=['coupon', 'updated_at'])

            notify_order_update(
                order,
                title=f'Order {order.order_number} placed',
                message=f'Your order total is KSh {order.total}.',
                send_email=False,
            )
            queue_order_confirmation_email(order)
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)


# ─── Order Tracking ────────────────────────────────────────────────────────────

class OrderTrackingView(APIView):
    """Return tracking steps for a specific order."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        try:
            order = _tracking_queryset().get(
                pk=pk, customer=request.user
            )
        except Order.DoesNotExist:
            return Response(
                {'error': {'code': 'not_found', 'message': 'Order not found.'}},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(_serialize_tracking_order(order))


class PublicOrderTrackingLookupView(APIView):
    """Lookup an order's tracking details using order number and contact info."""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = OrderTrackingLookupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order = _tracking_queryset().filter(
            order_number__iexact=serializer.validated_data['order_number']
        ).first()
        if not order or not _order_tracking_contact_matches(
            order,
            serializer.validated_data['contact_type'],
            serializer.validated_data['contact_value'],
        ):
            return Response(
                {
                    'error': {
                        'code': 'not_found',
                        'message': 'We could not find an order matching those details.',
                    }
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(_serialize_tracking_order(order, include_details=bool(request.user.is_authenticated and request.user.pk == order.customer_id)))


# ─── M-Pesa Initiate (spec-named alias) ───────────────────────────────────────

class MpesaInitiateView(APIView):
    """Initiate an M-Pesa prompt for an existing order."""

    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        order_id = request.data.get('order_id')
        phone = request.data.get('phone', '')
        amount = request.data.get('amount')

        if not order_id:
            return Response(
                {'error': {'code': 'validation_error', 'message': 'order_id is required.'}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            order = Order.objects.select_for_update().get(pk=order_id, customer=request.user)
        except Order.DoesNotExist:
            return Response(
                {'error': {'code': 'not_found', 'message': 'Order not found.'}},
                status=status.HTTP_404_NOT_FOUND,
            )

        if order.payment_method not in [Order.PAYMENT_MPESA_STK, Order.PAYMENT_MPESA_PAYBILL]:
            return Response({'detail': 'Only M-Pesa orders can accept new payments.'}, status=status.HTTP_400_BAD_REQUEST)

        if order.status not in [Order.STATUS_DRAFT, Order.STATUS_PENDING] or order.payment_status == Order.PAYMENT_STATUS_PAID:
            return Response({'detail': 'This order is no longer awaiting payment.'}, status=status.HTTP_400_BAD_REQUEST)
        existing = order.payment_intents.filter(
            provider=PaymentIntent.PROVIDER_MPESA,
            status__in=[PaymentIntent.STATUS_PENDING, PaymentIntent.STATUS_REQUIRES_ACTION],
        ).order_by('-created_at').first()
        if existing:
            return Response({
                'checkout_request_id': existing.checkout_request_id,
                'merchant_request_id': existing.merchant_request_id,
                'response_code': '0',
                'response_description': 'Payment request already pending.',
                'customer_message': 'Complete the existing payment request or cancel it before retrying.',
            })

        intent = PaymentIntent.objects.create(
            order=order,
            initiated_by=request.user,
            provider=PaymentIntent.PROVIDER_MPESA,
            status=PaymentIntent.STATUS_REQUIRES_ACTION,
            amount=resolve_mpesa_stk_amount(order.total),
            phone_number=phone,
            payload={'phone': phone},
        )

        try:
            mpesa_client = MpesaClient()
            normalized_phone, response_payload = mpesa_client.initiate_stk_push(
                payment_intent=intent,
                phone=phone,
                account_reference=order.order_number,
                description=f'Pay {order.order_number}',
            )
            intent.phone_number = normalized_phone
            intent.checkout_request_id = response_payload.get('CheckoutRequestID', '')
            intent.merchant_request_id = response_payload.get('MerchantRequestID', '')
            intent.payload = response_payload
            intent.save(update_fields=['phone_number', 'checkout_request_id', 'merchant_request_id', 'payload', 'updated_at'])
            order.payment_status = Order.PAYMENT_STATUS_REQUIRES_ACTION
            order.save(update_fields=['payment_status', 'updated_at'])
        except (MpesaConfigurationError, MpesaAPIError) as exc:
            intent.status = PaymentIntent.STATUS_FAILED
            intent.save(update_fields=['status', 'updated_at'])
            _record_payment_error(intent, 'mpesa_initiate_alias', str(exc))
            return Response(
                {'error': {'code': 'payment_unavailable', 'message': str(exc)}},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        create_order_event(order, 'payment_intent_created', 'M-Pesa prompt initiated.', actor=request.user)
        return Response({
            'checkout_request_id': intent.checkout_request_id,
            'merchant_request_id': intent.merchant_request_id,
            'response_code': '0',
            'response_description': response_payload.get('ResponseDescription', 'Success'),
            'customer_message': response_payload.get('CustomerMessage', 'Enter your M-Pesa PIN to complete payment.'),
        })


class MpesaStatusView(APIView):
    """Poll M-Pesa payment status by checkout_request_id."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, checkout_request_id):
        try:
            intent = PaymentIntent.objects.select_related('order').get(
                checkout_request_id=checkout_request_id,
                order__customer=request.user,
            )
        except PaymentIntent.DoesNotExist:
            return Response(
                {'error': {'code': 'not_found', 'message': 'Payment not found.'}},
                status=status.HTTP_404_NOT_FOUND,
            )

        status_map = {
            PaymentIntent.STATUS_SUCCEEDED: 'paid',
            PaymentIntent.STATUS_FAILED: 'failed',
            PaymentIntent.STATUS_REQUIRES_ACTION: 'pending',
            PaymentIntent.STATUS_CANCELLED: 'cancelled',
        }
        return Response({
            'status': status_map.get(intent.status, intent.status),
            'transaction_id': intent.provider_reference or None,
            'amount': float(intent.amount),
            'paid_at': intent.processed_at,
        })


# ─── Admin Order Status Update ─────────────────────────────────────────────────

class AdminOrderStatusView(APIView):
    """Update an order's status and dispatch_status."""

    permission_classes = [IsAdminUser]

    VALID_TRANSITIONS = {
        Order.STATUS_PENDING: [Order.STATUS_PROCESSING, Order.STATUS_CANCELLED],
        Order.STATUS_PROCESSING: [Order.STATUS_SHIPPED, Order.STATUS_CANCELLED],
        Order.STATUS_SHIPPED: [Order.STATUS_DELIVERED],
        Order.STATUS_PAID: [Order.STATUS_PROCESSING, Order.STATUS_CANCELLED],
    }

    @transaction.atomic
    def put(self, request, pk):
        try:
            order = Order.objects.select_for_update().get(pk=pk)
        except Order.DoesNotExist:
            return Response(
                {'error': {'code': 'not_found', 'message': 'Order not found.'}},
                status=status.HTTP_404_NOT_FOUND,
            )

        new_status = request.data.get('status')
        note = request.data.get('note', '')
        if new_status in (Order.STATUS_PROCESSING, Order.STATUS_SHIPPED, Order.STATUS_DELIVERED) and new_status != order.status:
            raise PermissionDenied('Pharmacists process and fulfil orders. Administrators can oversee the order and add notes.')

        if new_status and new_status != order.status:
            allowed = self.VALID_TRANSITIONS.get(order.status, [])
            if new_status not in allowed:
                return Response(
                    {'error': {'code': 'invalid_transition', 'message': f'Cannot transition from {order.status} to {new_status}.'}},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
            validator = AdminOrderUpdateSerializer(order, data={'status': new_status}, partial=True)
            validator.is_valid(raise_exception=True)
            if new_status == Order.STATUS_CANCELLED and order.inventory_committed:
                release_order_inventory(order)
            _apply_order_status_transition(
                order,
                new_status,
                actor=request.user,
                message=note or f'Status changed from {order.status} to {new_status}.',
            )
            log_admin_action(
                request.user, action='order_status_updated', entity_type='order',
                entity_id=order.id, message=f'Order {order.order_number} → {new_status}',
            )

        return Response(AdminOrderSerializer(order).data)


class OrderInvoicePDFView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        from django.shortcuts import get_object_or_404
        from django.http import HttpResponse, FileResponse
        from django.utils.text import get_valid_filename
        from .invoice_pdf import render_order_invoice
        queryset = Order.objects.prefetch_related('items')
        if request.user.role != User.ADMIN:
            queryset = queryset.filter(customer=request.user)
        order = get_object_or_404(queryset, pk=pk)
        response = HttpResponse(render_order_invoice(order), content_type='application/pdf')
        filename = get_valid_filename(f'invoice-{order.order_number}.pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Cache-Control'] = 'private, no-store'
        return response
