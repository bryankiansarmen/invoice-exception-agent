"""The record base class, and the clause that both contracts and terms use."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

Split = Literal["dev", "held_back"]


class Record(BaseModel):
    # Strict, so that a float never becomes a centavo amount without an error.
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class Clause(Record):
    clause_id: str
    text: str
