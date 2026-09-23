from enum import Enum


class ProviderType(str, Enum):
    """Provider type enumeration."""

    KIRO_CLI = "kiro_cli"
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    KIMI_CLI = "kimi_cli"
    QWEN_CLI = "qwen_cli"
    COPILOT_CLI = "copilot_cli"
    OPENCODE_CLI = "opencode_cli"
    HERMES = "hermes"
    CURSOR_CLI = "cursor_cli"
    ANTIGRAVITY_CLI = "antigravity_cli"
    OMP = "omp"
    GROK_CLI = "grok_cli"
    MINIMAX_CODE = "mcode"
    VIBE = "vibe"
    DEVIN_CLI = "devin_cli"
    # Credentials-free mock provider for tests/CI (no real CLI binary).
    MOCK_CLI = "mock_cli"
