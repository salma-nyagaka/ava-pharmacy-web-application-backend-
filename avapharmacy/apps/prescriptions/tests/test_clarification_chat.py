from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import Pharmacist, User
from apps.prescriptions.models import Prescription
from avapharmacy.test_compliance_fixtures import credential_fixture


class ClarificationChatTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.customer = User.objects.create_user(email='chat-patient@example.invalid', role=User.CUSTOMER)
        self.admin = User.objects.create_user(email='chat-admin@example.invalid', role=User.ADMIN)
        Pharmacist.objects.create(
            user=self.admin,
            permissions=[Pharmacist.PERMISSION_PRESCRIPTION_REVIEW],
            **credential_fixture(),
        )
        self.rx = Prescription.objects.create(patient=self.customer, patient_name='Synthetic customer')
        self.url = reverse('prescription-update', args=[self.rx.pk])

    def send(self, message):
        self.client.force_authenticate(self.admin)
        return self.client.patch(self.url, {
            'status': 'clarification', 'pharmacist_notes': message,
        }, format='json')

    def test_admin_message_reaches_customer_with_sender_and_text(self):
        response = self.send('Please upload the second page.')
        self.assertEqual(response.status_code, 200, response.data)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.clarification_message, 'Please upload the second page.')
        message = self.rx.clarification_messages.get()
        self.assertEqual(message.sender_id, self.admin.pk)
        self.assertEqual(message.sender_role, 'admin')
        self.assertEqual(message.message, 'Please upload the second page.')
        self.client.force_authenticate(self.customer)
        detail = self.client.get(reverse('prescription-detail', args=[self.rx.pk]))
        self.assertEqual(detail.data['clarification_messages'][0]['message'], message.message)

    def test_follow_up_messages_are_appended_while_awaiting_reply(self):
        for text in ['Please upload page two.', 'Please also include the date.', 'Please also include the date.']:
            response = self.send(text)
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.rx.clarification_messages.count(), 3)

    def test_customer_reply_keeps_history_and_returns_prescription_for_review(self):
        self.send('Please confirm the prescription date.')
        self.client.force_authenticate(self.customer)
        reply = self.client.post(reverse('prescription-clarification-reply', args=[self.rx.pk]), {
            'message': 'The date is 30 November.',
        }, format='json')
        self.assertEqual(reply.status_code, 201, reply.data)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.status, Prescription.STATUS_PENDING)
        self.assertEqual(list(self.rx.clarification_messages.values_list('sender_role', flat=True)), ['admin', 'patient'])

    def test_other_customers_cannot_send_messages_or_read_conversation(self):
        self.send('Please confirm the date.')
        other = User.objects.create_user(email='chat-other@example.invalid', role=User.CUSTOMER)
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(reverse('prescription-detail', args=[self.rx.pk])).status_code, 404)
        response = self.client.post(reverse('prescription-clarification-reply', args=[self.rx.pk]), {'message': 'Not my prescription'}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.rx.clarification_messages.count(), 1)

    def test_customer_can_send_reply_and_file_together(self):
        self.send('Please include the second page.')
        self.client.force_authenticate(self.customer)
        response = self.client.patch(reverse('prescription-resubmit', args=[self.rx.pk]), {
            'notes': 'Here is the missing page.',
            'files': [SimpleUploadedFile('page-two.pdf', b'%PDF-1.4 synthetic', content_type='application/pdf')],
        }, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.status, Prescription.STATUS_PENDING)
        self.assertEqual(self.rx.files.count(), 1)
        upload = self.rx.files.get()
        self.addCleanup(upload.file.delete, save=False)
        self.assertEqual(self.rx.clarification_messages.last().message, 'Here is the missing page.')
        self.assertEqual(upload.clarification_message_id, self.rx.clarification_messages.last().pk)
        attachments = response.data['clarification_messages'][-1]['attachments']
        self.assertEqual(attachments[0]['filename'], 'page-two.pdf')
        self.assertIn('token=', attachments[0]['file'])

    def test_customer_can_send_an_image_without_a_caption(self):
        self.send('Please send the missing photo.')
        self.client.force_authenticate(self.customer)
        response = self.client.patch(reverse('prescription-resubmit', args=[self.rx.pk]), {
            'files': [SimpleUploadedFile('photo.png', b'synthetic-image', content_type='image/png')],
        }, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        message = self.rx.clarification_messages.last()
        self.assertEqual(message.sender_role, 'patient')
        attachment = message.attachments.get()
        self.addCleanup(attachment.file.delete, save=False)
        self.assertEqual(attachment.prescription_id, self.rx.pk)
        self.assertEqual(response.data['clarification_messages'][-1]['attachments'][0]['filename'], 'photo.png')

    def test_empty_reply_does_not_change_the_review_status(self):
        self.send('Please confirm the missing detail.')
        self.client.force_authenticate(self.customer)
        response = self.client.patch(reverse('prescription-resubmit', args=[self.rx.pk]), {'notes': ' '}, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.rx.refresh_from_db()
        self.assertEqual(self.rx.status, Prescription.STATUS_CLARIFICATION)
        self.assertEqual(self.rx.clarification_messages.count(), 1)
