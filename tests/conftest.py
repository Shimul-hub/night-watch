import os

# Unit tests must never call a real LLM provider (numbered key variables included).
for _k in list(os.environ):
    if _k.startswith(("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "CEREBRAS_API_KEY")):
        del os.environ[_k]
for _k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "CEREBRAS_API_KEY"):
    os.environ[_k] = ""
