"""The conversational layer: model providers, context, and tools.

Reached only when the deterministic router has already declined. Everything in
here is on the slow path by construction — see `aipi5/main.py`, where the fast
path returns before any of this is imported into the turn.
"""


def create_client(cfg, api_key: str):
    """Build the configured conversation provider without importing both SDKs."""
    if cfg.provider == "anthropic":
        from .anthropic_client import AnthropicClient
        return AnthropicClient(cfg, api_key)
    if cfg.provider == "openai":
        from .client import OpenAIClient
        return OpenAIClient(cfg, api_key)
    raise ValueError(f"unsupported language model provider: {cfg.provider}")
