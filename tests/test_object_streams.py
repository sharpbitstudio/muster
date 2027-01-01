import contextlib
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import planted_secrets
from tests.test_gitio import GitRepoCase

TOOL = Path(__file__).resolve().parents[1] / "tools" / "object_streams.py"
_spec = importlib.util.spec_from_file_location("object_streams_under_test", TOOL)
object_streams = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(object_streams)

BLOCK, SLICE, STEP = object_streams.BLOCK, object_streams.SLICE, object_streams.STEP
LEAD = b"\n" * 100000
SEPARATOR = b"\n" * 1024 + b"\"'KEY-----\n---\n"
ROUTED = ("objects.yaml", "objects.tf", "objects.php", "nuget.config")
NUMBERS = b"".join(b"%07d_" % number for number in range(50000))
SUBMODULE = "lib/part"
FILES = {
    "conf/app.yaml": "kind: Sample\n",
    "copy.txt": "kind: Sample\n",
    "infra/main.tf": "size = 1\n",
    "infra/more/vars.HCL": "size = 2\n",
    "left/shared/item.txt": "one item\n",
    "right/shared/item.txt": "one item\n",
    "web/index.php": "<?php\n",
    "web/NuGet.Config": "<configuration/>\n",
}
TAGGED = {"only/tagged.yml": "kind: Tagged\n"}


def dotted(oid: str) -> bytes:
    return f"{oid[:len(oid) // 2]}.{oid[len(oid) // 2:]}".encode()


def blocks(stream: bytes) -> list[bytes]:
    return [stream[pos:pos + 100000] for pos in range(0, len(stream), 100000)]


class StreamCase(unittest.TestCase):
    def records(self, stream: bytes) -> list[tuple[bytes, bytes]]:
        """(header, data) of each record, its last newlines cut, after a check of the block layout."""
        lead, *rest = blocks(stream)
        self.assertEqual(lead, LEAD)
        found = []
        for block in rest:
            self.assertEqual((len(block), block[-2:]), (100000, b"\n\n"))
            before, *records = block.split(SEPARATOR)
            self.assertEqual(before, b"")
            for record in records:
                header, _, data = record.partition(b"\n")
                found.append((header, data.rstrip(b"\n")))
        return found


