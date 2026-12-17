"""Private storage for customer return evidence, served through authenticated views."""
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class ReturnEvidenceStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(location=Path(settings.BASE_DIR) / 'private_uploads' / 'returns')


def return_evidence_path(instance, filename):
    return f'{uuid.uuid4().hex}{Path(filename).suffix.lower()}'
