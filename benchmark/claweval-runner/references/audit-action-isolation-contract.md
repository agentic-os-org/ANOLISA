# Audit action isolation contract

Grading and branch checks need to read declared actions such as Gmail sent
messages or Todo created tasks without rewriting the captured audit evidence.
The helper returns a derived audit view with those actions exposed; it must not
share mutable lists, dictionaries, or nested values with the captured input.

## Supported derived actions

Two service and action-key pairs are derived when the key is not already
present in the service audit object:

- Gmail key `sent` reads the `sent_messages` list.
- Todo key `created_tasks` reads successful create receipts from the
  `calls` list.

Every other service and key is returned unchanged. If the requested key
already exists, including an empty list, the helper returns the original audit
mapping unchanged and does not replace or copy the declared value.

## Deep-copy guarantees

The derived view is a deep copy of the audit mapping. That includes:

- the outer mapping and each service audit object;
- the derived action list and every action item;
- nested dictionaries and lists inside action items;
- calls, receipts, and other services in the same view.

Mutating the derived list, an item, a nested mapping, or another service in the
derived mapping cannot change the original captured audit object. Repeated
calls produce independent views, and mutating one view does not change another.

## Input validation

A non-mapping audit object, a non-string service, or a missing or non-string
key returns the original input unchanged. A service audit that is not a
mapping, a missing `sent_messages` list, or a missing `calls` list also
returns the original input. Malformed receipts are skipped without raising.

## Todo receipt rules

A Todo create receipt is accepted only when its endpoint is the create
endpoint, its response body is a mapping with the created status, and the task
value is a mapping with a string title. The copied task keeps all fields from
the receipt, including nested values, while other fields and malformed calls
are ignored.
