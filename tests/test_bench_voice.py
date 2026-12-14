"""Testes do bench de voz — WER, regra de 1ª frase, instrumentação do STT,
casos de voz, relatório e tools simuladas. Sem Whisper, Ollama nem rede (CI-safe)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench import voice
from bench.cases import VOICE_CATEGORY, Case, load_cases
from bench.report import load_previous
from bench.wer import corpus_wer, normalize, wer, word_errors
from core import metrics
from core.sentences import first_sentence
from interfaces import voice_service

_CASES_DIR = Path(__file__).resolve().parents[1] / "bench" / "cases"


# ── WER ──
def test_wer_identico_e_zero():
    assert wer("toca Coldplay", "toca Coldplay") == 0.0


def test_wer_ignora_maiusculas_e_pontuacao():
    assert wer("Oi Jade, tudo bem?", "oi jade tudo bem") == 0.0


def test_wer_substituicao():
    assert word_errors("toca coldplay", "toque coldplay") == (1, 2)


def test_wer_insercao_e_delecao():
    assert word_errors("abre a calculadora", "abre a nova calculadora") == (1, 3)
    assert word_errors("abre a calculadora", "abre calculadora") == (1, 3)


def test_wer_acentos_contam_como_erro():
    # Normalização mínima de propósito: grafia diferente é achado de precisão.
    assert wer("está", "esta") == 1.0


def test_wer_referencia_vazia():
    assert wer("", "") == 0.0
    assert wer("", "ruído") == 1.0


def test_corpus_wer_pondera_por_palavras():
    pares = [("um dois três quatro", "um dois três quatro"), ("oi", "ei")]
    assert corpus_wer(pares) == pytest.approx(1 / 5)
    assert corpus_wer([]) is None


def test_normalize():
    assert normalize("  Toca, COLDPLAY!! ") == ["toca", "coldplay"]


# ── 1ª frase ──
def test_first_sentence_ainda_incompleta():
    assert first_sentence("Oi, Giovanni") is None


def test_first_sentence_completa_exige_espaco_depois():
    assert first_sentence("Oi, Giovanni! Tudo") == "Oi, Giovanni!"
    # "3.5" não é fim de frase enquanto o texto ainda chega.
    assert first_sentence("A versão 3.5") is None


def test_first_sentence_final_usa_texto_inteiro():
    assert first_sentence("Feito", final=True) == "Feito"
    assert first_sentence("   ", final=True) is None


def test_first_sentence_quebra_de_linha():
    assert first_sentence("Lista:\n- pão") == "Lista:"


# ── Instrumentação ──
class _FakeSegment:
    text = "toca coldplay"


class _FakeInfo:
    duration = 2.0


class _FakeModel:
    def transcribe(self, path, **kwargs):
        def _segments():
            yield _FakeSegment()

        return _segments(), _FakeInfo()


def test_transcribe_with_info_devolve_duracao(monkeypatch):
    monkeypatch.setattr(voice_service, "_get_whisper", lambda: _FakeModel())
    assert voice_service.transcribe_with_info("a.wav") == ("toca coldplay", 2.0)


def test_stt_cronometrado_dentro_do_capture(monkeypatch):
    monkeypatch.setattr(voice_service, "_get_whisper", lambda: _FakeModel())
    with metrics.capture() as turn:
        voice_service.transcribe("a.wav")
    assert "stt" in turn.steps


def test_stt_nao_cronometra_fora_do_capture(monkeypatch):
    chamadas = []
    original = metrics.perf_counter
    monkeypatch.setattr(metrics, "perf_counter", lambda: chamadas.append(1) or original())
    monkeypatch.setattr(voice_service, "_get_whisper", lambda: _FakeModel())
    voice_service.transcribe("a.wav")
    assert chamadas == []  # custo zero: nenhum relógio lido fora do bench


# ── Casos de voz ──
def test_casos_de_voz_carregam_e_sao_validos():
    casos = load_cases(_CASES_DIR / "voz.yaml")
    assert len(casos) >= 10
    assert all(c.category == VOICE_CATEGORY for c in casos)
    assert {c.expect.get("tool") for c in casos} >= {"spotify", "system_control", "file_create"}


def test_bench_de_texto_pula_a_categoria_de_voz():
    casos = load_cases(_CASES_DIR, exclude=frozenset({VOICE_CATEGORY}))
    assert casos
    assert all(c.category != VOICE_CATEGORY for c in casos)


def test_texto_de_referencia_dos_casos_decide_certo():
    """Controle: se o texto escrito já erra a decisão, o caso está mal escrito."""
    from core.agent_router import route

    for caso in load_cases(_CASES_DIR / "voz.yaml"):
        tool = route(caso.message)
        assert voice.reference_matches(caso, tool.name if tool else None), caso.id


# ── Avaliação, agregação e relatório ──
def _caso(expect: dict) -> Case:
    return Case(id="c", message="toca coldplay", category=VOICE_CATEGORY, expect=expect)


def test_evaluate_voice_aponta_tool_errada():
    r = voice.VoiceResult(case_id="c", status="ok", reference="x", route="tool", tool="outra")
    falhas = voice.evaluate_voice(_caso({"route": "tool", "tool": "spotify"}), r)
    assert falhas == ["tool: esperava 'spotify', veio 'outra'"]


def _resultado(case_id, *, stt, ok=True, ref_ok=True, transcript="toca coldplay"):
    return voice.VoiceResult(
        case_id=case_id,
        status="ok" if ok else "falhou",
        reference="toca coldplay",
        transcript=transcript,
        wer=wer("toca coldplay", transcript),
        tool="spotify" if ok else None,
        ref_tool="spotify",
        ref_ok=ref_ok,
        failures=[] if ok else ["tool: esperava 'spotify', veio None"],
        steps={
            "speech_end_to_text": stt,
            "speech_end_to_first_audio_current": 3.0,
            "speech_end_to_first_audio_streamed": 2.0,
        },
    )


def test_summarize_voice_metas_wer_e_culpa_do_stt():
    resultados = [
        _resultado("a", stt=0.5),
        _resultado("b", stt=0.8, ok=False, transcript="toque coldplay"),
    ]
    resumo = voice.summarize_voice(resultados)
    assert resumo["kind"] == "voice"
    assert resumo["targets"]["speech_end_to_text"]["ok"] is True
    assert resumo["targets"]["speech_end_to_first_audio_current"]["ok"] is False
    assert resumo["targets"]["speech_end_to_first_audio_streamed"]["ok"] is True
    assert resumo["wer_corpus"] == pytest.approx(1 / 4)
    assert resumo["decision_accuracy"] == 0.5
    assert resumo["stt_caused_failures"] == 1


def test_summarize_voice_separa_comando_de_conversa():
    comando = _resultado("a", stt=0.5)
    comando.route = "tool"
    conversa = _resultado("b", stt=0.9)
    conversa.route = "local"
    resumo = voice.summarize_voice([comando, conversa])
    assert set(resumo["by_group"]) == {"comando", "conversa"}
    assert resumo["by_group"]["comando"]["latency"]["speech_end_to_text"]["p50"] == 0.5
    assert resumo["by_group"]["conversa"]["latency"]["speech_end_to_text"]["p50"] == 0.9


def test_render_voice_marca_projecao_e_wakeword_nao_medido():
    resultados = [_resultado("a", stt=0.5)]
    info = {
        "whisper_model": "small",
        "whisper_device": "cpu",
        "whisper_compute": "int8",
        "whisper_beam": 5,
        "whisper_load_s": 1.0,
        "llm_model": "qwen3:8b",
        "tts_voice": "pt-BR-FranciscaNeural",
        "test_voice": voice.TEST_VOICE,
    }
    md = voice.render_voice(voice.summarize_voice(resultados), resultados, info=info)
    assert "projeção" in md
    assert "não medido" in md
    assert "piso" in md


def test_load_previous_separa_texto_de_voz(tmp_path):
    (tmp_path / "2026-01-01-000000.json").write_text(json.dumps({"route_accuracy": 1.0}))
    (tmp_path / "2026-01-02-000000-voz.json").write_text(json.dumps({"kind": "voice"}))
    assert load_previous(tmp_path) == {"route_accuracy": 1.0}
    assert load_previous(tmp_path, kind="voice") == {"kind": "voice"}


# ── Tools simuladas ──
def test_simulated_tools_troca_e_restaura_run():
    from tools.registry import get_registered_tools

    tools = get_registered_tools()
    antes = [t.run for t in tools]
    with voice.simulated_tools():
        for t in tools:
            assert "simulado" in t.run("qualquer coisa")
    assert [t.run for t in tools] == antes
    assert all("run" not in t.__dict__ for t in tools)


def test_audio_path_estavel_por_texto():
    assert voice.audio_path_for("toca coldplay") == voice.audio_path_for("toca coldplay")
    assert voice.audio_path_for("toca coldplay") != voice.audio_path_for("abre a calculadora")
