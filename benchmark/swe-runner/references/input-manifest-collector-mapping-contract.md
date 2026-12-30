# Input manifest collector mapping contract

Agent input manifest collectors contribute optional files and sections to the
per-instance manifest. Each contribution is merged into the manifest before
it is written, so both collector fields must be mappings with stable string
keys and deep-copied values.

## Collector field validation

`CollectedInputManifest.files` and `CollectedInputManifest.sections` must be
mappings. Lists, strings, numbers, tuples, and null values are rejected with a
type error that names the field. Every key must be a non-empty string with at
least one non-whitespace character; numeric keys, null keys, tuple keys, and
blank strings are rejected with a value error.

Mapping subclasses such as read-only mapping views and mapping proxies are
accepted. Their nested mappings are converted to plain dictionaries when
copied, and lists are copied recursively so manifest values never alias a
collector-owned object.

## Metadata validation

The metadata mapping passed to collectors must be a mapping whose keys are
strings. Each collector receives a fresh deep-copied read-only view, so a
collector that mutates a nested value in its view cannot change the original
metadata or another collector's view.

## Merge rules

Mappings are deep-merged in collector order. When both the existing target
value and the incoming value are mappings, their entries are merged
recursively. Otherwise the incoming value replaces the existing value using a
deep copy. Lists and scalars are copied recursively, and later collectors win
for conflicting scalar values.

An empty collector list produces empty `files` and `sections` mappings. A
non-`CollectedInputManifest` item passed to the merger raises a type error
that names the received type.

## Failure ordering

Validation happens while merging collector results, before the manifest
writer sorts keys or serializes JSON. Invalid collector output therefore fails
with a clear error instead of raising an attribute error or producing a
partially merged mapping.
