import uuid
from datetime import timedelta
from django.db import models
from django.utils import timezone


def prescription_upload_path(instance, filename):
    return f"prescriptions/{instance.prescription.id}/{filename}"


class Prescription(models.Model):
    SOURCE_UPLOAD = 'upload'
    SOURCE_E_PRESCRIPTION = 'e_prescription'
    SOURCE_CHOICES = [
        (SOURCE_UPLOAD, 'Upload'),
        (SOURCE_E_PRESCRIPTION, 'E-Prescription'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_CLARIFICATION = 'clarification'
    STATUS_REJECTED = 'rejected'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_APPROVED, 'Approved'),
        (STATUS_CLARIFICATION, 'Clarification Required'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    DISPATCH_NOT_STARTED = 'not_started'
    DISPATCH_QUEUED = 'queued'
    DISPATCH_PACKED = 'packed'
    DISPATCH_DISPATCHED = 'dispatched'
    DISPATCH_DELIVERED = 'delivered'

    DISPATCH_CHOICES = [
        (DISPATCH_NOT_STARTED, 'Not Started'),
        (DISPATCH_QUEUED, 'Queued'),
        (DISPATCH_PACKED, 'Packed'),
        (DISPATCH_DISPATCHED, 'Dispatched'),
        (DISPATCH_DELIVERED, 'Delivered'),
    ]

    reference = models.CharField(max_length=20, unique=True, blank=True)
    patient = models.ForeignKey(
        'accounts.User', on_delete=models.SET_NULL, null=True, related_name='prescriptions'
    )
    patient_name = models.CharField(max_length=200)
    doctor_name = models.CharField(max_length=200, blank=True)
    prescriber_registration = models.CharField(max_length=120, blank=True)
    prescriber_verification_reference = models.CharField(max_length=500, blank=True)
    prescribed_on = models.DateField(null=True, blank=True)
    valid_until = models.DateField(null=True, blank=True)
    authenticity_method = models.CharField(max_length=120, blank=True)
    authenticity_evidence = models.TextField(blank=True)
    verified_by = models.ForeignKey('accounts.User', on_delete=models.PROTECT, null=True, blank=True, related_name='verified_prescription_records')
    verified_at = models.DateTimeField(null=True, blank=True)
    original_due_on = models.DateField(null=True, blank=True)
    original_received_at = models.DateTimeField(null=True, blank=True)
    original_receipt_reference = models.CharField(max_length=500, blank=True)
    legal_hold = models.BooleanField(default=False)
    pharmacist = models.ForeignKey(
        'accounts.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_prescriptions'
    )
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_UPLOAD)
    clinician_prescription = models.ForeignKey(
        'consultations.ClinicianPrescription',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='linked_prescriptions',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    dispatch_status = models.CharField(max_length=20, choices=DISPATCH_CHOICES, default=DISPATCH_NOT_STARTED)
    notes = models.TextField(blank=True)
    pharmacist_notes = models.TextField(blank=True)
    clarification_message = models.TextField(blank=True)
    resubmitted_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-submitted_at']
        indexes = [
            models.Index(fields=['patient', 'status']),
            models.Index(fields=['status', '-submitted_at']),
            models.Index(fields=['dispatch_status', '-submitted_at']),
            models.Index(fields=['source', 'status']),
        ]

    def __str__(self):
        return self.reference

    def save(self, *args, **kwargs):
        if not self.original_due_on:
            from .compliance import working_day_due
            self.original_due_on = working_day_due(timezone.localdate(self.submitted_at or timezone.now()))
        if not self.reference:
            self.reference = f"RX-{uuid.uuid4().hex[:6].upper()}"
        super().save(*args, **kwargs)

    @property
    def is_overdue(self):
        if self.status != self.STATUS_PENDING:
            return False
        return self.submitted_at <= timezone.now() - timedelta(hours=24)


class PrescriptionFile(models.Model):
    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name='files')
    clarification_message = models.ForeignKey(
        'PrescriptionClarificationMessage', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='attachments',
    )
    file = models.FileField(upload_to=prescription_upload_path)
    filename = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['prescription', '-uploaded_at']),
        ]

    def __str__(self):
        return f"{self.prescription.reference} - {self.filename}"


