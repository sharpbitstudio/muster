# Contributing

This is the entry point for anyone who changes this repository, whether a person or a coding agent.

muster reads test reports after a test run and checks them against a testing policy ([POLICY.md](POLICY.md)). [CHANGELOG.md](CHANGELOG.md) lists the releases.

## Code

- Python 3.11 or newer, standard library only. No third-party packages, at runtime or in tests.
- Code runs on Linux and Windows.
- Text files are plain ASCII with LF line endings.

## Tests

```sh
python -m unittest discover -s tests -t . -v
```

The tests under `tests/` cover the tool in `src/muster/`, `bootstrap/muster.py`, `action.yml`, `action/main.py`, `tools/hygiene.py`, `tools/build_pyz.py`, `tools/object_streams.py`, `tools/check_release.py` and, of `.github/workflows/release.yml`, the permissions and that no script holds an expression; they import `muster` from `src/` without an install. `tests/test_docs.py` compares the documents with the code: the keys, the defaults and the whole example of `docs/config.md`, the inputs and their commands in `docs/running.md`, and every relative link of `README.md`, `POLICY.md`, `AGENTS.md`, `CHANGELOG.md` and `docs/`. `tests/test_json_docs.py` checks the JSON of every command against `schema/report-v1.json` and the tables of `docs/json.md`.

`tests/test_package.py` runs muster end to end in child processes. `MUSTER_UNDER_TEST` names what they run, a folder or an archive, relative to the repository root; the default is `src`. To test the archive as it is released, build it and set the variable:

```sh
python tools/build_pyz.py
MUSTER_UNDER_TEST=dist/muster.pyz python -m unittest tests.test_package
```

Fixtures are synthetic; never copy names, reports or paths from another project. A report fixture names no real host or user: a JUnit `hostname` is `localhost` or empty, a JaCoCo `sessioninfo` id is `localhost-` followed by hex digits, and no fixture has a `user.name` property; hygiene checks these three.

Synthetic absolute paths in tests and fixtures use a POSIX root whose first folder has more than one letter (for example `/work/src/...`); a test that needs a Windows drive or device path builds it at run time, since hygiene treats any drive or device path in the repository as a local one.

Synthetic globs and relative paths also use folders whose names have more than one letter, since hygiene reads a one-letter folder after a slash as a Git Bash drive path.

## Own policy

muster checks what it ships, every Python file under `src/`, `bootstrap/` and `action/`, with its own profile, `muster.toml`, and the lists in `policy/`. The check fails for a new package or folder under `src/`, or a new file under `bootstrap/` or `action/`, that no list covers: add it to `policy/critical.txt` or `policy/standard.txt` in the same change. A new module in `src/muster/` is standard, through `src/muster/*` in `policy/standard.txt`, unless it is added to a zone of `policy/critical.txt` by hand; that is done for code where a defect lets an invalid policy pass or breaks the contract with callers (the entry point, the bootstrap, the GitHub Action, exit codes, the profile schema, the JSON envelope). Check it before committing:

```sh
python -I src policy
```

muster also counts its own lines of code with `loc`, over the Python files under `src/`, `bootstrap/`, `action/` and `tests/`, with the language that the `[[language]]` table of `muster.toml` defines for them. A file it cannot count fails the check, so a new file type under one of them that the include globs take needs a language in `muster.toml`:

```sh
python -I src loc --fail-on-error
```

muster also runs its own `check`, with the sections that `[check] sections` of `muster.toml` lists, over the change against `main`. It reports the policy changes of the change (point 10 of POLICY.md) and the test budget of `loc`. muster's own budget is twice the default (point 7 of POLICY.md), since its tests are about twice the size of the code they cover. The check needs a current `origin/main` (`git fetch origin`):

```sh
python -I src check --base origin/main
```

## Bootstrap

`bootstrap/muster.py` is the script that other repositories copy as their `tools/muster.py`: it gets the release that the profile pins, checks its SHA-256 on every run and runs it. It must stay Python 3.8 syntax, and its scan of the command line is one of three copies, with those in `src/muster/cli.py` and `src/__main__.py`, that `test_scanners_read_what_argparse_reads` in `tests/test_cli.py` keeps equal.

## GitHub Action

`action.yml` lets a workflow of another repository run muster with `uses:`: it finds a Python on the runner and starts `action/main.py`, which turns the inputs into a command line and runs `src/` of the same checkout. `action/main.py` must stay Python 3.8 syntax.

## Archive

muster is released as one file, `muster.pyz`, pinned by its SHA-256. `python tools/build_pyz.py` writes it to `dist/`, with its digest in `muster.pyz.sha256`, and prints the digest. The same source gives the same bytes on every system and Python version, so the build takes nothing but names and content from the files. Under `src/` it accepts only regular `.py` files with ASCII names and LF line endings, and no links; anything else, `__pycache__` folders aside, fails the build.

