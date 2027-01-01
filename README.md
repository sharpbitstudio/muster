# muster

It doesn't run tests. After a test run it reads the reports any stack produces (coverage, test results, mutants) and checks them against the repo's policy: critical zones covered thoroughly, the suite inside its time budget, and test code growing in proportion to production code rather than past it. It reports the result in the CI summary, as a warning or, in strict mode, as a failed build, and flags every change to the policy itself so it is visible at merge time, whichever agent made it.

## Status

0.1.0 is the first release; [CHANGELOG.md](CHANGELOG.md) lists what it has and its known limitations. Before 1.0, a release may still change the format of [the profile](docs/config.md), and of the JSON result as [its compatibility rules](docs/json.md#compatibility) say.

## What it reads

| Report | Format |
|---|---|
| Coverage | JaCoCo XML |
| Mutants | PIT `mutations.xml` |
| Test results | JUnit XML |

The repository describes itself in a `muster.toml` profile: source roots, zones, thresholds and report paths. muster needs Python 3.11 or newer and no packages, and git to compare a change with its base.

## Ways to run it

1. **[GitHub Action](docs/running.md#the-github-action).** Pin an exact release tag; release tags are immutable, and Dependabot can bump the pin:

   ```yaml
   - uses: sharpbitstudio/muster@v0.1.0
   ```

   There is no moving major tag before 1.0. The Action runs its own source and uses the Python already on the runner.

2. **[Bootstrap script](docs/running.md#the-bootstrap).** A small standard-library script committed to your repository reads the pinned version and SHA-256 from `muster.toml`, downloads that release into a per-user cache, verifies the SHA-256 on every run and then runs it. No setting skips the checksum:

   ```sh
   python -I tools/muster.py check --base origin/main
   ```

3. **[Archive](docs/running.md#the-archive-by-hand).** Each release carries the whole tool as one file, `muster.pyz`. Download it, verify it as described there, and run it:

   ```sh
   python3 -I muster.pyz check --base origin/main
   ```

## Documentation

- [POLICY.md](POLICY.md): the testing policy muster checks.
- [docs/running.md](docs/running.md): the three ways to run muster, how to verify a release, and what to trust.
- [docs/config.md](docs/config.md): the profile and the policy files.
- [docs/adapters.md](docs/adapters.md): the reports muster reads, and the snapshot.
- [docs/exit-codes.md](docs/exit-codes.md): the exit codes, and what makes a run fail.
- [docs/json.md](docs/json.md): the JSON result, with its schema in [schema/report-v1.json](schema/report-v1.json).
- [CHANGELOG.md](CHANGELOG.md): the releases and their known limitations.
- [AGENTS.md](AGENTS.md): how to change this repository; [docs/ci-secret-scan.md](docs/ci-secret-scan.md) describes its secret scan.

## License

Apache License 2.0. See [LICENSE](LICENSE).
