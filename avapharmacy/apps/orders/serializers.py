import re
from django.urls import reverse

from rest_framework import serializers

from .models import Cart, CartItem, Coupon, DeliveryAudit, Order, OrderEvent, OrderItem, OrderNote, OutboundOrderPush, PaymentIntent, ReturnRequest, ShippingMethod
from .payment_helpers import (
    build_paybill_account_reference,
    get_paybill_account_label,
    get_paybill_instructions,
    get_paybill_number,
    resolve_order_number_from_paybill_reference,
)
from apps.accounts.models import Address
from apps.products.serializers import ProductListSerializer, VariantSerializer


class CouponSerializer(serializers.ModelSerializer):
    def validate_code(self, value):
        value = value.strip().upper()
        matches = Coupon.objects.filter(code__iexact=value)
        if self.instance:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise serializers.ValidationError('This coupon code is already in use.')
        return value

    def validate(self, attrs):
        value = attrs.get('value', getattr(self.instance, 'value', None))
        kind = attrs.get('discount_type', getattr(self.instance, 'discount_type', Coupon.TYPE_PERCENTAGE))
        if value is not None and (value <= 0 or (kind == Coupon.TYPE_PERCENTAGE and value > 100)):
            raise serializers.ValidationError({'value': ['Enter a percentage greater than 0 and at most 100.' if kind == Coupon.TYPE_PERCENTAGE else 'Discount must be greater than 0.']})
        for field in ('minimum_subtotal', 'maximum_discount'):
            if attrs.get(field) is not None and attrs[field] < 0:
                raise serializers.ValidationError({field: ['Enter zero or a positive amount.']})
        start = attrs.get('starts_at', getattr(self.instance, 'starts_at', None))
        end = attrs.get('ends_at', getattr(self.instance, 'ends_at', None))
        if start and end and end < start:
            raise serializers.ValidationError({'ends_at': ['End date must be on or after the start date.']})
        return attrs

    class Meta:
        model = Coupon
        fields = (
            'id', 'code', 'description', 'discount_type', 'value', 'minimum_subtotal',
            'maximum_discount', 'usage_limit', 'per_user_limit', 'is_active',
            'starts_at', 'ends_at'
        )


class CartItemSerializer(serializers.ModelSerializer):
    unit_price = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    product = ProductListSerializer(source='variant.product', read_only=True)
    variant = VariantSerializer(read_only=True)
    variant_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    subtotal = serializers.ReadOnlyField()
    prescription_id = serializers.CharField(source='prescription_reference', required=False, allow_null=True, allow_blank=True)
    prescription = serializers.IntegerField(source='prescription_id', read_only=True)
    prescription_item = serializers.IntegerField(source='prescription_item_id', read_only=True)

    class Meta:
        model = CartItem
        fields = (
            'id', 'product', 'variant', 'variant_id', 'quantity', 'unit_price', 'prescription_id',
            'prescription', 'prescription_item', 'selected_inventory',
            'otc_screening', 'subtotal', 'added_at'
        )
        read_only_fields = ('id', 'added_at')


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)
    subtotal = serializers.ReadOnlyField(source='total')
    item_count = serializers.ReadOnlyField()
    discount_total = serializers.ReadOnlyField()
    shipping_fee = serializers.ReadOnlyField()
    grand_total = serializers.ReadOnlyField()
    coupon = CouponSerializer(read_only=True)

    class Meta:
        model = Cart
        fields = (
            'id', 'items', 'coupon', 'subtotal', 'discount_total',
            'shipping_fee', 'grand_total', 'item_count', 'updated_at'
        )


