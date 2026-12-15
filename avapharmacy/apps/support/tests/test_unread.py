from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.support.models import SupportNote, SupportReadState, SupportTicket


class SupportUnreadTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.customer = User.objects.create_user(email='unread-customer@example.test', password='SyntheticQA123!', role='customer')
        self.other = User.objects.create_user(email='unread-other@example.test', password='SyntheticQA123!', role='customer')
        self.admin = User.objects.create_user(email='unread-admin@example.test', password='SyntheticQA123!', role='admin')
        self.second_admin = User.objects.create_user(email='unread-admin2@example.test', password='SyntheticQA123!', role='admin')
        self.ticket = SupportTicket.objects.create(customer=self.customer, customer_name='Test customer', customer_email=self.customer.email, subject='Test support')

    def note(self, author, internal=False, ticket=None):
        return SupportNote.objects.create(ticket=ticket or self.ticket, author=author, author_name='Test sender', message='Test reply', is_internal=internal)

    def count(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(reverse('support-unread'))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['unread_count']

    def read(self, user, note, ticket=None):
        self.client.force_authenticate(user)
        return self.client.post(reverse('support-ticket-read', args=[(ticket or self.ticket).pk]), {'through_note_id': note.pk}, format='json')

    def test_both_sides_count_incoming_replies_only(self):
        customer_reply = self.note(self.customer)
        admin_reply = self.note(self.admin)
        self.note(self.admin, internal=True)
        self.assertEqual(self.count(self.customer), 1)
        self.assertEqual(self.count(self.admin), 1)
        self.assertEqual(self.count(self.second_admin), 1)
        self.assertEqual(self.count(self.other), 0)
        self.assertFalse(SupportReadState.objects.exists())  # Listing never marks messages read.
        self.assertEqual(self.read(self.customer, admin_reply).status_code, 200)
        self.assertEqual(self.count(self.customer), 0)
        self.assertEqual(self.count(self.admin), 1)
        self.assertEqual(self.read(self.admin, customer_reply).status_code, 200)
        self.assertEqual(self.count(self.admin), 0)
        self.assertEqual(self.count(self.second_admin), 1)  # Each admin has their own unread count.

    def test_new_reply_remains_unread_after_old_snapshot_is_acknowledged(self):
        first = self.note(self.admin)
        second = self.note(self.admin)
        self.assertEqual(self.read(self.customer, first).status_code, 200)
        self.assertEqual(self.count(self.customer), 1)
        self.assertEqual(self.read(self.customer, second).status_code, 200)
        self.assertEqual(self.read(self.customer, first).status_code, 200)
        self.assertEqual(self.count(self.customer), 0)  # An older tab cannot rewind the cursor.
        self.note(self.admin)
        self.assertEqual(self.count(self.customer), 1)

    def test_internal_notes_and_other_customers_cannot_be_acknowledged(self):
        reply = self.note(self.admin)
        internal = self.note(self.admin, internal=True)
        self.assertEqual(self.read(self.other, reply).status_code, 404)
        self.assertEqual(self.read(self.customer, internal).status_code, 400)
        other_ticket = SupportTicket.objects.create(customer=self.other, customer_name='Other', customer_email=self.other.email, subject='Other ticket')
        other_note = self.note(self.admin, ticket=other_ticket)
        self.assertEqual(self.read(self.customer, other_note).status_code, 400)
        self.assertFalse(SupportReadState.objects.exists())
        self.assertEqual(self.count(self.customer), 1)

    def test_read_validates_message_id_and_requires_authentication(self):
        self.client.force_authenticate(self.customer)
        for value in (None, 'bad', 0, -1, 9999999):
            response = self.client.post(reverse('support-ticket-read', args=[self.ticket.pk]), {'through_note_id': value}, format='json')
            self.assertEqual(response.status_code, 400)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(reverse('support-unread')).status_code, (401, 403))

    def test_reply_endpoints_update_counts_and_resolved_tickets_still_notify(self):
        path = reverse('support-ticket-notes', args=[self.ticket.pk])
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.post(path, {'message': 'Customer response'}, format='json').status_code, 200)
        self.assertEqual(self.count(self.admin), 1)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(path, {'message': 'Admin response'}, format='json').status_code, 200)
        self.assertEqual(self.count(self.customer), 1)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.patch(reverse('support-ticket-detail', args=[self.ticket.pk]), {'status': 'resolved'}, format='json').status_code, 200)
        self.assertEqual(self.count(self.customer), 2)
