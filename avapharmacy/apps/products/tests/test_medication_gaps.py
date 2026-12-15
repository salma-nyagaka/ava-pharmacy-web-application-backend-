from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.products.models import Product, VariantInventory


class MedicationGapsTests(TestCase):
    url = '/api/admin/medication-gaps/'

    def setUp(self):
        self.admin = User.objects.create_user(email='medication-gaps@example.com', role='admin')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def medicine(self, name, complete=False, **kwargs):
        product = Product.objects.create(name=name, price=10, **kwargs)
        variant = product.variants.get()
        variant.regulatory_scope = 'medicine'
        if complete:
            for field in ['pil_source_url', 'pil_version', 'directions', 'warnings', 'contraindications', 'side_effects']:
                setattr(variant, field, 'Recorded test information')
            variant.pil_reviewed_by = self.admin
            variant.pil_reviewed_at = timezone.now()
        variant.save()
        return variant

    def test_excludes_complete_inactive_and_non_medicine_records(self):
        missing = self.medicine('Missing medicine')
        self.medicine('Complete medicine', complete=True)
        self.medicine('Inactive medicine', is_active=False)
        Product.objects.create(name='Non medicine', price=10)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['total'], 1)
        self.assertEqual(response.data['records'][0]['id'], missing.pk)
        self.assertEqual(len(response.data['records'][0]['missing_fields']), 8)

    def test_batch_gaps_stock_filters_and_expiry_boundary(self):
        variant = self.medicine('Batch medicine', complete=True)
        bad = VariantInventory.objects.create(variant=variant, stock_quantity=6, batch_number='  ', supplier='', expiry_date=None)
        # Zero-stock placeholders should not create work; today's expiry is still valid.
        VariantInventory.objects.create(variant=variant, stock_quantity=0)
        VariantInventory.objects.create(variant=variant, stock_quantity=4, batch_number='OK', supplier='Supplier', expiry_date=timezone.localdate())
        response = self.client.get(self.url, {'missing': 'supplier', 'stock': 'in_stock'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['summary']['batches'], 1)
        row = response.data['records'][0]
        self.assertEqual(row['missing_fields'], [])
        self.assertEqual(row['stock_quantity'], 10)
        self.assertEqual([batch['id'] for batch in row['batches']], [bad.pk])
        self.assertEqual(row['batches'][0]['missing_fields'], ['Batch number', 'Supplier', 'Expiry date'])
        self.assertEqual(self.client.get(self.url, {'stock': 'no_stock'}).data['total'], 0)
        bad.batch_number = 'EXPIRED'; bad.supplier = 'Supplier'; bad.expiry_date = timezone.localdate() - timedelta(days=1); bad.save()
        response = self.client.get(self.url, {'missing': 'expired'})
        self.assertEqual(response.data['records'][0]['batches'][0]['missing_fields'], ['Expired stock'])

    def test_search_field_filters_and_pagination(self):
        for index in range(22):
            self.medicine(f'Medicine {index:02}')
        special = self.medicine('Nebilet')
        special.directions = 'Use as recorded'; special.save()
        response = self.client.get(self.url, {'search': 'Nebilet', 'missing': 'directions'})
        self.assertEqual(response.data['total'], 0)
        response = self.client.get(self.url, {'search': special.sku})
        self.assertEqual(response.data['records'][0]['id'], special.pk)
        response = self.client.get(self.url, {'page': 2})
        self.assertEqual(response.data['total'], 23)
        self.assertEqual(len(response.data['records']), 3)
        self.assertEqual(response.data['page'], 2)
        self.assertEqual(self.client.get(self.url, {'missing': 'invented'}).status_code, 400)

    def test_customer_cannot_access_worklist(self):
        customer = User.objects.create_user(email='gaps-customer@example.com', role='customer')
        self.client.force_authenticate(customer)
        self.assertEqual(self.client.get(self.url).status_code, 403)
