import os

# Unit tests must never call a real LLM provider.
for _k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "CEREBRAS_API_KEY"):
    os.environ[_k] = ""
