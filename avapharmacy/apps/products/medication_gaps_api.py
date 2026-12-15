"""Read-only worklist of missing medicine information and batch provenance."""
from functools import reduce
from operator import or_

from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminOrInventoryStaff
from .models import Variant, VariantInventory


MEDICINE_FIELDS = {
    'pil_source_url': 'Patient leaflet source URL',
    'pil_version': 'Patient leaflet version',
    'directions': 'Directions for use',
    'warnings': 'Warnings',
    'contraindications': 'Contraindications',
    'side_effects': 'Side effects',
    'pil_reviewed_by': 'Professional reviewer',
    'pil_reviewed_at': 'Professional review date',
}
BATCH_FIELDS = {'batch_number': 'Batch number', 'supplier': 'Supplier', 'expiry_date': 'Expiry date'}


class MedicationGapsView(APIView):
    permission_classes = [IsAdminOrInventoryStaff]
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        today = timezone.localdate()
        variants = Variant.objects.filter(is_active=True, product__is_active=True).filter(
            Q(regulatory_scope='medicine') | Q(requires_prescription=True)
            | Q(prescription_classification__in=['otc', 'prescription', 'controlled'])
        )
        text_fields = [key for key in MEDICINE_FIELDS if not key.startswith('pil_reviewed_')]
        medicine_gaps = {
            key: Q(**{f'{key}__regex': r'^\s*$'}) | Q(**{f'{key}__isnull': True})
            if key in text_fields else Q(**{f'{key}__isnull': True})
            for key in MEDICINE_FIELDS
        }
        clinical_gap = reduce(or_, medicine_gaps.values())
        stock = VariantInventory.objects.filter(stock_quantity__gt=0)
        batch_gaps = {
            'batch_number': Q(batch_number__regex=r'^\s*$'), 'supplier': Q(supplier__regex=r'^\s*$'),
            'expiry_date': Q(expiry_date__isnull=True), 'expired': Q(expiry_date__lt=today),
        }
        batch_gap = reduce(or_, batch_gaps.values())
        problem_stock = stock.filter(batch_gap)
        variants = variants.annotate(
            has_batch_gap=Exists(problem_stock.filter(variant_id=OuterRef('pk'))),
            has_stock=Exists(stock.filter(variant_id=OuterRef('pk'))),
        )
        incomplete = variants.filter(clinical_gap | Q(has_batch_gap=True))
        summary = incomplete.aggregate(
            medications=Count('pk'), with_stock=Count('pk', filter=Q(has_stock=True)),
            medicine_details=Count('pk', filter=clinical_gap),
        )
        summary['batches'] = problem_stock.filter(variant_id__in=variants.values('pk')).count()
        missing = request.query_params.get('missing', '')
        if missing in medicine_gaps:
            incomplete = incomplete.filter(medicine_gaps[missing])
        elif missing in batch_gaps:
            incomplete = incomplete.filter(Exists(stock.filter(batch_gaps[missing], variant_id=OuterRef('pk'))))
        elif missing == 'medicine':
            incomplete = incomplete.filter(clinical_gap)
        elif missing == 'batch':
            incomplete = incomplete.filter(has_batch_gap=True)
        elif missing:
            raise serializers.ValidationError({'missing': 'Select a valid missing-information filter.'})
        search = request.query_params.get('search', '').strip()
        if search:
            incomplete = incomplete.filter(Q(product__name__icontains=search) | Q(name__icontains=search) | Q(sku__icontains=search))
        if request.query_params.get('stock') == 'in_stock':
            incomplete = incomplete.filter(has_stock=True)
        elif request.query_params.get('stock') == 'no_stock':
            incomplete = incomplete.filter(has_stock=False)
        elif request.query_params.get('stock'):
            raise serializers.ValidationError({'stock': 'Select a valid stock filter.'})
        try:
            page_number = max(1, int(request.query_params.get('page', 1)))
        except (ValueError, TypeError):
            raise serializers.ValidationError({'page': 'Enter a valid page.'})
        paginator = Paginator(incomplete.select_related('product').order_by('product__name', 'pk'), 20)
        page = paginator.get_page(page_number)
        # Prefetch only the displayed page, keeping query count independent of catalogue size.
        from django.db.models import prefetch_related_objects
        records = list(page.object_list)
        prefetch_related_objects(records, Prefetch('inventories', queryset=stock.select_related('store_listing__store').order_by('pk'), to_attr='audit_stock'))
        results = []
        for variant in records:
            missing_fields = [label for key, label in MEDICINE_FIELDS.items() if not str(getattr(variant, f'{key}_id' if key == 'pil_reviewed_by' else key) or '').strip()]
            batches = []
            for row in variant.audit_stock:
                gaps = [label for key, label in BATCH_FIELDS.items() if not str(getattr(row, key) or '').strip()]
                if row.expiry_date and row.expiry_date < today:
                    gaps.append('Expired stock')
                if gaps:
                    batches.append({'id': row.pk, 'store': row.store_listing.store.name if row.store_listing_id else row.source_name or row.location,
                        'quantity': row.stock_quantity, 'batch_number': row.batch_number, 'supplier': row.supplier,
                        'expiry_date': row.expiry_date, 'missing_fields': gaps, 'pos_synced': row.is_pos_synced or row.location == 'warehouse'})
            results.append({'id': variant.pk, 'product_id': variant.product_id, 'name': variant.product.name,
                'sku': variant.sku, 'strength': variant.strength, 'pack_size': variant.pack_size,
                'stock_quantity': sum(row.stock_quantity for row in variant.audit_stock),
                'missing_fields': missing_fields, 'batches': batches})
        return Response({'records': results, 'total': paginator.count, 'page': page.number, 'pages': paginator.num_pages,
            'summary': summary, 'filters': [{'value': key, 'label': label} for key, label in {**MEDICINE_FIELDS, **BATCH_FIELDS, 'expired': 'Expired stock'}.items()]})
