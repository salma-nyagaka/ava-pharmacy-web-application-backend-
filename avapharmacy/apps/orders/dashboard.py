"""Small, read-only dashboard with explicit payment dates and bounded lists."""
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminUser
from apps.prescriptions.models import Prescription
from apps.products.stock_alerts import stock_alert_records
from .models import Order, OrderEvent, PaymentIntent


PROCESSING_STATUSES = (Order.STATUS_PENDING, Order.STATUS_PAID, Order.STATUS_PROCESSING)


class ActiveOverviewAdmin(IsAdminUser):
    def has_permission(self, request, view):
        return (super().has_permission(request, view) and request.user.is_active
                and request.user.status == 'active')


class OverviewQuery(serializers.Serializer):
    range = serializers.ChoiceField(choices=(1, 7, 30), default=7)
    page = serializers.IntegerField(min_value=1, default=1)
    search = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    status = serializers.ChoiceField(choices=['all', *dict(Order.STATUS_CHOICES)], default='all')
    ordering = serializers.ChoiceField(
        choices=('created_at', '-created_at', 'total', '-total', 'order_number', '-order_number'),
        default='-created_at',
    )
    bucket = serializers.ChoiceField(choices=('all', 'collected'), default='all')
    day = serializers.DateField(required=False)


def period(query):
    business_tz = ZoneInfo(settings.TIME_ZONE)
    today = timezone.localdate(timezone=business_tz)
    days = int(query['range'])
    start_date = today - timedelta(days=days - 1)
    start = datetime.combine(start_date, time.min, tzinfo=business_tz)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=business_tz)
    return business_tz, today, start_date, start, end


def collection_orders():
    """One receipt per order; retries and duplicate successful callbacks cannot multiply sales.

    Legacy orders without a dated receipt are reported separately, never assigned
    an invented collection date. Recorded full refunds use their audit event date.
    """
    currency = getattr(settings, 'DASHBOARD_CURRENCY', 'KES')
    receipt = PaymentIntent.objects.filter(
        order_id=OuterRef('pk'), status=PaymentIntent.STATUS_SUCCEEDED,
        processed_at__isnull=False,
    ).order_by('processed_at', 'pk')
    paid_event = OrderEvent.objects.filter(
        order_id=OuterRef('pk'), event_type='payment_succeeded',
    ).order_by('created_at', 'pk')
    refund_event = OrderEvent.objects.filter(
        order_id=OuterRef('pk'), event_type='refunded',
    ).order_by('created_at', 'pk')
    return Order.objects.filter(
        payment_status__in=(Order.PAYMENT_STATUS_PAID, Order.PAYMENT_STATUS_REFUNDED),
    ).annotate(
        collected_at=Coalesce(Subquery(receipt.values('processed_at')[:1]), Subquery(paid_event.values('created_at')[:1])),
        collected_amount=Coalesce(Subquery(receipt.values('amount')[:1]), F('total')),
        collected_currency=Coalesce(Subquery(receipt.values('currency')[:1]), Value(currency)),
        refunded_at=Subquery(refund_event.values('created_at')[:1]),
    )


def money(value):
    return str((value or Decimal('0')).quantize(Decimal('0.01')))


