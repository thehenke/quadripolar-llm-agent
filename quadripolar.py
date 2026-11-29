#!/usr/bin/env python3
"""Quadripolar LLM agent for disinformation detection: reproduction package.

Usage
  python quadripolar.py evaluate [--split test]
  python quadripolar.py run --corpus recent --split test --config C6v21 \
      --base-url http://localhost:8000/v1 --out runs/recent_test_C6v21.jsonl
  python quadripolar.py score runs/recent_test_C6v21.jsonl

See README.md.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
CORPORA = ["recent", "fr2", "fakebr", "liar"]
NAMES = {"recent": "Recent", "fr2": "FR2", "fakebr": "Fake.Br", "liar": "LIAR"}

SHORT_MAX_CHARS = 350
STYLE_MIN = 0.8
RULE_CONFIDENCE = 0.85


def load_split(corpus, split):
    return pd.read_csv(ROOT / "data" / f"{corpus}_{split}.csv", dtype={"id": str})


def load_evidence(item_id):
    path = ROOT / "evidence" / f"{item_id}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def load_outputs(corpus, split):
    with open(ROOT / "outputs" / f"{corpus}_{split}.jsonl", encoding="utf-8") as f:
        return {r["id"]: r for r in map(json.loads, f)}


# ---------------------------------------------------------------- prompts

_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def render(name, **kw):
    template = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    return _PLACEHOLDER.sub(lambda m: str(kw.get(m.group(1), "")), template)


# ------------------------------------------------------------- JSON parsing

EXPECTED_KEYS = {
    "epistemologica": ["conceitos_chave", "entidades", "entidades_verificaveis", "autoridade_fabricada_suspeita",
                       "sequestro_semantico", "is_opiniao", "is_ironia", "warrant_epistemico"],
    "morfologica": ["sinais_positivos", "sinais_negativos", "clickbait", "sensacionalismo_score",
                    "verbos_imperativos", "caps_abuso", "pontuacao_anomala", "titulo_corpo_incoerente",
                    "diagnostico", "texto_degradado"],
    "teorica": ["hipoteses_veracidade", "hipoteses_falsidade", "arquetipos_desinformacao",
                "contradicao_interna", "falacias_identificadas"],
    "tecnica": ["n_evidencias", "nli_entails", "nli_contradicts", "nli_neutral", "veredito_evidencia",
                "alegacao_extraordinaria", "cobertura_esperada_ausente", "evidencia_citada", "citacao_suporte"],
    "veredito": ["verdict", "content_type", "fake_type", "confidence", "polo_decisivo",
                 "evidencia_citada", "rationale"],
}
OPTIONAL_KEYS = {"veredito": {"rationale"}, "tecnica": {"nli_neutral", "citacao_suporte"}}
ENUMS = {
    "morfologica": {"diagnostico": ["factual", "hibrido", "opinativo", "clickbait"]},
    "tecnica": {"veredito_evidencia": ["suporta", "refuta", "inconclusivo"]},
    "veredito": {"verdict": ["verdadeira", "falsa"], "content_type": ["factual", "opiniao", "ironia"],
                 "fake_type": ["desinformacao", "misinformacao", "clickbait", "rumor", "golpe"],
                 "polo_decisivo": ["tecnico", "teorico", "morfologico", "epistemologico"]},
}
SYNONYMS = {"fake_type": {"boato": "rumor", "hoax": "rumor"}}


def _candidates(text):
    out = []
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        out.append(fence.group(1))
    start = text.find("{")
    if start != -1:
        depth = 0
        for i in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            if depth == 0 and text[i] == "}":
                out.append(text[start:i + 1])
                break
    return out


def _clean(block):
    b = block.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    b = re.sub(r",(\s*[}\]])", r"\1", b)
    for a, c in (("None", "null"), ("True", "true"), ("False", "false")):
        b = re.sub(rf"\b{a}\b", c, b)
    return b


def _by_schema(block, keys):
    found = sorted((m.start(), m.end(), k) for k in keys
                   for m in [re.search(rf'"{re.escape(k)}"\s*:\s*', block)] if m)
    out = {}
    for i, (_, start, key) in enumerate(found):
        end = found[i + 1][0] if i + 1 < len(found) else len(block)
        raw = re.sub(r"[,\s]*$", "", block[start:end].strip())
        raw = re.sub(r"\}\s*```?\s*$", "", raw).strip().rstrip(",").strip()
        if not raw:
            continue
        try:
            out[key] = json.loads(raw)
            continue
        except json.JSONDecodeError:
            pass
        if raw.startswith("["):
            inner = re.sub(r"\]\s*$", "", raw[1:]).strip()
            out[key] = [x.strip().strip('"').strip() for x in re.split(r'"\s*,\s*"', inner.strip('"')) if x.strip()] if inner else []
        elif raw.startswith('"'):
            out[key] = raw.strip('"').strip()
        elif raw in ("true", "false"):
            out[key] = raw == "true"
        elif raw == "null":
            out[key] = None
        else:
            try:
                out[key] = float(raw) if "." in raw else int(raw)
            except ValueError:
                out[key] = raw.strip('"')
    return out or None


def extract_json(text, keys=None):
    if not text:
        return None
    cands = _candidates(text)

    def complete(obj):
        missing = [k for k in keys or [] if k not in obj]
        for c in cands or [text]:
            if not missing:
                break
            for k, v in (_by_schema(c, missing) or {}).items():
                obj.setdefault(k, v)
            missing = [k for k in keys if k not in obj]
        return obj

    for transform in (lambda c: c, _clean):
        for c in cands:
            try:
                obj = json.loads(transform(c))
                if isinstance(obj, dict):
                    return complete(obj)
            except json.JSONDecodeError:
                pass
    if keys:
        for c in cands or [text]:
            obj = _by_schema(c, keys)
            if obj:
                return obj
    return None


def fix_keys(pole, signal):
    if not isinstance(signal, dict):
        return signal
    expected = EXPECTED_KEYS.get(pole, [])
    extras = [k for k in signal if k not in expected]
    for k in [k for k in expected if k not in signal]:
        cand = difflib.get_close_matches(k, extras, n=1, cutoff=0.85)
        if cand:
            signal[k] = signal.pop(cand[0])
            extras.remove(cand[0])
    return signal


def _strip_accents(v):
    if not isinstance(v, str):
        return v
    return "".join(ch for ch in unicodedata.normalize("NFD", v) if unicodedata.category(ch) != "Mn")


def is_valid(pole, signal):
    if not isinstance(signal, dict):
        return False
    missing = [k for k in EXPECTED_KEYS.get(pole, []) if k not in signal and k not in OPTIONAL_KEYS.get(pole, set())]
    for field, allowed in ENUMS.get(pole, {}).items():
        v = _strip_accents(signal.get(field))
        v = SYNONYMS.get(field, {}).get(v, v)
        if v is not None and v not in allowed:
            return False
    return not missing


# --------------------------------------------------------------- LLM client

class LLM:
    MIN_GEN = 384
    CHARS_PER_TOKEN = 2.5

    def __init__(self, base_url, model, api_key="EMPTY", max_model_len=8192, timeout=600.0,
                 retry_temperature=0.7, validate_retries=2):
        from openai import OpenAI
        self.base_url, self.model, self.api_key = base_url.rstrip("/"), model, api_key
        self.max_model_len, self.retry_temperature, self.validate_retries = max_model_len, retry_temperature, validate_retries
        self.client = OpenAI(base_url=self.base_url, api_key=api_key, timeout=timeout)

    def _count(self, text):
        import httpx
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        try:
            r = httpx.post(f"{root}/tokenize", timeout=30, headers={"Authorization": f"Bearer {self.api_key}"},
                           json={"model": self.model, "messages": [{"role": "user", "content": text}]})
            r.raise_for_status()
            return int(r.json()["count"])
        except Exception:
            return int(len(text) / self.CHARS_PER_TOKEN)

    def _fit(self, text, min_gen=None):
        margin = 32
        limit = self.max_model_len - max(self.MIN_GEN, min_gen or 0) - margin
        n = self._count(text)
        for _ in range(3):
            if n <= limit:
                break
            keep = int(len(text) * limit / n * 0.95)
            text = text[:int(keep * 0.6)] + "\n\n[...trecho omitido por limite de contexto...]\n\n" + text[-int(keep * 0.4):]
            n = self._count(text)
        return text, max(self.max_model_len - n - margin, self.MIN_GEN)

    def generate(self, prompt, temperature=0.0, min_gen=None, retries=3):
        prompt, max_tokens = self._fit(prompt, min_gen)
        for attempt in range(retries + 1):
            try:
                r = self.client.chat.completions.create(
                    model=self.model, messages=[{"role": "user", "content": prompt}],
                    temperature=temperature, max_tokens=max_tokens,
                    extra_body={"chat_template_kwargs": {"enable_thinking": False}})
                return r.choices[0].message.content or ""
            except Exception as e:
                if attempt == retries:
                    print(f"call failed: {e}", file=sys.stderr)
                    return ""
                time.sleep(2 * 2 ** attempt)

    def pole(self, prompt_name, schema, **kw):
        prompt = render(prompt_name, **kw)
        text, parsed = "", None
        for attempt in range(self.validate_retries + 1):
            first = attempt == 0
            text = self.generate(prompt, temperature=0.0 if first else self.retry_temperature,
                                 min_gen=None if first else 2048)
            parsed = fix_keys(schema, extract_json(text, EXPECTED_KEYS.get(schema)))
            if is_valid(schema, parsed):
                break
        return text, parsed


# ------------------------------------------------------- Technical pole

def detect_language(text):
    markers = {"de", "da", "do", "que", "não", "para", "com", "uma", "por", "mais"}
    words = text.lower().split()[:80]
    if not words:
        return "pt"
    return "pt" if sum(w.strip(".,;:!?") in markers for w in words) / len(words) > 0.06 else "en"


def evidence_context(evidence):
    if not evidence or not evidence.get("sources"):
        if evidence and evidence.get("busca_ok") is False:
            return ("(A BUSCA FALHOU por erro técnico — timeout/indisponibilidade do "
                    "serviço. Isto NÃO é informação sobre a notícia: não conte a ausência "
                    "de evidência como indício de falsidade nem de veracidade.)")
        return "(a busca foi executada e não encontrou fontes relevantes sobre esta alegação)"
    parts = ["⚠️ COMO ESTA BUSCA FOI FEITA: foram disparadas DUAS consultas — uma pelo "
             "assunto da notícia e outra procurando ATIVAMENTE por desmentidos "
             "('é falso', 'boato', 'checagem'). Portanto é ESPERADO que apareçam matérias "
             "de agências de checagem aqui. Uma matéria que DESMENTE a alegação é "
             "`contradicts` (evidência de FALSIDADE) — nunca `entails`. Leia cada trecho "
             "perguntando: esta fonte AFIRMA o fato alegado, ou o REFUTA?\n"]
    parts += [f"[{i}] {s.get('title', '')} ({s.get('url', '')})\n{s.get('trecho', '')}"
              for i, s in enumerate(evidence["sources"], 1)]
    return "\n\n".join(parts)


_DEBUNK = re.compile(r"\b(é falso|e falso|boato|não é verdade|nao e verdade|fora de contexto|"
                     r"desmente|enganos[oa]|fake|checagem)", re.I)


def _norm_quote(t):
    t = unicodedata.normalize("NFKC", str(t)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[\"'“”‘’«»]", "", t)).strip()


def verify_refutation(signal, evidence):
    if not isinstance(signal, dict) or signal.get("veredito_evidencia") != "refuta":
        return signal
    corpus = _norm_quote(" ".join(f"{s.get('title', '')} {s.get('trecho', '')}"
                                  for s in (evidence or {}).get("sources") or []))
    literal = lambda q: bool(q) and _norm_quote(q)[:40] in corpus
    ok = [a for a in signal.get("afirmacoes") or [] if isinstance(a, dict) and a.get("central")
          and a.get("status") == "contradita" and literal(a.get("citacao_evento")) and literal(a.get("citacao_divergente"))]
    if ok or _DEBUNK.search(corpus):
        return {**signal, "refuta_verificada": True}
    return {**signal, "veredito_evidencia": "inconclusivo", "refuta_verificada": False,
            "veredito_evidencia_modelo": "refuta"}


# ------------------------------------------------- v2.1 rule aggregator

def _style(morf):
    try:
        s = float((morf or {}).get("sensacionalismo_score") or 0)
    except (TypeError, ValueError):
        s = 0.0
    return bool((morf or {}).get("clickbait")) or s >= STYLE_MIN


def decide(text, tec, morf=None, teor=None, short_max=SHORT_MAX_CHARS):
    tec, morf, teor = tec if isinstance(tec, dict) else {}, morf if isinstance(morf, dict) else {}, teor if isinstance(teor, dict) else {}
    ev = tec.get("veredito_evidencia")
    claims = [a for a in tec.get("afirmacoes") or [] if isinstance(a, dict)]
    central = [a for a in claims if a.get("central")]
    conf = sum(a.get("status") == "confirmada" for a in central)
    contr = sum(a.get("status") == "contradita" for a in central)
    first = bool(claims) and claims[0].get("status") == "contradita"
    strong = ev == "refuta" and (first or contr / max(conf + contr, 1) >= 0.5)
    style = _style(morf)
    corrob = bool(tec.get("alegacao_extraordinaria")) or bool(teor.get("contradicao_interna"))
    short = len(text or "") <= short_max
    if strong and (short or style):
        return "falsa", "R1"
    if ev == "refuta" and short:
        return "falsa", "R2"
    if style and corrob:
        return "falsa", "R3"
    if ev == "suporta" and not style:
        return "verdadeira", "R4"
    if ev == "inconclusivo" and conf >= 1 and not style:
        return "verdadeira", "R5"
    if ev == "inconclusivo" and conf == 0 and not style and short:
        return "falsa", "R6"
    return None, "abstain"


# --------------------------------------------- v1 / v2 verdict panels

def _g(signals, pole, key, default=None):
    d = signals.get(pole)
    return d.get(key, default) if isinstance(d, dict) else default


def _rule_v1(signals):
    g = lambda p, k: _g(signals, p, k)
    clickbait = bool(g("morfologica", "clickbait"))
    try:
        sensac = float(g("morfologica", "sensacionalismo_score") or 0)
    except (TypeError, ValueError):
        sensac = 0.0
    morf = clickbait or sensac >= 0.8
    extraord = bool(g("tecnica", "alegacao_extraordinaria"))
    contrad = bool(g("teorica", "contradicao_interna"))
    refuta = g("tecnica", "veredito_evidencia") == "refuta"
    if bool(g("morfologica", "texto_degradado")) and not morf:
        if refuta:
            return "➤ REGRA (medida): evidência externa REFUTA → **falsa**, confiança alta."
        if extraord:
            return ("➤ REGRA (medida): texto SEM forma analisável (declaração curta), então a "
                    "âncora morfológica não se aplica. Nesse caso a âncora é a **alegação "
                    "extraordinária**, presente aqui → aponta para **falsa**, com confiança "
                    "moderada (a regra acerta 59% neste tipo de texto — bem menos que nos "
                    "textos longos).")
        return ("➤ REGRA (medida): texto SEM forma analisável e sem alegação extraordinária "
                "→ **verdadeira**, confiança moderada. Neste tipo de texto os polos "
                "produzem pouco sinal; não invente indício.")
    if refuta:
        return ("➤ REGRA (medida): evidência externa REFUTA a alegação → **falsa**, "
                "confiança alta. É o sinal mais confiável do sistema (100% de acerto).")
    if morf and (extraord or contrad):
        anchor = "clickbait" if clickbait else f"sensacionalismo {sensac}"
        corrob = "alegação extraordinária" if extraord else "contradição interna"
        return (f"➤ REGRA (medida): âncora morfológica ({anchor}) + corroborante "
                f"({corrob}) → **falsa**. Esta combinação acerta 81% (P 80%, R 83%).")
    if morf or extraord or contrad:
        present = ", ".join(x for x, v in (("sinal morfológico", morf), ("alegação extraordinária", extraord),
                                           ("contradição interna", contrad)) if v)
        missing = ("falta a âncora morfológica (clickbait ou sensacionalismo ≥0.6)"
                   if not morf else "falta um corroborante")
        return (f"➤ REGRA (medida): há sinal isolado ({present}), mas {missing}. "
                f"Isoladamente NÃO basta para 'falsa' — foi essa combinação incompleta "
                f"que gerou 9 dos 11 falsos positivos medidos. Incline para "
                f"**verdadeira**, salvo razão concreta e específica em contrário.")
    return "➤ REGRA (medida): nenhum sinal discriminativo presente → **verdadeira**."


def panel_v1(signals):
    if not signals:
        return "(sem sinais estruturados)"
    g = lambda p, k: _g(signals, p, k)
    lines = []
    if isinstance(signals.get("epistemologica"), dict):
        lines.append(f"- Epistemológico: opinião={g('epistemologica', 'is_opiniao')} | "
                     f"ironia={g('epistemologica', 'is_ironia')} | "
                     f"AUTORIDADE FABRICADA={g('epistemologica', 'autoridade_fabricada_suspeita')} | "
                     f"sequestro semântico={g('epistemologica', 'sequestro_semantico')}")
    if isinstance(signals.get("morfologica"), dict):
        lines.append(f"- Morfológico: sensacionalismo={g('morfologica', 'sensacionalismo_score')} | "
                     f"clickbait={g('morfologica', 'clickbait')} | "
                     f"título incoerente com corpo={g('morfologica', 'titulo_corpo_incoerente')} | "
                     f"diagnóstico={g('morfologica', 'diagnostico')} | "
                     f"texto degradado={g('morfologica', 'texto_degradado')}")
    if isinstance(signals.get("teorica"), dict):
        lines.append(f"- Teórico: CONTRADIÇÃO INTERNA={g('teorica', 'contradicao_interna')} | "
                     f"arquétipos de desinformação={g('teorica', 'arquetipos_desinformacao') or []} | "
                     f"falácias={g('teorica', 'falacias_identificadas') or []}")
    if isinstance(signals.get("tecnica"), dict):
        lines.append(f"- Técnico: evidências={g('tecnica', 'n_evidencias')} | "
                     f"veredito da evidência={g('tecnica', 'veredito_evidencia')} | "
                     f"entails={g('tecnica', 'nli_entails')} contradicts={g('tecnica', 'nli_contradicts')} | "
                     f"alegação extraordinária={g('tecnica', 'alegacao_extraordinaria')} | "
                     f"cobertura esperada ausente={g('tecnica', 'cobertura_esperada_ausente')}")
    lines += ["", _rule_v1(signals)]
    return "\n".join(lines)


def _rule_v2(signals):
    g = lambda p, k: _g(signals, p, k)
    ev = g("tecnica", "veredito_evidencia")
    morf = _style(signals.get("morfologica"))
    extraord = bool(g("tecnica", "alegacao_extraordinaria"))
    contrad = bool(g("teorica", "contradicao_interna"))
    if ev == "refuta":
        div = g("tecnica", "afirmacao_divergente")
        return "➤ REGRA: evidência externa REFUTA" + (f" ({div})" if div else "") + " → **falsa**, confiança alta."
    if ev == "suporta":
        if morf and (extraord or contrad):
            return ("➤ REGRA: afirmações centrais confirmadas por fonte, mas há âncora de "
                    "estilo + corroborante. Pese os dois; na dúvida a confirmação externa "
                    "com citação prevalece.")
        return "➤ REGRA: todas as afirmações centrais CONFIRMADAS com citação literal → **verdadeira**."
    if isinstance(signals.get("tecnica"), dict) and ev == "inconclusivo":
        try:
            conf = int(g("tecnica", "n_confirmadas") or 0)
        except (TypeError, ValueError):
            conf = 0
        if conf >= 1:
            return ("➤ REGRA: evidência inconclusiva, mas o NÚCLEO da notícia foi confirmado "
                    "nas fontes (nenhuma contradição) → pende para **verdadeira**, salvo "
                    "detalhe concretamente implausível.")
        return ("➤ REGRA: evidência inconclusiva e NENHUMA afirmação central confirmada nas "
                "fontes → pende para **falsa** (confiança moderada).")
    if morf and (extraord or contrad):
        return "➤ REGRA: âncora de estilo + corroborante → **falsa**."
    return ("➤ Sem regra decisiva. Tom sóbrio não prova veracidade, mas 'falsa' exige "
            "razão CONCRETA e específica (órgão sem competência, número fora de escala, "
            "rito impossível, sinal de estilo com corroborante). Sem isso, pende para "
            "**verdadeira** com confiança baixa.")


def panel_v2(signals):
    base = panel_v1(signals).split("\n\n➤")[0]
    lines = [] if base.startswith("(sem sinais") else [base]
    t = signals.get("tecnica") if isinstance(signals.get("tecnica"), dict) else None
    if t is not None:
        lines.append(f"- Técnico (por afirmação): evento coberto={t.get('evento_coberto')} | "
                     f"confirmadas={t.get('n_confirmadas')} contraditas={t.get('n_contraditas')} | "
                     f"DETALHE CENTRAL AUSENTE={t.get('detalhe_central_ausente')} | "
                     f"divergência={t.get('afirmacao_divergente')}")
    lines += ["", _rule_v2(signals)]
    return "\n".join(lines)


def technical_for_verdict_v1(prose, signal):
    if not isinstance(signal, dict) or signal.get("veredito_evidencia") != "suporta":
        return prose
    return ("⚠️ NOTA DO SISTEMA — a busca encontrou material sobre o MESMO ASSUNTO, mas "
            "isso NÃO corrobora a alegação. A consulta foi construída a partir do próprio "
            "texto da notícia, então recuperar conteúdo relacionado é esperado mesmo quando "
            "a alegação é falsa. Trate esta evidência como INCONCLUSIVA e decida pelos "
            "demais polos. (Só `refuta` conta como evidência forte.)\n\n" + prose)


def technical_for_verdict_v2(prose, signal):
    if isinstance(signal, dict) and signal.get("refuta_verificada") is False:
        return ("⚠️ NOTA DO SISTEMA — o polo técnico concluiu 'refuta', mas as citações que "
                "sustentariam a contradição NÃO foram encontradas nos trechos das fontes. "
                "Trate a evidência como INCONCLUSIVA.\n\n" + prose)
    return prose


# ------------------------------------------------------------ the agent

CONFIGS = {
    "C1": ([], 1, "llm"), "C2": (["morfologica"], 1, "llm"), "C3": (["epistemologica"], 1, "llm"),
    "C4": (["tecnica"], 1, "llm"), "C5": (["teorica"], 1, "llm"),
    "C6": (["epistemologica", "morfologica", "teorica", "tecnica"], 1, "llm"),
    "C4v2": (["tecnica"], 2, "llm"), "C6v2": (["epistemologica", "morfologica", "teorica", "tecnica"], 2, "llm"),
    "C4v21": (["tecnica"], 2, "rule"), "C6v21": (["epistemologica", "morfologica", "teorica", "tecnica"], 2, "rule"),
}


def verdict_from_json(parsed):
    v = parsed.get("verdict") if isinstance(parsed, dict) else None
    try:
        c = float(parsed.get("confidence"))
    except (TypeError, ValueError, AttributeError):
        c = 0.5
    return (1 if v == "falsa" else 0), c


def run_item(llm, item_id, text, config):
    poles, version, aggregator = CONFIGS[config]
    prose, signals = {}, {}
    for pole in poles:
        if pole == "tecnica":
            evidence = load_evidence(item_id)
            prose[pole], signals[pole] = llm.pole("tecnica_nli" if version == 1 else "tecnica_nli_v2", "tecnica",
                                                  noticia=text, evidencia=evidence_context(evidence))
            if version == 2:
                signals[pole] = verify_refutation(signals[pole], evidence)
        else:
            prose[pole], signals[pole] = llm.pole(pole, pole, noticia=text)

    out = {"id": item_id, "config": config, "signals": signals}
    if aggregator == "rule":
        v, rule = decide(text, signals.get("tecnica"), signals.get("morfologica"), signals.get("teorica"))
        if v is not None:
            out.update(pred=int(v == "falsa"), confidence=RULE_CONFIDENCE, rule=rule)
            return out
        _, parsed = llm.pole("veredito", "veredito", noticia=text, data_hoje=datetime.now().strftime("%Y-%m-%d"),
                             painel_sinais=panel_v1({}))
        out["pred"], out["confidence"] = verdict_from_json(parsed)
        out["rule"] = "abstain"
        return out

    v2 = version == 2
    _, parsed = llm.pole(
        "veredito_v2" if v2 else "veredito", "veredito", noticia=text, data_hoje=datetime.now().strftime("%Y-%m-%d"),
        analise_epistemiologica=prose.get("epistemologica", ""), analise_morfologica=prose.get("morfologica", ""),
        analise_teorica=prose.get("teorica", ""),
        analise_tecnica=(technical_for_verdict_v2 if v2 else technical_for_verdict_v1)(prose.get("tecnica", ""), signals.get("tecnica")),
        painel_sinais=(panel_v2 if v2 else panel_v1)(signals))
    out["pred"], out["confidence"] = verdict_from_json(parsed)
    out["verdict_json"] = parsed
    return out


def cmd_run(a):
    llm = LLM(a.base_url, a.model, api_key=a.api_key, max_model_len=a.max_model_len)
    data = load_split(a.corpus, a.split)
    if a.limit:
        data = data.head(a.limit)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if os.path.exists(a.out):
        with open(a.out, encoding="utf-8") as f:
            done = {json.loads(line)["id"] for line in f}
    todo = [r for r in data.itertuples() if r.id not in done]
    lock = threading.Lock()

    def one(r):
        res = run_item(llm, r.id, r.text, a.config)
        res.update(corpus=a.corpus, split=a.split, label=int(r.label))
        with lock, open(a.out, "a", encoding="utf-8") as f:
            f.write(json.dumps(res, ensure_ascii=False) + "\n")

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        list(ex.map(one, todo))
    print(f"{len(todo)} items written to {a.out}")
    cmd_score(argparse.Namespace(files=[a.out]))


# ------------------------------------------------------------- statistics

def f1(y, p):
    tp = ((p == 1) & (y == 1)).sum(-1)
    fp = ((p == 1) & (y == 0)).sum(-1)
    fn = ((p == 0) & (y == 1)).sum(-1)
    return 100 * 2 * tp / np.maximum(2 * tp + fp + fn, 1)


def wilson(k, n, z=1.96):
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return 100 * (c - h), 100 * (c + h)


def mcnemar(y, a, b):
    from scipy.stats import binomtest
    ok_a, ok_b = a == y, b == y
    wins, losses = int((ok_a & ~ok_b).sum()), int((~ok_a & ok_b).sum())
    return wins, losses, (binomtest(wins, wins + losses).pvalue if wins + losses else 1.0)


def holm(pvals):
    order = np.argsort(pvals)
    m, out, running = len(pvals), np.empty(len(pvals)), 0.0
    for rank, i in enumerate(order):
        running = max(running, (m - rank) * pvals[i])
        out[i] = min(running, 1.0)
    return out


def metrics(y, p, s):
    from sklearn.metrics import roc_auc_score
    tp = int(((p == 1) & (y == 1)).sum()); fp = int(((p == 1) & (y == 0)).sum()); fn = int(((p == 0) & (y == 1)).sum())
    lo, hi = wilson(int((p == y).sum()), len(y))
    return dict(F1=float(f1(y, p)), Acc=100 * float((p == y).mean()), Acc_lo=lo, Acc_hi=hi,
                AUC=100 * roc_auc_score(y, s), Prec=100 * tp / max(tp + fp, 1), Rec=100 * tp / max(tp + fn, 1),
                FPR=100 * fp / max(int((y == 0).sum()), 1))


def predictions(corpus, split, short_max=SHORT_MAX_CHARS, drop=()):
    data = load_split(corpus, split)
    outs = load_outputs(corpus, split)
    rows = []
    for r in data.itertuples():
        o = outs[r.id]
        sig = o["signals"]
        tec = verify_refutation(sig.get("tecnica_v2"), load_evidence(r.id))
        c1 = o["v1"]["C1"]
        row = {"id": r.id, "text": r.text, "label": int(r.label)}
        for k, v in o["v1"].items():
            row[f"{k} v1"] = v["pred"]
            row[f"{k} v1 score"] = v["confidence"] if v["pred"] else 1 - v["confidence"]
        for cfg, parts in (("C4 v2.1", {"tec"}), ("C6 v2.1", {"tec", "morf", "teor"})):
            parts = parts - set(drop)
            v, rule = decide(r.text, tec if "tec" in parts else {}, sig.get("morfologica") if "morf" in parts else {},
                             sig.get("teorica") if "teor" in parts else {}, short_max)
            row[cfg] = c1["pred"] if v is None else int(v == "falsa")
            row[f"{cfg} score"] = row["C1 v1 score"] if v is None else (RULE_CONFIDENCE if v == "falsa" else 0.15)
            row[f"{cfg} rule"] = rule
        row["tec_signal"], row["pole_signals"] = tec, sig
        rows.append(row)
    return pd.DataFrame(rows)


def c7_features(df):
    feats = []
    for r in df.itertuples():
        sig = r.pole_signals
        t, mf, tf, e = r.tec_signal or {}, sig.get("morfologica") or {}, sig.get("teorica") or {}, sig.get("epistemologica") or {}
        claims = [a for a in t.get("afirmacoes") or [] if isinstance(a, dict)]
        central = [a for a in claims if a.get("central")]
        ev = t.get("veredito_evidencia")
        try:
            sens = float(mf.get("sensacionalismo_score") or 0)
        except (TypeError, ValueError):
            sens = 0.0
        short = int(len(str(r.text)) <= SHORT_MAX_CHARS)
        feats.append(dict(
            tec_refuta=int(ev == "refuta"), tec_suporta=int(ev == "suporta"),
            tec_n_conf=sum(a.get("status") == "confirmada" for a in central),
            tec_n_contr=sum(a.get("status") == "contradita" for a in central),
            tec_principal_contr=int(bool(claims) and claims[0].get("status") == "contradita"),
            tec_extraordinaria=int(bool(t.get("alegacao_extraordinaria"))),
            tec_refuta_curto=int(ev == "refuta") * short, tec_refuta_longo=int(ev == "refuta") * (1 - short),
            morf_clickbait=int(bool(mf.get("clickbait"))), morf_sensac=sens,
            teor_contradicao=int(bool(tf.get("contradicao_interna"))),
            epis_autoridade_fabricada=int(bool(e.get("autoridade_fabricada_suspeita"))),
            epis_opiniao=int(bool(e.get("is_opiniao"))),
            epis_warrant={"alto": 2, "medio": 1, "médio": 1, "baixo": 0}.get(str(e.get("warrant_epistemico")).lower(), 1),
            curto=short))
    return pd.DataFrame(feats)


POLE_FEATURES = {
    "tec": ["tec_refuta", "tec_suporta", "tec_n_conf", "tec_n_contr", "tec_principal_contr",
            "tec_extraordinaria", "tec_refuta_curto", "tec_refuta_longo"],
    "morf": ["morf_clickbait", "morf_sensac"], "teor": ["teor_contradicao"],
    "epis": ["epis_autoridade_fabricada", "epis_opiniao", "epis_warrant"],
}
ALL_FEATURES = [f for g in POLE_FEATURES.values() for f in g] + ["c1_score", "curto"]


def features(df):
    x = c7_features(df)
    x["c1_score"] = df["C1 v1 score"].values
    return x


def fit_logistic(x, y):
    from sklearn.linear_model import LogisticRegressionCV
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    return make_pipeline(StandardScaler(), LogisticRegressionCV(Cs=10, cv=5, max_iter=5000, random_state=0)).fit(x, y)


def cmd_evaluate(a):
    cfgs = ["C1 v1", "C2 v1", "C3 v1", "C4 v1", "C5 v1", "C6 v1", "C4 v2.1", "C6 v2.1"]
    pr = {c: predictions(c, a.split) for c in CORPORA}
    rng = np.random.default_rng(20261002)

    print(f"\n== Main results ({a.split} split): F1, accuracy [95% Wilson], ROC-AUC, precision, recall, FPR")
    rows, tests = [], []
    for c in CORPORA:
        d = pr[c]
        y = d.label.values
        idx = rng.integers(0, len(y), size=(10_000, len(y)))
        base = d["C1 v1"].values
        for k in cfgs:
            m = metrics(y, d[k].values, d[f"{k} score"].values)
            diff = f1(y[idx], d[k].values[idx]) - f1(y[idx], base[idx])
            rows.append(dict(corpus=NAMES[c], config=k, F1=m["F1"], Acc=m["Acc"],
                             Acc_CI=f"[{m['Acc_lo']:.0f}-{m['Acc_hi']:.0f}]", AUC=m["AUC"], Prec=m["Prec"],
                             Rec=m["Rec"], FPR=m["FPR"], dF1_vs_C1=m["F1"] - float(f1(y, base)),
                             dF1_CI=f"[{np.percentile(diff, 2.5):+.1f}, {np.percentile(diff, 97.5):+.1f}]"))
            if k != "C1 v1":
                w, l, p = mcnemar(y, d[k].values, base)
                tests.append(dict(corpus=NAMES[c], config=k, wins=w, losses=l, p=p))
    print(pd.DataFrame(rows).round(1).to_string(index=False))

    t = pd.DataFrame(tests)
    prim = t.config == "C6 v2.1"
    t.loc[prim, "p_holm_primary"] = holm(t.loc[prim, "p"].values)
    t["p_holm_grid"] = holm(t.p.values)
    print("\n== McNemar against C1 (exact), Holm-adjusted")
    print(t.to_string(index=False, float_format=lambda v: f"{v:.1e}"))

    print("\n== Rules of the v2.1 decision list: support / confidence (%)")
    rule_rows = []
    allp = pd.concat([pr[c].assign(corpus=c) for c in CORPORA])
    for rule in ["R1", "R2", "R3", "R4", "R5", "R6", "abstain"]:
        line = {"rule": rule}
        for c, d in list(pr.items()) + [("all", allp)]:
            sel = d["C6 v2.1 rule"] == rule
            ok = (d.loc[sel, "C6 v2.1"] == d.loc[sel, "label"]).mean() if sel.any() else np.nan
            okc1 = d.loc[sel, "C1 v1"] == d.loc[sel, "label"]
            okv = d.loc[sel, "C6 v2.1"] == d.loc[sel, "label"]
            line[c] = f"{100 * sel.mean():.0f} / {100 * ok:.0f}" if sel.any() else "-"
            if c != "all":
                line[f"net {c}"] = int((okv & ~okc1).sum() - (~okv & okc1).sum())
        rule_rows.append(line)
    print(pd.DataFrame(rule_rows).to_string(index=False))

    print("\n== Ablation of the v2.1 aggregator (F1)")
    variants = {"full": {}, "never short": {"short_max": -1}, "always short": {"short_max": 10 ** 9},
                "without Morphological": {"drop": ("morf",)}, "without Theoretical": {"drop": ("teor",)},
                "without Technical": {"drop": ("tec",)}}
    abl = []
    for name, kw in variants.items():
        line = {"variant": name}
        for c in CORPORA:
            d = predictions(c, a.split, **kw)
            line[NAMES[c]] = float(f1(d.label.values, d["C6 v2.1"].values))
        abl.append(line)
    print(pd.DataFrame(abl).round(1).to_string(index=False))

    if a.split == "test":
        print("\n== Learned aggregator C7 (test F1 / ROC-AUC), fitted on the development splits")
        from sklearn.metrics import roc_auc_score
        dev = {c: predictions(c, "dev") for c in CORPORA}
        xd = {c: features(dev[c]) for c in CORPORA}
        xt = {c: features(pr[c]) for c in CORPORA}
        pooled = fit_logistic(pd.concat(xd.values())[ALL_FEATURES], pd.concat([dev[c].label for c in CORPORA]))
        sets = {"C7 pooled": None, "C7 per corpus": ALL_FEATURES, "C1 score only": ["c1_score"]}
        sets.update({f"+ {p}": POLE_FEATURES[p] + ["c1_score"] + (["curto"] if p == "tec" else []) for p in POLE_FEATURES})
        out = []
        for name, cols in sets.items():
            line = {"aggregator": name}
            for c in CORPORA:
                y = pr[c].label.values
                model = pooled if cols is None else fit_logistic(xd[c][cols], dev[c].label)
                s = model.predict_proba(xt[c][ALL_FEATURES if cols is None else cols])[:, 1]
                line[NAMES[c]] = f"{float(f1(y, (s >= 0.5).astype(int))):.1f} / {100 * roc_auc_score(y, s):.1f}"
            out.append(line)
        print(pd.DataFrame(out).to_string(index=False))


def cmd_score(a):
    for path in a.files:
        with open(path, encoding="utf-8") as f:
            r = pd.DataFrame(map(json.loads, f))
        y, p = r.label.values, r.pred.values
        s = np.where(p == 1, r.confidence, 1 - r.confidence)
        m = metrics(y, p, s) if len(set(y)) > 1 else {"F1": float(f1(y, p)), "Acc": 100 * float((p == y).mean())}
        print(path, {k: round(v, 1) for k, v in m.items()})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("evaluate", help="recompute the tables from the recorded outputs (no GPU)")
    e.add_argument("--split", choices=["test", "dev"], default="test")
    r = sub.add_parser("run", help="run a configuration against an OpenAI-compatible vLLM server")
    r.add_argument("--corpus", choices=CORPORA, required=True)
    r.add_argument("--split", choices=["test", "dev"], default="test")
    r.add_argument("--config", choices=list(CONFIGS), default="C6v21")
    r.add_argument("--base-url", default=os.getenv("VLLM_BASE_URL", "http://localhost:8000/v1"))
    r.add_argument("--model", default=os.getenv("VLLM_MODEL", "Qwen/Qwen3-32B"))
    r.add_argument("--api-key", default=os.getenv("VLLM_API_KEY", "EMPTY"))
    r.add_argument("--max-model-len", type=int, default=8192)
    r.add_argument("--workers", type=int, default=8)
    r.add_argument("--limit", type=int)
    r.add_argument("--out", required=True)
    s = sub.add_parser("score", help="score the output of `run`")
    s.add_argument("files", nargs="+")
    a = ap.parse_args()
    {"evaluate": cmd_evaluate, "run": cmd_run, "score": cmd_score}[a.cmd](a)


if __name__ == "__main__":
    main()
