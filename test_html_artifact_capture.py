from pathlib import Path
import sys
import tempfile
import unittest

from browser import MyHubBrowser
from artifacts import _validate_content


class HtmlArtifactCaptureTests(unittest.TestCase):
    def test_preview_cleanup_removes_only_canvas_injected_bootstrap(self):
        source = '''<!doctype html><html><head><script src="https://myhub.ia.br/canvas-vendor/tailwind.js"></script><script>function canvasSyncFormState(){}; parent.postMessage("canvas-frame-ready", "*");</script></head><body><script type="module">import { ExplainerStage } from "/core/runtime/stage.js"; const stage = new ExplainerStage({}); stage.start((t, st) => {});</script></body></html>'''
        cleaned = MyHubBrowser._clean_myhub_html_preview(source)
        self.assertTrue(cleaned.lower().startswith('<!doctype html>'))
        self.assertTrue(cleaned.rstrip().lower().endswith('</html>'))
        self.assertNotIn('canvas-vendor/tailwind.js', cleaned)
        self.assertNotIn('canvasSyncFormState', cleaned)
        self.assertIn('ExplainerStage', cleaned)
        self.assertIn('/core/runtime/stage.js', cleaned)

    def test_html_expected_extension_and_validation(self):
        self.assertEqual(MyHubBrowser._expected_extensions(['html']), {'.html'})
        valid, _, ext = _validate_content('<!doctype html><html><body></body></html>', 'html', 'cena.html')
        self.assertTrue(valid)
        self.assertEqual(ext, '.html')
        valid, message, _ = _validate_content('<!doctype html><html><body>', 'html', 'cena.html')
        self.assertFalse(valid)
        self.assertIn('incompleto', message)

    def test_preview_validator_accepts_complete_html_and_rejects_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cena.html'
            path.write_text('<!doctype html><html><head></head><body><script>ok()</script></body></html>', encoding='utf-8')
            self.assertTrue(MyHubBrowser._validate_download(path, '.html')[0])
            path.write_text('<!doctype html><html><script>ok()</script>', encoding='utf-8')
            self.assertFalse(MyHubBrowser._validate_download(path, '.html')[0])


if __name__ == '__main__':
    unittest.main()
