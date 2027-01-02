# Instance completion output directory examples

The examples contrast an injected store with the default fallback store. Both
paths finalize the same prepared run and clean up its callbacks before saving.

## Injected store ignores unused output_dir

```python
store = RunOutputStore("/tmp/custom-store")
result = complete_instance_run(
    agent_name="cosh", prepared=prepared, agent_result=agent_result,
    output_dir="", output_store=store,
)
```

The blank `output_dir` is never validated. Finalization runs, cleanup callbacks
execute once, and `store` receives both the prediction and result files. The
same behavior applies to whitespace, control characters, unavailable home
directories, existing files, and non-directory ancestors.

## Fallback store validates first

```python
with pytest.raises(ValueError):
    complete_instance_run(
        agent_name="cosh", prepared=prepared, agent_result=agent_result, output_dir="",
    )
```

Without an injected store, validation fails before `finalize_instance_result`
runs. Cleanup callbacks remain registered and the default store is not built.
For a valid directory, completion writes `preds.json` and
`results/<instance_id>.json` there. Relative directories resolve against the
working directory, while `./~/anchored` remains anchored.