## Release

The workflow `.github/workflows/release.yml` prepares a release as a draft; the owner publishes it.

Before the run, the owner:

1. merges a change that sets `__version__` in `src/muster/__init__.py` and adds the line `## X.Y.Z - YYYY-MM-DD` to `CHANGELOG.md`, and waits until `ci` has passed on `main`;
2. builds the archive from a clean checkout of that commit and compares its digest with the one in the summary of the job `pyz`;
3. starts the workflow on `main` with the version and that digest.

The job `build` refuses any other branch and a commit whose newest `ci` run on `main` did not pass. It runs the tests, builds the archive and compares it with the two inputs (`tools/check_release.py`). The job `draft` can write to the repository, so it runs no code of it. It checks the archive against the digest again, refuses a version that has a tag, a release or a draft, attests the archive, verifies the attestation, makes the draft with `muster.pyz`, `muster.pyz.sha256` and `muster.pyz.sigstore.json`, reads it back and looks once more that the tag does not exist.

The owner looks at the draft and publishes it, which makes the tag `vX.Y.Z` at the commit of the draft. GitHub keeps a tag that exists already and ignores that commit, so the owner runs this command before and after:

```sh
git ls-remote origin refs/tags/vX.Y.Z
```

It prints nothing right before publishing, and the commit of the draft after it.

The first change of `src/` after a release raises `__version__` to the next version with `.dev0`, such as `0.2.0.dev0`, so that no other source carries the number of a release.

The workflow never publishes a release, never makes or moves a tag and never deletes a release, a draft, a tag or a file of a release; a re-run replaces only the build artifact of its own run. After a run that failed or was cancelled:

- a draft can be left, also one without all its files. Delete it by hand: the next run refuses the version while it is there. A draft has no tag, so there is none to delete;
- an attestation stays, since it is public for ever. It does no harm: it is true for the same archive, and the next run makes its own.

The workflow cannot be tried without making an attestation. After a change, run its scripts against stand-ins of `gh` and `git`.

## Checks

CI runs four checks:

- **gitleaks**, on every push and every pull request: over every fetched ref, every object and the working tree. Every object is scanned through streams that `tools/object_streams.py` writes, after a self-test that the same scan finds three planted tokens; [docs/ci-secret-scan.md](docs/ci-secret-scan.md) describes them;
- **hygiene**, `python tools/hygiene.py`, on every push and every pull request: over the tree and over the commits of the change; run it locally before committing, and with `--range origin/main..HEAD` before pushing;
- **tests**, on every push and every pull request: the unit tests on Linux and Windows for each supported Python version from 3.11 on, and in the same jobs `python -I src policy`, `python -I src loc --fail-on-error` and `python -I src check --base origin/main` over muster's own profile, with the whole history checked out (`fetch-depth: 0`) for the merge base with `main`. Each of these jobs then builds the archive and runs `tests/test_package.py` over it, and the job `pyz` fails unless all ten combinations of system and Python version gave the same digest; its list of the combinations changes with the matrix. The job `smoke` runs the action of the checkout on Linux and Windows, with the Python of the runner, over a repository that `tests/smoke_repo.py` makes. The job `tests` passes only when every combination, `pyz` and `smoke` passed;
- **identity**, on pushes to branches other than `main` and on pull requests from branches of this repository: every commit must carry the project's commit identity.

## Identity

- Commits made inside this repository use the project's commit identity (the one the identity job in `.github/workflows/ci.yml` checks).
- Every commit in any pull request, forks included, must use a GitHub noreply email address for author and committer.

## Commits and pull requests

- Subject line in the imperative mood, at most 72 characters.
- A blank line, then a body that explains why the change is needed.
- Commit messages are plain ASCII without control characters and carry no email address other than a GitHub noreply address, sign-off lines included, except the one Dependabot adds.
- No `Co-authored-by` or other attribution trailers, and no "generated with" or "generated by" lines, in commit messages or pull request descriptions.
- A change over the test budget carries a `Test-Budget: <reason>` trailer in one of its commits (point 7 of POLICY.md). It is not an attribution trailer, so the rule above does not forbid it, and hygiene accepts it.
- No directive in a commit message that tells GitHub to skip CI.
- Pull requests follow the template: What, Why, How verified.

## No scanner suppression

The repository has no mechanism that silences a scanner:

- no `.gitleaksignore` file, anywhere;
- no inline gitleaks suppression markers;
- no edits to `.gitleaks.toml` or `.gitattributes`; both are pinned by hash.

If a scanner reports something, remove the finding from the change. Do not suppress it.
