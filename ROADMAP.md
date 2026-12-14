# Roadmap

TokenScope today answers **how much** an AI agent setup spends and where. The long-term goal is to answer the harder question: **is that spend efficient relative to the quality you get back?**

This is a direction, not a commitment. Items are ordered by dependency, not by date. Nothing here ships until it can be measured and tested, and anything that touches live traffic is opt-in and off by default.

## Principles

- **Quality before savings.** A cost reduction only counts if quality held. No savings figure is shown without a quality measure beside it.
- **Unknown is not zero.** Missing data stays missing. Estimates are labelled as estimates, with their assumptions.
- **Local first.** Data stays on your machine unless you explicitly export it.
- **Observe by default.** The core stays read-only and dependency-free. Features that call models or alter requests live behind explicit opt-in and are kept separable from the observer.
- **Evidence over claims.** Every method is reproduced or benchmarked before it is recommended, and its limits are documented.

## Where we are

Observe-only recording for Hermes Agent: per-model, profile, project and tool usage; cache accounting; context size and handoff alerts; budgets; cost anomalies; an offline HTML report; and a what-if simulator. See the [README](README.md) and [CHANGELOG](CHANGELOG.md).

## Phase 1: Measure quality alongside cost

The foundation for everything else. Without a trustworthy quality signal, efficiency cannot be judged.

- **Outcome signals.** Capture task success from tests, exit codes, user accept/reject and other verifiable results, building on the existing cost-per-verified-success report.
- **Quality-adjusted cost benchmarks.** Cost per successful task, per accepted change and per quality point, with confidence intervals and sample sizes. Small samples are flagged, not hidden.
- **Automated cost anomaly detection.** Extend current anomaly reports with seasonal baselines, per-project thresholds and alerting hooks, plus a quality-aware view (a cost spike with no quality gain is different from one with).
- **Inference latency analysis.** Time to first token, decode throughput and queueing, separated from provider and network effects, so latency can be weighed against cost and quality.

## Phase 2: Standard plumbing

- **OpenTelemetry integration.** Export (and optionally ingest) usage, cost, latency and cache data using the OpenTelemetry GenAI semantic conventions, so TokenScope data can flow into existing observability stacks.
- **Provider-independent core and SDK.** A small, stable schema and library for recording usage from any provider or agent, with Hermes as one adapter rather than the only one.
- **Regression evaluation harness.** Replayable task suites that run against a pinned configuration and report quality, cost and latency deltas, so a model, prompt or routing change can be gated in CI.

## Phase 3: Counterfactuals and optimisation experiments

- **Evidence-based recommendations.** *Shipped as `tokenscope optimise` ([docs](docs/recommendations.md)).* Pulls the reports below into ranked findings, each with an evidence level, its risks and a verification plan. It never changes configuration. Still to come: semantic-cache candidates in the fast report (R11), latency-aware findings, workload-normalised anomalies, and Codex/OpenCode adapters feeding the same snapshot.

These need Phase 1 outcome data and Phase 2 replay to be credible.

- **Counterfactual model comparisons.** *Shipped in 0.7.0 as `tokenscope counterfactual` ([docs](docs/counterfactual.md)); the paired-run design in `docs/counterfactual-design.md` is still unrun.* Estimate what a different model would have cost and how it would have performed on the same recorded tasks. Offline replay first; the confounds (task difficulty, context drift, non-determinism) are documented and the output is reported as a bounded estimate, not a promise.
- **Model routing.** *Offline simulation shipped in 0.7.0 as `tokenscope route simulate` ([docs](docs/routing.md)); the recommender shipped as `tokenscope route recommend` ([docs](docs/routing.md#route-recommend)); live routing is not built.* Evaluate and recommend policies that send each request to the cheapest model that meets a quality target. Start with offline simulation against recorded traffic; any live routing is a separate, opt-in component.
- **Semantic caching.** *Measurement shipped as `tokenscope cache-sim` ([docs](docs/cache-sim.md)); no cache is built.* Measure how much traffic is redundant and what a cache would have saved, including the cost of wrong hits. Mutable or tool-dependent requests are excluded by default.
- **Context compression experiments.** Measure the quality cost of pruning, summarising or compressing context, per task type, before recommending any setting. *Harness shipped as `tokenscope compress-experiment` ([docs](docs/compress-experiment.md)); no real runs made yet (they spend quota and need approval).*

## Phase 4: Integrations

Adapters built on the provider-independent core, each documented with what it can and cannot observe.

- Hermes Agent (current)
- Claude Code
- OpenAI Codex CLI
- OpenCode
- Direct provider SDKs and OpenAI-compatible gateways

Where a tool does not expose usage data, the adapter says so rather than estimating silently.

## Research basis

Methods are drawn from published work and re-tested here rather than assumed. Starting points (verify the current version of each before relying on it):

| Area | Work |
| --- | --- |
| Cost-quality cascades and routing | FrugalGPT (Chen et al., 2023); RouteLLM (Ong et al., 2024); Hybrid LLM (Ding et al., 2024); AutoMix (Aggarwal et al., 2023) |
| Evaluation and LLM-as-judge | MT-Bench and Chatbot Arena (Zheng et al., 2023); Chatbot Arena (Chiang et al., 2024); HELM (Liang et al., 2022); RewardBench (Lambert et al., 2024) |
| Prompt and context compression | LLMLingua (Jiang et al., 2023); LongLLMLingua (Jiang et al., 2024); Selective Context (Li et al., 2023) |
| Semantic caching | GPTCache; MeanCache and related semantic-cache evaluations |
| Serving and latency | PagedAttention / vLLM (Kwon et al., 2023); Sarathi-Serve (Agrawal et al., 2024); DistServe (Zhong et al., 2024) |
| Telemetry standards | OpenTelemetry GenAI semantic conventions |

## How to influence this

Open an issue describing the question you want answered, not just the feature. Data from real setups (with sensitive content removed) is the most useful contribution. See [CONTRIBUTING](CONTRIBUTING.md).
