from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from apps.orders.models import ReturnRequest


def evidence(testcase):
    if not getattr(testcase, '_return_storage_ready', False):
        directory = TemporaryDirectory()
        testcase.addCleanup(directory.cleanup)
        for name in ('product_photo', 'receipt'):
            storage_patch = patch.object(ReturnRequest._meta.get_field(name), 'storage', FileSystemStorage(directory.name))
            storage_patch.start()
            testcase.addCleanup(storage_patch.stop)
        testcase._return_storage_ready = True
    image = BytesIO()
    Image.new('RGB', (10, 10), 'white').save(image, format='PNG')
    return {
        'product_photo': SimpleUploadedFile('product.png', image.getvalue(), content_type='image/png'),
        'receipt': SimpleUploadedFile('receipt.pdf', b'%PDF-1.4\nSynthetic receipt', content_type='application/pdf'),
    }
