"""Testes da factory de LLM para o provider de nuvem — sem rede nem chave real."""

import pytest

from core import llm_engine
from core.config import settings


def test_provider_de_nuvem_sem_modelo_da_erro_claro(monkeypatch):
    monkeypatch.setattr(settings, "CLOUD_PROVIDER", "anthropic")
    monkeypatch.setattr(settings, "CLOUD_MODEL", "")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "chave-de-teste")
    with pytest.raises(RuntimeError, match="JADE_CLOUD_MODEL"):
        llm_engine.get_llm("anthropic")


def test_modelo_de_nuvem_vem_do_env(monkeypatch):
    monkeypatch.setattr(settings, "CLOUD_MODEL", "modelo-x")
    # Vale para qualquer provider de nuvem, inclusive como provider principal.
    assert llm_engine._require_model("openai") == "modelo-x"
    assert llm_engine._require_model("gemini") == "modelo-x"


def test_provider_principal_de_nuvem_sem_modelo_da_erro_claro(monkeypatch):
    monkeypatch.setattr(settings, "CLOUD_MODEL", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "chave-de-teste")
    with pytest.raises(RuntimeError, match="JADE_CLOUD_MODEL"):
        llm_engine.get_llm("openai")


def test_config_padrao_nao_fixa_modelo_de_nuvem():
    # Sem .env, nada aponta para um modelo/fornecedor específico.
    import os

    if "JADE_CLOUD_MODEL" not in os.environ:
        assert settings.CLOUD_MODEL == ""
    if "JADE_CLOUD_PROVIDER" not in os.environ:
        assert settings.CLOUD_PROVIDER == ""
