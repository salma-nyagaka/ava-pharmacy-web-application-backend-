"""Apply the temporary homepage selection and its matched product photos."""
import json
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from PIL import Image

from apps.products.models import CMSBlock, Product


class Command(BaseCommand):
    help = 'Apply the eight-product homepage selection from its versioned manifest.'

    def add_arguments(self, parser):
        parser.add_argument('--download-images', action='store_true')
        parser.add_argument('--manifest', type=Path, default=settings.BASE_DIR / 'docs/home-top-rated-selection.json')

    def handle(self, *args, **options):
        manifest = json.loads(options['manifest'].read_text())
        items = manifest['products']
        products = {product.slug: product for product in Product.objects.filter(
            slug__in=[item['slug'] for item in items], is_active=True,
        ).prefetch_related('variants')}
        missing = [item['slug'] for item in items if item['slug'] not in products]
        if missing:
            raise CommandError('Missing active catalog products: ' + ', '.join(missing))

        for item in items:
            if not default_storage.exists(item['image']):
                if not options['download_images']:
                    raise CommandError('Missing product photo. Run with --download-images: ' + item['image'])
                import requests
                response = requests.get(item['image_source_url'], timeout=20)
                response.raise_for_status()
                with Image.open(BytesIO(response.content)) as photo:
                    photo.verify()
                item['image'] = default_storage.save(item['image'], ContentFile(response.content))

        image_fields = ['image', 'image_source', 'image_source_url', 'image_source_page_url', 'image_verified', 'image_checked_at']
        with transaction.atomic():
            for item in items:
                product = products[item['slug']]
                for instance in [product, *product.variants.all()]:
                    instance.image = item['image']
                    instance.image_source = item.get('image_source', 'web_scrape')
                    instance.image_source_url = item['image_source_url']
                    instance.image_source_page_url = item['image_source_page_url']
                    instance.image_verified = True
                    instance.image_checked_at = timezone.now()
                    instance.save(update_fields=image_fields)
            CMSBlock.objects.update_or_create(key=manifest['key'], defaults={
                'placement': manifest['placement'], 'title': manifest['title'],
                'subtitle': manifest['subtitle'], 'is_active': True,
                'content': {'product_slugs': [item['slug'] for item in items]},
            })
        self.stdout.write(self.style.SUCCESS(f'Updated homepage selection: {len(items)} products with photos.'))
