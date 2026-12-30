# Batch progress validation contract

The Rich batch progress reporter displays one line per completed instance and
logs the same completion event. Its constructor inputs, duration values, and
lifecycle transitions must remain well-defined even when a result carries
unusual timing values or a caller reuses the reporter.

## Total instance count

`total_instances` must be a non-negative integer. Booleans, floats, strings,
lists, dictionaries, and tuples are rejected with a type error. Negative
integers are rejected with a value error. Zero is accepted for an empty batch
that never records a completion.

## Duration normalization

Progress text and logs format a duration in seconds. A valid duration is a
finite, non-negative integer or float. Invalid values, including booleans,
strings, nulls, negative numbers, NaN, positive infinity, and negative
infinity, are normalized to zero seconds so progress never displays values
such as `nans`, `infs`, or negative elapsed times.

## Completion description

The description uses the completed count, total count, sanitized instance ID,
success or failure marker, and normalized duration. Markup characters in the
instance ID are escaped. The description always ends with a parenthesized
duration using one decimal place.

## Lifecycle states

A reporter has one active task at a time:

- `record_completion` before entering the context raises a runtime error;
- entering while a task is already active raises a runtime error;
- exiting clears the active task even when the underlying progress exit raises;
- recording after exit raises the same not-started error as before entry;
- re-entering after exit creates a new task and resets the active task ID;
- a failure while adding the initial task exits the progress context and leaves
  the reporter ready to retry.

The completed count is retained across re-entry; the active task ID is not.
