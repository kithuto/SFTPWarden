from __future__ import annotations

from typing import Any

import yaml

try:
    from yaml import CSafeLoader as SafeLoader
except ImportError:
    # Both loaders implement SafeConstructor, including the mapping hook below.
    from yaml import SafeLoader  # type: ignore[assignment]


class UniqueKeyLoader(SafeLoader):
    """Reject duplicate explicit keys while preserving normal YAML merge semantics."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        """Reject repeated keys before a later value can overwrite the first."""
        explicit: set[Any] = set()
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            # YAML 1.1 otherwise turns the literal FTP transport name into False.
            if key == "transport" and value_node.value == "off":
                value_node.tag = "tag:yaml.org,2002:str"
            if key in explicit:
                raise ValueError("Duplicate mapping key")
            explicit.add(key)
        return super().construct_mapping(node, deep=deep)
