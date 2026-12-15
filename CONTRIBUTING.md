# Contributing to jvm-vpa-recommender

Thanks for helping. This is a young, experimental project, so there is a lot of room for
useful contributions, and not only code.

## Ways to help

- **Try it and tell us what happened.** The most valuable thing right now is evidence from other
  setups: other VPA versions, other collectors (ZGC, Shenandoah, Parallel), real clusters, other
  heap/non-heap ratios. Open an issue with your configuration, the decision logs
  (`event: container_decision`) and what you expected.
- **Report bugs** and surprising decisions. The logs carry the inputs, thresholds and reasons of
  every decision, so a log excerpt usually makes a bug reproducible.
- **Improve the docs**: anything that confused you while installing or configuring is a doc bug.
- **Pick up an issue.** Good starting points: a CFS-throttling signal for CPU, a smaller
  recommender image, a policy for restarts during scale-down, more e2e scenarios. Comment on the
  issue before starting something large so we can agree on the approach.

Please do **not** open public issues for security problems. Use the repository's private
vulnerability reporting (the *Security* tab) instead.

## Development setup

You need Python 3.11+. The unit tests need nothing else.

```sh
python3.11 -m venv recommender/.venv
recommender/.venv/bin/pip install -e 'recommender[dev]'
```

The project's checks are [pre-commit](https://pre-commit.com) hooks, defined in
`.pre-commit-config.yaml`: ruff (lint and format), the unit tests, shellcheck for the lab scripts,
and actionlint and zizmor for the workflows. Install them once and they run on every commit:

```sh
pip install pre-commit        # or: pipx install pre-commit / brew install pre-commit
pre-commit install
pre-commit run --all-files    # run everything by hand
```

CI runs the very same hooks (`.github/workflows/ci.yml`), on Python 3.11 and 3.12, so a green local
run means a green pull request. To iterate on the tests alone:
`recommender/.venv/bin/pytest recommender/tests`. Ruff is configured in `recommender/pyproject.toml`
(line length 100). The pytest hook expects `recommender/.venv` to exist, as created above.

## How we write code

- **Test first.** Write the test, run it and watch it fail *for the right reason*, write the
  minimum code to pass, then refactor with the tests green. A pull request that changes behaviour
  without a test that would have failed before the change will be asked for one.
- **Keep the engine pure.** `engine.decide()` takes signals and returns a decision: no I/O, no
  clock, no globals. All I/O lives in the small clients behind the protocols in `ports.py`, which
  tests replace with fakes.
- **English only**: code, comments, docstrings, log messages, metric names and help text, docs and
  commit messages.
- **Licence header.** Every source file starts with
  `SPDX-License-Identifier: AGPL-3.0-or-later` in the comment syntax of the language.
- **Observability is part of the feature.** A new decision path needs a `Reason`, a log field
  that explains it and, when useful, a metric. The goal is to answer "why did it do that?" from
  the logs alone.
- **The decision rules are documented in the docstring of
  [`engine.py`](recommender/src/jvm_vpa_recommender/engine.py).** If you change them, update the
  docstring in the same pull request. The measurements behind the thresholds and the PromQL are in
  [`hacking/docs/`](hacking/docs/); add yours there when you settle a question with an experiment.

## Running the end-to-end lab

Changes to the engine, the loop or the PromQL should also be checked against a real VPA. The lab
creates a local kind cluster with Prometheus, the VPA, a demo Spring Boot app and nine scenarios
that load it and assert what the recommender and the VPA do. Everything is under
[`hacking/`](hacking/README.md):

```sh
make -C hacking cluster-up infra-up
make -C hacking app-build app-deploy recommender-build recommender-deploy
make -C hacking lab-tune
make -C hacking e2e ARGS="S2"        # one scenario; plain `make -C hacking e2e` runs all nine (about three hours)
```

You do not need to run all nine for every change; run the ones that exercise what you touched
and say which in the pull request. If you cannot run the lab, say so and a maintainer will.

**Safety rule:** the lab must never touch your other clusters. Every script goes through
`hacking/kctl.sh`, which pins a repo-local kubeconfig and the `kind-vpa-lab` context. Do not add
a bare `kubectl` call to a script.

## Container images and CI

Besides `ci.yml` (the pre-commit hooks), the images are built by `.github/workflows/images.yml`,
only for what changed:
`recommender/**` rebuilds the recommender image, `hacking/app/**` the demo app image. Pushes to
`main` publish to `ghcr.io`; pull requests build without pushing.

**Everything third-party is pinned**, and it must stay that way:

- GitHub Actions by full commit SHA, with the version in a trailing comment
  (`uses: owner/action@<40-hex> # v1.2.3`).
- Container images (`FROM` lines, manifests, and the images the Docker actions pull) by digest,
  keeping the tag in front for readability (`python:3.12-slim@sha256:...`).
- Never use `pull_request_target`, never interpolate `${{ ... }}` directly into a `run:` script
  (pass it through `env:`), and give each job only the `permissions` it needs.

Dependabot proposes the bumps; the pre-commit hooks pinned in `.pre-commit-config.yaml` follow the
same rule. `pre-commit run --all-files` runs actionlint and zizmor (`--pedantic`) on every workflow,
so an unpinned action or an unsafe `${{ }}` fails before it reaches review.

## Pull requests

- Keep them small and focused: one behaviour change or one fix per pull request.
- Use a descriptive title in the style of the history (`feat(engine): ...`, `fix(clients): ...`,
  `docs: ...`, `test: ...`) and explain *why* in the description, not only what.
- Include what you ran: `pre-commit run --all-files`, and which e2e scenarios if relevant.
- Be ready to adjust: reviews here are about keeping the decision logic predictable and the
  signals trustworthy.

## Licensing

The project is licensed under the [GNU AGPL-3.0](LICENSE). By submitting a contribution you
agree that it is licensed under the same terms, `AGPL-3.0-or-later`. There is no CLA.
