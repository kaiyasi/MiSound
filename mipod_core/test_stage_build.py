"""The image build ships every web file the server maps."""

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent


class StageBuildTests(unittest.TestCase):
    def test_every_mapped_static_file_exists(self):
        tree = ast.parse((ROOT / "http_server.py").read_text())
        mapped = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_STATIC_ASSETS" for t in node.targets):
                mapped = [v.elts[0].value for v in node.value.values if isinstance(v, ast.Tuple)]
        self.assertTrue(mapped)
        for name in mapped:
            with self.subTest(name=name):
                self.assertTrue((ROOT / "web" / name).is_file())

    def test_dockerfile_copies_the_whole_package(self):
        dockerfile = (ROOT.parent / "deploy/mipod-core/Dockerfile").read_text()
        self.assertIn("COPY --chown=10001:10001 mipod_core/ /app/mipod_core/", dockerfile)

    def test_v2_fonts_referenced_by_css_are_shipped(self):
        css = (ROOT / "web/v2/fonts.css").read_text()
        import re
        for name in re.findall(r"fonts/([0-9a-f]{16}\.woff2)", css):
            self.assertTrue((ROOT / "web/v2/fonts" / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
