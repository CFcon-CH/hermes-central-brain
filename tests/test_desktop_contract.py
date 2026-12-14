import importlib.util
from pathlib import Path
import unittest


class DesktopContractTests(unittest.TestCase):
    def test_unified_package_declares_the_backend_file(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location('central_brain_dashboard_test', root / 'dashboard/plugin_api.py')
        self.assertIsNotNone(spec)
        self.assertTrue(Path(spec.origin).is_file())
        import json
        manifest = json.loads((root / 'dashboard/manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest, {'name': 'central-brain', 'api': 'plugin_api.py'})
