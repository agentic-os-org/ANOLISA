# Audit action isolation examples

The examples below assume the captured audit object contains a Gmail service
and a Todo service. The returned view can be handed to a grader or branch
check without changing that captured object.

## Gmail sent messages

Captured input:

```json
{
  "gmail": {
    "sent_messages": [
      {"subject": "Status", "meta": {"folder": "sent"}}
    ],
    "drafts": []
  }
}
```

Deriving `sent` returns a view whose `sent` value equals `sent_messages`.
Appending an item to the derived list, editing a subject, or changing the
nested folder value leaves the captured list, subject, and folder unchanged.

## Todo created tasks

Captured calls may contain malformed entries, failed receipts, updates, and
successful creates. Only successful creates with a string title are copied:

```json
{
  "todo": {
    "calls": [
      {
        "endpoint": "/todo/tasks/create",
        "response_body": {
          "status": "created",
          "task": {"task_id": "todo_1", "title": "Prepare laptop"}
        }
      }
    ]
  }
}
```

Deriving `created_tasks` returns a list containing a deep copy of the task.
Changing that task title or adding a field to it does not change the call
receipt in the captured audit.

## Existing keys and missing evidence

- If the Todo audit already contains `created_tasks: []`, that empty list is
  returned as part of the original mapping and is not replaced.
- If Gmail has `sent_messages: "not-a-list"`, the original mapping is returned
  unchanged because no derived action list can be built.
- If the service audit is missing, is null, or is a list instead of a mapping,
  the original mapping is returned unchanged.
- A non-string service or key returns the original mapping unchanged.

## Other services

A derived view copies all services in the audit mapping, not only the selected
service. Mutating a nested value under an unrelated service in the derived
view leaves the captured unrelated service unchanged.
