# Evaluation

`scripts/eval_routing.py` compares a cheaper tier with the strong tier on recorded postings. A
task moves to a cheaper tier only at 0.90 or higher outcome agreement.

Results on 35 real postings, September 2026 (the postings are not included in this repo):

| Task | Tier | Agreement | Decision |
|---|---|---|---|
| `fit_assessment` | cheap | 0.91 (35 compared) | use cheap |
| `combined_extraction_and_fit_assessment` | cheap | 0.37 (30 compared) | stay on strong |
| `fit_assessment` | free, local 7B | 0.20 (35 compared) | rejected |
| `combined_extraction_and_fit_assessment` | free, local 7B | 0.34 (35 compared) | rejected |

`tests/fixtures/routing_eval/` ships three made-up postings that show the format. Record 30 to 50
real ones before you trust a result. Live evaluation is opt-in and never part of the tests.
