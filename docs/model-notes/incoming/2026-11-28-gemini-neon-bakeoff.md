## openrouter/google/gemini-4-neon

- 2026-11-28 — code-fix bakeoff (3 replayed Ringer fixes: 21ed5b7, 726fded, 7b0a770; hidden shipped regression test plus test_ringer/test_foundation_contracts). 3/3 first try via OpenCode 2.4 (`#high`), but $1.02–1.29 per cell real OpenRouter spend (150–186k tokens) and 6–8 min each, the slowest and priciest of five. On the multibyte tee bug it deleted 8-bit C1 escape handling instead of making the parser UTF-8 aware; the check passed it, while the other four models matched the shipped fix. Needs non-ZDR routing: both endpoints fail an account ZDR requirement.

## claude-opus-5-5

- 2026-11-28 — same code-fix bakeoff through Claude Code headless (`--effort high`, native sandbox). 3/3 first try, $0.32–0.38 per cell at list price (Claude Code total_cost_usd), about 2–3 min. Cheapest frontier result of the run.

## claude-fable-5-2

- 2026-11-28 — same code-fix bakeoff through Claude Code headless. 3/3 first try, $0.68–1.08 per cell at list price, 2–3.5 min. No quality edge over Opus 5.5 on these three fixes.

## gpt-6.2-astra

- 2026-11-28 — same code-fix bakeoff through Codex (`model_reasoning_effort=high`). 3/3 first try, about $0.64–1.02 per cell at list price (session token counts, cached input assumed at 10%), fastest at about 1.5–2 min.

## gpt-6.2-sol

- 2026-11-28 — same code-fix bakeoff through Codex. 3/3 first try, about $0.20–0.30 per cell at list price, about 2 min. Cheapest overall; fixes matched the shipped ones.

## OpenCode

- 2026-11-28 — OpenCode 2.4.1 dropped `--variant`; reasoning effort now rides in the model ID (`provider/model#high`). Manifests that pass `engine_args: ["--variant", ...]` fail at launch in under a second.
