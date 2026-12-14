"""Testes da tool de criação de arquivos por contexto — puros para o parsing,
com efeitos colaterais isolados num diretório temporário (CI-safe)."""

from pathlib import Path

import pytest

from core.agent_router import route
from core.config import settings
from tools.file_tool import (
    FileCreateTool,
    _extract_content,
    _extract_filename,
    _parse,
    _safe_filename,
)

tool = FileCreateTool()


def test_parse_txt_com_conteudo_apos_marcador():
    kind, req = _parse("crie um arquivo txt onde nele vai estar escrito eu amo minha namorada")
    assert kind == "create"
    assert req.extension == "txt"
    assert req.content == "eu amo minha namorada"


def test_parse_md_com_nome_explicito():
    kind, req = _parse(
        "faça um arquivo md chamado receita com o texto bolo de cenoura escrito nele"
    )
    assert kind == "create"
    assert req.extension == "md"
    assert req.filename == "receita"
    assert req.content.startswith("bolo de cenoura")


def test_parse_conteudo_entre_aspas_tem_prioridade():
    kind, req = _parse('crie um arquivo txt com "feliz aniversário" escrito nele')
    assert kind == "create"
    assert req.content == "feliz aniversário"


def test_parse_formato_desconhecido():
    assert _parse("crie um arquivo techiste com isso escrito nele")[0] == "unknown_format"


def test_parse_sem_formato_algum():
    assert _parse("crie um arquivo com isso escrito nele")[0] == "unknown_format"


def test_parse_nao_e_pedido_de_arquivo():
    assert _parse("qual é a capital da França?")[0] == "none"
    assert _parse("abra o arquivo de configurações")[0] == "none"  # sem verbo de criação


def test_extract_content_sem_marcador_fica_vazio():
    assert _extract_content("crie um arquivo txt") == ""


def test_extract_filename_none_quando_sem_marcador():
    assert _extract_filename("crie um arquivo txt com bolo escrito nele") is None


def test_safe_filename_remove_separador_de_caminho():
    # Nunca deve virar componente de diretório nem sair da pasta base.
    assert "/" not in _safe_filename("../../etc/passwd")
    assert "\\" not in _safe_filename("..\\..\\windows\\system32")
    assert ".." not in _safe_filename("nome com ../ dentro")


def test_accepts_evita_falso_positivo():
    assert tool.accepts("crie um arquivo txt com bolo escrito nele") is True
    assert tool.accepts("abra o bloco de notas") is False
    assert tool.accepts("me conte uma piada") is False


def test_route_seleciona_file_tool():
    r = route("crie um arquivo txt com bolo escrito nele")
    assert r is not None
    assert r.name == "file_create"


def test_run_cria_arquivo_no_diretorio_configurado(tmp_path: Path, monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "FILES_TOOL_BASE_DIR", tmp_path)

    resultado = tool.run("crie um arquivo txt onde vai estar escrito eu amo minha namorada")

    arquivos = list(tmp_path.glob("*.txt"))
    assert len(arquivos) == 1
    assert arquivos[0].read_text(encoding="utf-8") == "eu amo minha namorada"
    assert arquivos[0].name in resultado


def test_run_nao_sobrescreve_arquivo_existente(tmp_path: Path, monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "FILES_TOOL_BASE_DIR", tmp_path)
    (tmp_path / "bolo.txt").write_text("original", encoding="utf-8")

    tool.run("crie um arquivo txt chamado bolo com receita nova escrita nele")

    assert (tmp_path / "bolo.txt").read_text(encoding="utf-8") == "original"
    assert (tmp_path / "bolo_2.txt").exists()


def test_run_formato_desconhecido_nao_cria_arquivo(tmp_path: Path, monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "FILES_TOOL_BASE_DIR", tmp_path)

    resultado = tool.run("crie um arquivo techiste com isso escrito nele")

    assert list(tmp_path.iterdir()) == []
    assert ".txt" in resultado and ".md" in resultado


# ── Correções de precisão e segurança (substitui o PR #68) ──


@pytest.mark.parametrize(
    "mensagem",
    [
        "me explique como criar um arquivo md no python",
        "como faço para criar um arquivo txt no linux?",
        "crie um arquivo txt?",
        "o que é um arquivo md e como criar um?",
        "qual o melhor jeito de criar um arquivo txt",
        "por que criar um arquivo txt em vez de md",
        "me explica como gerar um arquivo de texto",
    ],
)
def test_accepts_recusa_perguntas_e_pedidos_informativos(mensagem):
    assert tool.accepts(mensagem) is False
    assert route(mensagem) is None


