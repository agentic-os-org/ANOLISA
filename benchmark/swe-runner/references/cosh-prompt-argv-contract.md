# Cosh prompt argv safety contract

The cosh adapter passes the task prompt as one command-line argument. An
operating-system argument cannot contain a NUL byte, and text containing lone
surrogate code points cannot always be encoded into the filesystem encoding.
The adapter therefore normalizes the prompt text before constructing argv and
before storing the prepared prompt.

## Prompt normalization

The prompt is first checked to be a string. Normal printable text, spaces,
tabs, newlines, and valid Unicode characters are preserved exactly. Two kinds
of values are rendered as visible escape text instead of reaching argv:

- a NUL byte becomes the four characters backslash, x, 0, 0;
- a lone UTF-16 surrogate code unit becomes backslash, u, followed by four
  lowercase hexadecimal digits.

The normalization runs in both preparation and execution. Preparation stores
the normalized prompt on the prepared run, and execution normalizes again so a
caller-constructed prepared run cannot bypass the boundary.

## Command construction

The cosh command always starts with the configured executable and the yolo
flag. A positive maximum turn count adds the max-session-turns option and its
decimal value before the prompt. Zero and negative limits omit the turn option.
The prompt is always the final argument.

## Executable path validation

The configured cosh path keeps the existing control-character, blank-path,
directory-syntax, and home-expansion checks. It additionally rejects lone
surrogate code points so probing or launching the executable cannot fail with
an encoding error. Normal Unicode characters, literal spaces, relative paths,
and tilde-expanded paths keep their previous behavior.

## Error boundaries

A non-string prompt is rejected with a value error before a command is built.
An invalid cosh path is rejected when the adapter is constructed. A valid
prompt with NUL or surrogate code units still launches the agent and preserves
those code points as readable escaped text for the model.

## Scope of normalization

Only the prompt argument is normalized by this boundary. The executable path
is validated separately and is never rewritten by prompt escaping. The yolo
flag and turn-limit option are fixed ASCII tokens and contain no prompt text.

Escaping a NUL byte does not change the logical prompt content: the model
still sees the same marker and can tell that a NUL was present. Escaping a
lone surrogate preserves the code unit value in a printable form instead of
letting the operating system reject the process launch.

Valid astral Unicode characters are not surrogates in Python strings and are
left unchanged. A pair of surrogate code units supplied by a caller is
escaped code unit by code unit rather than being silently replaced.

## Failure ordering

Path validation happens when the adapter is constructed, before any instance
preparation or container work starts. Prompt validation happens before the
command is logged or passed to the command runner. A non-string prompt fails
without launching a process, and a valid prompt always reaches the command
runner with no NUL bytes or lone surrogates.

## Test expectations

Tests cover plain text, tabs and newlines, astral characters, embedded and
repeated NUL bytes, high and low lone surrogates, mixed prompt text, invalid
prompt types, command ordering with and without a turn limit, preparation
normalization, and a real executable that records its argv.
