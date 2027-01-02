import contextlib
import copy
import io
import itertools
import json
import runpy
import sys
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

from muster import cli
from muster.flags import KINDS
from muster.report import VERDICT_RANK
from tests.test_bootstrap import bootstrap
from tests.test_check import JACOCO, PIT, RESULTS, TESTS, CheckCase, stand_in

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = (REPO_ROOT / "docs" / "json.md").read_text(encoding="ascii")
SCHEMA = json.loads((REPO_ROOT / "schema" / "report-v1.json").read_bytes())
TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: type(value) is int,
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}
KEYWORDS = {
    "$schema", "$defs", "$ref", "title", "description", "type", "const", "enum", "minimum", "required",
    "properties", "items", "allOf", "anyOf", "if", "then",
}  # fmt: skip
GONE = object()


def types(schema: dict) -> list[str]:
    found = schema.get("type", [])
    return [found] if isinstance(found, str) else found


def referred(schema: dict) -> dict:
    return SCHEMA["$defs"][schema["$ref"].removeprefix("#/$defs/")]


def same(first, second) -> bool:
    return type(first) is type(second) and first == second  # True == 1


def problems(value, schema: dict = SCHEMA, at: str = "$") -> list[str]:
    if schema.keys() - KEYWORDS:
        raise ValueError(f"{at}: unknown keywords {sorted(schema.keys() - KEYWORDS)}")
    found = problems(value, referred(schema), at) if "$ref" in schema else []
    if "type" in schema and not any(TYPES[name](value) for name in types(schema)):
        found.append(f"{at}: not {schema['type']}")
    if "const" in schema and not same(value, schema["const"]):
        found.append(f"{at}: not {schema['const']!r}")
    if "enum" in schema and not any(same(value, item) for item in schema["enum"]):
        found.append(f"{at}: not in {schema['enum']}")
    if "minimum" in schema and TYPES["integer"](value) and value < schema["minimum"]:
        found.append(f"{at}: below {schema['minimum']}")
    if isinstance(value, dict):
        found += [f"{at}.{name}: missing" for name in schema.get("required", []) if name not in value]
        for name, part in schema.get("properties", {}).items():
            if name in value:
                found += problems(value[name], part, f"{at}.{name}")
    if isinstance(value, list) and "items" in schema:
        for item in value:
            found += problems(item, schema["items"], f"{at}[]")
    for rule in schema.get("allOf", []):
        found += problems(value, rule, at)
    if "anyOf" in schema and all(problems(value, rule, at) for rule in schema["anyOf"]):
        found.append(f"{at}: fits no rule of anyOf")
    if "if" in schema and not problems(value, schema["if"], at):
        found += problems(value, schema["then"], at)
    return found


def subschemas(schema: dict):
    yield schema
    parts = [*schema.get("properties", {}).values(), *schema.get("$defs", {}).values()]
    parts += [*schema.get("allOf", []), *schema.get("anyOf", [])]
    for part in parts + [schema[key] for key in ("items", "if", "then") if key in schema]:
        yield from subschemas(part)


def nullable(schema: dict, at: str = "$"):
    if "$ref" in schema:
        yield from nullable(referred(schema), at)
    if "null" in types(schema):
        yield at
    for name, part in schema.get("properties", {}).items():
        yield from nullable(part, f"{at}.{name}")
    if "items" in schema:
        yield from nullable(schema["items"], f"{at}[]")
    for rule in schema.get("allOf", []):
        yield from nullable(rule["then"], at)


def places(value, at: str = "$"):
    """Each value of a document with its place, named as nullable() names it."""
    yield at, value
    if isinstance(value, dict):
        for name, item in value.items():
            yield from places(item, f"{at}.{name}")
    if isinstance(value, list):
        for item in value:
            yield from places(item, f"{at}[]")


def table(heading: str) -> list[list[str]]:
    lines = DOCUMENT.split(f"\n### {heading}\n")[1].splitlines()
    first = next(nr for nr, line in enumerate(lines) if line.startswith("|"))
    rows = itertools.takewhile(lambda line: line.startswith("|"), lines[first + 2 :])
    return [[cell.strip(" `") for cell in row.strip("|").split("|")] for row in rows]


