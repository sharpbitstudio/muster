# The JSON result

Every command of muster gives its result as one JSON document, called the envelope. This page is for a program that reads it. The JSON Schema [schema/report-v1.json](../schema/report-v1.json) describes the envelope, the flags, the data of the section `tests` and, of `coverage`, `data.delta.evaluated`; all other data is described only here.

## How to get it

- `--json-out FILE` writes the document to FILE, relative to the working directory. Missing folders are created.
- `--format json` prints the document to stdout in place of the text output. Messages still go to stderr.

Both can be given in one run. The document is ASCII, and other characters are `\u` escapes. A file name that is not valid UTF-8 can hold lone surrogates, such as `\udce9`.

The file is written on every exit code, 2 and 3 included, with these exceptions:

| Case | Exit code | FILE |
|---|---|---|
| `--help` | 0 | as it was |
| An output of the run, FILE or another one, is the profile, an input of the run, a file that muster protects or the same file as another output, or is under a source or test folder | 2 | as it was |
| FILE cannot be written | 2, or 3 when the run already ended with 3 | missing, incomplete or as it was |
| A bug in muster before it has checked its output files | 3 | as it was |
| muster itself could not start (Python older than 3.11, a broken install, an error of the bootstrap, an input that the GitHub Action refuses) or ended without an exit code of its own, and FILE is the profile, the file of `--baseline`, no regular file, larger than 16 MiB or neither empty nor an earlier result | 2 or 3 | as it was |
| The GitHub Action finds no Python, or cannot change to `working-directory` | 2 | as it was |
| The process is killed or interrupted | any | missing, incomplete or as it was |

An earlier result is here any JSON object with an integer `schema_version` and the `tool.name` `muster` or `muster-bootstrap`; nothing else in it is checked.

muster can refuse only the files that it knows, and overwrites FILE in these two cases:

- FILE is a JUnit file that `tests.results` matches, and the command is `version`, or the command line or the profile is not valid.
- FILE is named only by the profile, or is under one of its folders, and the profile is missing or no valid TOML, or the entry of `source.roots` or `source.tests` for that folder is not valid.

## When a document is valid

A file can be left from an earlier run. So:

1. Give every run a new path, or remove the file before the run.
2. Read the file after the process has ended, and use it only when its `exit_code` equals the exit code of the process. Otherwise, and when there is no file or no complete JSON in it, the run has no result: treat it as failed.

The second rule alone is not enough, since an old document can have the same exit code.

Decide by `exit_code` whether the run failed, not by `verdict`. An input error in a section that is not strict gives the verdict `error` and, without `--fail-on-error`, exit code 0, and a strict section that is `not-evaluated` can give exit code 1.

## The envelope

```json
{
  "schema_version": 1,
  "tool": {"name": "muster", "version": "0.1.0"},
  "command": "check",
  "commit": "<sha>",
  "base": {"ref": "origin/main", "commit": "<sha>"},
  "verdict": "warn",
  "exit_code": 0,
  "error": null,
  "sections": [
    {
      "name": "tests",
      "strict": false,
      "violation": false,
      "verdict": "warn",
      "verdict_text": "tests: 41 executed, 1 skipped, 0 failed (6 suite(s)); executed -2 against the baseline; 0 skip marker(s) added",
      "violations": [],
      "errors": [],
      "data": {
        "executed": 41,
        "skipped": 1,
        "failed": 0,
        "suites": 6,
        "baseline": {"executed": 43, "skipped": null, "commit": null, "source": "count"},
        "drop": {"executed": 2, "skipped_rise": null},
        "skip_markers_added": []
      }
    }
  ],
  "flags": [
    {
      "id": "test-count-drop::43->41#1",
      "kind": "test-count-drop",
      "severity": "weakening",
      "section": "tests",
      "path": null,
      "detail": "executed tests dropped by 2 against the baseline (43 -> 41)"
    }
  ]
}
```

Every key of the envelope is always there.

