"""Testes do roteador dual-model — heurística pura, sem chamar nenhum LLM."""

import pytest

from core import model_router
from core.config import settings
from core.model_router import choose_route, looks_informational


def test_looks_informational_verdadeiro():
    assert looks_informational("como preparar um bolo de cenoura?")
    assert looks_informational("qual a diferença entre TCP e UDP")
    assert looks_informational("me explica o que é fotossíntese")


def test_looks_informational_falso():
    assert not looks_informational("oi, tudo bem?")
    assert not looks_informational("valeu!")
    assert not looks_informational("bom dia")


def test_choose_route_sem_nuvem_sempre_local():
    assert (
        choose_route("como funciona um motor?", has_context=False, cloud_available=False) == "local"
    )


def test_choose_route_contexto_pessoal_fica_local():
    # Mesmo sendo "informativa", se veio das notas pessoais → local (privacidade).
    assert choose_route("como foi a reunião?", has_context=True, cloud_available=True) == "local"


def test_choose_route_informativa_vai_para_nuvem():
    assert (
        choose_route("como preparar um risoto de camarão?", has_context=False, cloud_available=True)
        == "cloud"
    )


def test_choose_route_conversa_simples_fica_local():
    assert choose_route("oi jade", has_context=False, cloud_available=True) == "local"


# ── cloud_available(): provider + chave + modelo ──


@pytest.fixture
def nuvem(monkeypatch):
    """Configura uma nuvem completa; cada teste desliga uma peça."""
    monkeypatch.setattr(settings, "ROUTER_ENABLED", True)
    monkeypatch.setattr(settings, "CLOUD_PROVIDER", "openai")
    monkeypatch.setattr(settings, "CLOUD_MODEL", "modelo-x")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "chave-de-teste")
    return monkeypatch


def test_cloud_available_com_tudo_configurado(nuvem):
    assert model_router.cloud_available()


def test_cloud_available_sem_provider(nuvem):
    nuvem.setattr(settings, "CLOUD_PROVIDER", "")
    assert not model_router.cloud_available()


def test_cloud_available_provider_desconhecido(nuvem):
    nuvem.setattr(settings, "CLOUD_PROVIDER", "outro")
    assert not model_router.cloud_available()


def test_cloud_available_sem_chave_do_provider(nuvem):
    nuvem.setattr(settings, "OPENAI_API_KEY", "")
    assert not model_router.cloud_available()


def test_cloud_available_sem_modelo(nuvem):
    nuvem.setattr(settings, "CLOUD_MODEL", "")
    assert not model_router.cloud_available()


def test_cloud_available_router_desligado(nuvem):
    nuvem.setattr(settings, "ROUTER_ENABLED", False)
    assert not model_router.cloud_available()
