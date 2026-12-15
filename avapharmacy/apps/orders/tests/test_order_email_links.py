from unittest.mock import patch
from django.test import TestCase, override_settings
from django.template.loader import render_to_string
from apps.accounts.models import User
from apps.orders.models import Order
from apps.orders.utils import _build_order_email_context, send_mpesa_receipt_email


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
