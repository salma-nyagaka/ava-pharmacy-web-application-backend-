from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.products.models import CMSBlock, Product


class HomeTopRatedCollectionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse('featured-products')

    def product(self, slug, **kwargs):
        return Product.objects.create(
            sku=slug, slug=slug, name=slug, price='1200.00', **kwargs,
        )

    def collection(self, slugs, **kwargs):
        return CMSBlock.objects.create(
            key='home_top_rated', placement='home_top_rated', title='Top Rated Products',
            content={'product_slugs': slugs}, **kwargs,
        )

    def rows(self, response):
        self.assertEqual(response.status_code, 200)
        payload = response.data
        return payload['results'] if isinstance(payload, dict) else payload

    def test_editorial_selection_keeps_all_eight_in_order_without_inventing_reviews(self):
        products = [self.product(f'curated-{index}') for index in range(8)]
        self.product('unselected')
        ordered = list(reversed(products))
        self.collection([product.slug for product in ordered])

        rows = self.rows(self.client.get(self.url, {'collection': 'home_top_rated', 'page_size': 8}))

        self.assertEqual([row['id'] for row in rows], [product.pk for product in ordered])
        self.assertTrue(all(row['review_count'] == 0 for row in rows))
        self.assertTrue(all(float(row['average_rating']) == 0 for row in rows))
        self.assertTrue(all(float(row['price']) == 1200 for row in rows))

    def test_unavailable_collection_does_not_substitute_other_products(self):
        self.product('unselected')
        self.assertEqual(self.rows(self.client.get(self.url, {'collection': 'home_top_rated'})), [])
        self.collection(['unselected'], is_active=False)
        self.assertEqual(self.rows(self.client.get(self.url, {'collection': 'home_top_rated'})), [])

    def test_collection_excludes_inactive_and_prescription_products(self):
        visible = self.product('visible')
        self.product('inactive', is_active=False)
        self.product('prescription', requires_prescription=True)
        self.collection(['inactive', 'missing', 'prescription', visible.slug, visible.slug])

        rows = self.rows(self.client.get(self.url, {'collection': 'home_top_rated'}))

        self.assertEqual([row['id'] for row in rows], [visible.pk])

    def test_malformed_collection_does_not_return_unrelated_products(self):
        self.product('unselected')
        self.collection('unselected')
        self.assertEqual(self.rows(self.client.get(self.url, {'collection': 'home_top_rated'})), [])
