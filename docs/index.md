# checkOwners

checkOwners infers who knows each part of a repository from its git history, then compares that with the CODEOWNERS file you committed. The repository is [smusali/checkowners](https://github.com/smusali/checkowners).

It reads git locally and sends nothing anywhere without a token. `--offline` opens no network connection.

## A five-minute audit

Git 2.23.0 or newer is required, and the clone needs full history. Install and the CI snippet are in the [README](https://github.com/smusali/checkowners/blob/main/README.md).

```bash
pip install checkowners
checkowners audit
```

`uvx checkowners audit` runs the same thing without installing. A bare `checkowners` runs `audit`, and the exit codes are in [Exit codes](USAGE.md#exit-codes). Action inputs, outputs, and permissions are in [GitHub Actions](USAGE.md#github-actions).

## Write CODEOWNERS

```bash
checkowners generate
```

The command fills the generated block and leaves a manual block alone. Where to go next:

- [Usage](USAGE.md) for every command, every config key, and CI.
- [Methodology](METHODOLOGY.md) for the signals, the formulas, and the limits.
- [Privacy](PRIVACY.md) for what is read, stored, and sent.
- [FAQ](FAQ.md) for tokens, teams, identity, and troubleshooting.
- [Examples](https://github.com/smusali/checkowners/blob/main/examples/README.md) for sample configs.
