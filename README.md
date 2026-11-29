# Quadripolar LLM Agent for Disinformation Detection

Code, data, and results of the paper

> **Claim-Level Evidence Confrontation in a Quadripolar LLM Agent for Disinformation Detection**
> Gabriel Nunes Henke and Denis Henrique Pinheiro Salvadeo
> Institute of Geosciences and Exact Sciences (IGCE), São Paulo State University (UNESP), Rio Claro, Brazil
> Manuscript submitted to IEEE Transactions on Computational Social Systems (under review).

The agent operationalizes the Quadripolar Method of De Bruyne with four fixed, factored poles
(Epistemological, Theoretical, Morphological, Technical) on a local open-weight model (Qwen3-32B).
The Technical pole confronts each atomic claim of a news item with retrieved evidence along a
named dimension (who, what, how much, where, when); a contradiction requires two literal
citations, checked in code. A decision list decides only on signal patterns measured as
reliable and otherwise abstains to direct prompting.

## Repository layout

| Path | Content |
|---|---|
| `quadripolar.py` | The whole method and evaluation in one file |
| `requirements.txt` | Python dependencies |
| `prompts/` | The eight prompts used in the experiments, verbatim (in Portuguese) |
| `data/{corpus}_{dev,test}.csv` | Development (200) and test (800) splits: `id, text, label` (1 = false, 0 = true) |
| `data/recent_metadata.csv` | Recent-news corpus: origin, generator, type of falsehood, register, seed item, what is false, outlet, URL, date |
| `evidence/{id}.json` | Retrieved evidence per item (queries and source passages), as used in every run |
| `outputs/{corpus}_{split}.jsonl` | Recorded outputs: verdicts of C1–C6 (v1) and the structured signals of each pole |
| `paper/` | LaTeX source (`main.tex`, `references.bib`, TikZ/pgfplots figures) and the PDF |
| `LICENSE` | MIT License (code) |
| `LICENSE_DATA.txt` | Terms of use of the data |

Corpora: `recent` (new corpus of Portuguese news, Aug.–Sep. 2026), `fr2` (FakeRecogna 2.0),
`fakebr` (Fake.Br, full text), `liar` (LIAR; true and mostly-true are mapped to true, half-true,
barely-true, false, and pants-fire to false). Each has 1,000 balanced items. Identifiers are
anonymized and do not encode the label.

## Requirements

- Python 3.10 or later and the packages in `requirements.txt`:

  ```bash
  python -m venv .venv && source .venv/bin/activate
  pip install -r requirements.txt
  ```

- To run the agent (step 2 only): a GPU server with [vLLM](https://github.com/vllm-project/vllm)
  serving `Qwen/Qwen3-32B-AWQ`. The experiments used one RTX 4090 (24 GB).
- To compile the paper: a TeX Live distribution with `IEEEtran`, `tikz`, and `pgfplots`.

No API key or account is needed: retrieval results are provided in `evidence/`.

## 1. Recompute the tables without a GPU

```bash
python quadripolar.py evaluate --split test
```

From the recorded outputs, this recomputes the main results (F1, accuracy with Wilson interval,
ROC-AUC, precision, recall, FPR, paired bootstrap of the F1 difference), the McNemar tests with
Holm's correction, the support, confidence, and net gain of each rule, the ablation of the
aggregator, and the learned aggregator C7 (pooled, per corpus, and with one pole at a time).
The citation check and the v2.1 rule are re-applied to the recorded signals and the cached
evidence. It takes a few seconds and reproduces the numbers of the paper.
Use `--split dev` for the development splits.

## 2. Run the agent

Serve the model (pinned revision, context of 8,192 tokens):

```bash
vllm serve Qwen/Qwen3-32B-AWQ --revision 0499c3ac83fdef8810b907a23894ba91e95eddd8 \
    --served-model-name Qwen/Qwen3-32B --quantization awq_marlin --max-model-len 8192
```

Run a configuration on a corpus and score it:

```bash
python quadripolar.py run --corpus recent --split test --config C6v21 \
    --base-url http://localhost:8000/v1 --out runs/recent_test_C6v21.jsonl
python quadripolar.py score runs/recent_test_C6v21.jsonl
```

| Config | Poles | Verdict |
|---|---|---|
| `C1` | none | direct prompting |
| `C2`, `C3`, `C4`, `C5` | Morphological, Epistemological, Technical, Theoretical (one each) | LLM synthesis (v1) |
| `C6` | all four | LLM synthesis (v1) |
| `C4v2`, `C6v2` | Technical (claim-level), or all four | revised LLM verdict (v2) |
| `C4v21`, `C6v21` | Technical (claim-level), or all four | decision list, abstaining to C1 (v2.1, proposed) |

Decoding is greedy (temperature 0); a pole that returns invalid JSON is resampled up to twice at
temperature 0.7. Runs resume from the output file if interrupted. The base URL and model can also
be set with the environment variables `VLLM_BASE_URL`, `VLLM_MODEL`, and `VLLM_API_KEY`.

Retrieval is not re-executed: the Technical pole reads `evidence/`, which is what every
configuration saw in the paper. The original retrieval rewrote each item into a keyword query
(`prompts/tecnica_query.md`), issued it as is and with debunk terms through Google Search
grounding on Vertex AI (Gemini 2.5 Flash), and kept three 500-token chunks from each of the top
three results per query. Because the verdict prompt includes the current date and GPU kernels are
not bit-exact across hardware and vLLM versions, a rerun reproduces the results statistically,
not item by item.

## 3. Compile the paper

```bash
cd paper && latexmk -pdf main.tex
```

## Data and responsible use

The false items of the recent-news corpus were written to imitate real outlets. They are false
by construction, each records what is false about it, and they are released for research on
disinformation detection only. See `LICENSE_DATA.txt` for the terms of use of each part of the
data, including the third-party corpora (FakeRecogna 2.0, Fake.Br, LIAR) and the retrieved web
passages.

## Citation

```bibtex
@unpublished{Henke2026Quadripolar,
  author = {Henke, Gabriel Nunes and Salvadeo, Denis Henrique Pinheiro},
  title  = {Claim-Level Evidence Confrontation in a Quadripolar {LLM} Agent for Disinformation Detection},
  note   = {Manuscript submitted to IEEE Transactions on Computational Social Systems},
  year   = {2026}
}
```

## License

Code: MIT (`LICENSE`). Data: `LICENSE_DATA.txt`.
