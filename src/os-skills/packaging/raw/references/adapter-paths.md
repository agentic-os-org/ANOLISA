# OS Skills raw adapter paths

[package.py](../package.py) writes the filtered OS Skills manifest to
`./.anolisa/component.toml` in each raw archive. In the
[source manifest](../../../component.toml), keep one `[[adapters]]` table per
framework and move its Skill tables with it when reordering adapters.
The archive preserves that order and uses each parent's `framework` to set
its paths.

| `framework` | Raw `source` | Raw `dest` |
| --- | --- | --- |
| `openclaw` | `.anolisa` | `{datadir}/adapters/os-skills/openclaw` |
| `hermes` | `.anolisa` | `{datadir}/adapters/os-skills/hermes` |

Both source tables use `trust = "first-party"` and `dest = "{datadir}/skills"`.
The parent paths above apply even when the [release catalog](../../released-skills.txt)
filters out every Skill for a framework. Each retained Skill keeps its own
`source` under `{datadir}/skills/`, as specified by [layout.toml](../layout.toml).

Run the offline checks from the repository root with Python 3.11 or newer.
They read the archived manifest for both adapter orders on the `x86_64` and
`aarch64` targets.

```sh
python3 -B -m unittest discover -s src/os-skills/tests -p 'test_pk_raw_adapter.py' -v
```
