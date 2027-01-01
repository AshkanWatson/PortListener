# Contributing to PortListener

Contributions are welcome. Please keep the project lightweight, secure, and testable.

## Development workflow

1. Fork and clone the repository.
2. Create a virtual environment: `python3 -m venv .venv && source .venv/bin/activate`.
3. Install dev dependencies: `pip install -e ".[dev]"`.
4. Make focused changes with type hints and docstrings.
5. Run checks before submitting:

```bash
pytest -q
ruff check portlistener scripts tests
bandit -r portlistener scripts/generate_sudoers.py -q
```

6. Open a pull request describing the motivation, behavior change, and test coverage.

## Ground rules

- Never execute commands from monitoring responses or accept shell strings as recovery commands.
- Never weaken reboot safeguards or sudoers allowlists.
- Every new configuration option must be validated in `portlistener/config.py` and documented in `README.md` / `config/example.yaml`.
- Every new recovery or network behavior must have automated tests using mocks or ephemeral local servers; tests must never reboot or run destructive commands.
- Avoid heavyweight dependencies; prefer the Python standard library.

## Reporting security issues

Please report vulnerabilities privately to the maintainer rather than in a public issue.
Include reproduction steps, affected version, and impact.

## License

By contributing you agree that your contributions are released under the MIT License
(see `LICENSE`).
