# Model summary label examples

## Literal semicolon versus model combination

Two traces are analyzed:

- trace `one` records `model: "A;B"` with 7 input tokens;
- trace `two` records `models: ["A", "B"]` with 23 input tokens.

The model summary contains two rows, each with one execution and one case:

| Model label | Input tokens | Executions |
| --- | --- | --- |
| `A;B` | 23 | 1 |
| `A\;B` | 7 | 1 |

Before the fix both traces produced the label `A;B` and merged into one row
with 30 input tokens and two executions.

## Other trace shapes

The same separation holds for every recorded model shape:

| Recorded metadata | Label |
| --- | --- |
| `model: "A;B"` | `A\;B` |
| `models: "A;B"` | `A\;B` |
| `models: ["A;B"]` | `A\;B` |
| `steps: [{"model": "A;B"}]` | `A\;B` |
| `models: ["A", "B"]` | `A;B` |

A trace with `models: ["A;B"]` and a trace with `steps: [{"model": "A;B"}]`
share the escaped group `A\;B`. Repeated `A;B` names within one session still
deduplicate to one component and one execution.

## Backslashes and multiple delimiters

| Recorded metadata | Label |
| --- | --- |
| `model: "A\\;B"` | `A\\\;B` |
| `models: ["A\\", "B"]` | `A\\;B` |
| `models: ["A;B", "C;D"]` | `A\;B;C\;D` |
| `models: ["A", "B", "C"]` | `A;B;C` |
| `model: "A;B;C"` | `A\;B\;C` |

Each row above remains a distinct group. Plain combinations such as
`models: ["model-a", "model-b"]` still appear as `model-a;model-b`, and blank or
missing model metadata still uses the empty label.
