# Repository Guidelines

## Project Structure

The OpenShift cluster provisioner is in `cluster-provision/`; reusable SSH and `oc` helpers are in `shared/`. CI runtime and diagnostics helpers are in `ci/`; GPU operator setup and DRA workload tests are in `e2e/`. The root `Makefile` provides test and cluster lifecycle commands, while `Containerfile` defines the CI image. Start configuration changes from `cluster-config.yaml.example`. `test-dummy.sh` remains the placeholder `make test` entry point. Consult `context-anchor.md` for project context and current decisions, and update it when a change materially affects that context.

## Development and Common Commands

Set up a local Python environment with `python3 -m venv .venv`, activate it, then install dependencies using `python -m pip install -r requirements.txt`. Use `make help` to list targets. `make test` runs the placeholder shell test; it does not validate cluster behavior. For an active cluster with `KUBECONFIG` set, run `make cluster-operators` before every GPU e2e run, then use `make test-gpu` for the claimed workload and no-claim control. `make must-gather` collects diagnostics. To manage a configured cluster, use `make cluster-deploy CONFIG_FILE_PATH=cluster-config.yaml`, `make cluster-stop CONFIG_FILE_PATH=cluster-config.yaml`, or `make cluster-delete CONFIG_FILE_PATH=cluster-config.yaml` (removes the cluster).

## Coding Style

Use Python 3.10+ syntax, four spaces for indentation, `snake_case` for modules and identifiers, and type hints for public functions. Keep helpers focused and document non-obvious behavior with docstrings or comments. Match the existing YAML key style (`snake_case`). No formatter or linter is configured, so keep changes consistent with neighboring code.

## Testing

There is no automated Python unit-test suite or coverage threshold yet. `make test` runs only the placeholder flow. `make cluster-operators` installs the e2e prerequisites on the live Intel SNO; `make test-gpu` runs the claimed workload and no-claim control, then removes its temporary namespace on exit. Add focused unit tests with new Python behavior and wire them into `make test` when establishing a suite.

## Commits and Pull Requests

Recent commits use short, descriptive subjects, often starting with an imperative verb (for example, `Add Intel CI cluster provisioning`). Keep commit subjects concise and action-oriented. Pull requests should describe the change and its impact, list validation commands and results, and call out configuration or operational changes. Include screenshots only when a change affects rendered output.

## Improvement Notes

Use `final_improvements.txt` to collect small caveats, edge cases, and deferred improvements. When the user points out an item to add, update only `final_improvements.txt`; do not make other codebase changes as part of that request. When the user later asks to explore the notes, review them together and make suggested project changes only within the scope the user requests.

## Configuration and Secrets

Copy `cluster-config.yaml.example` to the ignored local `cluster-config.yaml` and supply machine-specific values there. Never commit pull secrets, SSH private keys, passphrases, or kubeadmin credentials; use environment variables or protected runtime secrets for sensitive values. The job helper accepts separate `INTEL_CI_SSH_KEY_PATH` and `INTEL_CI_PULL_SECRET_PATH` values, falling back to `/var/run/intel-ci/b70_BMG_key` and `/var/run/intel-ci/pull-secret`; it stages the private key in a temporary directory and derives its `.pub` file.
