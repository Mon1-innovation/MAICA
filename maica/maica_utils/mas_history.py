"""MAS holiday flags describe the current period. MASHistorySaver archives and resets them."""

from collections.abc import Callable, Iterator

from .maica_utils import BilingualText


_HOLIDAYS = (
    ("圣诞节", "Christmas", (("_mas_d25_spent_d25", "d25.actions.spent_d25"),)),
    ("情人节", "Valentine's Day", (("_mas_f14_spent_f14", "f14.actions.spent_f14"),)),
    ("新年", "New Year's", (
        ("_mas_nye_spent_nye", "nye.actions.spent_nye"),
        ("_mas_nye_spent_nyd", "nye.actions.spent_nyd"),
    )),
)


def _archive_years(archives: object) -> list[dict] | None:
    """An explicitly empty archive is useful. A missing or unreadable one is not."""
    if not isinstance(archives, dict):
        return None
    years = []
    for year, events in archives.items():
        year = str(year)
        if len(year) == 4 and year.isascii() and year.isdigit() and isinstance(events, dict):
            years.append(events)
    return years if years or not archives else None


def _spent(*flags: object) -> int | None:
    # New Year's Eve and New Year's Day share one MAS archive year.
    if any(flag is True for flag in flags):
        return 1
    if all(flag is False for flag in flags):
        return 0
    return None


def _trips(count: object) -> int | None:
    # MAS counts outings, including multiple trips on the same Halloween.
    return count if type(count) is int and count >= 0 else None


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def holiday_facts(read: Callable[[str], object]) -> Iterator[BilingualText]:
    years = _archive_years(read("_mas_history_archives"))

    def tally(
        *fields: tuple[str, str], measure: Callable[..., int | None] = _spent
    ) -> tuple[int | None, int | None]:
        current = measure(*(read(key) for key, _ in fields))
        if years is None:
            return current, None

        # The current period is not archived yet. Never infer its year from the server clock.
        total = current or 0
        for events in years:
            # MAS pre-creates empty years and can archive None for unset variables.
            values = [events[key] for _, key in fields if events.get(key) is not None]
            if not values:
                continue
            observed = measure(*values)
            if observed is None:
                # A malformed value must not turn into a claim that this never happened.
                return current, None
            total += observed
        # A known positive survives a missing current flag, but zero requires explicit evidence.
        return current, total if total or current is not None else None

    for zh, en, fields in _HOLIDAYS:
        recent, total = tally(*fields)
        if recent:
            yield BilingualText(
                f"莫妮卡与{{player_name}}最近一起过了{zh}.",
                f"Monika and {{player_name}} have recently spent {en} together.",
            )
        if total:
            yield BilingualText(
                f"莫妮卡与{{player_name}}一起过了{total}次{zh}.",
                f"Monika and {{player_name}} have spent {en} together {_times(total)}.",
            )
        elif total == 0:
            yield BilingualText(
                f"莫妮卡和{{player_name}}还没有一起过{zh}.",
                f"Monika and {{player_name}} haven't spent {en} together yet.",
            )

    recent, total = tally(("_mas_player_bday_spent_time", "player_bday.spent_time"))
    if recent:
        yield BilingualText(
            "莫妮卡最近给{player_name}庆祝了生日.",
            "Monika has recently celebrated {player_name}'s birthday.",
        )
    if total:
        yield BilingualText(
            f"莫妮卡给{{player_name}}庆祝过{total}次生日.",
            f"Monika has celebrated {{player_name}}'s birthday {_times(total)}.",
        )
    elif total == 0:
        yield BilingualText(
            "莫妮卡还没有庆祝过{player_name}的生日.",
            "Monika hasn't celebrated {player_name}'s birthday yet.",
        )

    recent, total = tally(("_mas_bday_said_happybday", "922.actions.said_happybday"))
    if recent:
        yield BilingualText(
            "{player_name}最近庆祝了莫妮卡的生日.",
            "{player_name} has recently celebrated Monika's birthday.",
        )
    if total:
        yield BilingualText(
            f"{{player_name}}给莫妮卡庆祝过{total}次生日.",
            f"{{player_name}} has celebrated Monika's birthday {_times(total)}.",
        )
    elif total == 0:
        yield BilingualText(
            "{player_name}还没有给莫妮卡庆过生.",
            "{player_name} hasn't celebrated Monika's birthday yet.",
        )

    recent, total = tally(("_mas_o31_tt_count", "o31.tt.count"), measure=_trips)
    if recent:
        yield BilingualText(
            "莫妮卡与{player_name}最近一起过了万圣节, 并去要了糖果.",
            "Monika and {player_name} have recently gone trick-or-treating on Halloween.",
        )
    if total:
        yield BilingualText(
            f"莫妮卡与{{player_name}}在万圣节一起要过{total}次糖果.",
            f"Monika and {{player_name}} have gone trick-or-treating on Halloween {_times(total)}.",
        )
    elif total == 0:
        yield BilingualText(
            "莫妮卡和{player_name}还没有在万圣节要过糖果.",
            "Monika and {player_name} haven't gone trick-or-treating on Halloween yet.",
        )
