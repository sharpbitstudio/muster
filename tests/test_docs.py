import posixpath
import re
import tempfile
import tomllib
import unittest
from pathlib import Path

from muster import cli, config
from muster.paths import present_exact
from tests.test_action import HEAD, action

REPO_ROOT = Path(__file__).resolve().parents[1]
FENCED = re.compile(r"^ *```.*?^ *```$", re.M | re.S)
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="ascii")


def rows(name: str, first: str) -> list[list[str]]:
    """The cells of every row of the tables of a document whose first heading cell is `first`."""
    tables = re.findall(rf"^\| {first} \|.*\n\|[-|]+\n((?:\|.*\n)+)", read(name), re.M)
    return [[cell.strip() for cell in row.strip("|").split("|")] for table in tables for row in table.splitlines()]


def schema_keys(prefix: str, check) -> list[str]:
    if hasattr(check, "schema"):
        return [key for name, nested in check.schema.items() for key in schema_keys(f"{prefix}.{name}", nested)]
    if hasattr(getattr(check, "item", None), "schema"):
        return schema_keys(f"{prefix}[]", check.item)
    return [prefix]


def anchors(text: str) -> set[str]:
    """The fragments GitHub gives the headings of a document."""
    found: dict[str, int] = {}
    for heading in re.findall(r"^#+ (.+)$", FENCED.sub("", text), re.M):
        slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        found[slug] = found.get(slug, 0) + 1
    return {slug if nr == 0 else f"{slug}-{nr}" for slug, count in found.items() for nr in range(count)}


class ConfigDocTest(unittest.TestCase):
    def test_whole_example_loads(self):
        (example,) = re.findall(r"^```toml\n(.*?)^```$", read("docs/config.md"), re.M | re.S)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / config.DEFAULT_CONFIG).write_text(example, encoding="ascii", newline="\n")
        self.assertEqual(set(config.load(root).data), set(config.SCHEMA))

    def test_keys_are_those_of_the_schema(self):
        documented = [row[0].strip("`") for row in rows("docs/config.md", "Key")]
        known = [key for name, check in config.SCHEMA.items() for key in schema_keys(name, check)]
        self.assertEqual(sorted(documented), sorted(known))

    def test_defaults_are_those_of_an_empty_profile(self):
        empty = config.Config(REPO_ROOT, REPO_ROOT / config.DEFAULT_CONFIG, {})
        expected = {
            "zones.exemption_max_days": empty.exemption_max_days,
            "coverage.format": empty.coverage_format,
            **{f"coverage.floor.{name}": value for name, value in empty.coverage_floor.items()},
            **{f"coverage.delta.{name}": value for name, value in empty.coverage_delta.items()},
            "tests.format": empty.tests_format,
            "duration.source": empty.duration_source,
            "duration.warn_s": empty.duration_warn_s,
            "duration.error_s": empty.duration_error_s,
            "loc.budget_ratio": empty.budget_ratio,
            "loc.budget_grace_lines": empty.budget_grace_lines,
            "loc.budget_trailer": empty.budget_trailer,
            "mutation.format": empty.mutation_format,
            "mutation.threshold": empty.mutation_threshold,
            "mutation.target": empty.mutation_target,
        }
        shown = {key.strip("`"): default for key, _, default, _ in rows("docs/config.md", "Key") if default != "none"}
        self.assertEqual({key: tomllib.loads(f"x = {text.strip('`')}")["x"] for key, text in shown.items()}, expected)


class RunningDocTest(unittest.TestCase):
    def test_inputs_and_their_commands(self):
        table = {row[0].strip("`"): re.findall(r"`([^`]+)`", row[1]) for row in rows("docs/running.md", "Input")}
        self.assertEqual(list(table), re.findall(r"^  (\S+):$", HEAD.split("\nruns:\n")[0], re.M))
        self.assertEqual(table["command"], list(action.COMMANDS))
        given = {"strict": "true", "fail-on-error": "true", "snapshot": "true", "skip": "loc", "only": "loc"}

        def takes(command: str, name: str) -> bool:
            try:
                cli.build_parser().parse_args(action.build_argv({"command": command, name: given.get(name, "1")}))
            except cli.UsageError:
                return False
            return True

        for name in table.keys() - {"command"}:
            with self.subTest(name=name):
                self.assertEqual(table[name], [command for command in action.COMMANDS if takes(command, name)])


class LinkTest(unittest.TestCase):
    def test_relative_links(self):
        names = ["README.md", "POLICY.md", "AGENTS.md", "CHANGELOG.md"]
        names += [path.relative_to(REPO_ROOT).as_posix() for path in sorted((REPO_ROOT / "docs").glob("*.md"))]
        for name in names:
            for link in LINK.findall(FENCED.sub("", read(name))):
                if re.match(r"[a-z]+:", link):
                    continue
                target, _, fragment = link.partition("#")
                path = posixpath.normpath(posixpath.join(posixpath.dirname(name), target)) if target else name
                with self.subTest(name=name, link=link):
                    self.assertTrue(present_exact(REPO_ROOT, path))
                    if fragment:
                        self.assertIn(fragment, anchors(read(path)))


if __name__ == "__main__":
    unittest.main()
