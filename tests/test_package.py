import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import muster
from tests.test_check import APP, JACOCO, CheckCase, Run
from tests.test_json_docs import problems

ARTIFACT = Path(__file__).resolve().parents[1] / os.environ.get("MUSTER_UNDER_TEST", "src")


class PackageTest(CheckCase):
    def main(self, *argv: str, stdout=None, stderr=None) -> tuple[int, str, str]:
        """Every run of CheckCase, that of its setUp too, goes through the artifact."""
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(ARTIFACT), "--repo", str(self.repo), *argv],
            cwd=self.work,
            stdin=subprocess.DEVNULL,
            stdout=stdout or subprocess.PIPE,
            stderr=stderr or subprocess.PIPE,
            encoding="utf-8",
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def command(self, *argv: str, **options) -> Run:
        run = super().command(*argv, **options)
        self.assertEqual(problems(run.env), [])
        return run

    def test_version(self):
        self.assertEqual(self.main("version"), (0, f"muster {muster.__version__}\n", ""))

    def test_policy(self):
        run = self.command("policy")
        self.assertEqual((run.code, run.env["verdict"]), (0, "pass"), run.err)

    def test_check(self):
        run = self.check()
        self.assertEqual((run.code, run.env["exit_code"]), (0, 0), run.err)
        for text in (run.out, run.summary):
            self.assertTrue(text.endswith("\nmuster: PASSED\n"), text)

    def test_strict_violation(self):
        self.edit(JACOCO, 'mi="0" ci="3"', 'mi="3" ci="0"')
        self.edit(JACOCO, 'missed="0" covered="1"', 'missed="1" covered="0"')
        run = self.check("--strict-only", "coverage")
        self.assertEqual((run.code, run.section("coverage")["verdict"]), (1, "fail"), run.err)
        self.assertEqual(run.last_line, "muster: FAILED")

    def test_non_ascii_file_name(self):
        name = "src/main/java/org/example/Caf" + chr(0xE9) + ".java"
        self.write(name, "class Menu {}\n")
        run = self.command("policy")
        self.assertEqual(run.code, 2, run.err)
        for text in (run.out, run.summary, json.dumps(run.env, ensure_ascii=False)):
            self.assertIn(f"source file outside {APP}/: {name}", text)

    def test_usage_error_replaces_an_earlier_envelope(self):
        self.assertEqual(self.main("policy", "--json-out", "out.json")[0], 0)
        self.assertEqual(self.main("policy", "--json-out", "out.json", "--bogus")[0], 2)
        env = json.loads(self.json_out.read_bytes())
        self.assertEqual((env["verdict"], env["exit_code"], env["error"]["kind"]), ("error", 2, "usage"))

    def test_json_out_never_replaces_the_profile(self):
        profile = self.repo / "muster.toml"
        old = profile.read_bytes()
        code, out, err = self.main("policy", "--json-out", str(profile))
        self.assertEqual((code, profile.read_bytes()), (2, old), out + err)

    def test_stdout_without_a_reader(self):
        reader, writer = os.pipe()
        os.close(reader)
        try:
            run = self.check(stdout=writer)
        finally:
            os.close(writer)
        self.assertEqual((run.code, run.env["exit_code"], run.env["error"]["kind"]), (3, 3, "internal"), run.err)


if __name__ == "__main__":
    unittest.main()