def test_accepts_casa_verbo_por_palavra_inteira():
    # "gera" não pode casar dentro de "geral"; "cria" não casa "criança".
    assert tool.accepts("mostra o arquivo geral de configuração") is False
    assert tool.accepts("abre o arquivo da criança") is False
    assert tool.accepts("gera um arquivo txt com oi escrito nele") is True


def test_texto_sozinho_nao_define_txt():
    assert _parse("crie um arquivo com o texto bolo de cenoura")[0] == "unknown_format"


@pytest.mark.parametrize(
    "mensagem",
    [
        "crie um arquivo de texto com oi escrito nele",
        "crie um arquivo do bloco de notas com oi escrito nele",
        "crie um arquivo .txt com oi escrito nele",
    ],
)
def test_formatos_de_texto_explicitos_viram_txt(mensagem):
    kind, req = _parse(mensagem)
    assert kind == "create"
    assert req.extension == "txt"


def test_route_respeita_guarda_de_composicao():
    assert route("antes de criar um arquivo txt com oi escrito nele, abre a calculadora") is None


@pytest.mark.parametrize(
    "nome", ["CON", "con", "PRN", "AUX", "NUL", "COM1", "com9", "LPT1", "nul.txt"]
)
def test_nome_reservado_do_windows_vira_nome_seguro(nome):
    seguro = _safe_filename(nome)
    base = seguro.split(".")[0].upper()
    assert base not in {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
        f"LPT{i}" for i in range(1, 10)
    }
    assert seguro


def test_nome_sem_caracteres_de_controle():
    seguro = _safe_filename("ok\x00nome\x1f\x7fteste")
    assert all(ord(c) >= 32 and ord(c) != 127 for c in seguro)
    assert seguro


def test_run_com_nome_reservado_cria_arquivo_sem_excecao(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FILES_TOOL_BASE_DIR", tmp_path)
    resultado = tool.run("crie um arquivo txt chamado CON com oi escrito nele")
    arquivos = list(tmp_path.glob("*.txt"))
    assert len(arquivos) == 1
    assert arquivos[0].stem.upper() != "CON"
    assert arquivos[0].name in resultado


def test_run_com_caractere_nulo_no_nome_nao_quebra(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FILES_TOOL_BASE_DIR", tmp_path)
    tool.run("crie um arquivo txt chamado ok\x00x com oi escrito nele")
    assert len(list(tmp_path.glob("*.txt"))) == 1


def test_escrita_atomica_nao_sobrescreve_em_corrida(tmp_path, monkeypatch):
    """Mesmo que o arquivo apareça entre a escolha do nome e a escrita, o
    conteúdo existente nunca é sobrescrito (open com modo "x")."""
    from tools import file_tool

    monkeypatch.setattr(settings, "FILES_TOOL_BASE_DIR", tmp_path)
    alvo = tmp_path / "bolo.txt"
    original_open = Path.open

    def _open_com_corrida(self, mode="r", *a, **k):
        if self == alvo and "x" in mode and not alvo.exists():
            alvo.write_text("de outro processo", encoding="utf-8")
        return original_open(self, mode, *a, **k)

    monkeypatch.setattr(Path, "open", _open_com_corrida)
    file_tool._create_file(file_tool.FileCreateRequest("txt", "bolo", "novo"))

    assert alvo.read_text(encoding="utf-8") == "de outro processo"
    assert (tmp_path / "bolo_2.txt").read_text(encoding="utf-8") == "novo"


def test_tool_desligada_nao_captura_mensagem(monkeypatch):
    monkeypatch.setattr(settings, "FILES_TOOL_ENABLED", False)
    assert tool.accepts("crie um arquivo txt com oi escrito nele") is False
    assert route("crie um arquivo txt com oi escrito nele") is None


def test_pergunta_dentro_do_conteudo_nao_bloqueia_o_pedido():
    kind, req = _parse("crie um arquivo md chamado receita com o texto como fazer bolo?")
    assert kind == "create"
    assert req.filename == "receita"
    assert req.content.startswith("como fazer bolo")


@pytest.mark.parametrize(
    ("mensagem", "conteudo"),
    [
        (
            "faça um arquivo md chamado receita com a receita de bolo escrita nele",
            "receita de bolo",
        ),
        ("crie um arquivo txt com bolo escrito nele", "bolo"),
        ("crie um arquivo txt com o texto bolo de cenoura escrito nele", "bolo de cenoura"),
        (
            "crie um arquivo txt onde vai estar escrito eu amo minha namorada",
            "eu amo minha namorada",
        ),
    ],
)
def test_conteudo_com_x_escrito_nele(mensagem, conteudo):
    kind, req = _parse(mensagem)
    assert kind == "create"
    assert req.content == conteudo
