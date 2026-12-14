"""Fronteira de frase em texto que chega aos pedaços (streaming do LLM).

Base para falar a resposta da Jade frase a frase: assim que a primeira frase
está completa, ela já pode ir para o TTS, sem esperar o LLM terminar. Hoje é
usada pelo bench de voz para medir "LLM até a 1ª frase"; o streaming de voz
vai reutilizar a mesma regra.

Função pura, sem dependências — roda no CI.
"""

from __future__ import annotations

import re

# Fim de frase: . ! ? … (um ou mais) seguido de espaço/quebra de linha. Exigir o
# espaço depois evita cortar "3.5", "v1.2" ou "ex.:" no meio de um pedaço que
# ainda está chegando. Quebra de linha sozinha também fecha a frase (listas).
_BOUNDARY = re.compile(r"[.!?…]+[\"'”»)]*\s+|\n+")


def first_sentence(text: str, *, final: bool = False) -> str | None:
    """Primeira frase completa de `text`, ou None se ela ainda não terminou.

    `final=True` indica que o texto acabou (o LLM parou de gerar): aí o texto
    inteiro conta como a primeira frase, mesmo sem pontuação no fim.
    """
    for match in _BOUNDARY.finditer(text):
        sentence = text[: match.start()] + match.group(0).rstrip()
        sentence = sentence.strip()
        if sentence:
            return sentence
    if final:
        rest = text.strip()
        return rest or None
    return None
