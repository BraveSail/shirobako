import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('private_image', ROOT/'scripts/ci/publish_private_image.py')
assert spec is not None and spec.loader is not None
private_image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(private_image)


class PrivatePublicationTest(unittest.TestCase):
    def test_copy_is_the_same_verified_index_and_is_read_back(self):
        sha, digest = 'a'*40, 'sha256:'+'b'*64
        registry = Mock()
        registry.head.side_effect = [None, digest]
        private_image.publish(sha, digest, registry.head, registry.copy)
        registry.copy.assert_called_once_with('ghcr.io/bravesail/shirobako@'+digest,
                                             'ghcr.io/bravesail/shirobako-deploy:sha-'+sha)

    def test_existing_different_tag_is_never_overwritten(self):
        registry = Mock()
        registry.head.return_value = 'sha256:'+'c'*64
        with self.assertRaises(ValueError):
            private_image.publish('a'*40, 'sha256:'+'b'*64, registry.head, registry.copy)
        registry.copy.assert_not_called()

    def test_public_and_wrong_package_are_refused(self):
        meta = {'id':12, 'name':'shirobako-deploy','visibility':'private'}
        self.assertEqual(private_image.verify_package(meta,12),12)
        for update in ({'visibility':'public'},{'id':13},{'name':'shirobako'},
                       {'repository':{'full_name':'other/shirobako'}}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                private_image.verify_package({**meta,**update},12)
