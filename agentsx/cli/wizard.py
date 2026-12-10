"""Interactive initialization wizard (`agentsx init`) for 30-second onboarding."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agentsx.tools.builtin.exec.shell import resolve_shell


@dataclass(frozen=True)
class ProviderPreset:
    """Quick-setup metadata for a supported LLM provider."""

    name: str
    default_model: str
    env_var: str
    needs_key: bool = True


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "openai": ProviderPreset("openai", "gpt-4o", "AGENTSX_OPENAI_API_KEY"),
    "anthropic": ProviderPreset(
        "anthropic",
        "claude-sonnet-4-20250514",
        "AGENTSX_ANTHROPIC_API_KEY",
    ),
    "deepseek": ProviderPreset("deepseek", "deepseek-chat", "AGENTSX_DEEPSEEK_API_KEY"),
    "qwen": ProviderPreset("qwen", "qwen-plus", "AGENTSX_QWEN_API_KEY"),
    "gemini": ProviderPreset("gemini", "gemini-2.5-flash", "AGENTSX_GEMINI_API_KEY"),
    "ollama": ProviderPreset("ollama", "llama3", "", needs_key=False),
}


def upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Insert or update key=value pairs in an existing or new .env file."""
    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        key, _, _ = stripped.partition("=")
        clean_key = key.strip()
        if clean_key in remaining:
            new_lines.append(f"{clean_key}={remaining.pop(clean_key)}")
        else:
            new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def run_init_wizard(
    workspace: Path | None = None,
    *,
    env_path: Path | None = None,
    prompt_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> Path:
    """Run an interactive setup wizard generating .env and optional AGENTS.md.

    Args:
        workspace: Target project workspace (defaults to ``Path.cwd()``).
        env_path: Target ``.env`` path (defaults to ``workspace / ".env"``).
        prompt_fn: Input prompt callable (injectable for testing).
        output_fn: Output display callable (injectable for testing).

    Returns:
        Path to the written ``.env`` file.
    """
    ws = (workspace or Path.cwd()).resolve()
    target_env = env_path or (ws / ".env")

    output_fn("AgentsX Setup Wizard")
    output_fn("Supported providers: " + ", ".join(PROVIDER_PRESETS))
    raw_provider = prompt_fn("Provider [openai]: ").strip().lower() or "openai"
    preset = PROVIDER_PRESETS.get(raw_provider, PROVIDER_PRESETS["openai"])

    model = (
        prompt_fn(f"Default model [{preset.default_model}]: ").strip()
        or preset.default_model
    )

    updates: dict[str, str] = {
        "AGENTSX_MODEL_NAME": model,
        "AGENTSX_POLICY_DEFAULT": "prompt",
    }

    if preset.needs_key and preset.env_var:
        api_key = prompt_fn(f"{preset.env_var} (leave blank to skip): ").strip()
        if api_key:
            updates[preset.env_var] = api_key

    upsert_env_file(target_env, updates)

    agents_md = ws / "AGENTS.md"
    if not agents_md.exists():
        create_md = (
            prompt_fn("Create starter AGENTS.md in workspace? [y/N]: ").strip().lower()
        )
        if create_md in ("y", "yes"):
            agents_md.write_text(
                "# Project Instructions\n\n"
                "- Follow repository coding conventions.\n"
                "- Run tests before declaring completion.\n",
                encoding="utf-8",
            )
            output_fn(f"Created {agents_md}")

    shell_exe, _ = resolve_shell()
    output_fn(f"Configuration saved to {target_env}")
    output_fn(f"Detected shell: {shell_exe}")
    output_fn("Next: run `agentsx doctor` or `agentsx chat`")
    return target_env
