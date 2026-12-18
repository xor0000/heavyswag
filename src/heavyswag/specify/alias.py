from dataclasses import dataclass


@dataclass(frozen=True, slots=True, eq=False)
class Alias:
    """The JSON key for a DTO field, e.g. Annotated[str, Alias("userId")]."""

    value: str