class OverviewView(APIView):
    permission_classes = [ActiveOverviewAdmin]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response

    def get_query(self, request):
        serializer = OverviewQuery(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data


class AdminOverviewView(OverviewView):
    def get(self, request):
        query = self.get_query(request)
        business_tz, today, start_date, start, end = period(query)
        currency = getattr(settings, 'DASHBOARD_CURRENCY', 'KES')
        all_collections = collection_orders()
        dated = all_collections.filter(collected_currency=currency, collected_at__isnull=False)
        collected = dated.filter(collected_at__gte=start, collected_at__lt=end)
        refunded = dated.filter(
            payment_status=Order.PAYMENT_STATUS_REFUNDED, refunded_at__gte=start, refunded_at__lt=end,
        )
        gross = collected.aggregate(amount=Sum('collected_amount'))['amount'] or Decimal('0')
        refunds = refunded.aggregate(amount=Sum('collected_amount'))['amount'] or Decimal('0')
        daily = {}
        for rows, field, key in ((collected, 'collected_at', 'collected'), (refunded, 'refunded_at', 'refunded')):
            for row in rows.order_by().annotate(day=TruncDate(field, tzinfo=business_tz)).values('day').annotate(amount=Sum('collected_amount')):
                daily.setdefault(row['day'], {})[key] = row['amount']
        chart = []
        for offset in range(int(query['range'])):
            day = start_date + timedelta(days=offset)
            values = daily.get(day, {})
            collected_amount = values.get('collected', Decimal('0'))
            refunded_amount = values.get('refunded', Decimal('0'))
            chart.append({'date': day.isoformat(), 'collected': money(collected_amount),
                          'refunded': money(refunded_amount), 'net': money(collected_amount - refunded_amount)})

        pending_rx = Prescription.objects.filter(status=Prescription.STATUS_PENDING)
        order_queue = Order.objects.filter(status__in=PROCESSING_STATUSES)
        low = stock_alert_records('low', today)
        low_count = low.values('variant_id').distinct().count()
        expired = stock_alert_records('expired', today).count()
        expiring = stock_alert_records('expiring', today).count()
        overdue_rx = pending_rx.filter(submitted_at__lte=timezone.now() - timedelta(hours=24)).count()
        delayed_orders = order_queue.filter(created_at__lte=timezone.now() - timedelta(hours=24)).count()
        orders_count, rx_count = order_queue.count(), pending_rx.count()
        alerts = []

        def alert(count, title, detail, url, action, tone):
            if count:
                alerts.append({'count': count, 'title': title, 'detail': detail, 'url': url, 'action': action, 'tone': tone})

        alert(expired, 'Expired stock needs checking', 'Batches with stock past their expiry date.',
              '/admin/products-stock?view=stock&attention=expired', 'Check expired stock', 'danger')
        alert(overdue_rx, 'Prescriptions waiting over 24 hours', 'These prescriptions are still awaiting review.',
              '/admin/prescriptions?status=Pending&overdue=1', 'View waiting prescriptions', 'warning')
        alert(delayed_orders, 'Orders waiting over 24 hours', 'Check these orders and their next fulfilment step.',
              '/admin/orders?queue=to_process&overdue=1', 'Check waiting orders', 'warning')
        alert(low_count, 'Medicines are running low', 'Active medicine variants with a batch at or below its stock threshold.',
              '/admin/products-stock?view=stock&attention=low', 'Check low stock', 'warning')
        alert(expiring, 'Stock expires within 30 days', 'Review these batches before their expiry date.',
              '/admin/products-stock?view=stock&attention=expiring', 'Check expiry dates', 'info')
        alert(rx_count if not overdue_rx else 0, 'Prescriptions need review', 'Open the queue to see what is waiting.',
              '/admin/prescriptions?status=Pending', 'View prescriptions', 'info')
        alert(orders_count if not delayed_orders else 0, 'Orders need processing', 'Pending, paid, and processing orders need a next step.',
              '/admin/orders?queue=to_process', 'Process orders', 'info')

        return Response({
            'generated_at': timezone.now(), 'timezone': settings.TIME_ZONE, 'currency': currency,
            'period': {'days': int(query['range']), 'start': start_date, 'end': today},
            'sales': {'collected': money(gross), 'refunded': money(refunds), 'net': money(gross - refunds),
                      'payment_count': collected.count(),
                      'unmapped_orders': all_collections.filter(Q(collected_at__isnull=True) | ~Q(collected_currency=currency)).count(),
                      'undated_refunds': all_collections.filter(payment_status=Order.PAYMENT_STATUS_REFUNDED, refunded_at__isnull=True).count(),
                      'definition': 'Confirmed collections by payment date, less recorded full refunds by refund event date. Unpaid orders and unrecorded or undated refunds are excluded.'},
            'current': {'orders_to_process': orders_count, 'prescriptions_to_review': rx_count,
                        'medicines_running_low': low_count},
            'alerts': alerts, 'daily_sales': chart,
        })


class AdminOverviewOrdersView(OverviewView):
    def get(self, request):
        query = self.get_query(request)
        _, _, start_date, start, end = period(query)
        if query['bucket'] == 'collected':
            rows = collection_orders().filter(
                collected_at__gte=start, collected_at__lt=end,
                collected_currency=getattr(settings, 'DASHBOARD_CURRENCY', 'KES'),
            )
            if 'day' in query:
                if not start_date <= query['day'] < end.date():
                    raise serializers.ValidationError({'day': 'Choose a day within the selected period.'})
                day_start = datetime.combine(query['day'], time.min, tzinfo=start.tzinfo)
                rows = rows.filter(collected_at__gte=day_start, collected_at__lt=day_start + timedelta(days=1))
        else:
            rows = Order.objects.exclude(status=Order.STATUS_DRAFT)
        search = query['search'].strip()
        if search:
            rows = rows.filter(Q(order_number__icontains=search) | Q(shipping_first_name__icontains=search)
                               | Q(shipping_last_name__icontains=search))
        if query['status'] != 'all':
            rows = rows.filter(status=query['status'])
        ordering = query['ordering']
        if query['bucket'] == 'collected':
            ordering = ordering.replace('created_at', 'collected_at').replace('total', 'collected_amount')
        paginator = Paginator(rows.order_by(ordering, '-pk'), 5)
        page = paginator.get_page(query['page'])
        results = [{
            'id': order.pk, 'order_number': order.order_number,
            'customer_name': f'{order.shipping_first_name} {order.shipping_last_name}'.strip() or 'Customer',
            'created_at': order.created_at, 'status': order.status, 'payment_status': order.payment_status,
            'total': money(order.total),
            'collected_at': getattr(order, 'collected_at', None),
            'collected_amount': money(getattr(order, 'collected_amount', None)) if query['bucket'] == 'collected' else None,
        } for order in page.object_list]
        return Response({'results': results, 'count': paginator.count, 'page': page.number, 'pages': paginator.num_pages})