class OrderItemSerializer(serializers.ModelSerializer):
    subtotal = serializers.ReadOnlyField()
    product_id = serializers.IntegerField(source='variant.product.id', read_only=True)
    product_slug = serializers.CharField(source='variant.product.slug', read_only=True)
    variant = VariantSerializer(read_only=True)
    prescription_id = serializers.CharField(source='prescription_reference', read_only=True)
    prescription = serializers.IntegerField(source='prescription_id', read_only=True)
    prescription_item = serializers.IntegerField(source='prescription_item_id', read_only=True)

    class Meta:
        model = OrderItem
        fields = (
            'id', 'product_id', 'product_slug', 'product_name', 'product_sku', 'variant', 'variant_name', 'variant_sku',
            'quantity', 'unit_price', 'discount_total', 'prescription_id', 'prescription',
            'prescription_item', 'selected_inventory', 'otc_screening', 'subtotal'
        )


class OrderNoteSerializer(serializers.ModelSerializer):
    created_by_name = serializers.ReadOnlyField(source='created_by.full_name')

    class Meta:
        model = OrderNote
        fields = ('id', 'content', 'created_by_name', 'created_at')


class OrderEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.ReadOnlyField(source='actor.full_name')

    class Meta:
        model = OrderEvent
        fields = ('id', 'event_type', 'message', 'metadata', 'actor_name', 'created_at')


class PaymentIntentSerializer(serializers.ModelSerializer):
    next_action_url = serializers.SerializerMethodField()
    error_logs = serializers.SerializerMethodField()
    paybill_number = serializers.SerializerMethodField()
    paybill_account_reference = serializers.SerializerMethodField()
    paybill_account_label = serializers.SerializerMethodField()
    paybill_instructions = serializers.SerializerMethodField()
    submitted_reference = serializers.SerializerMethodField()

    def get_next_action_url(self, obj):
        if obj.provider == PaymentIntent.PROVIDER_CARD:
            return obj.client_secret or obj.payload.get('data', {}).get('link', '')
        return ''

    def get_error_logs(self, obj):
        return list((obj.payload or {}).get('error_logs') or [])

    def get_paybill_number(self, obj):
        return get_paybill_number() if obj.provider == PaymentIntent.PROVIDER_PAYBILL else ''

    def get_paybill_account_reference(self, obj):
        if obj.provider != PaymentIntent.PROVIDER_PAYBILL:
            return ''
        return obj.external_reference or build_paybill_account_reference(obj.order)

    def get_paybill_account_label(self, obj):
        return get_paybill_account_label() if obj.provider == PaymentIntent.PROVIDER_PAYBILL else ''

    def get_paybill_instructions(self, obj):
        return get_paybill_instructions() if obj.provider == PaymentIntent.PROVIDER_PAYBILL else ''

    def get_submitted_reference(self, obj):
        return (obj.payload or {}).get('submitted_reference', '') or obj.provider_reference

    class Meta:
        model = PaymentIntent
        fields = (
            'id', 'provider', 'status', 'reference', 'provider_reference',
            'external_reference', 'phone_number', 'merchant_request_id', 'checkout_request_id',
            'amount', 'currency', 'client_secret', 'next_action_url', 'payload', 'callback_payload', 'last_error',
            'error_logs', 'paybill_number', 'paybill_account_reference', 'paybill_account_label',
            'paybill_instructions', 'submitted_reference',
            'processed_at', 'created_at', 'updated_at'
        )


class ReturnRequestSerializer(serializers.ModelSerializer):
    product_photo = serializers.SerializerMethodField()
    receipt = serializers.SerializerMethodField()

    def evidence_url(self, obj, kind):
        if not getattr(obj, kind):
            return None
        return reverse('return-evidence-download', args=[obj.pk, kind])

    def get_product_photo(self, obj):
        return self.evidence_url(obj, 'product_photo')

    def get_receipt(self, obj):
        return self.evidence_url(obj, 'receipt')

    class Meta:
        model = ReturnRequest
        fields = (
            'id', 'order', 'order_item', 'request_type', 'reason', 'requested_refund_amount',
            'product_photo', 'receipt',
            'status', 'resolution_notes', 'returned_medicine_quarantined',
            'non_resale_acknowledged', 'inventory_disposition', 'disposal_reference',
            'handled_by', 'created_at', 'updated_at'
        )
        read_only_fields = (
            'id', 'status', 'resolution_notes', 'returned_medicine_quarantined',
            'non_resale_acknowledged', 'inventory_disposition', 'disposal_reference',
            'handled_by', 'created_at', 'updated_at',
        )


