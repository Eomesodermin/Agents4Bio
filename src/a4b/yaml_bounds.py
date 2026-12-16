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
    """SafeLoader that refuses aliases, duplicate mapping keys, deep nesting, and long int text."""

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

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                dup = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"unhashable mapping key {key_node.value!r}",
                    key_node.start_mark,
                ) from exc
            if dup:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


class StrictBoundedSafeLoader(BoundedSafeLoader):
    """BoundedSafeLoader that refuses duplicate and unhashable mapping keys."""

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


_CSAFE_LOADER = getattr(yaml, "CSafeLoader", None)


if _CSAFE_LOADER is not None:
    class _BoundedCSafeLoader(_CSAFE_LOADER):  # type: ignore[valid-type, misc]
        """CSafeLoader counterpart enforcing duplicate and unhashable mapping key rejection."""

        def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
            if not isinstance(node, yaml.MappingNode):
                raise yaml.constructor.ConstructorError(
                    None,
                    None,
                    f"expected a mapping node, but found {node.id}",
                    node.start_mark,
                )
            self.flatten_mapping(node)
            mapping: dict[Any, Any] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    dup = key in mapping
                except TypeError as exc:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"unhashable mapping key {key_node.value!r}",
                        key_node.start_mark,
                    ) from exc
                if dup:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"found duplicate key {key!r}",
                        key_node.start_mark,
                    )
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping
else:
    _BoundedCSafeLoader = None  # type: ignore[assignment, misc]


def _check_events_depth_and_aliases(text: str) -> None:
    depth = 0
    for ev in yaml.parse(text, Loader=_CSAFE_LOADER):
        if isinstance(ev, yaml.AliasEvent):
            raise AliasUsed("YAML aliases are forbidden")
        if isinstance(ev, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
            depth += 1
            if depth > MAX_YAML_DEPTH:
                raise YamlTooDeep(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
        elif isinstance(ev, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
            depth -= 1


def _bounded_load_impl(text: str, *, fallback_loader: type[yaml.SafeLoader]) -> Any:
    if not isinstance(text, str) or "\t" in text or _BoundedCSafeLoader is None:
        return yaml.load(text, Loader=fallback_loader)
    loader = None
    try:
        if len(text) > MAX_YAML_DEPTH:
            _check_events_depth_and_aliases(text)
        loader = _BoundedCSafeLoader(text)
        node = loader.get_single_node()
        if node is None:
            return None
        seen: set[int] = set()
        stack: list[tuple[yaml.Node, int]] = [(node, 0)]
        while stack:
            cur, depth = stack.pop()
            nid = id(cur)
            if nid in seen:
                raise AliasUsed("YAML aliases are forbidden")
            seen.add(nid)
            if isinstance(cur, yaml.SequenceNode):
                nd = depth + 1
                if nd > MAX_YAML_DEPTH:
                    raise YamlTooDeep(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
                for child in cur.value:
                    stack.append((child, nd))
            elif isinstance(cur, yaml.MappingNode):
                nd = depth + 1
                if nd > MAX_YAML_DEPTH:
                    raise YamlTooDeep(f"YAML nesting depth exceeds {MAX_YAML_DEPTH}")
                for k_node, v_node in cur.value:
                    stack.append((v_node, nd))
                    stack.append((k_node, nd))
            elif isinstance(cur, yaml.ScalarNode):
                if cur.tag == _INT_TAG and len(cur.value) > MAX_INT_TEXT:
                    raise IntTooLong(f"integer longer than {MAX_INT_TEXT} characters")
        return loader.construct_document(node)
    except yaml.YAMLError as exc:
        if isinstance(exc, (AliasUsed, YamlTooDeep, IntTooLong)):
            raise
        # Preserve SafeLoader error formatting on malformed YAML.
        return yaml.load(text, Loader=fallback_loader)
    finally:
        if loader is not None:
            loader.dispose()


def bounded_load(text: str) -> Any:
    return _bounded_load_impl(text, fallback_loader=BoundedSafeLoader)


def strict_bounded_load(text: str) -> Any:
    return _bounded_load_impl(text, fallback_loader=StrictBoundedSafeLoader)
