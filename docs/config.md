# The profile

The profile is one TOML file, by default `muster.toml` in the root of the repository. It says where the sources and the reports are, which code is critical, and which thresholds differ from the defaults. The policy itself is in [POLICY.md](../POLICY.md); the formats of the reports are in [adapters.md](adapters.md).

## How the profile is found

- The repository root is the folder that `--repo DIR` names. Without `--repo` it is the top level of the git repository around the working directory, and without one the working directory itself.
- The profile is `muster.toml` in that root. `--config FILE` names another one; a relative `FILE` is relative to the repository root, not to the working directory.
- `--repo` and `--config` come before the command: `python -I tools/muster.py --config other.toml check`.
- The files that other options name, such as `--json-out`, `--summary-file` and `--baseline`, are relative to the working directory.

The profile is UTF-8. For every command but `version`, a profile that is missing or is no valid TOML, an unknown key at any level, a value of the wrong type and a value out of range all end the run with [exit code 2](exit-codes.md#exit-code-2); the message names the key. No key is required by the profile itself: [each command names the keys it needs](#the-keys-each-command-needs).

## Paths

Every path in the profile is relative to the repository root and is written in one form: `/` between the parts, no `/` at the start or the end, no drive, no backslash, and no empty, `.` or `..` part. Upper and lower case matter on every system: a file exists for muster only when each part of its path has exactly that name on disk.

The folders of `source.roots` and `source.tests` must exist. A linked folder (a symbolic link or a junction) below one of them is not followed. The globs then pick from the files found:

| Set | Under | Kept by | Left out by | Used for |
|---|---|---|---|---|
| Source files | `source.roots` | `source.include` | `source.exclude`, `source.generated` | the zones, coverage and mutation |
| Test files | `source.tests` | `source.include` | `source.generated` | the own tests of the mutation targets and the added skip markers |
| Counted files | `source.roots` and `source.tests` | `source.include` | `source.generated`, `loc.exclude` | `loc` |

`source.exclude` does not apply to `loc`: a file that needs no zone can still be code to count.

Every source file must be classified (point 3 of [POLICY.md](../POLICY.md#3-every-source-file-is-classified)). The [policy files](#the-policy-files) write their paths relative to `zones.base`, and every source file must be under that folder. With an empty `zones.base` they are relative to the repository root.

## Globs of the profile

A glob of the profile matches the whole path of a file, relative to the repository root.

- `*` matches any characters within one part of the path.
- `**` is a whole part and matches any number of folders, also none. `**/*.java` matches `Main.java` and `org/example/app/Main.java`; `build/**` matches everything below `build`.
- `{a,b}` is a choice. Choices cannot be nested, and one glob has at most 1024 alternatives.
- Every other character stands for itself, `?` and `[` too.

A malformed glob is exit code 2. A glob that matches nothing is no error, but `policy` exits with code 2 when no source file is left, and `loc` when no counted file of the production code is: there `source.generated` and `loc.exclude` leave files out, `source.exclude` does not.

The policy files have a stricter grammar:

| | Profile | `zones.critical` | `zones.standard` |
|---|---|---|---|
| Relative to | the repository root | `zones.base` | `zones.base` |
| `**` | any whole part | only the whole last part | not allowed |
| Shape | any glob | any glob | `<package>/*`, or `*` for the files directly in the base folder |
| `*` in a folder name | yes | yes | no |
| `{a,b}` | yes | yes | yes |
| Matches nothing | allowed | invalid policy, for each alternative | invalid policy, for each alternative |
| Listed twice | allowed | invalid policy | invalid policy |

## Keys

In the tables, a *path* and a *glob* follow the rules above, a *fraction* is a number from 0 to 1, and a *number* is an integer or a decimal. A key with `[]` belongs to an array of tables: `coverage.full_run_suites[].name` is `name` in each `[[coverage.full_run_suites]]`. "None" means that the key has no default.

### Top level

| Key | Type | Default | Meaning |
|---|---|---|---|
| `schema` | integer | none | The version of this format. The only one is 1; any other value is refused. |

### `[tool]`

The release that the [bootstrap](running.md#the-bootstrap) downloads and runs; it needs both keys. muster itself only compares the version with its own: when they differ, the `policy` section gets a warning.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `tool.version` | string | none | `X.Y.Z` or `X.Y.Z-<label>`, without a leading `v`, at most 64 characters. |
| `tool.sha256` | string | none | The SHA-256 of `muster.pyz` of that release: 64 lower-case hex digits. |

### `[source]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `source.roots` | array of paths, not empty | none | The folders of the production code. The adapters look for `<root>/<package>/<file>`, so a root is the folder above the first package. |
| `source.tests` | array of paths | none | The folders of the test code. |
| `source.include` | array of globs, not empty | none | The files that count at all. |
| `source.exclude` | array of globs | none | Files that need no zone and are not measured. |
| `source.generated` | array of globs | none | Generated files: in no set at all. |

### `[zones]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `zones.base` | path, or empty for the repository root | none | The folder that the paths in the policy files are relative to. |
| `zones.critical` | path | none | The file with the [critical zones](#zones-of-critical-code). |
| `zones.standard` | path | none | The file with the [standard packages](#packages-of-standard-code). |
| `zones.exemptions` | path | none | The file with the [exemptions](#exemptions); without the key there are none. |
| `zones.exemption_max_days` | integer, 0 or more | `30` | How many days ahead an exemption may end. |

### `[policy]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `policy.snapshot` | path | none | The file that `policy --snapshot` writes and that the [freshness checks](adapters.md#the-snapshot-and-the-freshness-checks) read. Put it in a build folder that git ignores; it cannot be under a source or a test folder. |

### `[coverage]`

The thresholds are those of [point 4 of POLICY.md](../POLICY.md#4-a-global-floor-and-a-delta-gate-on-critical-lines). A threshold that is left out keeps its default, also when the other one of the pair is set.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `coverage.format` | string | `"jacoco"` | The format of the report; there is no other. |
| `coverage.report` | path | none | The [JaCoCo XML](adapters.md#jacoco-xml). |
| `coverage.floor.line` | fraction | `0.80` | The least line coverage of all source files that the report has, together. |
| `coverage.floor.branch` | fraction | `0.65` | The least branch coverage of all source files that the report has, together. |
| `coverage.delta.line` | fraction | `0.80` | The least line coverage of the changed lines in the critical files that the report has. |
| `coverage.delta.branch` | fraction | `0.80` | The least branch coverage of the changed lines in the critical files that the report has. |
| `coverage.full_run_suites[].name` | string, required | none | The name of a test suite, as in the JUnit XML, that runs only in a full test run. Without a result of it in the measured run, coverage is not evaluated. |
| `coverage.full_run_suites[].file` | path, required | none | The source file of that suite. It must exist, so that a renamed suite is noticed. |

A changed critical file without an exemption that the report does not have only gives a warning, also when the section is strict, and is listed in [`delta.no_data`](json.md#coverage) of the JSON result. It need not be a gap: JaCoCo leaves out a file without executable code, such as an interface with only abstract methods.

### `[tests]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `tests.format` | string | `"junit"` | The format of the results; there is no other. |
| `tests.results` | glob | none | The [JUnit XML](adapters.md#junit-xml) files of the test run. |

### `[duration]`

The thresholds are those of [point 5 of POLICY.md](../POLICY.md#5-a-duration-budget-with-warn-and-error-thresholds). A time equal to a threshold is not above it.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `duration.source` | string | `"task-json"` | Where the time comes from: `task-json`, a [timing record](adapters.md#the-timing-record) of the build, or `junit-span`, the [span of the JUnit suites](adapters.md#junit-span). |
| `duration.task_json` | path | none | The timing record. Needed with `task-json`. |
| `duration.task` | string | none | The task that the record must name. Without the key the task is not checked. |
| `duration.warn_s` | number above 0 | `240` | Seconds above which the run gets a warning. |
| `duration.error_s` | number above 0 | `300` | Seconds above which the run gets an error. |

`duration.error_s` must not be below `duration.warn_s`, and the defaults count: `warn_s = 400` alone is refused, since `error_s` is then 300.

### `[loc]`

The budget is that of [point 7 of POLICY.md](../POLICY.md#7-the-test-to-main-ratio-is-a-metric-the-per-change-budget-is-about-1x).

| Key | Type | Default | Meaning |
|---|---|---|---|
| `loc.exclude` | array of globs | none | Files that are not counted. |
| `loc.test_support` | array of globs | none | The files under `source.tests` that are fixtures and helpers; they are shown as a group of their own and still count as test lines in the budget. |
| `loc.budget_ratio` | number above 0 | `1.0` | How many test lines a change may add for each main line it adds. |
| `loc.budget_grace_lines` | integer, 0 or more | `50` | A change that adds at most this many test lines is never over the budget. |
| `loc.budget_trailer` | string of letters, digits and `-` | `"Test-Budget"` | The commit trailer that justifies a change over the budget. It starts with a letter or a digit. |

### `[mutation]`

The thresholds are those of [point 6 of POLICY.md](../POLICY.md#6-mutation-testing-over-an-allowlist).

| Key | Type | Default | Meaning |
|---|---|---|---|
| `mutation.format` | string | `"pit"` | The format of the report; there is no other. |
| `mutation.report` | path | none | The [PIT XML](adapters.md#pit-xml). |
| `mutation.targets` | path | none | The file with the [mutation targets](#mutation-targets). |
| `mutation.threshold` | fraction | `0.60` | The test strength below which the section has a violation. |
| `mutation.target` | fraction | `0.70` | The test strength to aim for; the summary says whether it is reached. |
| `mutation.own_test` | string | none | The file name of the unit test of a target. `{stem}` is the file name without its extension and must be there; `{ext}` is the extension with its dot. Needed with `mutation.targets`. |
| `mutation.own_test_forbidden` | array of globs of file names | none | File names that are no unit test. A target whose own test has such a name is refused. |
| `mutation.tool_versions.file` | path | none | A TOML file with a `[versions]` table. |
| `mutation.tool_versions.keys` | array of strings | none | The keys of that table whose versions the summary shows; one that is not found shows as `unknown`. |
| `mutation.known_variation[].class` | string, required | none | The simple name of the class of a mutant whose outcome changes between identical runs, without its package. |
| `mutation.known_variation[].method` | string, required | none | Its method. |
| `mutation.known_variation[].line` | integer, 0 or more, required | none | Its line. |
| `mutation.known_variation[].mutator` | string, required | none | The simple name of its mutator, such as `MathMutator`. |

- `mutation.target` must not be below `mutation.threshold`, and the defaults count here too.
- `mutation.tool_versions.keys` needs `mutation.tool_versions.file`. A key is not empty and is listed once.
- Only `mutation-diff` tolerates a known variation. An entry is listed once, and it is a tolerance only when it names exactly one mutant and a test that killed that mutant is present in the run of `--junit-after`.

### `[[language]]`

`loc` counts the lines of a file by its language, and `tests --base` looks for the skip patterns of its language. Java is built in, with `.java`, its comments, and `@Disabled` and `@Ignore` as skip patterns. Each `[[language]]` adds a language, or adds to Java.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `language[].name` | string, required | none | The name, used once. |
| `language[].extensions` | array of strings | none | The ends of the file names, each with its leading dot. The longest one that fits decides. |
| `language[].line_comment` | string | none | What starts a comment to the end of the line. |
| `language[].block_comment` | array of two strings | none | The start and the end of a block comment. |
| `language[].skip_patterns` | array of regular expressions (Python) | none | A line that one of them matches anywhere skips a test. |

- A new language needs at least one extension, and no two languages share one.
- An entry named `java` may add extensions and skip patterns. It cannot remove a built-in one or change the comment markers.
- For a new language, a comment marker inside a string counts as a comment.
- A counted file without a language is an input error of `loc`. Add its language, or leave it out with `loc.exclude`.

### `[output]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `output.dir` | path | none | The folder for the Markdown summary, `<command>.md`, overwritten by each run. Nothing is written there when `--summary-file`, or `--github` on a GitHub runner, names another summary. |

A summary that `--summary-file` or `--github` names is appended to. Without any of the three, no summary is written. muster cuts its text, with a note, where the file reaches about 900 KiB, since GitHub takes at most 1 MiB for the summary of a step; a `check` then leaves out the sections that follow. All runs that append to one file share that space.

### `[check]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `check.sections` | array of strings, not empty | none | The sections that `check` runs, each listed once: `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation`. They always run in this order. |

With `--base`, `check` also runs `policy` when only the profile at the merge base lists it, so that dropping the section from the list does not hide the change.

For one run, `--only policy,loc` keeps only the named ones of these sections, and a section that is not among them is exit code 2. `--skip loc` leaves sections out, and one that is not among them has no effect. The two options cannot be combined. A run with no section left, and `--baseline` in a run without `tests`, are exit code 2 too.

Whether a section is strict is no key of the profile; the caller decides it (see [exit-codes.md](exit-codes.md#the-options-that-change-the-exit-code)).

## The keys each command needs

A key that a command needs and the profile does not set is exit code 2. In a `check` run, a key that only one section needs is the error of that section, and the others still run.

| Command | Keys |
|---|---|
| `policy` | `source.roots`, `source.include`, `zones.base`, `zones.critical`, `zones.standard`; `mutation.own_test` and `source.tests` with `mutation.targets`; `policy.snapshot` for `--snapshot` without a file |
| `coverage` | those of `policy`, `coverage.report`, `policy.snapshot`; `tests.results` with `coverage.full_run_suites` |
| `duration` | `tests.results`; `duration.task_json` unless the source is `junit-span` |
| `loc` | `source.roots`, `source.include` |
| `tests` | `tests.results`; `source.tests` and `source.include` with `--base` |
| `mutation` | those of `policy`, `mutation.report`, `mutation.targets`, `mutation.own_test`, `source.tests`, `policy.snapshot` |
| `check` | `check.sections`, those of `policy`, and those of each section |
| `coverage-diff` | those of `policy` |
| `mutation-diff` | `source.roots` |

## The policy files

The critical zones, the standard packages, the exemptions and the mutation targets are text files of their own, in UTF-8, with one entry per line. Blank lines are skipped, and so are comment lines, which start with `#`. An entry that breaks a rule makes the policy invalid: `policy`, `coverage`, `mutation`, `coverage-diff` and `check` then exit with code 2, strict or not.

The examples below go with `zones.base = "src/main/java/org/example/app"`.

### Zones of critical code

```text
# Zone 1: money
billing/**
orders/{pricing,refunds}/*

# Zone 2: access
auth/**   # a comment may follow a glob
```

- A zone opens with a header, `# Zone <n>: <title>`, where `n` is from 1 to 999 without leading zeros. Each number has one header, and no glob comes before the first one.
- A comment line that starts with the word "zone" but is no valid header is refused, so that a mistyped header does not pass as a comment.
- A file belongs to one zone: globs of two zones must not match the same file.

### Packages of standard code

```text
codec/*
web/{forms,pages}/*
*
```

- An entry names a package without its subpackages; each subpackage has its own entry. `*` stands for the files directly in `zones.base`.
- A file that matches both lists is critical. An entry that matches only critical files is refused.

### Exemptions

```text
auth/LegacyToken.java | rewritten in the next change | 2027-01-31
```

- The three fields are the path of one critical source file, a reason, and the last day on which the exemption holds, as `YYYY-MM-DD` in UTC.
- The day is not past and at most `zones.exemption_max_days` ahead. When 7 days or fewer are left, the `coverage` section has a warning.
- A file has one entry. A comment cannot follow an entry.
- An exempt file is left out of the gate on changed lines. It still counts in the global floor.

### Mutation targets

```text
billing/Invoice.java
billing/rules/Discount.java
```

- An entry is the path of one source file, in a folder below `zones.base`: no glob, no white space and no comment behind it. The list has at least one entry, each of them once.
- Each target has its own unit test, named by `mutation.own_test`, in the same package under one of the folders of `source.tests`. With `"{stem}Test{ext}"`, the test of `billing/Invoice.java` is `InvoiceTest.java`.

## A whole example

```toml
schema = 1

[tool]
version = "0.1.0"
sha256  = "0000000000000000000000000000000000000000000000000000000000000000"

[source]
roots     = ["src/main/java"]
tests     = ["src/test/java"]
include   = ["**/*.java", "**/*.kt"]
exclude   = ["**/package-info.java"]
generated = ["src/main/java/org/example/app/generated/**"]

[zones]
base       = "src/main/java/org/example/app"
critical   = "policy/critical.txt"
standard   = "policy/standard.txt"
exemptions = "policy/exemptions.txt"
exemption_max_days = 30

[policy]
snapshot = "build/muster/snapshot.json"

[coverage]
report = "build/reports/jacoco/test/jacocoTestReport.xml"
floor  = { line = 0.80, branch = 0.65 }
delta  = { line = 0.80, branch = 0.80 }

[[coverage.full_run_suites]]
name = "org.example.app.ArchitectureTest"
file = "src/test/java/org/example/app/ArchitectureTest.java"

[tests]
results = "build/test-results/test/TEST-*.xml"

[duration]
source    = "task-json"
task_json = "build/muster/task.json"
task      = ":app:test"
warn_s    = 240
error_s   = 300

[loc]
exclude      = ["src/test/java/org/example/app/samples/**"]
test_support = ["src/test/java/org/example/app/support/**", "**/*Fixture.java"]
budget_ratio = 1.0
budget_grace_lines = 50
budget_trailer     = "Test-Budget"

[mutation]
report    = "build/reports/pitest/mutations.xml"
targets   = "policy/mutation.txt"
threshold = 0.60
target    = 0.70
own_test  = "{stem}Test{ext}"
own_test_forbidden = ["*IntegrationTest.*"]
tool_versions      = { file = "gradle/libs.versions.toml", keys = ["pitest"] }

[[mutation.known_variation]]
class   = "RetryPolicy"
method  = "nextDelay"
line    = 42
mutator = "MathMutator"

[[language]]
name          = "kotlin"
extensions    = [".kt"]
line_comment  = "//"
block_comment = ["/*", "*/"]
skip_patterns = ['@Disabled\b', '@Ignore\b']

[output]
dir = "build/muster"

[check]
sections = ["policy", "coverage", "duration", "loc", "tests", "mutation"]
```