class LayoutTest(StreamCase):
    def write(self, header: bytes, *sizes: int) -> bytes:
        with tempfile.TemporaryDirectory() as folder, open(Path(folder, "sample"), "wb") as out:
            stream = object_streams.Stream(out)
            for size in sizes:
                stream.put(header, NUMBERS[:size])
            size = stream.close()
            content = Path(folder, "sample").read_bytes()
        self.assertEqual(len(content), size)
        return content

    def test_records_lie_whole_in_blocks(self):
        longest = b"x" * object_streams.HEADER
        fits = 99998 - 40000 - 2 * (len(SEPARATOR) + len(longest) + 2)
        for sizes, count in (
            ((SLICE - 1,), 2),
            ((SLICE,), 2),
            ((40000, fits), 2),
            ((40000, fits + 1), 3),
        ):
            with self.subTest(sizes=sizes):
                content = self.write(longest, *sizes)
                self.assertEqual(self.records(content), [(longest, NUMBERS[:size]) for size in sizes])
                self.assertEqual(len(blocks(content)), count)

    def test_longer_record_in_slices(self):
        content = self.write(b"blob name", SLICE + 1)
        slices = [(b"blob name offset 0", NUMBERS[:SLICE]), (b"blob name offset %d" % STEP, NUMBERS[STEP:SLICE + 1])]
        self.assertEqual(self.records(content), slices)
        self.assertEqual(len(blocks(content)), 3)

    def test_windows_of_a_long_record(self):
        size = 3 * SLICE + 1000
        content = blocks(self.write(b"blob name", size))
        for name, start in (
            ("first slice end", SLICE - STEP // 2),
            ("later slice end", 2 * STEP + SLICE - STEP // 2),
            ("end of the record", size - STEP),
        ):
            with self.subTest(name):
                window = NUMBERS[start:start + STEP]
                self.assertTrue(any(window in block for block in content))


class ObjectIdTest(unittest.TestCase):
    def test_headers(self):
        for algorithm in (hashlib.sha1, hashlib.sha256):
            listed, other = (algorithm(word).hexdigest() for word in (b"listed", b"other"))
            cut = dotted(listed).decode()
            commit = (
                (f"tree {listed}", f"tree {cut}"),
                (f"parent {listed}", f"parent {cut}"),
                (f"parent {other}", f"parent {other}"),
                (f"mergetag object {listed}", f"mergetag object {cut}"),
                (f" object {listed}", f" object {cut}"),
                (f" tag {listed}", f" tag {listed}"),
                (f"object {listed} more", f"object {listed} more"),
                ("", ""),
                (f"tree {listed}", f"tree {listed}"),
            )
            tag = ((f"object {listed}", f"object {cut}"), ("type commit", "type commit"), ("", ""), (listed, listed))
            for kind, lines in (("commit", commit), ("tag", tag)):
                with self.subTest(algorithm=algorithm().name, kind=kind):
                    raw, expected = ("\n".join(column).encode() for column in zip(*lines))
                    self.assertEqual(object_streams.broken(listed.encode()), dotted(listed))
                    self.assertEqual(object_streams.unbare(raw, {listed.encode()}), expected)


class RepositoryTest(StreamCase, GitRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.out = self.root / "streams"
        self.out.mkdir()
        self.total = self.root / "total"

    def add(self, files: dict[str, str]) -> None:
        for path, text in files.items():
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(text.encode())
        self.run_git(self.repo, "add", *files)

    def oid(self, name: str) -> str:
        return self.run_git(self.repo, "rev-parse", name)

    def streams(self) -> tuple[str, dict[str, bytes]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = object_streams.main([str(self.repo), str(self.out), str(self.total)])
        self.assertEqual(code, 0, out.getvalue())
        content = {file.name: file.read_bytes() for file in self.out.iterdir()}
        self.assertEqual(content.keys(), {"objects.txt", *ROUTED})
        self.assertEqual(int(self.total.read_text()), sum(map(len, content.values())))
        return out.getvalue(), content

    def test_repository_without_objects(self):
        self.assertEqual(self.streams()[1], dict.fromkeys(("objects.txt", *ROUTED), LEAD))

    def test_objects_and_names(self):
        self.add(FILES)
        first = self.commit(self.repo, "First")
        self.run_git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{first},{SUBMODULE}")
        head = self.commit(self.repo, f"Second\n\ntree {first}")
        self.run_git(self.repo, "tag", "-a", "-m", "On a commit", "release")
        self.add(TAGGED)
        tree = self.run_git(self.repo, "write-tree")
        self.run_git(self.repo, "tag", "-a", "-m", "On a tree", "folder", tree)
        line, content = self.streams()
        found = self.records(content["objects.txt"])

        blobs = {}
        for path, text in (FILES | TAGGED).items():
            blobs[path] = (b"blob " + dotted(self.oid(f"{tree}:{path}")), text.encode().rstrip(b"\n"))
        raw = []
        for kind, name, ids in (
            ("commit", first, (self.oid(f"{first}^{{tree}}"),)),
            ("commit", head, (self.oid(f"{head}^{{tree}}"), first)),
            ("tag", "release", (head,)),
            ("tag", "folder", (tree,)),
        ):
            data = self.run_git(self.repo, "cat-file", kind, name).encode()
            for oid in ids:
                data = data.replace(oid.encode(), dotted(oid), 1)
            raw.append((f"{kind} ".encode() + dotted(self.oid(name)), data))
        names = {"release", "folder"}
        for path in (*FILES, *TAGGED, SUBMODULE):
            parts = path.split("/")
            names.update(parts, ("/".join(parts[:end]) for end in range(1, len(parts) + 1)))
        objects = [record for record in found if record[0] != b"name"]
        self.assertCountEqual(objects, {*blobs.values(), *raw})
        self.assertEqual(found[len(objects):], [(b"name", name.encode()) for name in sorted(names)])

        for stream, paths in (
            ("objects.yaml", ("conf/app.yaml", "only/tagged.yml")),
            ("objects.tf", ("infra/main.tf", "infra/more/vars.HCL")),
            ("objects.php", ("web/index.php",)),
            ("nuget.config", ("web/NuGet.Config",)),
        ):
            with self.subTest(stream=stream):
                self.assertCountEqual(self.records(content[stream]), [blobs[path] for path in paths])
        listed = self.run_git(self.repo, "rev-list", "--objects", "--all").count("\n") + 1
        size = len(blocks(content["objects.txt"]))
        self.assertTrue(line.startswith(f"objects: {listed}; objects.txt: records {len(found)}, blocks {size}; "), line)

    def test_failures(self):
        self.add({"keys/store.p12": "none\n"})
        self.commit(self.repo, "Add")
        empty = self.root / "empty"
        empty.mkdir()
        for repo, message in (
            (self.repo, "a blob has a name that matches the path-only rule pkcs12-file"),
            (empty, "git rev-list failed"),
        ):
            with self.subTest(message):
                argv = [sys.executable, "-I", "-B", TOOL, repo, self.out, self.total]
                proc = subprocess.run(argv, capture_output=True, text=True)
                self.assertEqual((proc.returncode, proc.stdout), (1, f"::error::{message}\n"), proc.stderr)
                self.assertNotIn("store", proc.stderr)
                self.assertFalse(self.total.exists())

    def test_planted_tokens(self):
        self.repo = self.root / "planted"
        planted_secrets.make(self.repo)
        across = planted_secrets.CASES[0]
        self.assertEqual(across.data.index(across.token) + len(across.token) // 2, SLICE)
        _, content = self.streams()
        for case in planted_secrets.CASES:
            with self.subTest(case.name):
                self.assertTrue(any(case.token in block for block in blocks(content[case.stream])))
        with mock.patch.object(object_streams, "STEP", SLICE):
            _, content = self.streams()
        self.assertFalse(any(across.token in block for block in blocks(content[across.stream])))


class PlantedReportTest(unittest.TestCase):
    def test_verify(self):
        cases = planted_secrets.CASES
        found = [{"RuleID": case.rule, "File": f"/objects/{case.stream}"} for case in cases]
        more = {"RuleID": "other-rule", "File": "/objects/objects.txt"}
        moved = found[0] | {"File": "/objects/nuget.config"}
        missing = [(case.name, case.rule, case.stream) for case in cases]
        for name, report, exit_code, expected in (
            ("all three and one more", json.dumps([*found, more]), "9", []),
            ("one missing", json.dumps(found[1:]), "9", missing[:1]),
            ("the right rule in the wrong stream", json.dumps([moved, *found[1:]]), "9", missing[:1]),
            ("exit code 0", "[]", "0", [("exit code 0",), *missing]),
            ("exit code 1", json.dumps(found), "1", [("exit code 1",)]),
            ("no JSON", "no report", "9", [("report",)]),
            ("no list", "null", "9", [("report",)]),
            ("no file", None, "9", [("report",)]),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                file = Path(folder, "findings.json")
                if report is not None:
                    file.write_text(report)
                out = io.StringIO()
                stop = self.assertRaises(SystemExit) if expected else contextlib.nullcontext()
                with contextlib.redirect_stdout(out), stop:
                    planted_secrets.verify(file, exit_code)
                if expected:
                    self.assertEqual(stop.exception.code, 1)
                errors = [line for line in out.getvalue().splitlines() if line.startswith("::error::")]
                self.assertEqual(len(errors), len(expected), errors)
                for line, parts in zip(errors, expected):
                    for part in parts:
                        self.assertIn(part, line)


if __name__ == "__main__":
    unittest.main()
