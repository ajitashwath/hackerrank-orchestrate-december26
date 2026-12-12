# Token usage and cost report

Run: full scored set used for the submitted `output.csv`.

## Model calls

| provider | model | calls | input tokens | output tokens |
| --- | --- | --- | --- | --- |
| none (deterministic Python agent) | none | 0 | 0 | 0 |

The agent makes no model calls. Every plan is derived from the kickoff SQLite reports and CSVs
with deterministic rules: metric reconstruction at the cutoff, greedy allocation under the scope
and ad caps, creative review of copy and video segments, and comparison analysis. The run is
therefore reproducible and free of token cost.

## Totals

- Requests in the run: 500
- Model calls: 0
- Total tokens: 0
- Average tokens per request: 0
- Estimated total cost: USD 0.00
- Estimated cost per request: USD 0.00

## Notes on reproducibility

Output is deterministic except for dictionary ordering, which is stable in Python 3.7+.
No API keys or credentials are used or stored.
