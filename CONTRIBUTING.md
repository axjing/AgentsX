# Contributing to AgentsX

Thank you for helping build the open deterministic test, replay, and supply-chain security harness for AI agents.

## Three 10-Minute Contribution Tracks

You do not need to learn the full agent loop to make a high-impact contribution:

1. **Add or Update Model Providers & Pricing (`agentsx/provider/data/catalog.toml`)**
   - Add OpenAI-compatible endpoints, context windows, and per-1M token pricing (`input_per_1m`, `cached_per_1m`, `output_per_1m`) purely in TOML.
   - Verify with `uv run python -m pytest tests/test_catalog.py -v`.

2. **Contribute Supply-Chain Security Audit Rules (`agentsx/security/auditor.py`)**
   - Add rules for `SKILL.md` prompt injection patterns, obfuscated scripts, unsafe AST calls in `.py` skills, or risky `mcp.json` configurations.
   - Include a targeted unit test in `tests/` verifying both positive detection and zero false positives.

3. **Add Behavioral Assertions or Eval Suites (`agentsx/testing/`, `agentsx/eval/`)**
   - Contribute reusable trace assertions in `agentsx/testing/assertions.py` or domain-specific `eval_suite.json` / Cassette fixtures.

## Development Setup

```bash
uv sync --extra dev
```

## Mandatory Validation Before Opening a PR

All pull requests must pass formatting, linting, strict type checking, and tests:

```bash
uv run ruff format --check agentsx/ tests/
uv run ruff check agentsx/ tests/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
```

Coding conventions are enforced strictly via [AGENTS.md](AGENTS.md) (Python 3.10+, 88-char line length, Google-style docstrings, native generics, no wildcard or inline imports).

## License

By contributing to AgentsX, you agree that your contributions will be licensed under the **Apache License 2.0** ([LICENSE](LICENSE)).
