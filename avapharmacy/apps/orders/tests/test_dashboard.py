from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.orders.models import Order, OrderEvent, PaymentIntent
from apps.products.models import Product, VariantInventory
from apps.products.stock_alerts import stock_alert_records


class PharmacyOverviewTests(TestCase):
    now = datetime(2026, 11, 27, 9, 0, tzinfo=dt_timezone.utc)

    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_user(email='overview-admin@example.test', role='admin')
        self.client.force_authenticate(self.admin)
        self.clock = patch('django.utils.timezone.now', return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def order(self, **kwargs):
        defaults = dict(shipping_first_name='Amina', shipping_last_name='Test',
                        total=Decimal('1000'), status='paid', payment_status='paid')
        defaults.update(kwargs)
        return Order.objects.create(**defaults)

    def receipt(self, order, amount='1000', when=None, **kwargs):
        return PaymentIntent.objects.create(order=order, provider='manual', status='succeeded',
                                            amount=amount, processed_at=when or self.now, **kwargs)

    def overview(self, **params):
        response = self.client.get(reverse('admin-overview'), params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_empty_is_real_zero_with_complete_calendar_and_no_private_fields(self):
        data = self.overview(range=7)
        self.assertEqual(data['sales']['net'], '0.00')
        self.assertEqual(len(data['daily_sales']), 7)
        self.assertEqual(data['daily_sales'][0]['date'], '2026-11-21')
        self.assertEqual(data['daily_sales'][-1]['date'], '2026-11-27')
        self.assertEqual(data['alerts'], [])
        response = self.client.get(reverse('admin-overview-orders'))
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_collections_use_receipt_date_amount_and_deduplicate_successful_retries(self):
        order = self.order(total=Decimal('5000'))
        Order.objects.filter(pk=order.pk).update(created_at=self.now - timedelta(days=20))
        self.receipt(order, '1000')
        self.receipt(order, '1000', when=self.now + timedelta(minutes=1))
        self.order(payment_status='pending', total=Decimal('9000'))
        self.receipt(self.order(), '300', when=self.now - timedelta(days=2))
        data = self.overview(range=1)
        self.assertEqual(data['sales']['collected'], '1000.00')
        self.assertEqual(data['sales']['payment_count'], 1)
        self.assertEqual(data['daily_sales'][0]['net'], '1000.00')

    def test_business_midnight_excludes_future_and_previous_local_day(self):
        self.receipt(self.order(), '100', when=datetime(2026, 11, 26, 21, 0, tzinfo=dt_timezone.utc))
        self.receipt(self.order(), '200', when=datetime(2026, 11, 26, 20, 59, tzinfo=dt_timezone.utc))
        self.receipt(self.order(), '400', when=datetime(2026, 11, 27, 21, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(self.overview(range=1)['sales']['net'], '100.00')

    def test_full_refund_is_deducted_on_recorded_refund_day_without_erasing_collection(self):
        order = self.order(payment_status='refunded', status='refunded')
        self.receipt(order, '1000', when=self.now - timedelta(days=2))
        OrderEvent.objects.create(order=order, event_type='refunded', message='Recorded external refund')
        data = self.overview(range=7)
        self.assertEqual(data['sales']['collected'], '1000.00')
        self.assertEqual(data['sales']['refunded'], '1000.00')
        self.assertEqual(data['sales']['net'], '0.00')
        self.assertEqual(data['daily_sales'][-1]['net'], '-1000.00')
        self.assertEqual(self.overview(range=1)['sales']['net'], '-1000.00')

    def test_undated_legacy_sales_and_other_currencies_are_explicitly_flagged(self):
        self.order()
        self.receipt(self.order(), '20', currency='USD')
        self.order(payment_status='refunded')
        data = self.overview(range=1)
        self.assertEqual(data['sales']['net'], '0.00')
        self.assertEqual(data['sales']['unmapped_orders'], 3)
        self.assertEqual(data['sales']['undated_refunds'], 1)

    def test_legacy_dated_payment_event_is_used_when_no_receipt_exists(self):
        order = self.order(total=Decimal('450'))
        OrderEvent.objects.create(order=order, event_type='payment_succeeded', message='Confirmed')
        self.assertEqual(self.overview(range=1)['sales']['net'], '450.00')

    def test_current_tasks_do_not_change_with_sales_period(self):
        for status in ('pending', 'paid', 'processing', 'shipped', 'draft', 'cancelled'):
            self.order(status=status)
        first, second = self.overview(range=1), self.overview(range=30)
        self.assertEqual(first['current']['orders_to_process'], 3)
        self.assertEqual(first['current'], second['current'])

    def test_orders_are_paginated_sorted_searchable_and_only_expose_required_fields(self):
        for amount in range(1, 9):
            self.order(total=amount)
        self.order(status='draft', total=999)
        response = self.client.get(reverse('admin-overview-orders'), {'ordering': '-total', 'page': 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 8)
        self.assertEqual(len(response.data['results']), 3)
        self.assertEqual(response.data['results'][0]['total'], '3.00')
        self.assertNotIn('shipping_email', response.data['results'][0])
        self.assertNotIn('items', response.data['results'][0])
        response = self.client.get(reverse('admin-overview-orders'), {'search': 'Amina', 'status': 'paid'})
        self.assertEqual(response.data['count'], 8)
        self.assertEqual(self.client.get(reverse('admin-overview-orders'), {'search': 'missing'}).data['count'], 0)

    def test_collected_drilldown_matches_card_and_filters_day(self):
        self.receipt(self.order(), '20')
        self.receipt(self.order(), '30', when=self.now - timedelta(days=1))
        self.order()
        response = self.client.get(reverse('admin-overview-orders'), {'range': 7, 'bucket': 'collected'})
        self.assertEqual(response.data['count'], self.overview(range=7)['sales']['payment_count'])
        response = self.client.get(reverse('admin-overview-orders'), {'range': 7, 'bucket': 'collected', 'day': '2026-11-27'})
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['collected_amount'], '20.00')

    def test_rejects_invalid_ranges_sort_and_days(self):
        for name, params in [('admin-overview', {'range': 999}), ('admin-overview-orders', {'page': -1}),
                             ('admin-overview-orders', {'ordering': 'customer__password'}),
                             ('admin-overview-orders', {'range': 1, 'bucket': 'collected', 'day': '2026-11-20'})]:
            self.assertEqual(self.client.get(reverse(name), params).status_code, 400)

    def test_only_active_admins_can_access_the_overview_and_order_list(self):
        for role in ('customer', 'pharmacist', 'doctor', 'inventory_staff', 'ppb_inspector'):
            user = User.objects.create_user(email=f'{role}@overview.test', role=role)
            self.client.force_authenticate(user)
            for name in ('admin-overview', 'admin-overview-orders'):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
        self.admin.status = 'suspended'
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(reverse('admin-overview')).status_code, 403)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(reverse('admin-overview')).status_code, (401, 403))

    def test_stock_drilldown_uses_same_alert_definition_and_excludes_inactive_or_expired_stock(self):
        product = Product.objects.create(name='Overview stock', is_active=True)
        variant = product.variants.create(name='Tablets', sku='OVERVIEW-TAB', price=100, is_active=True)
        VariantInventory.objects.filter(variant=variant).delete()
        low = VariantInventory.objects.create(variant=variant, batch_number='LOW', stock_quantity=2, low_stock_threshold=5)
        VariantInventory.objects.create(variant=variant, batch_number='EXPIRED', stock_quantity=2, low_stock_threshold=5, expiry_date=date(2026, 11, 26))
        VariantInventory.objects.create(variant=variant, batch_number='HIGH', stock_quantity=20, low_stock_threshold=5)
        self.assertEqual(list(stock_alert_records('low').values_list('pk', flat=True)), [low.pk])
        data = self.overview()
        self.assertEqual(data['current']['medicines_running_low'], 1)
        response = self.client.get(reverse('all-stock-records'), {'attention': 'low'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data['records']], [low.pk])
        variant.is_active = False
        variant.save(update_fields=['is_active'])
        self.assertEqual(self.overview()['current']['medicines_running_low'], 0)

    def test_order_list_query_count_does_not_grow_with_rows(self):
        for _ in range(10):
            self.order()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse('admin-overview-orders'))
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(queries), 3)
