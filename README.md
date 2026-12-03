# JEMF: Joint Execution and Mutation Feedback for LLM-based Unit Test Generation

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

JEMF is a framework for generating Python unit tests with large language models (LLMs). Its central contribution is the **formal definition, identification, and filtering of hallucinated tests** (non-existent symbols, tautological assertions, redundant cases, unreachable tests), which cuts the hallucinated-test ratio by more than half. Generation quality is further driven by **dual-channel feedback scheduling** — a unified router jointly schedules **execution feedback** (make broken tests run) and **mutation feedback** (make passing tests kill more mutants) — and by a **coverage–mutation–size joint selection** over the final test suite.

This repository is the artifact for the manuscript *"大模型单元测试生成的幻觉识别与过滤方法"* (under review). The implemented system is named **JEMF** (Joint Execution and Mutation Feedback), reflecting its dual-feedback scheduling mechanism; the paper's central contribution is the formal definition, identification, and filtering of hallucinated tests. The repository contains the full implementation, the benchmark-construction pipeline, all experiment entry points, and the aggregated result files backing every statistic reported in the paper.

## The three designs in one minute

| Design | What it does | Where |
|---|---|---|
| Hallucinated-test filtering | Four hallucination categories formalized in Definition 1; three of them refined into six decidable filtering rules, method unreachability covered by a call-reachability check | `llm_test_gen/modules/hallucination_filter.py` |
| Dual-channel feedback scheduling | A priority-based router (rules R1–R4) directs each refinement round to either the execution-feedback or mutation-feedback channel; hard errors take precedence | `llm_test_gen/core/router.py`, `core/pipeline.py` |
| Joint test-suite selection | Greedy solver maximizing `α·coverage + (1−α)·mutation-kill − β·size` under a token budget | `llm_test_gen/modules/selector.py` |

## Results at a glance (see the paper for full statistics)

- Hallucinated-test ratio drops from 32.09% (strongest single-channel baseline) to **13.39%** (−58%, p<10⁻²⁵, Cliff's δ=−0.47), consistent across three complexity levels, four baseline types, and replicated on a second base model (MiniMax-M3.1-Flash).
- Mutation score is not significantly different from the strongest single-channel baseline (p=0.42) while token cost decreases ~14% relative to the filter-disabled ablation.
- All p-values come from `results/significance_official.csv` (Wilcoxon signed-rank + Cliff's δ + Holm–Bonferroni over (sample, seed) pairs of completed samples).

## Repository layout

```
test-generator/
├── LICENSE                       # MIT
├── 项目说明.md                    # Chinese project overview (historical)
└── llm_test_gen/                 # The framework (see llm_test_gen/README.md for details)
    ├── config/                   # Centralized settings + baseline profiles (B1–B10)
    ├── core/                     # Pipeline state machine, router, feedback loops
    ├── modules/                  # Parser, executor, mutator, hallucination filter, selector, ...
    ├── scripts/                  # Experiment entry points, dataset builder, statistics
    ├── deploy/                   # Preflight checks, batch runner, server setup guide
    ├── results/                  # Aggregated data files backing the paper (see results/README.md)
    └── README.md                 # Detailed usage & paper-reproduction guide (Chinese)
```

## Quick start

Requirements: Python 3.10 (Pynguin 0.48.0 dependency), pytest, an OpenAI-compatible LLM endpoint.

```bash
cd llm_test_gen
pip install -r requirements.txt

# Configure: copy the template and fill in your endpoint/key (never commit .env)
cp .env.example .env

# Minimal end-to-end run (generates tests for one demo method)
python -m main
```

Run the eight baselines (B1–B8) plus ablations (B9/B10):

```bash
python -m scripts.run_experiment --config B8 --seeds 42
python -m scripts.run_experiment --config B1,B2,B3,B4,B5,B6,B7,B8 --seeds 42,2024,2025
```

Offline verification of all modules (no LLM calls, no network):

```bash
python -m scripts.verify_phase3   # pipeline / router / all baselines
python -m scripts.verify_phase6   # ablations / contribution decomposition / sensitivity
```

## Reproducing the paper

Detailed, step-by-step instructions (dataset construction, full-scale runs, and the official statistics pipeline) are in [`llm_test_gen/README.md`](llm_test_gen/README.md#论文数据复现审稿人向2026-11-28). Summary:

1. **Benchmark**: 120 method-level samples stratified from 6 open-source Python projects (PyPI sdists, pinned versions + sha256). Rebuild with `python -m scripts.build_dataset --mode full`.
2. **Experiments**: 10 configurations (B1–B8 + B9/B10 ablations) × 3 seeds (42/2024/2025) on the main base model (qwen-plus); simple + complex layers replicated on MiniMax-M3.1-Flash.
3. **Statistics**: `python scripts/stats_official.py` produces `significance_official.csv` — the single authoritative source of every p-value in the paper.
4. **Aggregated artifacts**: the `results/` directory holds the CSV/XLSX files behind Tables 3–7, the mutmut cross-check (ρ≈0.75), the HR filter replay (305 removed tests), the α-sensitivity replay, and the cross-base per-sample data. Per-sample raw run records are large and not committed; they are available from the authors on request.

## Citation

If this repository or the paper is useful to you, please cite the manuscript (citation block to be added upon publication).

## License

MIT — see [LICENSE](LICENSE).