| Key | Type | Meaning |
|---|---|---|
| `schema_version` | integer | 1 |
| `tool.name` | string | `muster`, or `muster-bootstrap` when the bootstrap script reports the error |
| `tool.version` | string or null | The version of muster, or of the bootstrap script, which has its own numbers. Null only when a broken install does not tell its version |
| `command` | string or null | The command of the run. Null when the command line has no known command |
| `commit` | string or null | The full id of `HEAD`. The working tree, which muster reads, may differ from it. Null for `version`, without a commit or git, and when the run ended before muster looked |
| `base` | object or null | What `--base` gave. Null without that option, and when the run ended before muster looked |
| `base.ref` | string | The ref as given |
| `base.commit` | string or null | The full id of the merge base of the ref and `HEAD`. Null when there is none, or when the ref does not exist |
| `verdict` | string | See [The verdict of the run](#the-verdict-of-the-run) |
| `exit_code` | integer | 0 to 3, see below |
| `error` | object or null | Why the run ended with exit code 2 or 3. Null on 0 and 1 |
| `error.kind` | string | See below |
| `error.message` | string | Text for a person |
| `sections` | array | The sections that ran, in the order they ran |
| `flags` | array | See [Flags](#flags) |

| `exit_code` | Meaning |
|---|---|
| 0 | None of the others. Sections that are not strict may still have violations and input errors |
| 1 | A violation in a strict section, or an input error in a strict section or under `--fail-on-error` |
| 2 | A usage, configuration, policy or bootstrap error. An output that cannot be written is one too |
| 3 | An internal error, also when stdout cannot be written |

| `error.kind` | Exit code | Meaning |
|---|---|---|
| `usage` | 2 | The command line, an output file or the Python version cannot be used |
| `config` | 2 | The profile, or something that it names, cannot be used |
| `policy` | 2 | The policy files break a rule or cannot be read |
| `bootstrap` | 2 | The bootstrap script could not find the pinned version, get its release or use this Python |
| `internal` | 3 | A bug, a broken install, a stdout that cannot be written, or a muster process that ended without an exit code of its own |

When sections of a `check` could not run, `error` is that of the first one that gave the run its exit code; the `errors` of each section hold its own.

`sections` is empty for `version`, and when the run failed before a section gave a result. A command other than `check` has one section, which has the name of the command.

## A section

Every key is always there.

| Key | Type | Meaning |
|---|---|---|
| `name` | string | `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation`, `coverage-diff` or `mutation-diff` |
| `strict` | boolean | Whether a violation of this section gives exit code 1 |
| `violation` | boolean | Whether the section has a violation. Some need a strict section, see below |
| `verdict` | string | See below |
| `verdict_text` | string | The verdict for a person |
| `violations` | array of strings | The text of each violation |
| `errors` | array of strings | The text of each input error, or in `check` the error that stopped this section |
| `data` | object | The measured values, see [Data](#data) |

Most violations count strict or not, also two reports that `coverage-diff` or `mutation-diff` cannot compare. Three are violations only in a strict section:

- an input error. `violation` can then be true while `violations` is empty; `errors` has the reason;
- a `coverage` that could not judge the report or the changed lines;
- a time above `duration.error_s`. Without strict, `violation` is false, `violations` is empty and the verdict is `warn`.

### The verdict of a section

The first rule that holds gives the verdict:

1. `error`: `errors` is not empty, or the section ended with exit code 2 or 3. When a command runs on its own, the exit code of the run counts as that of its section.
2. `not-evaluated`: the section could not judge, for example because a report is missing or stale, or because the base was not found.
3. `fail`: a violation in a strict section.
4. `warn`: a violation in a section that is not strict, or a warning.
5. `pass`.

Rule 2 comes before rule 3. For example, `coverage --strict --base origin/main` in a clone without that ref cannot judge the changed lines. A strict section that cannot judge them has a violation, so the exit code is 1, but the verdict is `not-evaluated`. The reason is in `violations`. The global coverage can be below the floor in the same run, and its text is then there too: `floor_ok` and `delta.evaluated` in `data` tell the two apart.

### The verdict of the run

On exit code 2 and 3 it is `error`. Otherwise it is the worst verdict of the sections, in this order from best to worst: `pass`, `not-evaluated`, `warn`, `fail`, `error`. Without a section it is `pass`.

So a run with one strict section that is `not-evaluated` and another one with a warning has the verdict `warn`, and may have exit code 1.

## Data

The keys of `data` depend on the section. These rules hold for all of them:

- Paths are relative to the repository root, with forward slashes.
- Ratios and thresholds of coverage and mutation are fractions: 0.8 is 80%.
- `data` is `{}` when `check` reports a section that was stopped by an error of its own, such as a missing key of the profile or a bug.
- On an invalid policy `data` has only the key `changes`, with null, in the section `policy`, and is `{}` in `coverage`, `mutation` and `coverage-diff`. `check` then has only the section `policy`.
- On an input error `data` of `coverage`, `mutation`, `coverage-diff` and `mutation-diff` has fewer keys, as noted below. So look at `outcome` first.
- Options that `--help` does not show are for the tests of muster. What they change in the document is not described here.

A key is always there unless its row says otherwise.

### `policy`

| Key | Type | Meaning |
|---|---|---|
| `sources` | integer | The source files that the policy classifies |
| `critical` | integer | Those in a critical zone |
| `standard` | integer | Those in a standard package |
| `zones` | object | The number of files of each critical zone that has any, by the name of the zone, such as `Z1` |
| `exemptions` | array | `{"path", "until"}` of each exemption; `until` is the last day, `YYYY-MM-DD` |
| `mutation_targets` | integer or null | The number of mutation targets. Null when the profile names no list of them |
| `changes` | object or null | The policy against the merge base. Null without `--base` |

`changes` has these keys: `ref` and `commit`, as in `base`; `evaluated`, whether the policies could be compared; `reason`, why not, or null; `weakening` and `info`, the number of flags of each severity from this comparison, so without `tool-version-skew`. When `evaluated` is false, the numbers cover only changed policy files, so 0 does not mean that nothing changed.

### `coverage`

| Key | Type | Meaning |
|---|---|---|
| `outcome` | string | `pass`, `violation`, `incomplete` (the changed lines could not be judged, which in a strict section is a `violation`), `not-evaluated` or `error` |
| `freshness` | string | `checked`, also when there was no report to compare with the snapshot and the sources |
| `thresholds` | object | `floor` and `delta`, each with the fractions `line` and `branch` |
| `excluded` | object | The files of the report that are under a source root but not classified: their `count` and, in `paths`, the first 10. Absent when the report is missing or cannot be read |
| `unresolved` | object | The files of the report that are under no source root: their `count` and, in `names`, the first 10. Absent when `excluded` is |
| `reasons` | array of strings | Why the report was not judged. Only with the outcome `not-evaluated` |
| `global` | object | The counters of all source files that the report has |
| `critical` | object | The counters of those in critical zones |
| `standard` | object | The counters of those in standard packages |
| `zones` | object | The counters of each critical zone that has a file in the report, by the name of the zone |
| `floor_ok` | boolean | Whether `global` reaches the floor |
| `exemptions` | object | Paths of exempt files: `active`, and `expiring` for those of them that end within 7 days. `expired` is always empty, since an expired exemption makes the policy invalid |
| `delta` | object | The changed lines of critical files. Only with `--base` |

The keys from `global` on are absent with the outcomes `not-evaluated` and `error`.

Counters are `{"files", "line", "branch"}`, where `line` and `branch` are pairs `[missed, covered]`.

`delta` is `{"evaluated": false}` when the change could not be computed. Otherwise `evaluated` is true, and there are more keys:

| Key of `delta` | Type | Meaning |
|---|---|---|
| `source` | string | `git` |
| `line`, `branch` | pair | `[missed, covered]` over the changed lines of all `files` |
| `fails` | array of strings | The thresholds that were missed, as text |
| `files` | array | For each changed critical file with coverage data and without an exemption: `path`, `zone`, `changed` (the number of changed lines), the pairs `line` and `branch`, and `note`, a text that may be empty |
| `uncovered` | object | By path, texts that name the changed lines without coverage and those with missed branches |
| `no_data` | array of strings | Changed critical files without an exemption that the report does not have. They [only give a warning](config.md#coverage), also in a strict section |
| `exempt` | array of strings | Changed critical files with an exemption |
| `standard_files` | integer | The number of changed standard files, which have no delta gate |
| `unclassified` | array | Always empty |
| `untracked` | array of strings | The classified files that git does not track. Every line of a critical one without an exemption counts as changed |

### `duration`

| Key | Type | Meaning |
|---|---|---|
| `task_seconds` | number or null | The time of the test task. Null unless a timing record was judged |
| `junit_span_seconds` | number or null | The time from the start of the first JUnit suite to the end of the last one. Null without a suite that has a timestamp, and on an input error |
| `task` | object or null | The timing record: `task`, `start_ms`, `end_ms` (epoch milliseconds), `outcome`, `failure`. `task`, `outcome` and `failure` can be null. The whole object is null without a record, with the source `junit-span` and on an input error |
| `source` | string | `task-json` or `junit-span`: which of the two times is judged |
| `thresholds` | object | `warn_s` and `error_s`, in seconds |

### `loc`

| Key | Type | Meaning |
|---|---|---|
| `groups` | object | For each of `main`, `test` and `test-support`: `files` and `loc`, the lines without blank and comment lines |
| `test_ratio` | number or null | `loc` of `test` over `loc` of `main`. Null when `main` has none |
| `all_ratio` | number or null | The same for `test` and `test-support` together |
| `change` | object or null | For each group the pair `[added, deleted]` of raw lines since the merge base. Null without `--base`, without a merge base and when git failed or an untracked file could not be read |
| `budget` | object or null | The test budget of the change. Null when `change` is |
| `uncounted` | object | The number of files that have no language and were not counted, by extension |

A `change` that is null although `--base` was given leaves the verdict as it is. Check for it when you need the numbers.

`budget` has these keys: `test` and `main`, the added lines, where `test` includes `test-support`; `ratio` and `grace`, the limits; `trailer`, the name of the commit trailer that justifies a change over them; `over`, whether the change is over the budget; `justification`, the values of the trailer. `justification` is null within the budget and when the commits could not be read, and empty when the change is over the budget and no commit has the trailer.

### `tests`

| Key | Type | Meaning |
|---|---|---|
| `executed` | integer or null | The test cases that were not skipped, failed ones included |
| `skipped` | integer or null | The skipped test cases |
| `failed` | integer or null | The test cases that failed |
| `suites` | integer or null | The suites |
| `baseline` | object or null | What `--baseline` gave: `executed`, `skipped`, `commit` and `source`, which is `file` or `count`. Null without that option and when its file cannot be used. With a count, `skipped` and `commit` are null |
| `drop` | object or null | `executed`, how many fewer tests were executed than in the baseline, and `skipped_rise`, how many more were skipped. Neither is below 0. Null without a usable `baseline` and when a JUnit file cannot be read |
| `skip_markers_added` | array or null | `{"path", "line", "text"}` of each added line of a test file that matches a skip pattern. Null, not empty, when muster could not look: without `--base`, without a merge base, or when git failed or a file could not be read |

The four totals are null together: when there is no JUnit file, and when one of them cannot be read. In the first case `drop` still counts the run as 0 executed tests, and `skipped_rise` is null, as it is with a count.

### `mutation`

| Key | Type | Meaning |
|---|---|---|
| `outcome` | string | `pass`, `below` (the threshold) or `error` |
| `thresholds` | object | The fractions `threshold` and `target` |
| `totals` | object | The counters of all mutants |
| `statuses` | object | The number of mutants of each status, named as in the report; `?` for a missing or empty status |
| `mutators` | object | The number of mutants of each mutator |
| `files` | object | By path, the counters of each mutation target and each other mutated file under a source root, with `notes`, an array of texts |
| `classes` | object | The counters of each mutated class |
| `zones` | object or null | By zone, `standard` included, its counters, with `files`, the number of files. Null when the zones could not be judged |
| `zone_reasons` | array of strings | Why `zones` is null; else empty |
| `no_mutations` | array of strings | The mutation targets without a mutant |
| `not_covered` | array of strings | The mutation targets that have mutants, of which no test reaches any |
| `outside` | array of strings | The mutated files under a source root that are no mutation target |
| `unresolved` | object | By the name in the report, the counters and `notes` of each mutated file under no source root, which is neither in `files` nor in `outside` |
| `versions` | object | The tool versions that the profile asks for, by key; `unknown` for one that was not found |

When the report is missing or cannot be read, only `outcome` (`error`) and `thresholds` are there. The outcome is also `error`, with every key, when a mutated file is not in the list of targets or when no mutant is covered.

Counters are `total`, `no_coverage`, `detected`, `killed`, `survived`, `covered` (`total` less `no_coverage`), `strength` (`detected` over `covered`, null when that is 0) and `score` (`detected` over `total`, null when that is 0).

### `coverage-diff`

| Key | Type | Meaning |
|---|---|---|
| `outcome` | string | `pass`, `warn`, `not-comparable` or `error`. With `error` there is no other key |
| `totals` | object | For `before` and `after`, the pairs `line` and `branch`, each `[missed, covered]` |
| `files` | array | The comparable files whose covered lines or branches changed, critical ones first |
| `warned` | array of strings | The critical files that lost coverage beyond the tolerance |
| `info` | array of strings | The other files that lost coverage |
| `not_comparable` | array | `{"path", "unresolved", "reason"}` of each file that has other code in the two reports, or is in one of them only |
| `empty` | array of strings | Which of `before` and `after` is a report without a source file |
| `junit` | object or null | The test cases of the two runs: the numbers `before` and `after`, and the names `removed` and `added`. Null without `--junit-before` and `--junit-after` |

Each of `files` has: `path`; `unresolved`, true when the file is under no source root and `path` is its name in the report; `zone`, which is `unknown` for a file that the policy does not classify; `critical`, also true for such a file; `lines` and `branches`, pairs `[before, after]` of covered ones; `lost_lines` and `lost_branch_lines`, texts that name lines; `branch_loss`, the lost branches, summed over the lines that lost any; `loss`, whether anything was lost; and `warn`, whether the file is in `warned`.

### `mutation-diff`

| Key | Type | Meaning |
|---|---|---|
| `outcome` | string | `pass`, `known-variation` (every lost mutant is one that the profile lists and that has a killing test present in the run of `--junit-after`, which also passes), `warn`, `not-comparable` or `error`. With `error` there is no other key |
| `totals` | object | For `before` and `after`, the counters as in `mutation` |
| `files` | object | By path, `before` and `after` with the counters of each file whose `total`, `covered` or `detected` changed |
| `unresolved` | object | The same for files under no source root, by the name in the report |
| `lost` | array | The mutants detected before and not after |
| `gained` | array | `{"mutant", "status"}` of the mutants detected after and not before |
| `only_before` | array of strings | The mutants of the first report only |
| `only_after` | array of strings | The mutants of the second report only |
| `empty` | array of strings | Which of `before` and `after` is a report without a mutant |
| `known_variation_ambiguous` | array | The entries of `[[mutation.known_variation]]` that name more than one mutant and so excuse none: `class`, `method`, `line`, `mutator` and `matches`, the number of mutants |

Each of `lost` has: `mutant`; `status`, the pair of the statuses before and after; `killing_tests`, as the first report names them; `known_variation`, whether the profile excuses it, which needs a `killing_test_after` of `present`; and `killing_test_after`, which is `present`, `deleted`, `unresolved`, `no killing test recorded` or, without `--junit-after`, `not checked`.

## Flags

A flag says that a change may weaken the policy or the tests, or is only a note. A flag itself changes no verdict and no exit code. A section that makes a flag with the severity `weakening` also makes a warning, so its verdict is not `pass`.

| Key | Type | Meaning |
|---|---|---|
| `id` | string | The identity of the flag, unique in the document |
| `kind` | string | One of the kinds below |
| `severity` | string | `weakening` or `info`, fixed for each kind |
| `section` | string | The name of the section that made it |
| `path` | string or null | The file it is about. Null for a flag about no file, and for one about a profile outside the repository |
| `detail` | string | One line of text for a person |

The `id` is opaque. Compare it as a whole and never take it apart.

The flags are in the order of `sections`.

### Kinds

| Kind | Severity | Meaning |
|---|---|---|
| `critical-file-left-zone` | weakening | A file moved from a critical zone to the standard packages |
| `measurement-excluded` | weakening | A file that is still there is no longer classified, counted as a test file or counted by `loc` |
| `exemption-added` | weakening | A file has a coverage exemption that it did not have |
| `exemption-extended` | weakening | An exemption ends later |
| `zone-removed` | weakening | A critical zone is gone from the list of zones |
| `mutation-target-removed` | weakening | A file that is still classified is no longer a mutation target |
| `threshold-loosened` | weakening | A threshold or limit of the profile is less strict |
| `full-run-suite-removed` | weakening | The profile no longer names a suite that proves a full test run |
| `skip-pattern-removed` | weakening | A language of the profile lost a skip pattern |
| `section-removed` | weakening | `check.sections` lost a section |
| `known-variation-added` | weakening | The profile has a new entry of known variation, whether it matches a mutant or not |
| `tool-checksum-changed` | weakening | The pinned checksum of muster is gone, or differs while the version is the same or was removed |
| `policy-file-changed` | info | The profile or a policy file has changed lines |
| `mutation-target-added` | info | A file is a new mutation target |
| `threshold-tightened` | info | A threshold or limit of the profile is stricter |
| `zone-changed` | info | A file moved to another critical zone, or from the standard packages to one |
| `tool-version-changed` | info | The pinned version of muster changed, or the table `[tool]` was added or removed |
| `tool-version-skew` | info | The version that runs is not the one that the profile pins |
| `skip-marker` | weakening | The change adds a line to a test file that skips a test |
| `test-count-drop` | weakening | Fewer tests were executed than in the baseline |
| `skipped-rise` | weakening | More tests were skipped than in the baseline |
| `budget` | info | The change adds more test lines than the test budget allows, justified or not |

`test-count-drop` and `skipped-rise` need `--baseline`, and `tool-version-skew` needs neither option. Every other kind needs `--base`.

## A result as the baseline of a later run

`tests` and `check` take the document of an earlier run with `--baseline FILE`. muster reads only these fields of it:

- `schema_version`, which must be 1, and `tool.name`, which must be `muster`;
- `commit`, a string or null, which is copied to `data.baseline.commit`;
- of the one section with the name `tests`, `data.executed` and `data.skipped`, which must be integers and not null.

So the document must come from `tests` or from a `check` that ran the section `tests`. Its exit code and its verdicts do not matter. A file that does not fit is an input error of the section `tests`, which still reports its own totals. A value of only digits is a count, so give a file with such a name as `./123`.

Keep the file of the baseline and the one of `--json-out` apart: muster refuses to overwrite its own baseline, with exit code 2.

## Compatibility

`schema_version` stays 1 as long as a program that follows this page keeps working. Inside version 1 there are only additions: new keys, sections, commands, kinds of errors and kinds of flags. A key is not removed or renamed, and its type and meaning stay.

- Ignore keys, sections and kinds of flags that you do not know.
- The values of `verdict`, `severity`, `tool.name` and `exit_code` are fixed in version 1.
- The texts in `verdict_text`, `violations`, `errors`, `error.message`, `detail`, `reasons`, `reason` and `notes` are for people, and their wording can change in any release. Do not parse them.