class PrescriptionItem(models.Model):
    selected_inventory = models.ForeignKey(
        'products.VariantInventory', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+',
    )
    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name='items')
    name = models.CharField(max_length=200)
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='prescription_items',
    )
    variant = models.ForeignKey(
        'products.Variant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='prescription_items',
    )
    administration_route = models.CharField(max_length=100, blank=True)
    instructions = models.TextField(blank=True)
    is_refill = models.BooleanField(default=False)
    refill_interval = models.PositiveIntegerField(null=True, blank=True)
    refill_unit = models.CharField(max_length=10, choices=[('days', 'Days'), ('months', 'Months')], default='days')
    next_refill_at = models.DateField(null=True, blank=True)
    dose = models.CharField(max_length=100, blank=True)
    frequency = models.CharField(max_length=100, blank=True)
    duration = models.CharField(max_length=100, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    quantity_measurement = models.CharField(max_length=60, default='unit(s)', blank=True)
    is_controlled_substance = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=['prescription', 'product']),
            models.Index(fields=['prescription', 'variant']),
        ]

    def __str__(self):
        return f"{self.prescription.reference} - {self.name}"


class PrescriptionAuditLog(models.Model):
    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name='audit_logs')
    action = models.CharField(max_length=500)
    notes = models.TextField(blank=True)
    performed_by = models.ForeignKey(
        'accounts.User', on_delete=models.SET_NULL, null=True, blank=True
    )
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['prescription', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.prescription.reference} - {self.action}"


class PrescriptionReviewDecision(models.Model):
    ACTION_APPROVE = 'approve'
    ACTION_REJECT = 'reject'
    ACTION_REQUEST_CLARIFICATION = 'request_clarification'
    ACTION_CHOICES = [
        (ACTION_APPROVE, 'Approve'),
        (ACTION_REJECT, 'Reject'),
        (ACTION_REQUEST_CLARIFICATION, 'Request Clarification'),
    ]

    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name='review_decisions')
    pharmacist = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='prescription_review_decisions',
    )
    action = models.CharField(max_length=30, choices=ACTION_CHOICES)
    from_status = models.CharField(max_length=20, choices=Prescription.STATUS_CHOICES)
    to_status = models.CharField(max_length=20, choices=Prescription.STATUS_CHOICES)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['prescription', '-created_at'], name='rxrev_rx_created_idx'),
            models.Index(fields=['pharmacist', '-created_at'], name='rxrev_pharm_created_idx'),
            models.Index(fields=['action', '-created_at'], name='rxrev_action_created_idx'),
        ]

    def __str__(self):
        return f"{self.prescription.reference} - {self.action}"


class PrescriptionClarificationMessage(models.Model):
    SENDER_PATIENT = 'patient'
    SENDER_PHARMACIST = 'pharmacist'
    SENDER_ADMIN = 'admin'
    SENDER_SYSTEM = 'system'

    SENDER_CHOICES = [
        (SENDER_PATIENT, 'Patient'),
        (SENDER_PHARMACIST, 'Pharmacist'),
        (SENDER_ADMIN, 'Admin'),
        (SENDER_SYSTEM, 'System'),
    ]

    prescription = models.ForeignKey(
        Prescription,
        on_delete=models.CASCADE,
        related_name='clarification_messages',
    )
    sender = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='prescription_clarification_messages',
    )
    sender_role = models.CharField(max_length=20, choices=SENDER_CHOICES, default=SENDER_SYSTEM)
    sender_name = models.CharField(max_length=200, blank=True)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['prescription', 'created_at']),
            models.Index(fields=['sender_role', 'created_at']),
        ]

    def __str__(self):
        return f"{self.prescription.reference} - {self.sender_role}"


class PrescriptionVersion(models.Model):
    prescription = models.ForeignKey(Prescription, on_delete=models.PROTECT, related_name='preserved_versions')
    snapshot = models.JSONField()
    reviewed_by = models.ForeignKey('accounts.User', on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
