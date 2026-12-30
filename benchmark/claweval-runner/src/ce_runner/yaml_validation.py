# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from typing import IO, Any

import yaml

YamlStream = str | bytes | IO[str] | IO[bytes]


class DuplicateKeyError(ValueError):
    pass


class UniqueKeyLoader(yaml.SafeLoader):
    def __init__(self, stream: YamlStream) -> None:
        super().__init__(stream)
        self._active_anchors: set[str] = set()
        self._validated_mapping_ids: set[int] = set()

    def compose_node(
        self, parent: yaml.Node | None, index: yaml.Node | int | None
    ) -> yaml.Node:
        event = self.peek_event()
        anchor = event.anchor
        if isinstance(event, yaml.AliasEvent):
            if anchor in self._active_anchors:
                raise yaml.composer.ComposerError(
                    None, None, "recursive alias is not allowed", event.start_mark
                )
            return super().compose_node(parent, index)
        if anchor is None:
            return super().compose_node(parent, index)

        # Completed anchors remain available for ordinary aliases and merges.
        self._active_anchors.add(anchor)
        try:
            return super().compose_node(parent, index)
        finally:
            self._active_anchors.discard(anchor)

    def _validate_merge_node(self, node: yaml.Node, deep: bool) -> None:
        if isinstance(node, yaml.MappingNode):
            self._validate_mapping_node(node, deep)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                self._validate_merge_node(item, deep)

    def _validate_mapping_node(self, node: yaml.MappingNode, deep: bool) -> None:
        if id(node) in self._validated_mapping_ids:
            return
        self._validated_mapping_ids.add(id(node))
        first_lines: dict[str, int] = {}
        has_merge = False
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                if has_merge:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        "found duplicate merge key",
                        key_node.start_mark,
                    )
                has_merge = True
                self._validate_merge_node(value_node, deep)
                continue
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "mapping keys must be strings",
                    key_node.start_mark,
                )
            if key in first_lines:
                line = key_node.start_mark.line + 1
                raise DuplicateKeyError(
                    f"Duplicate key {key!r} at line {line} "
                    f"(first defined at line {first_lines[key]})"
                )
            first_lines[key] = key_node.start_mark.line + 1

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        try:
            return super().construct_object(node, deep=deep)
        except (KeyError, ValueError):
            if not isinstance(node, yaml.ScalarNode):
                raise
            raise yaml.YAMLError("invalid YAML scalar") from None

    def construct_mapping(self, node: yaml.Node, deep: bool = False) -> dict[str, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        self._validate_mapping_node(node, deep)
        self.flatten_mapping(node)
        return super().construct_mapping(node, deep=deep)


def load_yaml_unique(stream: YamlStream) -> Any:
    try:
        return yaml.load(stream, Loader=UniqueKeyLoader)
    except RecursionError:
        raise yaml.YAMLError("YAML is nested too deeply to load") from None
