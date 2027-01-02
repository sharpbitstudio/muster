# The reports muster reads

muster never runs a test. It reads the files that the build leaves behind, at the paths that [the profile](config.md) names. This page says what each file must hold, and what a command does when a file is missing or wrong.

Three outcomes come up again and again:

- **Input error:** a file is there and cannot be used. The section gives no verdict and lists the error. The exit code stays 0 unless the section is strict or `--fail-on-error` is given.
- **Not evaluated:** the files are fine, or simply not there, but they do not allow a verdict. Only `coverage`, `coverage-diff` and `mutation-diff` fail for it, and only when strict.
- **Exit code 2:** the profile or the policy is the problem, not the report.

[exit-codes.md](exit-codes.md) has the whole table.

For every report, a path that names a folder instead of a file is an input error, and so is a file that cannot be read or is no well-formed XML or JSON. Upper and lower case count in the names of the profile: a report under a name in another case is missing. The files and folders of the options are found as the system finds them.

## JaCoCo XML

| Read by | From | For |
|---|---|---|
| `coverage` | `coverage.report` | the floor, the zones and the changed lines |
| `duration` | `coverage.report`, when the key is set and the file exists, only with `duration.source = "task-json"` and a record with the outcome `success` | the check that a [timing record](#the-timing-record) is from the same run |
| `coverage-diff` | `--before`, `--after` | the comparison of two runs |

The root element is `<report>`. Packages may be nested in `<group>` elements. muster reads:

| Element | Attributes | Use |
|---|---|---|
| `<sessioninfo>` | `start`, `dump` (milliseconds since 1970, UTC) | when the tests ran |
| `<package>` | `name`, with `/` between the parts | the first half of the source path |
| `<sourcefile>` | `name` | the second half of the source path |
| `<line>` in a source file | `nr`, `mi`, `ci`, `mb`, `cb` | the covered lines and branches of the changed lines |
| `<counter>` in a source file | `type`, `missed`, `covered` | the totals, from the types `LINE` and `BRANCH` |

Every number is a whole number. A missing attribute, a second `<sourcefile>`, line or counter of the same name, and a session that ends before it starts are input errors.

muster looks for `<package>/<name>` under each folder of `source.roots`:

| The file is | `coverage` |
|---|---|
| a source file | measures it |
| under a root, but left out by the globs of `[source]` | leaves it out of every total |
| under no root | is not evaluated |
| under two roots | exits with code 2, as every command that resolves the sources does |

So when the report holds generated sources, either add their folder to `source.roots` and a glob for them to `source.generated`, or keep them out of the report.

| The report | `coverage` |
|---|---|
| is missing | not evaluated |
| cannot be read, or has another shape | input error |
| has no `<sessioninfo>`, no `<sourcefile>`, or no source file of the profile | not evaluated |

For `coverage-diff`, a missing file is an input error. Two reports are compared file by file; a file that only one of them has, whose set of lines differs, or that has a line with another number of instructions or branches, makes the result `NOT COMPARABLE`, since the production code then changed between the runs. With `--junit-before` and `--junit-after` it also lists the tests that went and came; the two options go together.

## JUnit XML

| Read by | From | For |
|---|---|---|
| `tests` | `tests.results` | the number of tests |
| `duration` | `tests.results` | the start and the end of the run |
| `coverage` | `tests.results`, only with `coverage.full_run_suites` | the proof that the run was not filtered |
| `coverage-diff` | every `*.xml` below `--junit-before` and `--junit-after` | the names of the tests |
| `mutation-diff` | every `*.xml` below `--junit-after` | whether the test that killed a mutant still exists |

The root element is `<testsuite>` or `<testsuites>`; suites may be nested. muster reads:

| Element | Attributes and children | Use |
|---|---|---|
| `<testsuite>` | `name`, `timestamp`, `time` (seconds; 0 when it is missing) | the start and the end of the suite |
| `<testcase>` | `name`, `classname`; a child `<skipped>`, `<failure>` or `<error>` | the counts and the names |

- A timestamp is `YYYY-MM-DDThh:mm:ss`, with an optional fraction and an optional `Z` or offset. **Without a zone it is taken as UTC.** A tool that writes local time without an offset makes a run look hours older or newer than it is.
- A suite without a timestamp has no time: `duration` and `coverage.full_run_suites` do not see it, but its tests are counted.
- The number of executed tests is the number of test cases less the skipped ones. A failed test is counted and is no violation: the test run itself already failed.

| The files | `tests` | `duration` | `coverage` with full-run suites |
|---|---|---|---|
| none matches the glob | not evaluated | not measured, or no current timing | not evaluated |
| one cannot be read, or has another root element | input error, no totals | input error | input error |
| one has a bad `timestamp`, or a bad `time` in a suite with a `timestamp` | not noticed | input error | input error |

`tests --baseline` compares with an earlier run: either a number of executed tests, or the [JSON envelope](json.md) that an earlier `tests` or `check` run wrote with `--json-out`. A drop of the executed tests and a rise of the skipped ones are flagged, never a violation. A baseline file that is missing or holds no counts is an input error.

## PIT XML

| Read by | From | For |
|---|---|---|
| `mutation` | `mutation.report` | the test strength of the [mutation targets](config.md#mutation-targets) |
| `mutation-diff` | `--before`, `--after` | the comparison of two runs, mutant by mutant |

The file is the `mutations.xml` of PIT. The root element is `<mutations>`, with one `<mutation>` for each mutant:

| Part of `<mutation>` | Needed | Use |
|---|---|---|
| attribute `detected`, `true` or `false` | yes | whether a test noticed the mutant |
| attribute `status` | no | `KILLED`, `SURVIVED` and `NO_COVERAGE` have a meaning of their own; any other one is only shown |
| `<sourceFile>`, `<mutatedClass>` | yes | the source path |
| `<lineNumber>`, `<mutator>` | yes | the mutant |
| `<mutatedMethod>`, `<methodDescription>`, `<indexes>`, `<description>` | no | the mutant |
| `<killingTest>` | no | the tests that killed it, separated by a vertical bar |

Whether a mutant is detected comes from the attribute alone. A `KILLED` mutant that is not detected, and a `SURVIVED` or `NO_COVERAGE` one that is, are input errors.

| The report of `mutation` | Outcome |
|---|---|
| is missing, cannot be read, has another shape or no mutant | input error |
| has a mutant in a file that is not a mutation target | input error: the report and the list do not belong together |
| has no mutant that a test reaches | input error |
| has no mutant, or no reached one, in one of the targets | a warning |
| has a source file under two roots | exit code 2 |

Note the difference: a missing JaCoCo report is not an input error, a missing PIT report is. Leave `mutation` out of `check.sections`, or out of one run with `--skip mutation`, when the mutation tests do not run every time.

`mutation-diff` reads the same file. A missing file and a mutant that occurs twice are input errors. Reports with different mutants, or without any, are `NOT COMPARABLE`. A lost mutant, detected before and not after, is a violation unless every lost mutant is a `mutation.known_variation` of the profile whose killing test is found in the results of `--junit-after`.

## The timing record

With `duration.source = "task-json"`, the default, the time of the test run comes from a small JSON file that the build writes at the end of its test task, at `duration.task_json`:

```json
{
  "task": ":app:test",
  "start_ms": 1767225600000,
  "end_ms": 1767225780000,
  "outcome": "success",
  "failure": null
}
```

| Field | Type | Needed | Meaning |
|---|---|---|---|
| `task` | string or null | only with `duration.task`, and equal to it | the task that ran |
| `start_ms` | integer | yes | when the task started, in milliseconds since 1970, UTC |
| `end_ms` | integer, not below `start_ms` | yes | when it ended, in the same unit |
| `outcome` | string or null | for a verdict | `success`, `failed`, or anything else for a task that did not run |
| `failure` | string or null | no | why it failed; the message shows it on one line |

Other fields are ignored. A number written as a string or with a decimal point is not an integer.

| The record | `duration` |
|---|---|
| is missing | not measured |
| cannot be read, has a field of a wrong type, or names another task | input error |
| has the outcome `failed` | incomplete run, no verdict |
| has any other outcome but `success` | not measured |
| has the outcome `success`, but the results on disk are from another run | no current timing |
| has the outcome `success` and fits the results | the time, against `duration.warn_s` and `duration.error_s` |

The results fit when every JUnit suite, and every session of the JaCoCo report if there is one, lies between `start_ms` and `end_ms`, give or take one second. Without any JUnit suite there is no current timing either. So write the record also when the tests fail, and take the start before the first suite and the end after the last one.

A time above `duration.error_s` fails the run when the section is strict, and an input error when it is strict or with `--fail-on-error`. No other outcome fails it.

## `junit-span`

With `duration.source = "junit-span"` no record is needed. The time is the span of the JUnit suites, from the first start to the last end.

- It is a lower bound: the start of the build tool, the compilation and the work after the last suite are not in it.
- Nothing checks that the files are from one run. A file left over from an earlier run widens the span, so clear the results before the tests.
- A failed run is judged like any other.
- Without any JUnit suite that has a timestamp the time is not measured.

## The snapshot and the freshness checks

A coverage report says nothing about the sources it was made from. A report of an earlier run, or of a run with a filter, would pass as the current one. So `coverage` compares it with a snapshot:

```sh
python -I tools/muster.py policy --snapshot
```

writes `policy.snapshot`, a JSON file with the time, the paths of all source files, and a SHA-256 of the critical zones, the standard packages, the exemptions and the tables `[source]` and `[zones]` of the profile.

- `--snapshot FILE` writes the snapshot to FILE instead, relative to the working directory. `coverage` and `mutation` still read `policy.snapshot`.
- `--zones-out FILE` writes one line for each source file to FILE, relative to the working directory: the path, the zone and the last day of its exemption, if it has one, separated by tabs.

**Write it right before the tests**, on the sources that the tests then run on: the tests must start after the snapshot, and the sources and the policy must still be the same when `coverage` runs. Writing it after the tests does not help, since the snapshot is then newer than the run. When nothing has changed since the last snapshot, the file and its time stay as they are. When the policy is invalid or a policy file is missing, no snapshot is written and the old one is removed.

`coverage` is `NOT EVALUATED`, with every reason listed, when one of these holds:

| Reason | What to do |
|---|---|
| there is no JaCoCo report | run the tests with coverage |
| there is no snapshot | write it before the tests |
| the critical zones, the standard packages, the exemptions, `[source]` or `[zones]` changed after the snapshot | write the snapshot and run the tests again |
| a source file was added or removed after the snapshot | the same |
| the first session of the report started before the snapshot, by more than one second | run the tests again; if the build skips them as up to date, force them, and delete old execution data |
| a suite of `coverage.full_run_suites` has no result between the earliest start and the latest dump of the sessions of the report, give or take one second | run all tests, without a filter |
| the report has no `<sessioninfo>`, or a source file under no root | see [JaCoCo XML](#jacoco-xml) |
| the report has no source file of the profile | check `source.roots` and the report path |

A snapshot that is there but is no snapshot is an input error.

The snapshot holds the names of the source files, not their content: an edit of a file between the tests and `coverage` is not noticed.

`mutation` uses the snapshot only for the table of the zones. When the snapshot is missing, broken or no longer fits, the table is left out with a warning; the test strength is still judged. A mutated file that is no source file leaves the table out too, but it is also an input error, so the strength has no verdict. The age of the PIT report is not checked.
