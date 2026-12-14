"""WER (word error rate) do STT — implementação simples, sem dependência nova.

WER = (substituições + deleções + inserções) / palavras da referência, pela
distância de Levenshtein entre as listas de palavras.

A normalização é mínima de propósito: minúsculas, sem pontuação e com espaços
colapsados. Acentos e grafias ("TXT" × "texto", "Coldplay" × "cold play")
**contam** como erro — se o Whisper ouvir diferente e a tool não aceitar, isso é
um achado de precisão, não ruído a esconder.
"""

from __future__ import annotations

import re
import unicodedata

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def normalize(text: str) -> list[str]:
    """Palavras de `text` em minúsculas, sem pontuação."""
    text = unicodedata.normalize("NFC", text).lower()
    text = _PUNCT.sub(" ", text)
    return text.split()


def word_errors(reference: str, hypothesis: str) -> tuple[int, int]:
    """(erros, palavras da referência) entre a referência e a transcrição."""
    ref = normalize(reference)
    hyp = normalize(hypothesis)
    # Levenshtein por palavra, uma linha por vez (memória O(len(hyp))).
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, start=1):
        current = [i] + [0] * len(hyp)
        for j, hyp_word in enumerate(hyp, start=1):
            current[j] = min(
                previous[j] + 1,  # deleção
                current[j - 1] + 1,  # inserção
                previous[j - 1] + (ref_word != hyp_word),  # substituição/acerto
            )
        previous = current
    return previous[-1], len(ref)


def wer(reference: str, hypothesis: str) -> float:
    """WER de uma frase. Referência vazia: 0.0 se a transcrição também for vazia, senão 1.0."""
    errors, words = word_errors(reference, hypothesis)
    if words == 0:
        return 0.0 if errors == 0 else 1.0
    return errors / words


def corpus_wer(pairs: list[tuple[str, str]]) -> float | None:
    """WER agregado: soma dos erros / soma das palavras de referência (não a média
    das frases, que daria peso igual a uma frase de 2 e de 10 palavras)."""
    total_errors = total_words = 0
    for reference, hypothesis in pairs:
        errors, words = word_errors(reference, hypothesis)
        total_errors += errors
        total_words += words
    return total_errors / total_words if total_words else None
