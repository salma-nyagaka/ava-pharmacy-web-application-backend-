from django.test import TestCase
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.accounts.models import User
from apps.orders.models import Order, ReturnRequest
from . import test_order_creation as creation_fixtures
from .return_fixtures import evidence


class ReturnEvidenceTests(TestCase):
    setUp = creation_fixtures.OrderCreationFlowTests.setUp
    _direct_order = creation_fixtures.OrderCreationFlowTests._direct_order

    def test_both_attachments_required_for_every_request_type(self):
        order = self._direct_order(status=Order.STATUS_DELIVERED)
        self.client.force_authenticate(self.customer)
        for request_type in ('return', 'refund', 'replacement'):
            response = self.client.post(reverse('order-return', args=[order.pk]), {
                'reason': 'Damaged product', 'request_type': request_type,
            }, format='multipart')
            self.assertEqual(response.status_code, 400)
            self.assertIn('product_photo', response.data['error']['details'])
            self.assertIn('receipt', response.data['error']['details'])
        self.assertFalse(ReturnRequest.objects.exists())

    def test_each_attachment_is_required_independently(self):
        order = self._direct_order(status=Order.STATUS_DELIVERED)
        self.client.force_authenticate(self.customer)
        for missing in ('product_photo', 'receipt'):
            files = evidence(self)
            del files[missing]
            response = self.client.post(reverse('order-return', args=[order.pk]), {
                **files, 'reason': 'Damaged product',
            }, format='multipart')
            self.assertEqual(response.status_code, 400)
            self.assertIn(missing, response.data['error']['details'])

    def test_oversized_attachments_are_rejected(self):
        order = self._direct_order(status=Order.STATUS_DELIVERED)
        self.client.force_authenticate(self.customer)
        files = evidence(self)
        for name, file in files.items():
            file.file.seek(0, 2)
            file.file.write(b' ' * (10 * 1024 * 1024))
            file.file.seek(0)
            file.size = len(file.file.getvalue())
        response = self.client.post(reverse('order-return', args=[order.pk]), {
            **files, 'reason': 'Damaged product',
        }, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertIn('product_photo', response.data['error']['details'])
        self.assertIn('receipt', response.data['error']['details'])
        self.assertFalse(ReturnRequest.objects.exists())

    def test_invalid_photo_and_receipt_are_rejected(self):
        order = self._direct_order(status=Order.STATUS_DELIVERED)
        self.client.force_authenticate(self.customer)
        files = evidence(self)
        files['product_photo'] = SimpleUploadedFile('fake.png', b'not an image', content_type='image/png')
        files['receipt'] = SimpleUploadedFile('fake.pdf', b'not a receipt', content_type='application/pdf')
        response = self.client.post(reverse('order-return', args=[order.pk]), {
            **files, 'reason': 'Damaged product',
        }, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertIn('product_photo', response.data['error']['details'])
        self.assertIn('receipt', response.data['error']['details'])
        self.assertFalse(ReturnRequest.objects.exists())

    def test_evidence_saved_and_only_owner_or_admin_can_download(self):
        order = self._direct_order(status=Order.STATUS_DELIVERED)
        self.client.force_authenticate(self.customer)
        response = self.client.post(reverse('order-return', args=[order.pk]), {
            **evidence(self), 'reason': 'Damaged product',
        }, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        row = ReturnRequest.objects.get(order=order)
        listing = self.client.get(reverse('return-requests'))
        self.assertIn('evidence', str(listing.data))
        other = User.objects.create_user(email='other-return@example.com', password='testpass123')
        for kind in ('product_photo', 'receipt'):
            url = reverse('return-evidence-download', args=[row.pk, kind])
            self.client.force_authenticate(self.customer)
            downloaded = self.client.get(url)
            self.assertEqual(downloaded.status_code, 200)
            self.assertEqual(downloaded['Cache-Control'], 'private, no-store')
            self.assertTrue(b''.join(downloaded.streaming_content))
            self.client.force_authenticate(self.admin)
            downloaded = self.client.get(url)
            self.assertEqual(downloaded.status_code, 200)
            self.assertTrue(b''.join(downloaded.streaming_content))
            self.client.force_authenticate(other)
            self.assertEqual(self.client.get(url).status_code, 404)
            self.client.force_authenticate(None)
            self.assertIn(self.client.get(url).status_code, (401, 403))
