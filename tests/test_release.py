import contextlib
import hashlib
import importlib.util
import io
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import muster
from muster.config import TOOL_VERSION_SHAPE
from tests.test_config import TOOL_VERSION_ROWS

REPO_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_release_under_test", REPO_ROOT / "tools" / "check_release.py")
check_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_release)

ARCHIVE = b"the archive\n"
DIGEST = hashlib.sha256(ARCHIVE).hexdigest()
OTHER = hashlib.sha256(b"another archive\n").hexdigest()
LOG, PYZ, SUM = "CHANGELOG.md", "dist/muster.pyz", "dist/muster.pyz.sha256"


class CheckReleaseTest(unittest.TestCase):
    def check(self, version: str, sha256: str, source: str, files: dict[str, str | None]) -> tuple[int, list[str]]:
        """Run over a tree that is right but for `files`, where None leaves a file out."""
        tree = {LOG: f"# Changes\n\n## {version} - 2027-01-02\n", PYZ: ARCHIVE.decode(), SUM: f"{DIGEST}  muster.pyz\n"}
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "dist").mkdir()
            for name, text in (tree | files).items():
                if text is not None:
                    (Path(folder) / name).write_bytes(text.encode("utf-8"))
            with mock.patch.object(check_release, "ROOT", Path(folder)), contextlib.redirect_stdout(out):
                with mock.patch.object(muster, "__version__", source):
                    code = check_release.main(["--", version, sha256])
        return code, out.getvalue().splitlines()

    def test_problems(self):
        heading = "## 1.2.3 - 2027-01-02\n"
        rows = (
            ("all right", DIGEST, "1.2.3", {}, ()),
            ("another version in the source", DIGEST, "1.2.4", {}, ("VERSION",)),
            ("no changelog", DIGEST, "1.2.3", {LOG: None}, (LOG,)),
            ("another version in the changelog", DIGEST, "1.2.3", {LOG: "## 1.2.30 - 2027-01-02\n"}, (LOG,)),
            ("a dot is no wildcard", DIGEST, "1.2.3", {LOG: "## 1x2.3 - 2027-01-02\n"}, (LOG,)),
            ("two headings", DIGEST, "1.2.3", {LOG: heading * 2}, (LOG,)),
            ("no such day", DIGEST, "1.2.3", {LOG: "## 1.2.3 - 2027-02-29\n"}, (LOG,)),
            ("another form of a date", DIGEST, "1.2.3", {LOG: "## 1.2.3 - 20270102\n"}, (LOG,)),
            ("text after the date", DIGEST, "1.2.3", {LOG: "## 1.2.3 - 2027-01-02 \n"}, (LOG,)),
            ("upper case", DIGEST.upper(), "1.2.3", {}, ("SHA256", PYZ, SUM)),
            ("another archive", OTHER, "1.2.3", {SUM: f"{OTHER}  muster.pyz\n"}, (PYZ,)),
            ("one space", DIGEST, "1.2.3", {SUM: f"{DIGEST} muster.pyz\n"}, (SUM,)),
            ("no line feed", DIGEST, "1.2.3", {SUM: f"{DIGEST}  muster.pyz"}, (SUM,)),
            ("nothing built", DIGEST, "1.2.3", {PYZ: None, SUM: None}, (PYZ, SUM)),
            ("everything", "", "1.2.4", {LOG: ""}, ("VERSION", LOG, "SHA256", PYZ, SUM)),
        )
        for name, sha256, source, files, expected in rows:
            with self.subTest(name):
                code, lines = self.check("1.2.3", sha256, source, files)
                self.assertEqual([line.split(": ")[0] for line in lines], [f"::error::{key}" for key in expected])
                self.assertEqual(code, 1 if expected else 0)

    def test_version_shape(self):
        for version, accepted in TOOL_VERSION_ROWS:
            with self.subTest(version):
                expected = (0, []) if accepted else (1, [f"::error::VERSION: must be {TOOL_VERSION_SHAPE}"])
                self.assertEqual(self.check(version, DIGEST, version, {}), expected)

    @unittest.skipIf(muster.__version__.endswith(".dev0"), "a development version has no line in the changelog")
    def test_own_version_is_in_the_changelog(self):
        problems = check_release.find_problems(REPO_ROOT, muster.__version__, DIGEST)
        self.assertEqual([text for text in problems if text.startswith(("VERSION", LOG))], [])


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="ascii")

    def test_permissions(self):
        top, jobs = self.text.split("\njobs:\n")
        _, *parts = re.split(r"^  ([\w-]+):\n", jobs, flags=re.MULTILINE)
        found = {"": top} | dict(zip(parts[::2], parts[1::2], strict=True))
        expected = {
            "": ["contents: read"],
            "build": ["contents: read", "actions: read"],
            "draft": ["contents: write", "id-token: write", "attestations: write"],
        }
        for name, text in found.items():
            blocks = re.findall(r"^( *)permissions:\n((?:\1 .*\n)*)", text, re.MULTILINE)
            found[name] = [line.strip() for _, block in blocks for line in block.splitlines()]
            self.assertEqual(len(blocks), 1, name)
        self.assertEqual(found, expected)

    def test_no_expression_in_a_script(self):
        scripts = re.findall(r"^( *)(?:- )?run:(.*\n(?:(?:\1 .*)?\n)*)", self.text, re.MULTILINE)
        self.assertEqual(len(scripts), len(re.findall(r"\brun:", self.text)))
        for _, script in scripts:
            self.assertNotIn("${{", script)


if __name__ == "__main__":
    unittest.main()
