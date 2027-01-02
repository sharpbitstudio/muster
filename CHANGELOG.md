# Changelog

What each release of muster brings to its users, the newest first.

## 0.1.0 - 2027-01-02

The first release. muster reads the reports of a test run and checks them against the [testing policy](POLICY.md).

- **Policy:** every source file is in a critical zone or in a standard package, as [the profile](docs/config.md) and its policy files say. With `--base`, changes that weaken the policy are flagged.
- **Coverage** from JaCoCo XML: a floor for all code in the report and a threshold for the changed lines of the critical files in it.
- **Test results** from JUnit XML: the duration of the run, fewer executed tests than before, and added skip markers.
- **Mutants** from PIT XML: the test strength of the files that the profile lists. [docs/adapters.md](docs/adapters.md) describes all reports.
- **Lines of code:** the ratio of test code to production code, and a budget for the test lines that a change adds.
- **Comparing two runs:** `coverage-diff` and `mutation-diff` show what a removal of tests has cost.
- **Warnings first:** a violation fails the build only when you [make its section strict](docs/exit-codes.md#the-options-that-change-the-exit-code).
- **Results** as annotations, as a Markdown summary and as [JSON with a schema](docs/json.md).
- **Three ways to run it:** the GitHub Action, a bootstrap script in your repository, or the archive `muster.pyz`. [docs/running.md](docs/running.md) describes them.

### Known limitations

Changes of the policy:

- Some keys of the profile have no flag of their own, such as `duration.source` and the extensions of a language. A change of one can weaken the policy and shows only as the note that the profile changed.
- A renamed file counts as a new file when less than half of its content stayed the same, or when one change renames more than about 1000 files. If it also left a critical zone, no flag says so. A moved file that git does not track yet is recognised only when its content is unchanged.
- A critical zone that gets another number is flagged as removed.

Tests and lines of code:

- Skip markers are found in the raw text. One in a comment or in a string is flagged too, and so is an old one when its file was moved or its line was indented anew.
- The test budget counts raw lines, with blank lines and comments, and every line of a moved test file counts as added. So a change that only moves tests can be over the budget.
- `loc` reads every file as UTF-8. In a UTF-16 file, blank lines and comments count as code.

Reports:

- Not everything that is out of date is noticed: [an edit of a source file after the tests, an old PIT report](docs/adapters.md#the-snapshot-and-the-freshness-checks), and a JUnit file that an earlier run left behind, for `tests` and for [`junit-span`](docs/adapters.md#junit-span).
- When the JUnit results show a test by a display name, `mutation-diff` looks for it in the test sources, and it can read only Java there. A known variation whose killing test is in another language then counts as a lost mutant.
- `mutation-diff` takes the tests that killed a mutant from `<killingTest>` only, not from the full mutation matrix of PIT.

Output files:

- An output file that is a hard link to a source file or to a JUnit file is not noticed, and muster can write into that file.
- Without a usable `muster.toml`, `--json-out` replaces any file that it names, [a source file too](docs/json.md#how-to-get-it).
- When the profile cannot be used, the summary that an earlier run wrote to `output.dir` stays as it was, for `check` with its old final line. The exit code and the messages are those of the new run.

The bootstrap:

- It reads the command line on its own, and [two odd forms of it](docs/running.md#limits) differently from muster.
