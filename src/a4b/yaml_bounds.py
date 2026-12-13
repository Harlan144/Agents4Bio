"""Bounded YAML loader for contributor files.

Nesting is counted at compose time over every sequence and mapping node, whatever its tag, so the limit does not
depend on how deep the caller already is on the Python stack. Integer scalars are refused on their text, before
PyYAML builds them (hex, octal, binary and base-60 ints are built without Python's int-to-str digit limit, and
base 60 is quadratic in the text length).
"""
from __future__ import annotations

from typing import Any

import yaml

MAX_YAML_DEPTH = 12
MAX_INT_TEXT = 64
_INT_TAG = "tag:yaml.org,2002:int"


class AliasUsed(yaml.YAMLError):
    pass


class YamlTooDeep(yaml.YAMLError):
    pass


class IntTooLong(yaml.YAMLError):
    pass


class BoundedSafeLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases, nesting deeper than MAX_YAML_DEPTH and int text longer than MAX_INT_TEXT."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._bounded_depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise AliasUsed("YAML aliases are forbidden")
        nested = self.check_event(yaml.SequenceStartEvent, yaml.MappingStartEvent)
        if nested:
            self._bounded_depth += 1
            if self._bounded_depth > MAX_YAML_DEPTH:
                raise YamlTooDeep(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
        try:
            node = super().compose_node(parent, index)
        finally:
            if nested:
                self._bounded_depth -= 1
        if isinstance(node, yaml.ScalarNode) and node.tag == _INT_TAG and len(node.value) > MAX_INT_TEXT:
            raise IntTooLong(f"integer longer than {MAX_INT_TEXT} characters")
        return node


class StrictBoundedSafeLoader(BoundedSafeLoader):
    """BoundedSafeLoader that refuses duplicate mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in mapping:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"unhashable mapping key {key_node.value!r}",
                    key_node.start_mark,
                ) from exc
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def bounded_load(text: str) -> Any:
    return yaml.load(text, Loader=BoundedSafeLoader)
