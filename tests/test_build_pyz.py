import contextlib
import hashlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import muster

TOOL = Path(__file__).resolve().parents[1] / "tools" / "build_pyz.py"
_spec = importlib.util.spec_from_file_location("build_pyz_under_test", TOOL)
build_pyz = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_pyz)

SOURCES = {
    "LICENSE": b"Free to use.\n",
    "src/__main__.py": b"print('ready')\n",
    "src/app.py": b"",
    "src/app/__init__.py": b"",
    "src/app/core.py": b"LIMIT = 3\n",
}
ENTRIES = ["LICENSE", "__main__.py", "app.py", "app/__init__.py", "app/core.py"]
ACCENTED = "caf" + chr(0xE9)


def junction(target: Path, link: Path) -> None:
    __import__("_winapi").CreateJunction(str(target), str(link))  # Windows only; needs no privilege


def symlink(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError:
        raise unittest.SkipTest("cannot create a symbolic link here") from None


def failing(module, name: str, path: Path):
    real = getattr(module, name)

    def call(*args):
        if Path(args[-1]) == path:
            raise PermissionError(13, "refused")
        return real(*args)

    return mock.patch.object(module, name, call)


class BuildCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))

    def tree(self, name: str) -> Path:
        root = self.base / name
        for path, content in SOURCES.items():
            self.put(root / path, content)
        self.put(root / "src/app/__pycache__/core.cpython-313.pyc", b"\0\r\n")
        return root

    def put(self, file: Path, content: bytes) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)

    def build(self, root: Path, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(build_pyz, "ROOT", root):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = build_pyz.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def archive(self, root: Path) -> bytes:
        self.assertEqual(self.build(root)[0], 0)
        self.assertEqual(sorted(os.listdir(root / "dist")), ["muster.pyz", "muster.pyz.sha256"])
        return (root / "dist/muster.pyz").read_bytes()


class ArchiveTest(BuildCase):
    def test_same_source_gives_the_same_bytes(self):
        root = self.tree("first")
        first = self.archive(root)
        self.assertEqual(self.archive(root), first)
        copy = self.base / "elsewhere" / "copy"
        shutil.copytree(root / "src", copy / "src")
        shutil.copy(root / "LICENSE", copy)
        for file in copy.rglob("*"):
            os.utime(file, (1_000_000_000, 1_000_000_000))
        with mock.patch.dict(os.environ, SOURCE_DATE_EPOCH="1234567890"):
            self.assertEqual(self.archive(copy), first)

    def test_entries(self):
        data = self.archive(self.tree("first"))
        self.assertTrue(data.startswith(b"#!/usr/bin/env python3\nPK"))
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual((archive.namelist(), archive.comment), (ENTRIES, b""))
            for info in archive.infolist():
                with self.subTest(entry=info.filename):
                    source = info.filename if info.filename == "LICENSE" else f"src/{info.filename}"
                    self.assertEqual(archive.read(info), SOURCES[source])
                    self.assertEqual((info.date_time, info.compress_type), ((1980, 1, 1, 0, 0, 0), zipfile.ZIP_STORED))
                    self.assertEqual((info.create_system, info.create_version, info.extract_version), (3, 20, 20))
                    self.assertEqual((info.external_attr, info.internal_attr, info.flag_bits), (0o644 << 16, 0, 0))
                    self.assertEqual((info.extra, info.comment), (b"", b""))

    def test_real_source(self):
        out = self.base / "real.pyz"
        self.assertEqual(self.build(TOOL.parents[1], "--out", str(out))[0], 0)
        proc = subprocess.run([sys.executable, "-I", "-B", str(out), "version"], capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout), (0, f"muster {muster.__version__}\n"), proc.stderr)


