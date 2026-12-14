"""Roteador dual-model — escolhe entre o modelo local (Qwen3) e o modelo de nuvem.

Filosofia (visão do usuário, arquitetura §8):
- **Qwen3 (local, privado, barato):** conversa comum, tarefas simples e tudo
  que toca dados pessoais/memória (privacidade — não vai para a nuvem).
- **Modelo de nuvem (mais capaz):** perguntas informativas/complexas de
  conhecimento geral (ex.: "como preparar tal receita").

A decisão é **determinística e testável** (heurística), na mesma linha do
roteador de tools; pode evoluir para um classificador por LLM no futuro.
"""

from __future__ import annotations

from core.config import settings

# Sinais de que a mensagem é informativa/complexa → vale escalar para a nuvem.
_INFORMATIONAL = (
    "como ",
    "por que",
    "porque",
    "por quê",
    "o que é",
    "o que são",
    "o que e ",
    "explique",
    "explica",
    "me ensina",
    "ensina a",
    "receita",
    "passo a passo",
    "diferença",
    "diferenca",
    "qual a melhor",
    "quais as",
    "defina",
    "significa",
    "significado",
    "história",
    "historia",
    "resuma",
    "compare",
    "vantagens",
    "desvantagens",
    "como funciona",
    "me ajude a entender",
)

# A partir de quantas palavras a mensagem já é considerada "complexa".
_LONG_MESSAGE_WORDS = 18


# Chave de API exigida por cada provider de nuvem suportado.
_PROVIDER_KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


def cloud_available() -> bool:
    """True se o roteamento está ligado E provider, chave e modelo de nuvem
    estão configurados (`JADE_CLOUD_PROVIDER`, chave do provider, `JADE_CLOUD_MODEL`)."""
    key_name = _PROVIDER_KEYS.get(settings.CLOUD_PROVIDER)
    return (
        settings.ROUTER_ENABLED
        and key_name is not None
        and bool(getattr(settings, key_name, ""))
        and bool(settings.CLOUD_MODEL)
    )


def looks_informational(message: str) -> bool:
    """Heurística: a mensagem parece uma pergunta de conhecimento/complexa?"""
    low = message.lower()
    if any(sig in low for sig in _INFORMATIONAL):
        return True
    return len(low.split()) >= _LONG_MESSAGE_WORDS


def choose_route(message: str, *, has_context: bool, cloud_available: bool) -> str:
    """Retorna 'local' (Qwen3) ou 'cloud' (modelo de nuvem)."""
    if not cloud_available:
        return "local"
    if has_context:
        # Perguntas sobre dados pessoais (RAG) ficam locais — privacidade.
        return "local"
    return "cloud" if looks_informational(message) else "local"
