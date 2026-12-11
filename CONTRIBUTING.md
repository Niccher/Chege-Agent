# Contributing to Chege Agent

Thank you for your interest in contributing to Chege Agent! This is an active, work-in-progress hobby project built to scale cleanly, and fellow coders of all experience levels are very welcome to help improve it.

## Branching Model

- **`main`** — stable release branch.
- **`dev`** — active staging & integration branch.

Please create your feature or bugfix branch from `dev` and open your Pull/Merge Request targeting **`dev`**. Maintainers will merge `dev` into `main` once changes are verified.

## Local Development Setup

```bash
git clone https://github.com/Niccher/Chege-Agent.git
cd Chege-Agent

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Run the development server:

```bash
chege-agent serve --sandbox local --reload
```

## Running Tests & Checks

Before opening a pull request, make sure all checks pass:

```bash
pytest -v
ruff check src tests
bash -n scripts/deploy.sh scripts/llamacpp.sh
```

Or use the shortcuts in `Makefile`:

```bash
make test
make lint
```

## Pull Request Guidelines

- Keep pull requests focused on a single bug fix or feature.
- Add unit or integration tests in `tests/` for new behavior or bug fixes.
- Update `docs/` and `README.md` if you change routes, environment variables, or deployment flags.
- Never commit `.env`, `data/`, `logs/`, `workdir/`, or any API tokens.
- Use Conventional Commits (e.g., `feat(agent): ...`, `fix(sandbox): ...`, `docs: ...`).
