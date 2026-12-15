import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('build_release', Path(__file__).with_name('build-release.py'))
build_release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_release)


class AssetVersionTests(unittest.TestCase):
    def test_versions_follow_content(self):
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp) / 'assets'
            (assets / 'lib').mkdir(parents=True)
            (assets / 'app.js').write_text('one')
            (assets / 'lib' / 'x.css').write_text('two')
            page = Path(temp) / 'index.html'
            page.write_text('<script src="/hardware/assets/app.js?v=20261105-1"></script>'
                            '<link href="/hardware/assets/lib/x.css?v=1">'
                            '<script src="/hardware/assets/missing.js?v=keep"></script>'
                            '<script src="/hardware/assets/../../etc/passwd?v=keep"></script>'
                            '<img src="/hardware/assets/app.js">')
            build_release.stamp_asset_versions(page, assets)
            text = page.read_text()
            self.assertIn('app.js?v=' + hashlib.sha256(b'one').hexdigest()[:12], text)
            self.assertIn('lib/x.css?v=' + hashlib.sha256(b'two').hexdigest()[:12], text)
            self.assertIn('missing.js?v=keep', text)
            self.assertIn('passwd?v=keep', text)
            self.assertIn('<img src="/hardware/assets/app.js">', text)
            (assets / 'app.js').write_text('changed')
            page.write_text('<script src="/hardware/assets/app.js?v=20261105-1"></script>')
            build_release.stamp_asset_versions(page, assets)
            self.assertIn(hashlib.sha256(b'changed').hexdigest()[:12], page.read_text())


if __name__ == '__main__':
    unittest.main()
