"""Helpers for short, searchable Discord option lists."""

from collections.abc import Iterable

from discord import app_commands


def string_choices(options: Iterable[tuple[str, str]], current: str = "") -> list[app_commands.Choice[str]]:
    query = current.strip().casefold()
    choices = []
    for label, value in options:
        if query in label.casefold() or query in value.casefold():
            choices.append(app_commands.Choice(name=label[:100], value=value))
            if len(choices) == 25:
                break
    return choices
