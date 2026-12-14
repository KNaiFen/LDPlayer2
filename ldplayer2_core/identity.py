from __future__ import annotations

from dataclasses import dataclass
import re


CORE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")


@dataclass(frozen=True, order=True)
class NodeKey:
    core_id: str
    node_id: int

    @property
    def value(self) -> str:
        return f"{self.core_id}:{self.node_id}"

    @classmethod
    def parse(cls, value: str) -> "NodeKey":
        if ":" not in value:
            raise ValueError(f"node key must be core_id:node_id: {value!r}")
        core_id, node_id_text = value.split(":", 1)
        return cls(validate_core_id(core_id), int(node_id_text))

    def __str__(self) -> str:
        return self.value


def validate_core_id(value: str) -> str:
    text = str(value).strip()
    if not CORE_ID_RE.fullmatch(text):
        raise ValueError(f"core_id is invalid: {value!r}")
    return text


def node_key(core_id: str, node_id: int) -> str:
    return NodeKey(validate_core_id(core_id), int(node_id)).value
