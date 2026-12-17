"""Shared stock alert definitions for the overview and its drill-down lists."""
from datetime import timedelta

from django.db.models import F, Q
from django.db.models.functions import NullIf, Coalesce
from django.db.models import Value
from django.utils import timezone

from .models import VariantInventory


def stock_alert_records(kind, today=None):
    today = today or timezone.localdate()
    rows = VariantInventory.objects.filter(
        variant__is_active=True, variant__product__is_active=True,
    ).filter(
        Q(store_listing__isnull=True)
        | Q(store_listing__is_active=True, store_listing__store__is_active=True)
    ).exclude(status=VariantInventory.STATUS_DAMAGED)
    if kind == 'expired':
        return rows.filter(stock_quantity__gt=0, expiry_date__lt=today)
    usable = rows.filter(Q(expiry_date__isnull=True) | Q(expiry_date__gte=today))
    if kind == 'expiring':
        return usable.filter(stock_quantity__gt=0, expiry_date__lte=today + timedelta(days=30))
    if kind == 'low':
        return usable.annotate(
            alert_threshold=Coalesce(NullIf('low_stock_threshold', Value(0)), F('reorder_level')),
        ).filter(stock_quantity__gt=0, stock_quantity__lte=F('alert_threshold'))
    if kind == 'out':
        return usable.filter(stock_quantity=0)
    raise ValueError('Unknown stock alert kind')
