# Exit codes

| Code | Meaning |
|---|---|
| 0 | The run is done and nothing it found has to fail the build. By default that includes violations and input errors: they are reported as warnings, but a time above `duration.error_s` as an `::error` annotation. |
| 1 | A violation in a strict section, or an input error in a strict section or with `--fail-on-error`. |
| 2 | The command line, the profile or the policy cannot be used, or a file cannot be written. No option changes this. |
| 3 | An error inside muster, or a stdout that cannot be written. No option changes this. |

`--help` exits with 0.

## The options that change the exit code

| Found in a section | By default | `--strict`, or `--strict-only` with this section | `--fail-on-error` |
|---|---|---|---|
| a violation | 0 | 1 | 0 |
| an input error, such as a report that cannot be read | 0 | 1 | 1 |
| no verdict in `coverage`, `coverage-diff` or `mutation-diff` | 0 | 1 | 0 |
| no verdict in any other section | 0 | 0 | 0 |
| a warning or a flag | 0 | 0 | 0 |

- `--strict` makes every section strict. `--strict-only policy,coverage` makes only the named ones strict; a name that does not run has no effect, and an unknown one is exit code 2. The two options cannot be combined.
- `--fail-on-error` can be combined with either of them.

What each section can find:

| Section | Violations | Input errors |
|---|---|---|
| `policy` | none; an invalid policy is exit code 2 | none |
| `coverage` | coverage below the floor, or changed critical lines below the delta threshold | the JaCoCo report, the snapshot or, with `coverage.full_run_suites`, a JUnit file cannot be read |
| `duration` | a time above `duration.error_s`, only when strict | the timing record, a JUnit file or the JaCoCo report cannot be read |
| `loc` | none | a file without a language, or one that cannot be read |
| `tests` | none | a JUnit file or the baseline cannot be used |
| `mutation` | test strength below `mutation.threshold` | the PIT report is missing or cannot be read, does not fit the mutation targets, or has no mutant that a test reaches |
| `coverage-diff` | a critical file lost a covered line or more than one covered branch | one of the files of the options is missing or cannot be read |
| `mutation-diff` | a lost mutant that does not pass as [known variation](config.md#mutation) | the same |

Except for `coverage-diff` and `mutation-diff`, a missing JaCoCo report and missing JUnit results are no input errors: at most the section has no verdict. [adapters.md](adapters.md) has the details for each report. Changes of the policy, a change over the test budget, fewer executed tests and added skip markers are only flagged, also when strict; the decision is made in review ([POLICY.md](../POLICY.md)). A changed critical file that the JaCoCo report does not have is [only a warning](config.md#coverage), also when strict.

## Exit code 2

- The command line: an unknown command or option, options that do not go together, an empty file name or ref.
- The profile, for every command but `version`: missing, not valid, or without a key that the command needs ([config.md](config.md)).
- The policy: a policy file is missing or breaks a rule, a source file is not classified, an exemption has expired. `policy`, `coverage`, `mutation`, `coverage-diff` and `check` check this; `duration`, `loc`, `tests` and `mutation-diff` do not read the policy files.
- The reports: a source file that is found under two folders of `source.roots`.
- The outputs: the file of `--json-out`, the summary, the snapshot or `--zones-out` cannot be written, or it is the profile, an input, another output, or a file under a source or a test folder. With `--base`, for `policy` and `check`, the profile at the merge base, its [policy files](config.md#the-policy-files) and its source and test folders count too while they are still there, but not the reports it names. On such a clash nothing is removed or written.

## A base that cannot be resolved

`--base REF` compares with the merge base of `REF` and `HEAD`. When git finds none, because the ref does not exist or the checkout is too shallow, the run goes on without the comparison:

| Section | What is left out | Exit code |
|---|---|---|
| `policy` | the changes of the policy, with a warning | 0, also when strict |
| `coverage` | the check of the changed lines, with a warning; the floor is still judged | 0, or 1 when strict |
| `loc` | the lines of the change and the test budget, with a note in the summary | 0, also when strict |
| `tests` | the added skip markers, with a warning | 0, also when strict |
| `duration`, `mutation` | nothing, they use no base | |

`--fail-on-error` changes none of this. So in CI, fetch the whole history, and make `coverage` strict if a missing base must not pass unnoticed. An empty ref, and one that starts with `-`, is exit code 2.

## How `check` combines its sections

An invalid policy ends the run with exit code 2 before any other section, whichever sections were chosen. Otherwise every section runs, also after one that failed: a key that only one section needs, or an error inside one section, does not stop the others. The exit code of the run is 3 when a section had an error inside muster, else 2 when a section could not run, else 1 when a section fails by the table above, else 0.

## stdout and stderr

- Text mode prints workflow annotations (`::warning ...`, `::error ...`) and one line for each section to stdout. `--format json` prints only the [JSON envelope](json.md) there.
- When stdout is missing or cannot be written, such as a pipe whose reader has gone, every command exits with 3, in place of any other code. The files of `--json-out` and of the summary are still written and report the error. So do not cut the output with a command that stops reading early, such as `head`. The one exception is the final line of `check`: when only that line cannot be written, the exit code stays.
- stderr gets the messages of exit codes 2 and 3. A stderr that is missing or cannot be written never changes the exit code.

## The final line of `check`

`check` ends with one line that says how the run ended: `muster: PASSED` on exit code 0, and `muster: FAILED` on any other. It is the last line of stdout in text mode, and the last paragraph of the summary in both modes, also when the summary [was cut](config.md#output).

`muster: PASSED` means that the exit code is 0, not that every section had a verdict. Without strict sections and without `--fail-on-error`, a run with warnings and input errors passes too.

There is no final line

- for any other command, and for `check --help`;
- on stdout with `--format json`; the envelope has `exit_code` and `verdict`;
- on stdout when stdout could not be written; the summary still has it;
- in the summary when only that line cannot be written there; the exit code stays;
- when the command line is so wrong that the command is not known, such as a misspelled `check`.

muster on a Python older than 3.11, the [bootstrap](running.md#the-bootstrap) and the [GitHub Action](running.md#the-github-action) print `muster: FAILED` too when they cannot start a `check` run. On a runner without any Python the Action does not.
