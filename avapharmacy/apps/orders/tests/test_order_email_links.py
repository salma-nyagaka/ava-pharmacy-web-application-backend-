from decimal import Decimal
from html import unescape
from unittest.mock import patch
from django.core import mail
from django.test import TestCase, override_settings
from django.template.loader import render_to_string
from apps.accounts.models import User
from apps.orders.models import Order, OrderItem
from apps.orders.utils import (
    _build_order_email_context,
    send_mpesa_receipt_email,
    send_order_confirmation_email,
    send_order_status_email,
)


@override_settings(FRONTEND_BASE_URL='http://localhost:3000')
class OrderEmailLinkTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(email='order-links@example.test')
        self.order = Order.objects.create(customer=user, shipping_email=user.email)
        self.expected = f'http://localhost:3000/account/orders/{self.order.pk}'

    def test_confirmation_and_status_email_link_directly_to_my_order(self):
        context = _build_order_email_context(self.order, heading='Order update', intro='Your order was updated.', preheader='Update', primary_cta_label='View Order')
        self.assertEqual(context['account_order_url'], self.expected)
        html = render_to_string('orders/emails/order_confirmation.html', context)
        text = render_to_string('orders/emails/order_confirmation.txt', context)
        self.assertIn(f'href="{self.expected}"', html)
        self.assertIn(self.expected, text)
        self.assertNotIn('/login?redirect=', html)

    @patch('apps.orders.utils.send_rendered_email')
    def test_payment_receipt_link_also_opens_my_order(self, send):
        send_mpesa_receipt_email(order=self.order)
        self.assertEqual(send.call_args.kwargs['context']['cta_url'], self.expected)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class OrderEmailItemTests(TestCase):
    def setUp(self):
        self.order = Order.objects.create(
            shipping_email='order-items@example.test',
            subtotal=Decimal('3120.00'), shipping_fee=Decimal('0.00'), total=Decimal('3120.00'),
        )
        self.name = "ANDOLEX C LOZENGES HONEY/LEMON 16'S"

    def add_item(self, **kwargs):
        return OrderItem.objects.create(order=self.order, **{
            'product_name': self.name,
            'variant_name': self.name,
            'product_sku': 'ANDOLEX',
            'variant_sku': 'ANDOLEX-16',
            'quantity': 1,
            'unit_price': Decimal('1560.00'),
            **kwargs,
        })

    def email_context(self):
        return _build_order_email_context(
            self.order, heading='Order update', intro='Your order was updated.',
            preheader='Update', primary_cta_label='View Order',
        )

    def test_confirmation_shipped_and_delivered_emails_show_one_name_and_total_quantity(self):
        self.add_item()
        self.add_item()
        for status in ('confirmation', 'shipped', 'delivered'):
            with self.subTest(status=status):
                if status == 'confirmation':
                    send_order_confirmation_email(order=self.order)
                else:
                    heading = f'Order has been {status}'
                    send_order_status_email(
                        order=self.order, subject=heading, heading=heading, intro=heading,
                    )
                message = mail.outbox[-1]
                body = unescape(message.body)
                html = unescape(message.alternatives[0][0])
                self.assertEqual(body.count(self.name), 1)
                self.assertEqual(html.count(self.name), 1)
                self.assertIn(f'{self.name} x 2, KSh 3120.00', body)
                self.assertIn('Qty 2 · KSh 1560.00 each', html)
                self.assertIn('Total: KSh 3120.00', message.body)
        self.assertEqual(self.order.items.count(), 2)

    def test_existing_quantities_are_added_and_subtotals_preserved(self):
        self.add_item(quantity=2)
        self.add_item(quantity=3)
        context = self.email_context()
        self.assertEqual(len(context['items']), 1)
        self.assertEqual(context['items'][0]['quantity'], 5)
        self.assertEqual(context['items'][0]['subtotal'], Decimal('7800.00'))
        self.assertEqual(context['item_count'], 5)

    def test_name_comparison_ignores_case_and_extra_whitespace(self):
        self.add_item(variant_name=f'  {self.name.lower()}  ')
        self.assertEqual(self.email_context()['items'][0]['name'], self.name)

    def test_distinct_variants_skus_and_prices_remain_separate(self):
        self.add_item()
        self.add_item(variant_name='Honey/Lemon 24 pack', variant_sku='ANDOLEX-24')
        self.add_item(variant_sku='ANDOLEX-OTHER')
        self.add_item(unit_price=Decimal('1500.00'))
        items = self.email_context()['items']
        self.assertEqual(len(items), 4)
        self.assertEqual(items[1]['name'], f'{self.name} - Honey/Lemon 24 pack')
        self.assertEqual([item['quantity'] for item in items], [1, 1, 1, 1])

    def test_payment_receipt_combines_repeated_items(self):
        self.add_item()
        self.add_item(quantity=2)
        send_mpesa_receipt_email(order=self.order)
        message = mail.outbox[-1]
        self.assertEqual(unescape(message.body).count(self.name), 1)
        self.assertIn(f'{self.name} x3', unescape(message.body))
        self.assertEqual(unescape(message.alternatives[0][0]).count(self.name), 1)
