"""Compare free-form date metadata as dates, in the CLI.
"""

import operator
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Tuple

from dateutil import parser as date_parser

from simdb.query import QueryType, parse_query_arg

if TYPE_CHECKING:
    from simdb.database.models import Simulation

_QUERY_DATE = re.compile(
    r"^(?:\d{4}([-/.])\d{1,2}\1\d{1,2}|\d{1,2}([-/.])\d{1,2}\2\d{4})"
    r"(?:[T ]\d{1,2}_\d{2}(?:_\d{2})?)?$"
)

_DAY_FIRST = re.compile(r"^\d{1,2}([-/.])\d{1,2}\1\d{4}")

_DEFAULT = datetime(1900, 1, 1)

_OPERATORS: Dict[QueryType, Callable[[Any, Any], bool]] = {
    QueryType.GT: operator.gt,
    QueryType.GE: operator.ge,
    QueryType.LT: operator.lt,
    QueryType.LE: operator.le,
    QueryType.AGT: operator.gt,
    QueryType.AGE: operator.ge,
    QueryType.ALT: operator.lt,
    QueryType.ALE: operator.le,
}

# Keys the server stores as columns and already compares as dates or identifiers.
_SERVER_KEYS = ("alias", "uuid", "creation_date")


def parse_date(value: Any) -> Optional[datetime]:
    """
    Read a stored metadata value as a date, in UTC.

    :param value: The stored value.
    :return: The date, or None if the value cannot be read as a date. A value without
        a time zone is taken to be UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    try:
        parsed = date_parser.parse(
            text, dayfirst=_DAY_FIRST.match(text) is not None, default=_DEFAULT
        )
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class DateConstraint:
    """A query constraint comparing a metadata key with a date."""

    name: str
    query_type: QueryType
    date: datetime

    def matches(self, stored: Any) -> Optional[bool]:
        """
        :return: Whether the stored value satisfies the constraint, or None if it
            cannot be read as a date.
        """
        stored_date = parse_date(stored)
        if stored_date is None:
            return None
        return _OPERATORS[self.query_type](stored_date, self.date)


def split_date_constraints(
    constraints: Iterable[str],
) -> Tuple[List[str], List[DateConstraint]]:
    """
    Take out the constraints that compare a metadata key with a date.

    :param constraints: The query constraints, e.g. ``key=gt:2026-01-01``.
    :return: The constraints to send to the server, where each date comparison is
        replaced by ``key=exist:``, and the date comparisons for the CLI to apply.
    :raises ValueError: if a value written as a date is not a valid date.
    """
    server_constraints: List[str] = []
    date_constraints: List[DateConstraint] = []
    for constraint in constraints:
        name, _, arg = constraint.partition("=")
        try:
            value, query_type = parse_query_arg(arg)
        except ValueError:
            # Left for the server to report.
            server_constraints.append(constraint)
            continue
        if (
            name in _SERVER_KEYS
            or query_type not in _OPERATORS
            or not _QUERY_DATE.match(value)
        ):
            server_constraints.append(constraint)
            continue
        date = parse_date(value.replace("_", ":"))
        if date is None:
            # Shaped like a date but not one (e.g. 31/02/2026): comparing it as
            # text would give wrong results without warning.
            raise ValueError(f"Invalid date '{value}' in constraint {constraint}.")
        date_constraints.append(DateConstraint(name, query_type, date))
        exist = f"{name}=exist:"
        if exist not in server_constraints:
            server_constraints.append(exist)
    return server_constraints, date_constraints


def filter_by_dates(
    simulations: List["Simulation"], date_constraints: List[DateConstraint]
) -> Tuple[List["Simulation"], List[str]]:
    """
    Keep the simulations whose stored dates satisfy every date constraint.

    :return: The matching simulations, and notes about simulations left out because
        a stored value could not be read as a date.
    """
    if not date_constraints:
        return simulations, []
    kept = []
    unreadable: Dict[str, int] = {}
    for simulation in simulations:
        keep = True
        for constraint in date_constraints:
            values = simulation.find_meta(constraint.name)
            match = constraint.matches(values[0]) if values else None
            if match is None:
                unreadable[constraint.name] = unreadable.get(constraint.name, 0) + 1
            if not match:
                keep = False
                break
        if keep:
            kept.append(simulation)
    notes = [
        f"{count} simulation(s) left out: their {name} could not be read as a date."
        for name, count in unreadable.items()
    ]
    return kept, notes