class DeliveryAuditSerializer(serializers.ModelSerializer):
    recorded_by_name = serializers.ReadOnlyField(source='recorded_by.full_name')

    def validate(self, attrs):
        if attrs.get('event_type') == 'delivered':
            if not attrs.get('recipient_verified') or not attrs.get('recipient_name', '').strip():
                raise serializers.ValidationError('Delivered events require verified recipient identity.')
            request = self.context.get('request')
            view = self.context.get('view')
            order = Order.objects.filter(pk=getattr(view, 'kwargs', {}).get('pk')).first()
            sensitive = attrs.get('temperature_sensitive') or (order and order.items.filter(variant__is_temperature_sensitive=True).exists())
            attrs['temperature_sensitive'] = bool(sensitive)
            if sensitive and (attrs.get('cold_chain_intact') is not True or attrs.get('temperature_reading_c') is None):
                raise serializers.ValidationError('Successful delivery requires intact cold chain and a temperature reading. Record a failed event for an excursion.')
            if sensitive and order:
                for item in order.items.filter(variant__is_temperature_sensitive=True).select_related('variant'):
                    variant = item.variant
                    reading = attrs.get('temperature_reading_c')
                    if variant.storage_temperature_min_c is None or variant.storage_temperature_max_c is None or not variant.storage_temperature_min_c <= reading <= variant.storage_temperature_max_c:
                        raise serializers.ValidationError('Missing temperature limits or temperature excursion. Record a failed event and hold for review.')
        if attrs.get('event_type') == 'failed' and not attrs.get('failure_reason', '').strip():
            raise serializers.ValidationError({'failure_reason': 'Explain why delivery failed.'})
        return attrs

    class Meta:
        model = DeliveryAudit
        fields = (
            'id', 'order', 'event_type', 'courier_name', 'courier_phone',
            'tracking_reference', 'recipient_name', 'recipient_phone',
            'recipient_verified', 'package_condition', 'temperature_sensitive',
            'temperature_reading_c', 'cold_chain_intact', 'failure_reason',
            'notes', 'recorded_by', 'recorded_by_name', 'recorded_at',
        )
        read_only_fields = ('id', 'order', 'recorded_by', 'recorded_by_name', 'recorded_at')


class ShippingMethodSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShippingMethod
        fields = (
            'id', 'code', 'name', 'description', 'fee', 'free_shipping_threshold',
            'estimated_delivery_window', 'is_active', 'sort_order'
        )


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    notes = OrderNoteSerializer(many=True, read_only=True)
    events = OrderEventSerializer(many=True, read_only=True)
    payment_intents = PaymentIntentSerializer(many=True, read_only=True)
    return_requests = ReturnRequestSerializer(many=True, read_only=True)
    delivery_audits = DeliveryAuditSerializer(many=True, read_only=True)
    shipping_address = serializers.ReadOnlyField()
    paybill_number = serializers.SerializerMethodField()
    paybill_account_reference = serializers.SerializerMethodField()
    paybill_account_label = serializers.SerializerMethodField()
    paybill_instructions = serializers.SerializerMethodField()
    coupon = CouponSerializer(read_only=True)
    shipping_method = ShippingMethodSerializer(read_only=True)

    def get_paybill_number(self, obj):
        return get_paybill_number()

    def get_paybill_account_reference(self, obj):
        return build_paybill_account_reference(obj)

    def get_paybill_account_label(self, obj):
        return get_paybill_account_label()

    def get_paybill_instructions(self, obj):
        return get_paybill_instructions()

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'status', 'payment_method', 'payment_status',
            'payment_reference', 'flutterwave_tx_ref', 'flutterwave_tx_id',
            'coupon', 'coupon_code', 'delivery_method', 'delivery_notes', 'shipping_method',
            'shipping_first_name', 'shipping_last_name', 'shipping_email',
            'shipping_phone', 'shipping_street', 'shipping_city', 'shipping_county',
            'shipping_address', 'paybill_number', 'paybill_account_reference', 'paybill_account_label',
            'paybill_instructions', 'subtotal', 'discount_total', 'shipping_fee', 'total',
            'inventory_committed',
            'items', 'notes', 'events', 'payment_intents', 'return_requests', 'delivery_audits',
            'placed_at', 'created_at', 'updated_at'
        )


class CheckoutSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=100)
    last_name = serializers.CharField(max_length=100)
    email = serializers.EmailField()
    phone = serializers.CharField(max_length=20)
    street = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    city = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    county = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    address_id = serializers.IntegerField(required=False, allow_null=True)
    save_address = serializers.BooleanField(required=False, default=False)
    address_label = serializers.CharField(max_length=50, required=False, allow_blank=True, default='')
    set_default_address = serializers.BooleanField(required=False, default=False)
    payment_method = serializers.ChoiceField(choices=[(Order.PAYMENT_MPESA_STK, 'M-Pesa prompt'), (Order.PAYMENT_MPESA_PAYBILL, 'M-Pesa Paybill')])
    delivery_method = serializers.CharField(max_length=30, default='standard')
    shipping_method_id = serializers.IntegerField(required=False, allow_null=True)
    delivery_notes = serializers.CharField(required=False, allow_blank=True)
    prescription_reference = serializers.CharField(max_length=20, required=False, allow_blank=True)
    bot_challenge_token = serializers.CharField(required=False, allow_blank=True, write_only=True)
    device_id = serializers.CharField(required=False, allow_blank=True, write_only=True)
    website = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def validate(self, attrs):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        address = None
        address_id = attrs.get('address_id')

        if address_id is not None:
            if not getattr(user, 'is_authenticated', False):
                raise serializers.ValidationError({'address_id': 'Authentication is required to use a saved address.'})
            try:
                address = Address.objects.get(pk=address_id, user=user)
            except Address.DoesNotExist:
                raise serializers.ValidationError({'address_id': 'Saved address not found.'})
            attrs['street'] = address.street
            attrs['city'] = address.city
            attrs['county'] = address.county

        if not attrs.get('street', '').strip() or not attrs.get('city', '').strip() or not attrs.get('county', '').strip():
            raise serializers.ValidationError({'address': 'Street, city, and county are required.'})

        attrs['saved_address'] = address
        attrs['street'] = attrs['street'].strip()
        attrs['city'] = attrs['city'].strip()
        attrs['county'] = attrs['county'].strip()
        attrs['address_label'] = attrs.get('address_label', '').strip()
        attrs['prescription_reference'] = attrs.get('prescription_reference', '').strip()
        return attrs


class CouponApplySerializer(serializers.Serializer):
    code = serializers.CharField(max_length=40)


class AdminOrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    notes = OrderNoteSerializer(many=True, read_only=True)
    events = OrderEventSerializer(many=True, read_only=True)
    payment_intents = PaymentIntentSerializer(many=True, read_only=True)
    return_requests = ReturnRequestSerializer(many=True, read_only=True)
    delivery_audits = DeliveryAuditSerializer(many=True, read_only=True)
    customer_name = serializers.SerializerMethodField()
    customer_email = serializers.SerializerMethodField()
    customer_phone = serializers.SerializerMethodField()
    shipping_address = serializers.ReadOnlyField()
    paybill_number = serializers.SerializerMethodField()
    paybill_account_reference = serializers.SerializerMethodField()
    paybill_account_label = serializers.SerializerMethodField()
    paybill_instructions = serializers.SerializerMethodField()
    coupon = CouponSerializer(read_only=True)
    shipping_method = ShippingMethodSerializer(read_only=True)

    def get_paybill_number(self, obj):
        return get_paybill_number()

    def get_customer_name(self, obj):
        return f'{obj.shipping_first_name} {obj.shipping_last_name}'.strip() or getattr(obj.customer, 'full_name', '') or ''

    def get_customer_email(self, obj):
        return obj.shipping_email or getattr(obj.customer, 'email', '') or ''

    def get_customer_phone(self, obj):
        return obj.shipping_phone or getattr(obj.customer, 'phone', '') or ''

    def get_paybill_account_reference(self, obj):
        return build_paybill_account_reference(obj)

    def get_paybill_account_label(self, obj):
        return get_paybill_account_label()

    def get_paybill_instructions(self, obj):
        return get_paybill_instructions()

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'customer', 'customer_name', 'customer_email',
            'customer_phone', 'status', 'payment_method', 'payment_status',
            'payment_reference', 'flutterwave_tx_ref', 'flutterwave_tx_id',
            'coupon', 'coupon_code', 'delivery_method',
            'delivery_notes', 'shipping_method', 'shipping_first_name', 'shipping_last_name',
            'shipping_email', 'shipping_phone', 'shipping_street', 'shipping_city',
            'shipping_county', 'shipping_address', 'paybill_number', 'paybill_account_reference',
            'paybill_account_label', 'paybill_instructions', 'subtotal', 'discount_total',
            'shipping_fee', 'total', 'inventory_committed', 'items', 'notes', 'events', 'payment_intents',
            'return_requests', 'delivery_audits', 'placed_at', 'created_at', 'updated_at'
        )
        read_only_fields = (
            'id', 'order_number', 'customer', 'items', 'subtotal', 'discount_total',
            'shipping_fee', 'total', 'created_at'
        )


class AdminOrderUpdateSerializer(serializers.ModelSerializer):
    def validate(self, attrs):
        order = self.instance
        next_status = attrs.get('status', order.status)
        payment_status = attrs.get('payment_status', order.payment_status)
        if next_status == Order.STATUS_DELIVERED and next_status != order.status:
            from apps.support.compliance import delivery_error
            error = delivery_error(order)
            if error:
                raise serializers.ValidationError({'status': error})
        if next_status != order.status:
            if order.status in [Order.STATUS_CANCELLED, Order.STATUS_REFUNDED, Order.STATUS_DELIVERED]:
                raise serializers.ValidationError({'status': 'A terminal order cannot change fulfillment status.'})
            if next_status == Order.STATUS_REFUNDED:
                raise serializers.ValidationError({'status': 'Use the refund action to record a refund.'})
            if next_status == Order.STATUS_CANCELLED and order.status == Order.STATUS_SHIPPED:
                raise serializers.ValidationError({'status': 'A shipped order must use the return workflow.'})
            if next_status in [Order.STATUS_PROCESSING, Order.STATUS_SHIPPED, Order.STATUS_DELIVERED]:
                if payment_status != Order.PAYMENT_STATUS_PAID:
                    raise serializers.ValidationError({'status': 'Payment must be confirmed before fulfillment.'})
                if order.items.exists() and not order.inventory_committed:
                    raise serializers.ValidationError({'status': 'Finalize checkout before fulfillment.'})
        if payment_status == Order.PAYMENT_STATUS_REFUNDED and order.payment_status != payment_status:
            raise serializers.ValidationError({'payment_status': 'Use the refund action to record a refund.'})
        return attrs

    class Meta:
        model = Order
        fields = ('status', 'payment_status', 'payment_reference', 'delivery_method', 'delivery_notes', 'shipping_method')


class OrderNoteCreateSerializer(serializers.Serializer):
    content = serializers.CharField()


class OrderTrackingLookupSerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=30)
    contact = serializers.CharField(max_length=120)

    def validate(self, attrs):
        order_number = attrs.get('order_number', '').strip().upper()
        contact = attrs.get('contact', '').strip()
        if not order_number:
            raise serializers.ValidationError({'order_number': 'Order number is required.'})
        if not contact:
            raise serializers.ValidationError({'contact': 'Phone number or email address is required.'})

        if '@' in contact:
            attrs['contact_type'] = 'email'
            attrs['contact_value'] = serializers.EmailField().run_validation(contact.lower())
        else:
            digits = re.sub(r'\D+', '', contact)
            if len(digits) < 9:
                raise serializers.ValidationError({'contact': 'Enter the phone number or email address used when ordering.'})
            attrs['contact_type'] = 'phone'
            attrs['contact_value'] = digits[-9:]

        attrs['order_number'] = order_number
        attrs['contact'] = contact
        return attrs


class PaymentIntentCreateSerializer(serializers.Serializer):
    order_id = serializers.IntegerField()
    provider = serializers.ChoiceField(choices=[(PaymentIntent.PROVIDER_MPESA, 'M-Pesa'), (PaymentIntent.PROVIDER_PAYBILL, 'Paybill')])
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    return_url = serializers.URLField(required=False, allow_blank=True)
    reference_code = serializers.CharField(max_length=120, required=False, allow_blank=True)
    metadata = serializers.JSONField(required=False)


class FlutterwaveInitiateSerializer(serializers.Serializer):
    order_id = serializers.IntegerField()
    return_url = serializers.URLField(required=False, allow_blank=True)


class FlutterwaveStatusSerializer(serializers.Serializer):
    transaction_id = serializers.CharField(max_length=120, required=False, allow_blank=True)


class AdminPaybillReconcileSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[
        (PaymentIntent.STATUS_SUCCEEDED, 'Succeeded'),
        (PaymentIntent.STATUS_FAILED, 'Failed'),
    ])
    provider_reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    message = serializers.CharField(max_length=255, required=False, allow_blank=True)
    payload = serializers.JSONField(required=False)


class MpesaC2BRegisterSerializer(serializers.Serializer):
    response_type = serializers.ChoiceField(
        choices=[('Completed', 'Completed'), ('Cancelled', 'Cancelled')],
        required=False,
    )


class PaybillWebhookSerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    account_reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    transaction_reference = serializers.CharField(max_length=120)
    status = serializers.ChoiceField(choices=[
        (PaymentIntent.STATUS_SUCCEEDED, 'Succeeded'),
        (PaymentIntent.STATUS_FAILED, 'Failed'),
        (PaymentIntent.STATUS_PENDING, 'Pending'),
        (PaymentIntent.STATUS_REQUIRES_ACTION, 'Requires Action'),
    ], default=PaymentIntent.STATUS_SUCCEEDED)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)
    message = serializers.CharField(max_length=255, required=False, allow_blank=True)
    payload = serializers.JSONField(required=False)

    def validate(self, attrs):
        if not attrs.get('order_number', '').strip() and not attrs.get('account_reference', '').strip():
            raise serializers.ValidationError({'order_number': 'order_number or account_reference is required.'})
        if not attrs.get('order_number', '').strip() and attrs.get('account_reference', '').strip():
            attrs['order_number'] = resolve_order_number_from_paybill_reference(attrs['account_reference'])
        return attrs


class PaymentWebhookSerializer(serializers.Serializer):
    reference = serializers.CharField(max_length=64)
    status = serializers.ChoiceField(choices=PaymentIntent.STATUS_CHOICES)
    provider_reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    message = serializers.CharField(max_length=255, required=False, allow_blank=True)
    payload = serializers.JSONField(required=False)


class OrderStatusWebhookSerializer(serializers.Serializer):
    order_number = serializers.CharField(max_length=20)
    status = serializers.ChoiceField(choices=Order.STATUS_CHOICES)
    message = serializers.CharField(max_length=255, required=False, allow_blank=True)
    payload = serializers.JSONField(required=False)


class OutboundOrderPushSerializer(serializers.ModelSerializer):
    order_number = serializers.ReadOnlyField(source='order.order_number')

    class Meta:
        model = OutboundOrderPush
        fields = (
            'id', 'order', 'order_number', 'action', 'status', 'attempt_count',
            'max_attempts', 'next_attempt_at', 'last_attempt_at', 'processed_at',
            'response_status_code', 'response_body', 'last_error', 'created_at', 'updated_at',
        )


class AdminInvoiceSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    customer_name = serializers.SerializerMethodField()
    customer_email = serializers.SerializerMethodField()
    customer_phone = serializers.SerializerMethodField()
    shipping_address = serializers.ReadOnlyField()
    coupon = CouponSerializer(read_only=True)
    shipping_method = ShippingMethodSerializer(read_only=True)
    payment_intent_status = serializers.SerializerMethodField()

    def get_customer_name(self, obj):
        if obj.customer:
            return obj.customer.full_name
        return f"{obj.shipping_first_name} {obj.shipping_last_name}".strip()

    def get_customer_email(self, obj):
        if obj.customer:
            return obj.customer.email
        return obj.shipping_email

    def get_customer_phone(self, obj):
        if obj.customer:
            return getattr(obj.customer, 'phone', obj.shipping_phone)
        return obj.shipping_phone

    def get_payment_intent_status(self, obj):
        latest = obj.payment_intents.order_by('-created_at').first()
        return latest.status if latest else None

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'status', 'payment_method', 'payment_status',
            'payment_reference', 'customer_name', 'customer_email', 'customer_phone',
            'coupon', 'coupon_code', 'shipping_method', 'delivery_method', 'delivery_notes',
            'shipping_first_name', 'shipping_last_name', 'shipping_email',
            'shipping_phone', 'shipping_street', 'shipping_city', 'shipping_county',
            'shipping_address', 'subtotal', 'discount_total', 'shipping_fee', 'total',
            'items', 'payment_intent_status', 'placed_at', 'created_at', 'updated_at',
        )


class ReturnRequestCreateSerializer(serializers.ModelSerializer):
    product_photo = serializers.ImageField(required=True, allow_null=False, write_only=True)
    receipt = serializers.FileField(required=True, allow_null=False, write_only=True)

    def validate_product_photo(self, file):
        if file.size > 10 * 1024 * 1024:
            raise serializers.ValidationError('Product photo must be 10 MB or smaller.')
        if file.image.format not in ('JPEG', 'PNG'):
            raise serializers.ValidationError('Upload a JPEG or PNG product photo.')
        return file

    def validate_receipt(self, file):
        if file.size > 10 * 1024 * 1024:
            raise serializers.ValidationError('Receipt must be 10 MB or smaller.')
        header = file.read(8)
        file.seek(0)
        if not (header.startswith(b'%PDF-') or header == b'\x89PNG\r\n\x1a\n' or header.startswith(b'\xff\xd8\xff')):
            raise serializers.ValidationError('Upload a PDF, JPEG or PNG receipt.')
        return file

    class Meta:
        model = ReturnRequest
        fields = ('order_item', 'request_type', 'reason', 'requested_refund_amount', 'product_photo', 'receipt')


class ReturnRequestAdminUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReturnRequest
        fields = (
            'status', 'resolution_notes', 'requested_refund_amount',
            'returned_medicine_quarantined', 'non_resale_acknowledged',
            'inventory_disposition', 'disposal_reference',
        )

    def validate(self, attrs):
        status_value = attrs.get('status', getattr(self.instance, 'status', None))
        if status_value == ReturnRequest.STATUS_REFUNDED and self.instance.order.payment_status != Order.PAYMENT_STATUS_REFUNDED:
            raise serializers.ValidationError('Record the external order refund before closing this return as refunded.')
        if status_value in {ReturnRequest.STATUS_RECEIVED, ReturnRequest.STATUS_REFUNDED}:
            quarantined = attrs.get('returned_medicine_quarantined', getattr(self.instance, 'returned_medicine_quarantined', False))
            non_resale = attrs.get('non_resale_acknowledged', getattr(self.instance, 'non_resale_acknowledged', False))
            if not quarantined or not non_resale:
                raise serializers.ValidationError(
                    'Returned medicines must be quarantined and marked as non-resale before closing the return.'
                )
        return attrs
