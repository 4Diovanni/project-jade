"""Bench de voz: latência e precisão do caminho falado (áudio → Jade → áudio).

Cada caso de `bench/cases/voz.yaml` é falado por uma voz sintética (edge-tts,
voz diferente da Jade), transcrito pelo mesmo `transcribe_with_info()` que a API
usa, respondido por uma `ChatSession` nova e sintetizado de volta. O cronômetro
começa no **fim da fala** (o áudio pronto) e tudo é medido a partir dele.

O que se mede, por caso:
- **fim da fala → texto**: STT completo (meta ≤ 1 s), com o RTF (tempo de
  transcrição ÷ duração do áudio);
- **LLM até o 1º pedaço e até a 1ª frase completa** (regra de
  `core.sentences.first_sentence`), e a resposta completa;
- **TTS da 1ª frase até os primeiros bytes** e **TTS da resposta inteira**;
- **fim da fala → primeiro áudio**, em duas versões:
  - *atual*: o `/voice/chat` de hoje transcreve, espera a resposta inteira,
    sintetiza o áudio inteiro e só então toca;
  - *projeção com streaming*: 1ª frase pronta + TTS da 1ª frase até os primeiros
    bytes. É uma **projeção** do que o streaming da 1ª frase daria, não algo que
    a Jade já faz.

Precisão: WER do STT contra o texto da frase e a rota/tool decidida a partir da
transcrição, com uma coluna de controle (a rota decidida a partir do texto de
referência). Se só a transcrição erra, o erro é do STT.

As tools rodam **simuladas** (`simulated_tools`): `accepts()` é real, `run()` é
trocado por um stub — o bench não abre apps, não mexe no volume, não toca nada
no Spotify e não grava arquivos.

Medição só aqui, no runner: fora do bench, nada disso é executado.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import perf_counter

from bench.aggregate import percentile
from bench.cases import Case, CaseError, load_cases
from bench.wer import corpus_wer, wer
from core.config import settings
from core.sentences import first_sentence

_BENCH_DIR = Path(__file__).parent
VOICE_CASES = _BENCH_DIR / "cases" / "voz.yaml"
AUDIO_DIR = _BENCH_DIR / "audio"
REPORTS_DIR = _BENCH_DIR / "reports"

#: Voz que "fala" as frases de teste — diferente da voz da Jade de propósito.
TEST_VOICE = "pt-BR-AntonioNeural"

#: Metas (segundos). A do wake-word não é medida aqui (ver `render_voice`).
TARGETS: dict[str, float] = {
    "speech_end_to_text": 1.0,
    "speech_end_to_first_audio_current": 2.5,
    "speech_end_to_first_audio_streamed": 2.5,
}

#: Rótulos do relatório, na ordem em que aparecem.
STEP_LABELS: dict[str, str] = {
    "speech_end_to_text": "Fim da fala → texto transcrito",
    "stt_rtf": "RTF do STT (transcrição ÷ duração do áudio)",
    "llm_first_chunk": "Texto → 1º pedaço da resposta",
    "llm_first_sentence": "Texto → 1ª frase completa",
    "reply_full": "Texto → resposta completa",
    "tts_first_sentence_first_bytes": "TTS da 1ª frase → primeiros bytes",
    "tts_full_reply": "TTS da resposta inteira",
    "speech_end_to_first_audio_current": "Fim da fala → 1º áudio (pipeline atual)",
    "speech_end_to_first_audio_streamed": "Fim da fala → 1º áudio (projeção c/ streaming)",
}


@dataclass
class VoiceResult:
    case_id: str
    #: "ok" | "falhou" | "erro"
    status: str
    reference: str
    transcript: str = ""
    wer: float | None = None
    route: str | None = None
    tool: str | None = None
    #: tool decidida a partir do TEXTO de referência (controle)
    ref_tool: str | None = None
    #: a decisão a partir do texto de referência bate com a esperada?
    ref_ok: bool | None = None
    steps: dict[str, float] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    detail: str = ""


# ── Áudio de teste ────────────────────────────────────────────
def audio_path_for(text: str, voice: str = TEST_VOICE) -> Path:
    """Caminho do áudio de teste da frase (nome estável por voz + texto)."""
    digest = hashlib.sha1(f"{voice}|{text}".encode(), usedforsecurity=False).hexdigest()[:12]
    return AUDIO_DIR / f"{digest}.mp3"


def ensure_audio(text: str, voice: str = TEST_VOICE) -> Path:
    """Gera (uma vez) o áudio da frase com o edge-tts e devolve o caminho."""
    path = audio_path_for(text, voice)
    if not path.exists() or path.stat().st_size == 0:
        import edge_tts

        path.parent.mkdir(parents=True, exist_ok=True)
        # Grava num temporário e só renomeia com conteúdo: uma falha no meio
        # (ex.: o serviço recusar a conexão) não deixa um .mp3 vazio no cache.
        tmp = path.with_suffix(".tmp")
        try:
            asyncio.run(edge_tts.Communicate(text, voice).save(str(tmp)))
            if tmp.stat().st_size == 0:
                raise RuntimeError(f"edge-tts não gerou áudio para {text!r}")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return path


# ── Tools simuladas ───────────────────────────────────────────
@contextlib.contextmanager
def simulated_tools() -> Iterator[None]:
    """Troca o `run()` de cada tool registrada por um stub durante o bloco.

    `accepts()` continua real (a decisão de rota é o que se mede); só a ação
    some. O `run` original é restaurado ao sair, mesmo com exceção.
    """
    from tools.registry import get_registered_tools

    tools = get_registered_tools()
    originais = [(t, t.__dict__.get("run")) for t in tools]
    for t in tools:
        t.run = lambda query, _name=t.name: f"Feito ({_name}, simulado no bench)."  # type: ignore[method-assign]
    try:
        yield
    finally:
        for t, original in originais:
            if original is None:
                with contextlib.suppress(AttributeError):
                    del t.run
            else:
                t.run = original  # type: ignore[method-assign]


# ── TTS ───────────────────────────────────────────────────────
def tts_timing(text: str) -> tuple[float, float]:
    """(segundos até os primeiros bytes de áudio, segundos até o fim) do TTS da
    Jade para `text`, pelo stream do edge-tts (mesma voz/prosódia da Jade)."""
    import edge_tts

    async def _run() -> tuple[float, float]:
        started = perf_counter()
        first = None
        communicate = edge_tts.Communicate(
            text, settings.TTS_VOICE, rate=settings.TTS_RATE, pitch=settings.TTS_PITCH
        )
        async for chunk in communicate.stream():
            if first is None and chunk.get("type") == "audio":
                first = perf_counter() - started
        total = perf_counter() - started
        return (first if first is not None else total), total

    return asyncio.run(_run())


# ── Execução ──────────────────────────────────────────────────
def _new_session():
    """Sessão nova, já com o sync do vault concluído — em produção a sessão nasce
    quando a tela abre, bem antes da fala; o sync não entra na conta."""
    from core.chat import ChatSession

    session = ChatSession(use_journal=False)
    sync = getattr(session, "_sync_thread", None)
    if sync is not None:
        sync.join()
    return session


def run_voice_case(case: Case) -> VoiceResult:
    """Fala, transcreve, responde e sintetiza um caso, cronometrando cada etapa."""
    from core.agent_router import route as route_tool
    from core.metrics import capture
    from interfaces.voice_service import transcribe_with_info

    result = VoiceResult(case_id=case.id, status="erro", reference=case.message)
    try:
        ref_tool = route_tool(case.message)
        result.ref_tool = ref_tool.name if ref_tool else None
        result.ref_ok = reference_matches(case, result.ref_tool)
        audio = ensure_audio(case.message)
        session = _new_session()

        steps: dict[str, float] = {}
        started = perf_counter()
        with capture() as turn:
            # ── fim da fala → texto ──
            transcript, audio_seconds = transcribe_with_info(audio)
            t_text = perf_counter() - started

            # ── texto → resposta (aos pedaços) ──
            t_first_chunk = t_first_sentence = None
            parts: list[str] = []
            for chunk in session.stream(transcript):
                agora = perf_counter() - started
                if not chunk:
                    continue
                parts.append(chunk)
                if t_first_chunk is None:
                    t_first_chunk = agora
                if t_first_sentence is None and first_sentence("".join(parts)):
                    t_first_sentence = agora
            t_reply = perf_counter() - started
            reply = "".join(parts)
            t_first_chunk = t_reply if t_first_chunk is None else t_first_chunk
            t_first_sentence = t_reply if t_first_sentence is None else t_first_sentence

        # ── TTS (fora do capture: rede, não decisão da Jade) ──
        sentence = first_sentence(reply, final=True) or reply
        tts_first_bytes, _ = tts_timing(sentence) if sentence else (0.0, 0.0)
        _, tts_full = tts_timing(reply) if reply else (0.0, 0.0)

        stt = turn.steps.get("stt", t_text)
        steps = {
            "speech_end_to_text": t_text,
            "stt_rtf": stt / audio_seconds if audio_seconds else 0.0,
            "llm_first_chunk": t_first_chunk - t_text,
            "llm_first_sentence": t_first_sentence - t_text,
            "reply_full": t_reply - t_text,
            "tts_first_sentence_first_bytes": tts_first_bytes,
            "tts_full_reply": tts_full,
            "speech_end_to_first_audio_current": t_reply + tts_full,
            "speech_end_to_first_audio_streamed": t_first_sentence + tts_first_bytes,
        }

        result.transcript = transcript
        result.wer = wer(case.message, transcript)
        result.route = turn.meta.get("route")  # type: ignore[assignment]
        result.tool = turn.meta.get("tool")  # type: ignore[assignment]
        result.steps = steps
        result.failures = evaluate_voice(case, result)
        result.status = "falhou" if result.failures else "ok"
    except Exception as e:  # um caso quebrado não derruba a suíte
        result.status = "erro"
        result.detail = f"{type(e).__name__}: {e}"
    return result


def reference_matches(case: Case, ref_tool: str | None) -> bool:
    """A tool decidida a partir do texto de referência é a esperada? (rota
    `tool` exige a tool certa; as demais rotas exigem que nenhuma tool aceite)."""
    if case.expect.get("route") == "tool" or "tool" in case.expect:
        return ref_tool == case.expect.get("tool", ref_tool) and ref_tool is not None
    return ref_tool is None


def evaluate_voice(case: Case, result: VoiceResult) -> list[str]:
    """Confere rota e tool decididas a partir da transcrição."""
    falhas: list[str] = []
    esperado_rota = case.expect.get("route")
    if esperado_rota and result.route != esperado_rota:
        falhas.append(f"rota: esperava {esperado_rota!r}, veio {result.route!r}")
    esperado_tool = case.expect.get("tool")
    if esperado_tool and result.tool != esperado_tool:
        falhas.append(f"tool: esperava {esperado_tool!r}, veio {result.tool!r}")
    return falhas


# ── Agregação e relatório (funções puras) ─────────────────────
#: Grupos do relatório: comandos (tool, sem LLM) e conversa (LLM). Misturar os
#: dois esconde a latência do LLM — um p50 de "0,01 s" só diria que a maioria
#: das frases era comando.
GROUPS = ("comando", "conversa")


def group_of(r: VoiceResult) -> str:
    return "comando" if r.route == "tool" else "conversa"


def _latency(results: list[VoiceResult]) -> dict:
    etapas: dict[str, list[float]] = {}
    for r in results:
        for etapa, valor in r.steps.items():
            etapas.setdefault(etapa, []).append(valor)
    return {
        etapa: {"p50": percentile(v, 50), "p95": percentile(v, 95), "n": len(v)}
        for etapa, v in etapas.items()
    }


def _targets(latencia: dict) -> dict:
    return {
        etapa: {
            "target": alvo,
            "p50": latencia[etapa]["p50"],
            "p95": latencia[etapa]["p95"],
            "ok": latencia[etapa]["p95"] <= alvo,
        }
        for etapa, alvo in TARGETS.items()
        if etapa in latencia
    }


def summarize_voice(results: list[VoiceResult]) -> dict:
    avaliados = [r for r in results if r.status in {"ok", "falhou"}]
    latencia = _latency(avaliados)
    metas = _targets(latencia)
    por_grupo = {}
    for grupo in GROUPS:
        membros = [r for r in avaliados if group_of(r) == grupo]
        if membros:
            lat = _latency(membros)
            por_grupo[grupo] = {"n": len(membros), "latency": lat, "targets": _targets(lat)}
    acerto = sum(1 for r in avaliados if not r.failures) / len(avaliados) if avaliados else None
    # Controle: a referência acertou e a transcrição não → o erro é do STT.
    stt_culpado = sum(1 for r in avaliados if r.failures and r.ref_ok)
    ref_erradas = sum(1 for r in avaliados if r.ref_ok is False)
    return {
        "kind": "voice",
        "total": len(results),
        "evaluated": len(avaliados),
        "ok": sum(1 for r in avaliados if r.status == "ok"),
        "errored": sum(1 for r in results if r.status == "erro"),
        "decision_accuracy": acerto,
        "stt_caused_failures": stt_culpado,
        "reference_wrong": ref_erradas,
        "wer_corpus": corpus_wer([(r.reference, r.transcript) for r in avaliados]),
        "wer_mean": (sum(r.wer or 0.0 for r in avaliados) / len(avaliados) if avaliados else None),
        "latency": latencia,
        "targets": metas,
        "by_group": por_grupo,
    }


def _s(value: float | None, casas: int = 2) -> str:
    return f"{value:.{casas}f}" if value is not None else "—"


def render_voice(summary: dict, results: list[VoiceResult], *, info: dict, tag: str = "") -> str:
    quando = datetime.now().strftime("%Y-%m-%d %H:%M")
    linhas = [
        f"# Benchmark de voz da Jade — {quando}" + (f" · `{tag}`" if tag else ""),
        "",
        f"{summary['evaluated']} execução(ões) avaliada(s) · {summary['ok']} ok · "
        f"{summary['evaluated'] - summary['ok']} falhou · {summary['errored']} erro",
        "",
        "## Ambiente",
        "",
        f"- STT: faster-whisper `{info['whisper_model']}` · device `{info['whisper_device']}` · "
        f"`{info['whisper_compute']}` · beam {info['whisper_beam']} · VAD ligado",
        f"- Carga do modelo Whisper (uma vez, fora da conta): {_s(info['whisper_load_s'])} s",
        f"- LLM local: `{info['llm_model']}` (aquecido antes dos casos)",
        f"- TTS da Jade: edge-tts `{info['tts_voice']}` (online: a latência de rede entra no TTS)",
        f"- Áudio de teste: sintético, voz `{info['test_voice']}`. **O WER aqui é um piso "
        "otimista** — voz real, microfone e ruído vão piorar.",
        "- Tools simuladas (decisão real, ação não executada).",
        "",
        "## Metas",
        "",
        "| Meta | Grupo | Alvo | p50 | p95 | Situação |",
        "|---|---|---|---|---|---|",
    ]
    for grupo, dados_grupo in summary["by_group"].items():
        for etapa, dados in dados_grupo["targets"].items():
            situacao = "✅ dentro" if dados["ok"] else "❌ acima"
            linhas.append(
                f"| {STEP_LABELS[etapa]} | {grupo} (n={dados_grupo['n']}) | "
                f"≤ {dados['target']:.1f} s | {_s(dados['p50'])} s | {_s(dados['p95'])} s | "
                f"{situacao} |"
            )
    linhas += [
        '| "ok jade" → começar a ouvir | — | ≤ 0,3 s | — | — | não medido: não há modelo '
        "de wake-word treinado nesta máquina |",
        "",
        "> A linha *pipeline atual* é o que o `/voice/chat` faz hoje (resposta inteira, "
        "depois o áudio inteiro). A linha *projeção c/ streaming* soma a 1ª frase pronta "
        "e os primeiros bytes do TTS dela: é o que o streaming da 1ª frase daria, "
        "**ainda não implementado**. Metas comparadas pelo p95 — com poucas execuções "
        "(ex.: conversa n=9) o p95 por posição é o próprio **máximo**: um caso longo "
        "domina a coluna.",
        "",
        "## Latência por etapa",
        "",
        "Comandos vão para uma tool (sem LLM); conversa passa pelo modelo local.",
        "",
        "| Etapa | Comando p50 | Comando p95 | Conversa p50 | Conversa p95 |",
        "|---|---|---|---|---|",
    ]
    for etapa, rotulo in STEP_LABELS.items():
        unidade = "" if etapa == "stt_rtf" else " s"
        celulas: list[str] = []
        for grupo in GROUPS:
            dados = summary["by_group"].get(grupo, {}).get("latency", {}).get(etapa)
            if dados:
                celulas += [f"{_s(dados['p50'])}{unidade}", f"{_s(dados['p95'])}{unidade}"]
            else:
                celulas += ["—", "—"]
        linhas.append(f"| {rotulo} | " + " | ".join(celulas) + " |")
    acerto = summary["decision_accuracy"]
    linhas += [
        "",
        "## Precisão",
        "",
        f"- **WER do STT (corpus):** {_pct(summary['wer_corpus'])} · média por frase: "
        f"{_pct(summary['wer_mean'])}",
        f"- **Decisão certa a partir da transcrição (rota + tool):** {_pct(acerto)}",
        f"- **Falhas causadas pelo STT** (a referência acertou, a transcrição não): "
        f"{summary['stt_caused_failures']}",
        f"- **Casos em que nem o texto de referência decide certo** (caso mal escrito "
        f"ou roteador): {summary['reference_wrong']}",
        "",
        "| Caso | Falado | Transcrito | WER | Tool (controle) | Decisão | Fim da fala → texto |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        decisao = r.tool or r.route or "—"
        marca = "✅" if r.status == "ok" else ("⚠️ erro" if r.status == "erro" else "❌")
        linhas.append(
            f"| `{r.case_id}` | {r.reference} | {r.transcript or r.detail} | "
            f"{_pct(r.wer)} | {r.ref_tool or '—'} | {marca} {decisao} | "
            f"{_s(r.steps.get('speech_end_to_text'))} s |"
        )
    problemas = [r for r in results if r.status != "ok"]
    if problemas:
        linhas += ["", "## Execuções que não passaram", ""]
        for r in problemas:
            motivo = "; ".join(r.failures) or r.detail
            linhas.append(f"- **`{r.case_id}`** — {r.status}: {motivo}")
    return "\n".join(linhas) + "\n"


def _pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "—"


def write_voice(summary: dict, results: list[VoiceResult], *, info: dict, tag: str = "") -> Path:
    import json

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    nome = datetime.now().strftime("%Y-%m-%d-%H%M%S") + f"-{tag or 'voz'}"
    md = REPORTS_DIR / f"{nome}.md"
    md.write_text(render_voice(summary, results, info=info, tag=tag), encoding="utf-8")
    por_caso = [
        {
            "case_id": r.case_id,
            "status": r.status,
            "group": group_of(r),
            "reference": r.reference,
            "transcript": r.transcript,
            "wer": r.wer,
            "route": r.route,
            "tool": r.tool,
            "steps": r.steps,
            "detail": r.detail,
        }
        for r in results
    ]
    (REPORTS_DIR / f"{nome}.json").write_text(
        json.dumps({**summary, "info": info, "results": por_caso}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return md


# ── Entrada ───────────────────────────────────────────────────
def _warm_up(audio: Path) -> float:
    """Carrega o Whisper (devolve o tempo de carga), faz uma transcrição e uma
    chamada ao LLM fora da conta — senão o 1º caso mede o cold start."""
    from interfaces import voice_service

    started = perf_counter()
    voice_service._get_whisper()
    load = perf_counter() - started
    voice_service.transcribe_with_info(audio)
    _new_session().send("oi")
    return load


def main(*, repeat: int = 1, tag: str = "") -> int:
    from bench.runner import health_check, isolated_notes

    try:
        health_check()
    except RuntimeError as e:
        print(f"❌ {e}")
        return 1
    if settings.TTS_BACKEND.lower() != "edge":
        print("❌ O bench de voz mede o TTS pelo edge-tts (JADE_TTS_BACKEND=edge).")
        return 1
    try:
        cases = load_cases(VOICE_CASES)
    except CaseError as e:
        print(f"❌ Caso inválido: {e}")
        return 1

    print(f"🎙️  Gerando áudios de teste ({len(cases)} frases, voz {TEST_VOICE})…")
    for case in cases:
        ensure_audio(case.message)

    from interfaces import voice_service

    resultados: list[VoiceResult] = []
    with isolated_notes(), simulated_tools():
        print("🔥 Aquecendo Whisper e LLM…")
        load = _warm_up(ensure_audio(cases[0].message))
        total = len(cases) * repeat
        feito = 0
        for _ in range(repeat):
            for case in cases:
                feito += 1
                print(f"[{feito}/{total}] {case.id} … ", end="", flush=True)
                r = run_voice_case(case)
                resultados.append(r)
                print(f"{r.status} · {r.transcript!r}")

    info = {
        "whisper_model": settings.WHISPER_MODEL,
        "whisper_device": voice_service.WHISPER_DEVICE,
        "whisper_compute": voice_service.WHISPER_COMPUTE_TYPE,
        "whisper_beam": voice_service.WHISPER_BEAM_SIZE,
        "whisper_load_s": load,
        "llm_model": settings.OLLAMA_MODEL,
        "tts_voice": settings.TTS_VOICE,
        "test_voice": TEST_VOICE,
        "repeat": repeat,
    }
    resumo = summarize_voice(resultados)
    caminho = write_voice(resumo, resultados, info=info, tag=tag)
    print(f"\n📄 Relatório de voz: {caminho}")
    return 0
