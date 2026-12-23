# Contributing

## Setup

```bash
git clone https://github.com/phungmanhcuong/postgres-simulator
cd postgres-simulator
python -m venv .venv && . .venv/bin/activate
pip install -e ".[test]" ruff
pytest -q && ruff check .
```

The tests need no server: the answers of real PostgreSQL are fixtures in `tests/fixtures/real`.

## Rules

- **Real PostgreSQL decides.** A behaviour goes in with a scenario in `tests/fixtures/scenarios` and its recording from
  PostgreSQL 16 in `tests/fixtures/real`. Do not write an answer from the documentation or from memory.
- **Held-out files stay held out.** `holdout_*.json` was scored once; do not change the engine to make it pass and
  call the result the same measurement. A fix for something it found goes in with a new scenario file.
- **Tests are stories.** Each test tells what a user can rely on, with mockkit's `story` fixture: a one-line docstring, then
  Given, When and Then. After a change write the document again: `pytest --mockkit-stories=docs/stories.md`.
- **Say what is not covered.** New gaps go into `docs/limits.md`; unsupported input raises `NotSimulated`.
- `docs/comparison.md` and the score block of the README are generated: `python tools/gen_docs.py`.
- One commit per change, in the imperative, no generated noise.
