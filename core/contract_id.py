"""Shared stable identity for normalized v2 predicates."""
from hashlib import sha256
import json

from core.schema import Predicate


def rule_id(scene: str, predicate: Predicate) -> str:
    encoded = json.dumps(predicate.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    return f"{scene}/{predicate.type}/{sha256(encoded).hexdigest()}"

