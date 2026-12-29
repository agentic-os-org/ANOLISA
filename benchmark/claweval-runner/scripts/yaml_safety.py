"""Shared PyYAML loader helpers for model configuration scripts."""

from __future__ import annotations

import yaml


class DuplicateKeyError(yaml.YAMLError):
    """A YAML mapping that lists the same key more than once."""


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects repeated keys, of which PyYAML keeps only the last."""

    def compose_mapping_node(self, anchor: str | None) -> yaml.MappingNode:
        # Check here, before merge keys are expanded: a key that overrides one
        # inherited through "<<" is not a duplicate.
        node = super().compose_mapping_node(anchor)
        first_lines: dict[object, int] = {}
        for key_node, _ in node.value:
            # PyYAML applies every "<<", and rejects keys that are not scalars.
            if key_node.tag == "tag:yaml.org,2002:merge" or not isinstance(
                key_node, yaml.ScalarNode
            ):
                continue
            if key_node.tag == "tag:yaml.org,2002:value":
                key = key_node.value  # a plain "=", which PyYAML reads as a string
            else:
                # Compare values, because "1" and "0x1" are the same key.
                key = self.construct_object(key_node)
            line, column = key_node.start_mark.line + 1, key_node.start_mark.column + 1
            if key in first_lines:
                # Leave the key out of the message: it may hold private data.
                raise DuplicateKeyError(
                    f"duplicate key at line {line}, column {column} "
                    f"(first used at line {first_lines[key]})"
                )
            first_lines[key] = line
        return node
