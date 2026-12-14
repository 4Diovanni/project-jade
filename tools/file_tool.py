"""Tool de criação/escrita de arquivos por contexto (Issue #63, Fase 4).

Interpreta pedidos em linguagem natural do tipo "crie um arquivo txt onde
vai estar escrito X" e separa três informações da frase: **formato**
(extensão), **nome** (opcional) e **conteúdo**. Se o formato não é
reconhecido, não cria nada — responde com os formatos suportados.

Como em `tools/system_tool.py`, o parsing (`_parse`) é puro/testável e a
escrita em disco fica isolada em `_create_file`.

Precisão: só aceita **pedidos**, nunca perguntas ("como criar um arquivo
txt?" vai para o chat), e casa verbos/palavras inteiras ("geral" não é
"gera"). Segurança: o nome do arquivo é sempre saneado (`_safe_filename`:
sem separador de caminho, `..`, caracteres de controle nem nome reservado do
Windows), a escrita fica restrita a `settings.FILES_TOOL_BASE_DIR` e é
atômica (`open(..., "x")`) — nunca sobrescreve um arquivo existente.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core.config import settings
from tools.base import JadeTool

# Extensões suportadas nesta entrega (ver Issue #63 — mais formatos depois).
# "texto" sozinho NÃO define formato ("com o texto ..." é marcador de conteúdo).
_EXTENSION_ALIASES: dict[str, str] = {
    "txt": "txt",
    ".txt": "txt",
    "md": "md",
    "markdown": "md",
    ".md": "md",
}
# Expressões de várias palavras que também indicam .txt.
_EXTENSION_PHRASES: dict[str, str] = {
    "arquivo de texto": "txt",
    "bloco de notas": "txt",
}
_SUPPORTED_FORMATS_MSG = (
    "`.txt` (texto simples, ex.: 'crie um arquivo txt com bolo de cenoura escrito nele') "
    "e `.md` (Markdown, ex.: 'crie um arquivo md com a receita escrita nele')"
)

_CREATE_VERBS = (
    "crie",
    "cria",
    "criar",
    "faça",
    "faca",
    "fazer",
    "gera",
    "gerar",
    "escreva",
    "escrever",
)

_CONTENT_MARKERS = (
    "com o seguinte texto",
    "com o conteúdo",
    "com o conteudo",
    "com a frase",
    "com o texto",
    "que diz",
    "dizendo",
    "escrito",
    "escrita",
    "contendo",
)

_NAME_MARKERS = (
    "com o nome",
    "chamado",
    "chamada",
    "chame de",
    "nomeado",
    "nomeada",
    "nome de",
)

# Verbo de criação e a palavra "arquivo" casados como palavras inteiras.
_CREATE_VERB_RE = re.compile(r"\b(?:" + "|".join(_CREATE_VERBS) + r")\b")
_FILE_WORD_RE = re.compile(r"\barquivos?\b")

# Sinais de pergunta/pedido informativo: nesses casos a pessoa quer saber
# COMO criar um arquivo, não que a Jade crie um — a mensagem vai para o chat.
_QUESTION_RE = re.compile(
    r"\b(?:como|explique|explica|qual|quais|o que é|o que e|por que|por quê)\b"
)

_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# Nomes que o Windows reserva para dispositivos (com ou sem extensão).
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
# Teto de tentativas nome_2, nome_3... antes de desistir.
_MAX_NAME_ATTEMPTS = 1000
# "com [o texto|a frase|o/a] X escrito/escrita nele/nela/dentro".
_FRAMED_CONTENT = re.compile(
    r"\bcom\s+(?:(?:o\s+texto|a\s+frase|o\s+conte[úu]do)\s+|(?:o|a|os|as)\s+)?"
    r"(.+?)\s+escrit[oa]s?\s+(?:nele|nela|dentro)\b",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"[\"“]([^\"”]+)[\"”]|'([^']+)'")


@dataclass
class FileCreateRequest:
    extension: str
    filename: str
    content: str


def _request_head(low: str) -> str:
    """Parte da frase antes do conteúdo/nome (aspas ou marcadores) — é nela que
    se procura sinal de pergunta, para um conteúdo como "como fazer bolo" não
    transformar o pedido em pergunta."""
    cut = len(low)
    for marker in (*_CONTENT_MARKERS, *_NAME_MARKERS, "onde", '"', "“", "'"):
        idx = low.find(marker)
        if idx != -1:
            cut = min(cut, idx)
    return low[:cut]


def _looks_like_question(low: str) -> bool:
    head = _request_head(low)
    return "?" in head or bool(_QUESTION_RE.search(head))


def _is_create_request(low: str) -> bool:
    if not (_FILE_WORD_RE.search(low) and _CREATE_VERB_RE.search(low)):
        return False
    return not _looks_like_question(low)


def _extract_extension(low: str) -> str | None:
    for phrase, ext in _EXTENSION_PHRASES.items():
        if phrase in low:
            return ext
    for word in re.findall(r"[\wà-ú.]+", low):
        if word in _EXTENSION_ALIASES:
            return _EXTENSION_ALIASES[word]
    return None


def _extract_content(query: str) -> str:
    quoted = _QUOTED.search(query)
    if quoted:
        return (quoted.group(1) or quoted.group(2)).strip()

    # "com X escrito nele": o conteúdo é o X entre "com" e "escrito".
    framed = _FRAMED_CONTENT.search(query)
    if framed:
        return framed.group(1).strip(" .!\"'“”")

    low = query.lower()
    for marker in _CONTENT_MARKERS:
        idx = low.find(marker)
        if idx == -1:
            continue
        rest = query[idx + len(marker) :].strip(" :")
        rest = re.sub(r"^(que\s+)", "", rest, flags=re.IGNORECASE)
        rest = rest.strip(" .!\"'“”")
        if rest:
            return rest
    return ""


def _safe_filename(name: str) -> str:
    """Saneia um nome de arquivo: sem separador de caminho, caracteres
    inválidos no Windows nem caracteres de controle, e nunca um nome reservado
    do Windows (CON, NUL, COM1...). Nunca produz `..` nem componente de
    diretório — é sempre um nome solto, escrito dentro de FILES_TOOL_BASE_DIR."""
    name = _CONTROL_CHARS.sub("", name)
    name = _INVALID_FILENAME_CHARS.sub("", name)
    name = name.replace("..", "")
    name = re.sub(r"\s+", "_", name.strip())
    name = name.strip("._") or "arquivo"
    if name.split(".")[0].upper() in _WINDOWS_RESERVED:
        name = f"arquivo_{name}"
    return name[:80]


def _extract_filename(query: str) -> str | None:
    low = query.lower()
    for marker in _NAME_MARKERS:
        idx = low.find(marker)
        if idx == -1:
            continue
        rest = query[idx + len(marker) :].strip(" :")
        # Corta assim que começar a parte de conteúdo (ex.: "... com o nome
        # bolo onde vai estar escrito a receita").
        rest = re.split(
            r"\s+(?:onde|com|contendo|escrito|escrita|dizendo)\b",
            rest,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        name = rest.strip(" .!\"'“”")
        if name:
            return _safe_filename(name)
    return None


def _default_filename(content: str) -> str:
    if content:
        base = _safe_filename(" ".join(content.split()[:4]))
        if base and base != "arquivo":
            return base
    return f"arquivo_{datetime.now():%Y%m%d_%H%M%S}"


def _parse(query: str) -> tuple[str, FileCreateRequest | None]:
    """Interpreta o pedido. Retorna (kind, dado) sem efeitos colaterais.

    kinds: 'create' (FileCreateRequest pronto) · 'unknown_format' (é pedido
    de criação de arquivo, mas o formato não foi reconhecido) · 'none'
    (não é pedido de criação de arquivo)."""
    low = query.lower().strip()
    if not _is_create_request(low):
        return "none", None

    extension = _extract_extension(low)
    if extension is None:
        return "unknown_format", None

    content = _extract_content(query)
    filename = _extract_filename(query) or _default_filename(content)
    return "create", FileCreateRequest(extension=extension, filename=filename, content=content)


def _write_new_file(base_dir: Path, req: FileCreateRequest) -> Path | None:
    """Cria o arquivo de forma atômica com `open(..., "x")`: se o nome já
    existe (mesmo que tenha surgido agora, por outro processo), tenta
    nome_2, nome_3... Nunca sobrescreve nem segue um link já existente."""
    for n in range(1, _MAX_NAME_ATTEMPTS + 1):
        stem = req.filename if n == 1 else f"{req.filename}_{n}"
        path = base_dir / f"{stem}.{req.extension}"
        try:
            with path.open("x", encoding="utf-8") as f:
                f.write(req.content)
        except FileExistsError:
            continue
        return path
    return None


def _create_file(req: FileCreateRequest) -> str:
    base_dir = settings.FILES_TOOL_BASE_DIR
    base_dir.mkdir(parents=True, exist_ok=True)

    path = _write_new_file(base_dir, req)
    if path is None:
        return (
            f"Não consegui criar o arquivo {req.filename}.{req.extension} em {base_dir}: "
            "já existem arquivos demais com esse nome."
        )

    if req.content:
        return f"Criei o arquivo {path.name} em {base_dir} com o conteúdo pedido."
    return f"Criei o arquivo {path.name} em {base_dir} (vazio, nenhum conteúdo foi especificado)."


class FileCreateTool(JadeTool):
    name = "file_create"
    description = (
        "Cria e escreve arquivos (.txt, .md) na área de trabalho a partir de um "
        "pedido em linguagem natural, extraindo formato, nome (opcional) e "
        "conteúdo do texto. Use para pedidos como 'crie um arquivo txt com "
        "\"...\" escrito nele' ou 'faça um arquivo md chamado receita com a "
        "receita de bolo'."
    )
    trigger_hints = ("arquivo",) + _CREATE_VERBS

    def accepts(self, message: str) -> bool:
        # Desligada, a tool não captura nada: a mensagem segue para o chat.
        if not settings.FILES_TOOL_ENABLED:
            return False
        return _is_create_request(message.lower())

    def run(self, query: str) -> str:
        if not settings.FILES_TOOL_ENABLED:
            return "A criação de arquivos está desativada (JADE_FILES_TOOL_ENABLED=false)."

        kind, req = _parse(query)
        if kind == "unknown_format":
            return (
                "Não reconheci o formato do arquivo. Hoje eu sei criar "
                f"{_SUPPORTED_FORMATS_MSG}. Me diga qual desses você quer."
            )
        if kind != "create" or req is None:
            return (
                "Não identifiquei um pedido de criação de arquivo. Tente algo como "
                "'crie um arquivo txt com ... escrito nele'."
            )
        return _create_file(req)
