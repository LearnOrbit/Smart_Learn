"""AI generation service package.

Public surface (used by ai_generator_routes.py and main.py):

    from backend.services.ai import (
        AIProvider,              # protocol
        OpenAICompatProvider,    # concrete (default)
        GeminiProvider,          # concrete (optional)
        get_provider,            # factory: returns the configured provider
        AIAuthError, AIRateLimitError, AITimeoutError,
        AIValidationError, AIUnknownError,
    )

The factory is environment-driven:

    AI_PROVIDER=openai-compat  -> OpenAICompatProvider (DEFAULT)
                                   Any OpenAI-compatible endpoint via
                                   LLM_BASE_URL / LLM_MODEL / LLM_API_KEY /
                                   LLM_TIMEOUT_SECONDS.  Stdlib-only: no
                                   paid or closed-source SDK required.
    AI_PROVIDER=gemini         -> GeminiProvider (optional; needs the
                                   google-genai package installed)
    AI_PROVIDER=mock           -> MockProvider   (no network, useful in tests)

Local/offline fallbacks (the hand-written study-material, flashcards and
chatbot responses in main.py, plus MockProvider) are untouched: routes
that wrap provider calls in try/except keep falling back to them when the
provider is unconfigured or fails.
"""
from .aiProvider import (
    AIProvider,
    AIAuthError,
    AIRateLimitError,
    AITimeoutError,
    AIValidationError,
    AIUnknownError,
)
from .geminiProvider import GeminiProvider, MockProvider
from .openaiCompatProvider import OpenAICompatProvider

# The default provider: any OpenAI-compatible endpoint, no SDK dependency.
DEFAULT_PROVIDER = "openai-compat"


def get_provider() -> AIProvider:
    """Return the provider selected by the AI_PROVIDER env var.

    Defaults to :class:`OpenAICompatProvider`.  Raises AIUnknownError if
    the configured provider name is unknown — caller should turn that into
    a friendly 500, never a stack trace.
    """
    import os
    name = (os.environ.get("AI_PROVIDER") or DEFAULT_PROVIDER).lower().strip()
    if name in ("openai-compat", "openai_compat", "openai", "llm", ""):
        return OpenAICompatProvider()
    if name == "gemini":
        return GeminiProvider()
    if name == "mock":
        return MockProvider()
    raise AIUnknownError(f"Unknown AI_PROVIDER '{name}'.")


__all__ = [
    "AIProvider",
    "OpenAICompatProvider",
    "GeminiProvider",
    "MockProvider",
    "DEFAULT_PROVIDER",
    "get_provider",
    "AIAuthError",
    "AIRateLimitError",
    "AITimeoutError",
    "AIValidationError",
    "AIUnknownError",
]