class OutputTest(BuildCase):
    def test_checksum_file(self):
        root = self.tree("first")
        for argv, out in (((), root / "dist/muster.pyz"), (("--out", "new/tool.pyz"), self.base / "new/tool.pyz")):
            with self.subTest(argv=argv), contextlib.chdir(self.base):
                code, stdout, stderr = self.build(root, *argv)
                digest = hashlib.sha256(out.read_bytes()).hexdigest()
                self.assertEqual((code, stdout, stderr), (0, f"{digest}\n", ""))
                self.assertEqual((out.parent / f"{out.name}.sha256").read_bytes(), f"{digest}  {out.name}\n".encode())
                self.assertEqual(len(list(out.parent.iterdir())), 2)

    def test_bad_arguments(self):
        root = self.tree("first")
        names = ("", "new/", "two\nlines", ".", "..", "new/.", "new/..")
        for argv in (("--bogus",), *(("--out", name) for name in names)):
            with self.subTest(argv=argv), contextlib.chdir(self.base):
                with self.assertRaises(SystemExit) as raised:
                    self.build(root, *argv)
                self.assertEqual((raised.exception.code, os.listdir()), (2, ["first"]))

    def test_files_of_an_interrupted_build_survive(self):
        root = self.tree("first")
        others = {f"muster.pyz.{os.getpid()}.{kind}.tmp": kind.encode() for kind in ("archive", "checksum", "old")}
        for name, content in others.items():
            self.put(root / "dist" / name, content)
        refused = failing(os, "replace", root / "dist/muster.pyz")
        for code, context in ((0, contextlib.nullcontext()), (1, refused)):
            with self.subTest(code=code), context:
                self.assertEqual(self.build(root)[0], code)
                found = {file.name: file.read_bytes() for file in (root / "dist").iterdir()}
                self.assertEqual(found.keys() - others.keys(), {"muster.pyz", "muster.pyz.sha256"})
                self.assertEqual({name: found.get(name) for name in others}, others)

    def test_cleanup_that_fails(self):
        root = self.tree("first")
        self.archive(root)
        out = root / "dist/muster.pyz"
        for name in ("unlink", "rmdir"):
            with self.subTest(name=name):
                self.put(root / "src/app.py", f"FAILING = '{name}'\n".encode())
                with mock.patch.object(os, name, side_effect=PermissionError(13, "busy")):
                    code, stdout, stderr = self.build(root)
                digest = hashlib.sha256(out.read_bytes()).hexdigest()
                self.assertEqual((code, stdout, stderr), (0, f"{digest}\n", ""))
                self.assertEqual((root / "dist/muster.pyz.sha256").read_bytes(), f"{digest}  muster.pyz\n".encode())


class RefusalTest(BuildCase):
    def refusals(self):
        away = self.base / "away"
        yield "src/app/notes.txt", lambda root: self.put(root / "src/app/notes.txt", b"text\n")
        yield "src/core.pyc", lambda root: self.put(root / "src/core.pyc", b"code")
        yield ascii(ACCENTED)[1:-1], lambda root: self.put(root / f"src/{ACCENTED}.py", b"")
        yield ascii(ACCENTED)[1:-1], lambda root: (root / "src" / ACCENTED).mkdir()
        yield "src/app/core.py", lambda root: self.put(root / "src/app/core.py", b"LIMIT = 3\r\n")
        yield "LICENSE", lambda root: self.put(root / "LICENSE", b"Free\r\n")
        yield "LICENSE", lambda root: (root / "LICENSE").unlink()
        yield "src/linked.py", lambda root: symlink(away / "app.py", root / "src/linked.py")
        yield "src/linked", lambda root: symlink(away, root / "src/linked")
        if sys.platform == "win32":
            yield "src/joined", lambda root: junction(away, root / "src/joined")
        yield "src/app", lambda root: failing(os, "listdir", root / "src/app")
        yield "more than 100", lambda root: mock.patch.object(build_pyz, "SIZE_LIMIT", 100)
        yield "muster.pyz", lambda root: failing(os, "replace", root / "dist/muster.pyz")

    def test_refused_build_keeps_the_old_output(self):
        self.put(self.base / "away/app.py", b"")
        for nr, (named, change) in enumerate(self.refusals()):
            with self.subTest(nr=nr, named=named):
                root = self.tree(f"tree{nr}")
                self.archive(root)
                old = {file.name: file.read_bytes() for file in (root / "dist").iterdir()}
                self.put(root / "src/app.py", b"CHANGED = True\n")
                with change(root) or contextlib.nullcontext():
                    code, stdout, stderr = self.build(root)
                self.assertEqual((code, stdout, stderr.count("\n")), (1, "", 1), stderr)
                self.assertIn(named, stderr)
                self.assertEqual({file.name: file.read_bytes() for file in (root / "dist").iterdir()}, old)

    def test_refused_first_build_leaves_nothing(self):
        root = self.tree("first")
        with failing(os, "replace", root / "dist/muster.pyz"):
            self.assertEqual(self.build(root)[0], 1)
        self.assertEqual(list((root / "dist").iterdir()), [])

    def test_cleanup_that_fails_does_not_hide_the_error(self):
        root = self.tree("first")
        busy = mock.patch.object(os, "rmdir", side_effect=PermissionError(13, "busy"))
        with failing(os, "replace", root / "dist/muster.pyz"), busy:
            code, _, stderr = self.build(root)
        self.assertEqual((code, stderr.count("\n")), (1, 1), stderr)
        self.assertIn("refused", stderr)


if __name__ == "__main__":
    unittest.main()