class Runs(CheckCase):
    def envelope(self, *argv: str, main=None) -> None:
        out = io.StringIO()
        if main is None:
            code, text, _ = self.main(*argv, "--format", "json")
        else:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main(["--repo", str(self.repo), *argv, "--format", "json"])
            text = out.getvalue()
        self.found.append((argv, code, json.loads(text)))

    def collect(self) -> list[tuple[tuple[str, ...], int, dict]]:
        self.found = []
        jacoco, pit, results = (str(self.repo / path) for path in (JACOCO, PIT, RESULTS))
        coverage_diff = ("coverage-diff", "--before", jacoco, "--after", jacoco)
        mutation_diff = ("mutation-diff", "--before", pit, "--after", pit)
        for argv in (
            ("version",),
            ("policy",),
            ("policy", "--base", "main"),
            ("coverage",),
            ("coverage", "--base", "main"),
            ("duration",),
            ("loc",),
            ("loc", "--base", "main"),
            ("tests",),
            ("mutation",),
            coverage_diff,
            (*coverage_diff, "--junit-before", results, "--junit-after", results),
            mutation_diff,
            ("check", "--json-out", "earlier.json"),
            ("tests", "--baseline", "earlier.json"),
            ("check", "--strict", "--base", "nowhere"),
            ("check", "--bogus"),
            ("--bogus",),
        ):
            self.envelope(*argv)
        with mock.patch.dict(cli.ANALYSES, {"tests": stand_in("bug")}):
            self.envelope("check")
            self.envelope("tests")
        self.envelope("check", main=bootstrap.main)
        with mock.patch.object(bootstrap, "read_pin", side_effect=RuntimeError("broke")):
            self.envelope("check", main=bootstrap.main)
        entry = runpy.run_path(str(REPO_ROOT / "src" / "__main__.py"), run_name="entry_point")
        self.envelope("check", main=lambda argv: entry["refuse_old_python"](argv, (3, 10)))
        with mock.patch.dict(sys.modules, {"muster": None}):
            self.envelope("check", main=lambda argv: entry["report_error"](argv, 3, "internal", "broke"))
        self.write(f"{TESTS}/codec/LaterTest.java", "@Disabled\nclass LaterTest {\n" + "    int field;\n" * 60 + "}\n")
        self.envelope("check", "--base", "main", "--baseline", "9")
        (self.repo / JACOCO).unlink()
        self.write(PIT, "<")
        self.write(f"{RESULTS}/TEST-broken.xml", "<")
        self.envelope("check")
        self.write(JACOCO, "<")
        for argv in (("coverage",), coverage_diff, mutation_diff):
            self.envelope(*argv)
        self.write("policy/standard.txt", "")
        for argv in (("policy",), ("coverage",), ("check",)):
            self.envelope(*argv)
        return self.found


class EnvelopeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runs = Runs()
        cls.addClassCleanup(runs.doCleanups)
        runs.setUp()
        cls.runs = runs.collect()

    def test_schema(self):
        for argv, code, env in self.runs:
            with self.subTest(argv=argv, code=code):
                self.assertEqual((problems(env), env["exit_code"]), ([], code))
        self.assertEqual({code for _, code, _ in self.runs}, {0, 1, 2, 3})

    def test_stopped_section_with_an_unknown_key(self):
        sections = [section for _, _, env in self.runs for section in env["sections"]]
        stopped = next(section for section in sections if section["name"] == "tests" and not section["data"])
        self.assertEqual(problems(stopped | {"data": {"later": 1}}, SCHEMA["$defs"]["section"]), [])

    def test_null_is_allowed_only_where_it_is_written(self):
        seen = defaultdict(set)
        for _, _, env in self.runs:
            for at, value in places(env):
                seen[at].add(value is None)
        for at in nullable(SCHEMA):
            with self.subTest(at=at):
                self.assertEqual(seen[at], {True, False})

    def test_data_keys_of_the_document(self):
        keys = defaultdict(set)
        for _, _, env in self.runs:
            for section in env["sections"]:
                keys[section["name"]] |= section["data"].keys()
        for name in cli.ANALYSES:
            with self.subTest(section=name):
                self.assertEqual({row[0] for row in table(f"`{name}`")}, keys[name])

    def test_refused(self):
        rows = (
            (("schema_version",), True),
            (("tool", "name"), "other"),
            (("command",), GONE),
            (("commit",), 5),
            (("base", "commit"), GONE),
            (("verdict",), None),
            (("exit_code",), "0"),
            (("error",), "usage"),
            (("flags",), None),
            (("flags", 0, "severity"), "high"),
            (("sections", "coverage", "data", "delta", "evaluated"), None),
            (("sections", "tests", "errors"), "broken"),
            (("sections", "tests", "data", "executed"), GONE),
            (("sections", "tests", "data", "failed"), GONE),
            (("sections", "tests", "data", "executed"), -1),
            (("sections", "tests", "data", "drop", "executed"), None),
        )
        good = next(env for argv, _, env in self.runs if argv[0] == "check" and env["flags"])
        for path, value in rows:
            with self.subTest(path=path, value=value):
                env = copy.deepcopy(good)
                names = [section["name"] for section in env["sections"]]
                target, last = env, path[-1]
                for key in path[:-1]:
                    target = target[names.index(key) if key in names else key]
                if value is GONE:
                    del target[last]
                else:
                    target[last] = value
                at = "$" + "".join("[]" if key == 0 or key in names else f".{key}" for key in path)
                self.assertEqual({problem.split(":")[0] for problem in problems(env)}, {at})


class SchemaTest(unittest.TestCase):
    def test_keywords_and_required_keys(self):
        for schema in subschemas(SCHEMA):
            with self.subTest(schema=schema):
                self.assertLessEqual(schema.keys(), KEYWORDS)
                if "properties" in schema:  # the conditions on the data of tests have only `required`
                    self.assertLessEqual(set(schema.get("required", [])), schema["properties"].keys())

    def test_unknown_keyword(self):
        with self.assertRaises(ValueError):
            problems({}, {"requires": ["verdict"]})

    def test_closed_lists(self):
        flag = SCHEMA["$defs"]["flag"]["properties"]
        self.assertEqual(set(SCHEMA["$defs"]["verdict"]["enum"]), VERDICT_RANK.keys())
        self.assertEqual(set(flag["severity"]["enum"]), set(KINDS.values()))


class DocumentTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual({kind: severity for kind, severity, _ in table("Kinds")}, KINDS)


if __name__ == "__main__":
    unittest.main()
