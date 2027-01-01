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

import yaml


class DuplicateKeyError(ValueError):
    pass


class UniqueKeyLoader(yaml.SafeLoader):
    def _validate_merge_node(self, node, deep, seen):
        if isinstance(node, yaml.MappingNode):
            self._validate_mapping_node(node, deep, seen)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                self._validate_merge_node(item, deep, seen)

    def _validate_mapping_node(self, node, deep, seen):
        validated = getattr(self, "_validated_mapping_ids", None)
        if validated is None:
            validated = set()
            self._validated_mapping_ids = validated
        if id(node) in validated:
            return
        validated.add(id(node))
        first_lines = {}
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                self._validate_merge_node(value_node, deep, seen)
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found unacceptable key ({exc})",
                    key_node.start_mark,
                ) from exc
            if key in first_lines:
                line = key_node.start_mark.line + 1
                raise DuplicateKeyError(
                    f"Duplicate key {key!r} at line {line} "
                    f"(first defined at line {first_lines[key]})"
                )
            first_lines[key] = key_node.start_mark.line + 1

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, f"expected a mapping node, but found {node.id}", node.start_mark
            )
        self._validate_mapping_node(node, deep, set())
        self.flatten_mapping(node)
        return super().construct_mapping(node, deep=deep)


def load_yaml_unique(stream):
    return yaml.load(stream, Loader=UniqueKeyLoader)
