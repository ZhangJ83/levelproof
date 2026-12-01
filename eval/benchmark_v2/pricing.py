"""USD reference pricing. Local Ollama API fees and equivalent cloud fees stay separate."""
from dataclasses import asdict, dataclass
import json
from math import isfinite
from pathlib import Path


@dataclass(frozen=True)
class Pricing:
    input_usd_per_million: float = 0.06
    output_usd_per_million: float = 0.06
    source: str = "https://www.siliconflow.com/models/qwen3-8b"
    as_of: str = "2026-12-01"
    model: str = "Qwen/Qwen3-8B"

    @classmethod
    def load(cls, path: Path | None) -> "Pricing":
        price = cls(**json.loads(path.read_bytes())) if path else cls()
        for value in (price.input_usd_per_million, price.output_usd_per_million):
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                raise ValueError("Pricing rates must be finite nonnegative USD numbers")
        return price

    def metadata(self) -> dict:
        return asdict(self) | {"currency": "USD", "local_ollama_excludes": ["electricity", "hardware"]}

    def costs(self, prompt: int | None, completion: int | None, *, local: bool) -> dict:
        reference = None if prompt is None or completion is None else (
            prompt * self.input_usd_per_million + completion * self.output_usd_per_million
        ) / 1_000_000
        return {"token_cost": 0.0 if local else reference,
                "local_ollama_api_cost_usd": 0.0 if local else None,
                "cloud_reference_cost_usd": reference}
