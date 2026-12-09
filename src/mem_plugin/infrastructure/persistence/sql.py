"""Dialect-specific expressions used by the shared SQL repositories."""


def array_rows(parameter: str, element_type: str, sqlite: bool) -> str:
    if sqlite:
        return f"SELECT value FROM json_each(:{parameter})"
    return f"SELECT unnest(CAST(:{parameter} AS {element_type}[]))"


def add_interval(timestamp: str, amount: str, sqlite: bool, *, days: bool = False) -> str:
    if sqlite:
        seconds = f"({amount})*86400" if days else amount
        return f"add_seconds({timestamp},{seconds})"
    unit = "day" if days else "second"
    return f"{timestamp}+({amount})*interval '1 {unit}'"


def content_hash(value: str, sqlite: bool) -> str:
    if sqlite:
        return f"content_hash({value})"
    return f"encode(sha256(convert_to({value},'UTF8')),'hex')"
