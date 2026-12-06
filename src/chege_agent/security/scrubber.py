import re
from typing import Any

# Regular expressions for common secret signatures (SEC-08)
SECRET_PATTERNS = [
    # AWS Access Key ID
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    # GitHub Personal Access Token
    (re.compile(r"\bghp_[a-zA-Z0-9]{36}\b"), "[REDACTED_GITHUB_PAT]"),
    (re.compile(r"\bgithub_pat_[a-zA-Z0-9_]{82}\b"), "[REDACTED_GITHUB_TOKEN]"),
    # OpenAI / Anthropic / OpenRouter style API keys
    (re.compile(r"\bsk-[a-zA-Z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    # Google / Gemini API keys
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b"), "[REDACTED_GOOGLE_KEY]"),
    # Groq API keys
    (re.compile(r"\bgsk_[a-zA-Z0-9]{20,}\b"), "[REDACTED_GROQ_KEY]"),
    # xAI / Grok API keys
    (re.compile(r"\bxai-[a-zA-Z0-9]{20,}\b"), "[REDACTED_XAI_KEY]"),
    # Hugging Face tokens
    (re.compile(r"\bhf_[a-zA-Z0-9]{20,}\b"), "[REDACTED_HF_TOKEN]"),
    # Perplexity API keys
    (re.compile(r"\bpplx-[a-zA-Z0-9]{20,}\b"), "[REDACTED_PPLX_KEY]"),
    # Slack Tokens
    (re.compile(r"\bxox[baprs]-[0-9a-zA-Z]{10,48}\b"), "[REDACTED_SLACK_TOKEN]"),
    # Private Key blocks
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Generic bearer tokens / basic auth in headers
    (
        re.compile(r"(?i)\bBearer\s+[a-zA-Z0-9_\-\.]{20,}\b"),
        "Bearer [REDACTED_BEARER_TOKEN]",
    ),
    # URI credentials (e.g., postgresql+psycopg://user:password@host/db)
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/@\s]+:)([^@\s]+)(@)"),
        r"\1[REDACTED_PASSWORD]\3",
    ),
    # Generic .env / config secret assignments (KEY_NAME=value)
    (
        re.compile(
            r"(?im)^(\s*(?:export\s+)?[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY)\s*=\s*)(['\"]?)([^\s'\"#]{6,})(\2)"
        ),
        r"\1\2[REDACTED_SECRET]\4",
    ),
]


def scrub_secrets(text: str) -> str:
    """
    Scan and redact sensitive tokens and credentials from strings before
    logging, emitting events, or returning them to the model context.
    """
    if not text:
        return ""

    scrubbed = text
    for pattern, replacement in SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def scrub_object(value: Any) -> Any:
    """Recursively scrub secrets inside nested dicts, lists, and strings."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {k: scrub_object(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_object(v) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub_object(v) for v in value)
    return value
