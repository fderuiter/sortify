"""Policy Engine module for evaluating compliance policies and validating lock paths."""

import calendar
import fnmatch
import functools
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict

from smart_autosorter.core.path_utils import validate_target_path

MAX_POLICY_REGEX_LENGTH = 256
MAX_CONDITION_NESTING_LEVELS = 2
MAX_CONDITION_CLAUSES = 32

METADATA_POLICY_TYPES: frozenset[str] = frozenset(
    {"age", "modified_date", "created_date", "exif_date", "size"}
)

_SIZE_UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}

_AGE_UNIT_SECONDS: dict[str, float] = {
    "": 86400.0,
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
    "w": 7 * 86400.0,
    "wk": 7 * 86400.0,
    "wks": 7 * 86400.0,
    "week": 7 * 86400.0,
    "weeks": 7 * 86400.0,
    "mo": 30 * 86400.0,
    "mon": 30 * 86400.0,
    "mons": 30 * 86400.0,
    "month": 30 * 86400.0,
    "months": 30 * 86400.0,
    "y": 365 * 86400.0,
    "yr": 365 * 86400.0,
    "yrs": 365 * 86400.0,
    "year": 365 * 86400.0,
    "years": 365 * 86400.0,
}


_NUMERIC_UNIT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")
_BETWEEN_RE = re.compile(r"(?i)^between\s+(.+?)\s+and\s+(.+)$")
_SYMBOLIC_OP_RE = re.compile(r"^(>=|<=|==|!=|>|<|=)\s*(.+)$")

_SIZE_NATURAL_PREFIXES: tuple[tuple[str, str], ...] = (
    (r"(?i)^(?:greater\s+than|larger\s+than|more\s+than|over)\s+(.+)$", ">"),
    (r"(?i)^(?:at\s+least)\s+(.+)$", ">="),
    (r"(?i)^(?:less\s+than|smaller\s+than|under)\s+(.+)$", "<"),
    (r"(?i)^(?:at\s+most)\s+(.+)$", "<="),
)

_AGE_NATURAL_PREFIXES: tuple[tuple[str, str], ...] = (
    (r"(?i)^(?:older\s+than|more\s+than|over)\s+(.+)$", ">"),
    (r"(?i)^(?:at\s+least)\s+(.+)$", ">="),
    (
        r"(?i)^(?:newer\s+than|younger\s+than|less\s+than|under|within|in\s+the\s+last)\s+(.+)$",
        "<=",
    ),
)

_DATE_NATURAL_PREFIXES: tuple[tuple[str, str], ...] = (
    (r"(?i)^(?:in\s+the\s+last|within)\s+(.+)$", "rel_recent"),
    (r"(?i)^(?:older\s+than|more\s+than)\s+(.+)$", "rel_older"),
    (r"(?i)^(?:on\s+or\s+after|since|from)\s+(.+)$", ">="),
    (r"(?i)^(?:after)\s+(.+)$", ">"),
    (r"(?i)^(?:on\s+or\s+before|until)\s+(.+)$", "<="),
    (r"(?i)^(?:before)\s+(.+)$", "<"),
    (r"(?i)^(?:on)\s+(.+)$", "=="),
)


def _parse_numeric_quantity(
    token: str,
    unit_table: Mapping[str, int | float],
    *,
    literal_label: str,
    unit_label: str,
) -> tuple[float, float]:
    """Parse a numeric-with-unit literal into ``(scaled_value, unit_multiplier)``."""
    m = _NUMERIC_UNIT_RE.match(token)
    if not m:
        raise ValueError(f"Invalid {literal_label} literal: '{token}'")
    num = float(m.group(1))
    raw_unit = m.group(2)
    unit = raw_unit.lower()
    if unit not in unit_table:
        raise ValueError(f"Unsupported {unit_label} unit '{raw_unit}' in '{token}'")
    multiplier = float(unit_table[unit])
    return num * multiplier, multiplier


def _parse_expression_parts(
    expression: str,
    *,
    empty_label: str,
    natural_prefixes: tuple[tuple[str, str], ...],
    allow_between: bool = False,
) -> tuple[str, str, str | None, bool]:
    """Split a metadata expression into ``(op, primary, secondary, is_between_or_symbolic)``."""
    cleaned = str(expression or "").strip()
    if not cleaned:
        raise ValueError(f"{empty_label} expression cannot be empty.")

    if ".." in cleaned:
        left, right = cleaned.split("..", 1)
        return "range", left, right, False

    if allow_between and (between_m := _BETWEEN_RE.match(cleaned)):
        return "range", between_m.group(1), between_m.group(2), True

    for pat, op in natural_prefixes:
        if nm := re.match(pat, cleaned):
            return op, nm.group(1), None, False

    if op_m := _SYMBOLIC_OP_RE.match(cleaned):
        op = "==" if op_m.group(1) == "=" else op_m.group(1)
        return op, op_m.group(2), None, True

    return "==", cleaned, None, False


def _parse_size_quantity(token: str) -> int:
    """Parse a byte size literal such as '50MB', '1.5 GB', or '1024' into integer bytes."""
    scaled, _ = _parse_numeric_quantity(
        token, _SIZE_UNIT_MULTIPLIERS, literal_label="size", unit_label="size"
    )
    return int(round(scaled))


@functools.lru_cache(maxsize=512)
def _parse_size_expression(expression: str) -> tuple[str, int, int | None]:
    """Parse a size rule expression into (operator, primary_bytes, secondary_bytes)."""
    op, primary, secondary, _ = _parse_expression_parts(
        expression,
        empty_label="Size",
        natural_prefixes=_SIZE_NATURAL_PREFIXES,
        allow_between=True,
    )
    if op == "range" and secondary is not None:
        low, high = _parse_size_quantity(primary), _parse_size_quantity(secondary)
        return ("range", high, low) if low > high else ("range", low, high)
    return op, _parse_size_quantity(primary), None


def _parse_duration_quantity(token: str) -> tuple[float, float]:
    """Parse an age/duration literal such as '30d', '2 weeks', or '12h' into (seconds, unit_seconds)."""
    return _parse_numeric_quantity(
        token, _AGE_UNIT_SECONDS, literal_label="age/duration", unit_label="age"
    )


@functools.lru_cache(maxsize=512)
def _parse_age_expression(expression: str) -> tuple[str, float, float]:
    """Parse an age rule expression into (operator, primary_seconds, secondary_or_unit_seconds)."""
    op, primary, secondary, _ = _parse_expression_parts(
        expression,
        empty_label="Age",
        natural_prefixes=_AGE_NATURAL_PREFIXES,
        allow_between=False,
    )
    if op == "range" and secondary is not None:
        low, _ = _parse_duration_quantity(primary)
        high, _ = _parse_duration_quantity(secondary)
        return ("range", high, low) if low > high else ("range", low, high)
    sec, unit_sec = _parse_duration_quantity(primary)
    return op, sec, unit_sec


def _parse_date_bounds(token: str) -> tuple[datetime, datetime]:
    """Parse a calendar date or datetime token into inclusive (start_bound, end_bound)."""
    cleaned = token.strip()
    if not cleaned:
        raise ValueError("Date literal cannot be empty.")

    # Year only: YYYY
    m_year = re.match(r"^(\d{4})$", cleaned)
    if m_year:
        y = int(m_year.group(1))
        if not (1900 <= y <= 2200):
            raise ValueError(f"Year out of supported range: {y}")
        return datetime(y, 1, 1, 0, 0, 0), datetime(y, 12, 31, 23, 59, 59, 999999)

    # Year-month: YYYY-MM or YYYY/MM
    m_ym = re.match(r"^(\d{4})[\-/](\d{1,2})$", cleaned)
    if m_ym:
        y = int(m_ym.group(1))
        mo = int(m_ym.group(2))
        if not (1900 <= y <= 2200 and 1 <= mo <= 12):
            raise ValueError(f"Invalid year-month literal: '{cleaned}'")
        last_day = calendar.monthrange(y, mo)[1]
        return (
            datetime(y, mo, 1, 0, 0, 0),
            datetime(y, mo, last_day, 23, 59, 59, 999999),
        )

    # Date without time: YYYY-MM-DD or YYYY/MM/DD
    m_ymd = re.match(r"^(\d{4})[\-/](\d{1,2})[\-/](\d{1,2})$", cleaned)
    if m_ymd:
        y = int(m_ymd.group(1))
        mo = int(m_ymd.group(2))
        d = int(m_ymd.group(3))
        start = datetime(y, mo, d, 0, 0, 0)
        end = datetime(y, mo, d, 23, 59, 59, 999999)
        return start, end

    # Full ISO datetime
    iso_dt = datetime.fromisoformat(cleaned)
    if iso_dt.tzinfo is not None:
        iso_dt = iso_dt.astimezone().replace(tzinfo=None)
    return iso_dt, iso_dt


@functools.lru_cache(maxsize=512)
def _parse_date_expression(
    expression: str,
) -> tuple[str, Any, Any]:
    """Parse a date rule expression into an evaluable specification."""
    op, primary, secondary, flag = _parse_expression_parts(
        expression,
        empty_label="Date",
        natural_prefixes=_DATE_NATURAL_PREFIXES,
        allow_between=True,
    )
    if op == "range" and secondary is not None:
        low_start, low_end = _parse_date_bounds(primary)
        high_start, high_end = _parse_date_bounds(secondary)
        if not flag and low_start > high_end:
            low_start, high_end = high_start, low_end
        return "range", low_start, high_end

    if op in ("rel_recent", "rel_older"):
        sec, _ = _parse_duration_quantity(primary)
        return op, sec, None

    if flag:
        rhs = primary.strip()
        try:
            start_b, end_b = _parse_date_bounds(rhs)
            return op, start_b, end_b
        except ValueError:
            # Support relative shorthand such as '< 30d' (within 30d) or '> 30d' (older than 30d)
            sec, _ = _parse_duration_quantity(rhs)
            if op in ("<", "<="):
                return "rel_recent", sec, None
            if op in (">", ">="):
                return "rel_older", sec, None
            raise

    start_b, end_b = _parse_date_bounds(primary)
    return op, start_b, end_b


def validate_metadata_expression(rule_type: str, expression: str) -> None:
    """Validate a metadata policy rule expression, raising ValueError if malformed."""
    rtype = str(rule_type or "").strip().lower()
    if rtype == "size":
        _parse_size_expression(expression)
        return
    if rtype == "age":
        _parse_age_expression(expression)
        return
    if rtype in ("modified_date", "created_date", "exif_date"):
        _parse_date_expression(expression)
        return
    raise ValueError(f"Unsupported metadata policy rule type: '{rule_type}'")


def _evaluate_scalar_relation(
    op: str,
    value: float,
    primary: float,
    secondary: float | None = None,
) -> bool | None:
    """Evaluate shared range and ordering operators, returning None for equality operators."""
    if op == "range" and secondary is not None:
        return primary <= value <= secondary
    if op == ">":
        return value > primary
    if op == ">=":
        return value >= primary
    if op == "<":
        return value < primary
    if op == "<=":
        return value <= primary
    return None


def evaluate_size_expression(expression: str, size_bytes: int) -> bool:
    """Evaluate a parsed size expression against a file's byte count."""
    op, primary, secondary = _parse_size_expression(expression)
    rel = _evaluate_scalar_relation(op, size_bytes, primary, secondary)
    if rel is not None:
        return rel
    if op == "!=":
        return size_bytes != primary
    return size_bytes == primary


def _to_local_naive(dt: datetime) -> datetime:
    """Normalize timezone-aware datetimes to local naive timestamps for comparison."""
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def evaluate_age_expression(
    expression: str, mtime: datetime, now: datetime | None = None
) -> bool:
    """Evaluate a parsed age expression against a file's modification timestamp."""
    ref_now = _to_local_naive(now) if now is not None else datetime.now()
    norm_mtime = _to_local_naive(mtime)
    age_sec = max(0.0, (ref_now - norm_mtime).total_seconds())
    op, primary, secondary = _parse_age_expression(expression)
    rel = _evaluate_scalar_relation(op, age_sec, primary, secondary)
    if rel is not None:
        return rel
    if secondary >= 86400.0:
        is_equal = int(age_sec // secondary) == int(primary // secondary)
    else:
        is_equal = abs(age_sec - primary) < 1.0
    return (not is_equal) if op == "!=" else is_equal


def evaluate_date_expression(
    expression: str, target_dt: datetime, now: datetime | None = None
) -> bool:
    """Evaluate a parsed date expression against a resolved datetime."""
    ref_now = _to_local_naive(now) if now is not None else datetime.now()
    norm_target = _to_local_naive(target_dt)
    op, first, second = _parse_date_expression(expression)
    if op == "range":
        return first <= norm_target <= second
    if op == "rel_recent":
        return norm_target >= (ref_now - timedelta(seconds=float(first)))
    if op == "rel_older":
        return norm_target < (ref_now - timedelta(seconds=float(first)))
    if op == ">":
        return norm_target > second
    if op == ">=":
        return norm_target >= first
    if op == "<":
        return norm_target < first
    if op == "<=":
        return norm_target <= second
    if op == "!=":
        return not (first <= norm_target <= second)
    return first <= norm_target <= second


VALID_MATCH_MODES = ("all", "any", "none")
VALID_CONDITION_FIELDS = (
    "name",
    "extension",
    "content",
    "path",
    "any_text",
    "size",
    "age",
    "modified_date",
    "created_date",
    "exif_date",
)
VALID_CONDITION_OPERATORS = (
    "contains",
    "equals",
    "starts_with",
    "ends_with",
    "glob",
    "regex",
    "metadata",
)


def _parse_brace_quantifier(pattern: str, pos: int) -> tuple[int, bool] | None:
    """Parse a ``{m}``, ``{m,}``, or ``{m,n}`` quantifier starting at ``pos``.

    Returns ``(end_index_inclusive, is_repeating_or_variable)`` when ``pattern[pos:]``
    begins with a valid regex brace quantifier, or ``None`` when ``{`` is literal.
    """
    if pos >= len(pattern) or pattern[pos] != "{":
        return None
    close = pattern.find("}", pos + 1)
    if close == -1:
        return None
    inner = pattern[pos + 1 : close]
    if not inner:
        return None
    if "," not in inner:
        if not inner.isdigit():
            return None
        count = int(inner)
        return close, count != 1
    parts = inner.split(",")
    if len(parts) != 2:
        return None
    lo_s, hi_s = parts
    if (lo_s and not lo_s.isdigit()) or (hi_s and not hi_s.isdigit()):
        return None
    if not lo_s and not hi_s:
        return None
    lo = int(lo_s) if lo_s else 0
    hi = int(hi_s) if hi_s else None
    if hi is not None and hi < lo:
        return None
    is_quant = hi is None or hi > 1 or lo != hi
    return close, is_quant


def _consume_quantifier(pattern: str, pos: int) -> tuple[int, bool] | None:
    """Consume a regex quantifier token (including lazy/possessive suffix) at ``pos``."""
    n = len(pattern)
    if pos >= n:
        return None
    ch = pattern[pos]
    if ch in ("*", "+", "?"):
        end = pos
        if end + 1 < n and pattern[end + 1] in ("?", "+"):
            end += 1
        return end, True
    brace = _parse_brace_quantifier(pattern, pos)
    if brace is not None:
        end, is_quant = brace
        if end + 1 < n and pattern[end + 1] in ("?", "+"):
            end += 1
        return end, is_quant
    return None


def _has_overlapping_alternation(branches: list[str] | None) -> bool:
    """Return True if a quantified alternation has empty or prefix-overlapping literal branches."""
    if not branches or len(branches) < 2:
        return False
    for idx, b1 in enumerate(branches):
        if b1 == "":
            return True
        for b2 in branches[idx + 1 :]:
            if b2 == "" or b1.startswith(b2) or b2.startswith(b1):
                return True
    return False


def _detect_nested_quantifiers(pattern: str) -> bool:
    """Return True if ``pattern`` contains nested repetition quantifiers or ambiguous quantified alternation (ReDoS risk)."""
    n = len(pattern)
    i = 0
    in_char_class = False
    class_start = -1
    # Each frame: [has_quantifier, branches_if_pure_literal_or_None, current_branch_chars_or_None]
    stack: list[list[Any]] = []

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            esc_ch = pattern[i + 1] if i + 1 < n else ""
            if stack and stack[-1][2] is not None:
                if esc_ch and not esc_ch.isalnum():
                    stack[-1][2].append(esc_ch)
                else:
                    stack[-1][1] = None
                    stack[-1][2] = None
            i += 2
            continue

        if in_char_class:
            if ch == "]" and i > class_start:
                in_char_class = False
            i += 1
            continue

        if ch == "[":
            in_char_class = True
            class_start = i + 2 if (i + 1 < n and pattern[i + 1] == "^") else i + 1
            if stack:
                stack[-1][1] = None
                stack[-1][2] = None
            i += 1
            continue

        if ch == "(":
            if stack:
                stack[-1][1] = None
                stack[-1][2] = None
            # Advance past group header syntax like (?:, (?=, (?!, (?<=, (?<!, (?P<name>, (?#...)
            if i + 1 < n and pattern[i + 1] == "?":
                if i + 2 < n and pattern[i + 2] == "#":
                    close_comment = pattern.find(")", i + 3)
                    i = n if close_comment == -1 else close_comment + 1
                    continue
                j = i + 2
                if j < n and pattern[j] == "P" and j + 1 < n and pattern[j + 1] == "<":
                    end_name = pattern.find(">", j + 2)
                    j = (end_name + 1) if end_name != -1 else (j + 2)
                elif (
                    j < n
                    and pattern[j] == "<"
                    and j + 1 < n
                    and pattern[j + 1] in ("=", "!")
                ):
                    j += 2
                else:
                    while j < n and pattern[j] in "aiLmsux-:":
                        j += 1
                        if pattern[j - 1] == ":":
                            break
                    if j == i + 2 and j < n and pattern[j] in ("=", "!"):
                        j += 1
                stack.append([False, [], []])
                i = j
                continue
            stack.append([False, [], []])
            i += 1
            continue

        if ch == "|":
            if stack and stack[-1][1] is not None and stack[-1][2] is not None:
                stack[-1][1].append("".join(stack[-1][2]))
                stack[-1][2] = []
            i += 1
            continue

        if ch == ")":
            frame = stack.pop() if stack else [False, None, None]
            inner_has_quant = bool(frame[0])
            branches: list[str] | None = frame[1]
            if branches is not None and frame[2] is not None:
                branches.append("".join(frame[2]))
            quant = _consume_quantifier(pattern, i + 1)
            if quant is not None:
                end_q, is_quant = quant
                if is_quant and (
                    inner_has_quant or _has_overlapping_alternation(branches)
                ):
                    return True
                if stack and (inner_has_quant or is_quant):
                    stack[-1][0] = True
                i = end_q + 1
                continue
            if stack and inner_has_quant:
                stack[-1][0] = True
            i += 1
            continue

        quant = _consume_quantifier(pattern, i)
        if quant is not None:
            end_q, is_quant = quant
            if is_quant and stack:
                stack[-1][0] = True
                stack[-1][1] = None
                stack[-1][2] = None
            i = end_q + 1
            continue

        if stack and stack[-1][2] is not None:
            if ch in (".", "^", "$"):
                stack[-1][1] = None
                stack[-1][2] = None
            else:
                stack[-1][2].append(ch)

        i += 1

    return False


@functools.lru_cache(maxsize=512)
def _compile_safe_regex(pattern: str, case_sensitive: bool = False) -> re.Pattern[str]:
    """Validate and compile a bounded, ReDoS-safe regular expression."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("Policy regular expression must be a non-empty string.")
    if len(pattern) > MAX_POLICY_REGEX_LENGTH:
        raise ValueError(
            f"Policy regular expression exceeds maximum length of "
            f"{MAX_POLICY_REGEX_LENGTH} characters ({len(pattern)} > {MAX_POLICY_REGEX_LENGTH})."
        )
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        compiled = re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(
            f"Invalid policy regular expression '{pattern}': {exc}"
        ) from exc

    if _detect_nested_quantifiers(pattern):
        raise ValueError(
            f"Unsafe policy regular expression '{pattern}': nested quantifiers are forbidden to prevent ReDoS."
        )
    return compiled


def validate_safe_regex(
    pattern: str, *, case_sensitive: bool = False
) -> re.Pattern[str]:
    """Validate a policy regular expression against length, syntax, and ReDoS bounds.

    Parameters
    ----------
    pattern : str
        Regular expression string to validate and compile.
    case_sensitive : bool, optional
        Whether to compile without ``re.IGNORECASE``.

    Returns
    -------
    re.Pattern[str]
        Compiled regular expression object.
    """
    return _compile_safe_regex(pattern, bool(case_sensitive))


def validate_policy_conditions(
    conditions: Any,
    *,
    max_depth: int = MAX_CONDITION_NESTING_LEVELS,
    max_clauses: int = MAX_CONDITION_CLAUSES,
) -> list[dict[str, Any]]:
    """Validate and normalize a ``PolicyRule`` condition tree.

    Parameters
    ----------
    conditions : Any
        List of leaf ``PolicyCondition`` clauses and/or nested condition groups.
    max_depth : int, optional
        Maximum allowed tree depth (defaults to 2 levels).
    max_clauses : int, optional
        Maximum allowed leaf condition clauses per policy rule (defaults to 32).

    Returns
    -------
    list[dict[str, Any]]
        Normalized condition tree.
    """
    if not isinstance(conditions, list) or not conditions:
        raise ValueError("Policy conditions must be a non-empty list.")

    total_clauses = 0

    def _walk(nodes: list[Any], depth: int) -> list[dict[str, Any]]:
        nonlocal total_clauses
        if depth > max_depth:
            raise ValueError(
                f"Policy conditions exceed maximum nesting depth of {max_depth} levels."
            )
        normalized: list[dict[str, Any]] = []
        for node in nodes:
            if not isinstance(node, dict):
                raise ValueError("Each policy condition or group must be a dictionary.")

            if "conditions" in node or (
                "match_mode" in node and "field" not in node and "value" not in node
            ):
                sub_conds = node.get("conditions")
                if not isinstance(sub_conds, list) or not sub_conds:
                    raise ValueError(
                        "Nested policy condition group must contain a non-empty 'conditions' list."
                    )
                if depth + 1 > max_depth:
                    raise ValueError(
                        f"Policy conditions exceed maximum nesting depth of {max_depth} levels."
                    )
                raw_mode = node.get("match_mode", "all")
                if (
                    not isinstance(raw_mode, str)
                    or raw_mode.strip().lower() not in VALID_MATCH_MODES
                ):
                    raise ValueError(
                        f"Invalid nested condition group match_mode: {raw_mode}. "
                        f"Must be one of {list(VALID_MATCH_MODES)}."
                    )
                grp_out: dict[str, Any] = {
                    "match_mode": raw_mode.strip().lower(),
                    "conditions": _walk(sub_conds, depth + 1),
                }
                if "negate" in node and node["negate"] is not None:
                    if not isinstance(node["negate"], bool):
                        raise ValueError(
                            "Nested condition group 'negate' property must be a boolean."
                        )
                    grp_out["negate"] = node["negate"]
                normalized.append(grp_out)
                continue

            total_clauses += 1
            if total_clauses > max_clauses:
                raise ValueError(
                    f"Policy conditions exceed maximum of {max_clauses} clauses per rule."
                )

            raw_field = node.get("field")
            if (
                not isinstance(raw_field, str)
                or raw_field.strip().lower() not in VALID_CONDITION_FIELDS
            ):
                raise ValueError(
                    f"Invalid policy condition field: {raw_field}. "
                    f"Must be one of {list(VALID_CONDITION_FIELDS)}."
                )
            field_norm = raw_field.strip().lower()

            raw_op = node.get("operator", "contains")
            if (
                not isinstance(raw_op, str)
                or raw_op.strip().lower() not in VALID_CONDITION_OPERATORS
            ):
                raise ValueError(
                    f"Invalid policy condition operator: {raw_op}. "
                    f"Must be one of {list(VALID_CONDITION_OPERATORS)}."
                )
            op_norm = raw_op.strip().lower()

            raw_val = node.get("value")
            if not isinstance(raw_val, str) or not raw_val.strip():
                raise ValueError("Policy condition 'value' must be a non-empty string.")

            clause_case = False
            if "case_sensitive" in node and node["case_sensitive"] is not None:
                if not isinstance(node["case_sensitive"], bool):
                    raise ValueError(
                        "Policy condition 'case_sensitive' property must be a boolean."
                    )
                clause_case = node["case_sensitive"]

            if "negate" in node and node["negate"] is not None:
                if not isinstance(node["negate"], bool):
                    raise ValueError(
                        "Policy condition 'negate' property must be a boolean."
                    )

            if field_norm in METADATA_POLICY_TYPES:
                if op_norm != "metadata":
                    raise ValueError(
                        f"Metadata policy condition field '{field_norm}' requires operator "
                        f"'metadata', got '{op_norm}'."
                    )
                validate_metadata_expression(field_norm, raw_val)
            else:
                if op_norm == "metadata":
                    raise ValueError(
                        f"Policy condition operator 'metadata' is only valid for metadata fields "
                        f"{sorted(METADATA_POLICY_TYPES)}, not '{field_norm}'."
                    )
                if op_norm == "regex":
                    validate_safe_regex(raw_val, case_sensitive=clause_case)

            clause_out: dict[str, Any] = {
                "field": field_norm,
                "operator": op_norm,
                "value": raw_val,
            }
            if "negate" in node and node["negate"] is not None:
                clause_out["negate"] = node["negate"]
            if "case_sensitive" in node and node["case_sensitive"] is not None:
                clause_out["case_sensitive"] = node["case_sensitive"]
            normalized.append(clause_out)

        return normalized

    return _walk(conditions, 1)


def _freeze_condition_tree(
    nodes: list[dict[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """Freeze a normalized condition tree so cached structures cannot be mutated."""
    frozen: list[Mapping[str, Any]] = []
    for node in nodes:
        sub = node.get("conditions")
        if isinstance(sub, list):
            frozen_node: dict[str, Any] = {
                k: (_freeze_condition_tree(v) if k == "conditions" else v)
                for k, v in node.items()
            }
            frozen.append(MappingProxyType(frozen_node))
        else:
            frozen.append(MappingProxyType(dict(node)))
    return tuple(frozen)


@functools.lru_cache(maxsize=512)
def _validate_policy_conditions_from_json(
    canonical_json: str,
) -> tuple[Mapping[str, Any], ...]:
    """Validate and freeze a condition tree from its canonical JSON representation."""
    return _freeze_condition_tree(
        validate_policy_conditions(json.loads(canonical_json))
    )


def _get_validated_policy_conditions(
    raw_conditions: Any,
) -> tuple[Mapping[str, Any], ...]:
    """Return a cached, immutable normalized condition tree keyed by canonical JSON."""
    try:
        canonical_json = json.dumps(
            raw_conditions,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return _freeze_condition_tree(validate_policy_conditions(raw_conditions))
    return _validate_policy_conditions_from_json(canonical_json)


def summarize_policy_conditions(
    conditions: list[dict[str, Any]],
    match_mode: str = "all",
    negate: bool = False,
) -> str:
    """Build a concise human-readable summary string for a condition tree.

    Parameters
    ----------
    conditions : list[dict[str, Any]]
        Condition clauses or nested condition groups.
    match_mode : str, optional
        Combinator mode (``'all'``, ``'any'``, or ``'none'``).
    negate : bool, optional
        Whether the outer group result is negated.

    Returns
    -------
    str
        Readable boolean summary suitable for ``PolicyRule['expression']``.
    """
    if not conditions:
        return "*"

    op_labels = {
        "equals": "==",
        "contains": "contains",
        "starts_with": "starts_with",
        "ends_with": "ends_with",
        "glob": "glob",
        "regex": "regex",
    }

    parts: list[str] = []
    for item in conditions:
        if not isinstance(item, dict):
            continue
        if "conditions" in item and isinstance(item.get("conditions"), list):
            parts.append(
                summarize_policy_conditions(
                    item["conditions"],
                    match_mode=str(item.get("match_mode", "all")).lower(),
                    negate=bool(item.get("negate", False)),
                )
            )
            continue
        fld = str(item.get("field", "name")).lower()
        op = str(item.get("operator", "contains")).lower()
        val = str(item.get("value", ""))
        prefix = "NOT " if item.get("negate") else ""
        if fld in METADATA_POLICY_TYPES or op == "metadata":
            parts.append(f"{prefix}{fld} '{val}'")
        else:
            op_disp = op_labels.get(op, op)
            cs_tag = " [Aa]" if item.get("case_sensitive") else ""
            parts.append(f"{prefix}{fld} {op_disp} '{val}'{cs_tag}")

    mode_upper = str(match_mode or "all").strip().upper()
    if mode_upper not in ("ALL", "ANY", "NONE"):
        mode_upper = "ALL"
    joined = ", ".join(parts) if parts else "*"
    summary = f"{mode_upper}({joined})"
    return f"NOT({summary})" if negate else summary


def _has_glob_wildcard(expression: str) -> bool:
    """Return True when ``expression`` contains fnmatch wildcard syntax."""
    return (
        "*" in expression
        or "?" in expression
        or ("[" in expression and "]" in expression)
    )


def _is_extension_mask(expression: str) -> bool:
    """Return True when ``expression`` is a bare filename extension mask such as '.pdf'."""
    return (
        expression.startswith(".") and "/" not in expression and "\\" not in expression
    )


def match_pattern_expression(
    expression: str,
    filename: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
) -> bool:
    """Evaluate a pattern expression against a filename using wildcards, extension masks, regex, or substring matching.

    Parameters
    ----------
    expression : str
        Pattern rule expression (glob mask such as ``*.pdf``, extension mask such as ``.pdf``,
        bounded regular expression when ``regex=True``, or plain substring text).
    filename : str
        File path or basename to test against the pattern expression.
    regex : bool, optional
        When True, evaluate ``expression`` as a bounded ReDoS-safe regular expression.
    case_sensitive : bool, optional
        When True, preserve character casing during matching.

    Returns
    -------
    bool
        True if the filename matches the pattern expression, False otherwise.
    """
    if not expression or not filename:
        return False
    raw_expr = str(expression)
    expr_clean = raw_expr.strip()
    if not expr_clean:
        return False
    clean_fp = (
        str(filename).split("::", 1)[1] if "::" in str(filename) else str(filename)
    )
    fn_base = os.path.basename(clean_fp)
    if not fn_base:
        return False

    if regex:
        compiled = validate_safe_regex(raw_expr, case_sensitive=case_sensitive)
        return bool(compiled.search(fn_base))

    target_fn = fn_base if case_sensitive else fn_base.lower()
    expr_cmp = expr_clean if case_sensitive else expr_clean.lower()

    if _has_glob_wildcard(expr_cmp):
        return fnmatch.fnmatchcase(target_fn, expr_cmp)

    if _is_extension_mask(expr_cmp):
        return fnmatch.fnmatchcase(target_fn, f"*{expr_cmp}")

    return expr_cmp in target_fn


class PolicyEvaluationResult(BaseModel):
    """Structured Pydantic model for policy evaluation result."""

    type: str = ""
    expression: str = ""
    target_path: str = ""
    priority: int = 0
    halting: bool = False
    halt_evaluation: bool = False
    rename_pattern: str = ""
    resolved_date: str | None = None

    model_config = ConfigDict(extra="allow")

    def dict(self, *args, **kwargs) -> dict[str, Any]:
        """Backward compatibility method for legacy Pydantic v1 callers."""
        return self.model_dump(*args, **kwargs)

    def __getitem__(self, item: str) -> Any:
        """Support item lookup via bracket syntax for dictionary compatibility."""
        if hasattr(self, item):
            return getattr(self, item)
        extra = getattr(self, "__pydantic_extra__", None)
        if extra and item in extra:
            return extra[item]
        raise KeyError(item)

    def get(self, item: str, default: Any = None) -> Any:
        """Support dictionary get method."""
        try:
            return self[item]
        except KeyError:
            return default

    def __contains__(self, item: str) -> bool:
        """Check if key exists in attributes or extra fields."""
        extra = getattr(self, "__pydantic_extra__", None) or {}
        return hasattr(self, item) or item in extra


def _rule_attr(rule: Any, key: str, default: Any = None) -> Any:
    """Safely read an attribute or dict key from a policy rule object."""
    if isinstance(rule, dict):
        return rule.get(key, default)
    if hasattr(rule, "get"):
        return rule.get(key, default)
    return getattr(rule, key, default)


class _LazyFileAttributes:
    """Per-evaluation lazy cache for os.stat, embedded header metadata, parsed path context, and lowercased text."""

    def __init__(self, disk_path: str | None) -> None:
        self.disk_path = disk_path
        self._stat_loaded = False
        self._stat: os.stat_result | None = None
        self._embedded_loaded = False
        self._embedded_dt: datetime | None = None
        self._doc_text_source: str | None = None
        self._doc_text_lower: str | None = None
        self._eval_ctx_fp: str | None = None
        self._eval_ctx_doc: Any = None
        self._eval_ctx_status: str | None = None
        self._eval_ctx: _PolicyEvalContext | None = None

    def get_eval_context(
        self,
        file_path: str,
        doc_text: str,
        status_match: str | None,
    ) -> "_PolicyEvalContext":
        """Lazily build and cache normalized path and pass-state context per file."""
        if (
            self._eval_ctx is not None
            and self._eval_ctx_fp == file_path
            and self._eval_ctx_doc is doc_text
            and self._eval_ctx_status == status_match
        ):
            return self._eval_ctx
        ctx = _create_eval_context(file_path, doc_text, status_match, attrs=self)
        self._eval_ctx_fp = file_path
        self._eval_ctx_doc = doc_text
        self._eval_ctx_status = status_match
        self._eval_ctx = ctx
        return ctx

    def get_doc_text_lower(self, doc_text: str) -> str:
        """Lazily lowercase and cache ``doc_text`` keyed by object identity."""
        if self._doc_text_lower is None or self._doc_text_source is not doc_text:
            self._doc_text_source = doc_text
            self._doc_text_lower = doc_text.lower()
        return self._doc_text_lower

    def get_stat(self) -> os.stat_result | None:
        if not self._stat_loaded:
            self._stat_loaded = True
            if self.disk_path:
                try:
                    st = os.stat(self.disk_path)
                except (OSError, ValueError):
                    st = None
                if st is not None and stat.S_ISREG(st.st_mode):
                    self._stat = st
        return self._stat

    def get_mtime(self) -> datetime | None:
        st = self.get_stat()
        if st is None:
            return None
        try:
            return datetime.fromtimestamp(st.st_mtime)
        except (OSError, OverflowError, ValueError):
            return None

    def get_ctime(self) -> datetime | None:
        st = self.get_stat()
        if st is None:
            return None
        if sys.platform == "win32":
            raw_ts = st.st_birthtime
        else:
            raw_ts = getattr(st, "st_birthtime", None)
            if raw_ts is None:
                raw_ts = st.st_ctime
        try:
            return datetime.fromtimestamp(raw_ts)
        except (OSError, OverflowError, ValueError):
            return None

    def get_embedded_date(self) -> datetime | None:
        if not self._embedded_loaded:
            self._embedded_loaded = True
            if self.disk_path and self.get_stat() is not None:
                from smart_autosorter.core.extractor_strategies import (
                    extract_embedded_date,
                )

                self._embedded_dt = extract_embedded_date(self.disk_path)
        return self._embedded_dt

    def resolve_date_str(self, rule_type: str) -> str | None:
        rtype = str(rule_type or "").lower()
        dt: datetime | None = None
        if rtype == "exif_date":
            dt = self.get_embedded_date()
        elif rtype == "created_date":
            dt = self.get_ctime()
        if dt is None:
            dt = self.get_mtime()
        return dt.strftime("%Y-%m-%d") if dt is not None else None


def sanitize_observed_value(value: str, *, max_len: int = 120) -> str:
    """Scrub secret tokens and user home paths from an observed trace value.

    Mirrors ``ExtractionPreviewModal._scrub_preview_string`` and collapses
    multiline whitespace into a concise single-line preview string.
    """
    from smart_autosorter.core.path_utils import scrub_user_home_paths
    from smart_autosorter.core.text_utils import sanitize_secret_patterns

    raw = str(value or "")
    scrubbed = sanitize_secret_patterns(
        scrub_user_home_paths(raw),
        replacement="[REDACTED]",
    )
    collapsed = " ".join(scrubbed.split()).strip()
    if max_len > 3 and len(collapsed) > max_len:
        return f"{collapsed[: max_len - 3]}..."
    return collapsed


def _extract_observed_snippet(
    text: str,
    needle: str,
    *,
    max_len: int = 96,
) -> str:
    """Return a concise sanitized snippet from ``text``, centered around ``needle`` if found."""
    from smart_autosorter.core.path_utils import scrub_user_home_paths
    from smart_autosorter.core.text_utils import sanitize_secret_patterns

    if not text:
        return ""
    scrubbed = sanitize_secret_patterns(
        scrub_user_home_paths(str(text)),
        replacement="[REDACTED]",
    )
    collapsed = " ".join(scrubbed.split()).strip()
    if len(collapsed) <= max_len:
        return collapsed
    needle_clean = str(needle or "").strip()
    if needle_clean:
        idx = collapsed.lower().find(needle_clean.lower())
        if idx >= 0:
            half = max(16, (max_len - len(needle_clean)) // 2)
            start = max(0, idx - half)
            end = min(len(collapsed), start + max_len)
            prefix = "..." if start > 0 else ""
            suffix = "..." if end < len(collapsed) else ""
            return f"{prefix}{collapsed[start:end]}{suffix}"
    return f"{collapsed[: max_len - 3]}..."


def _format_byte_size(size_bytes: int) -> str:
    """Format a byte count into a concise human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    for unit, div in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if size_bytes >= div:
            return f"{size_bytes / div:.1f} {unit} ({size_bytes} B)"
    return f"{size_bytes} B"


@dataclass
class PolicyClauseTrace:
    """Structured evaluation trace for a single leaf clause or nested condition group."""

    node_type: str  # "clause" or "group"
    field: str
    operator: str
    expected: str
    negate: bool
    matched: bool
    observed: str
    raw_matched: bool = False
    case_sensitive: bool = False
    children: list["PolicyClauseTrace"] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this clause or group trace to a JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "node_type": self.node_type,
            "field": self.field,
            "operator": self.operator,
            "expected": self.expected,
            "negate": self.negate,
            "case_sensitive": self.case_sensitive,
            "raw_matched": self.raw_matched,
            "matched": self.matched,
            "observed": self.observed,
        }
        if self.children:
            data["children"] = [child.to_dict() for child in self.children]
        if self.error:
            data["error"] = self.error
        return data


@dataclass
class PolicyExplainResult:
    """Structured non-short-circuiting evaluation explanation for a policy rule."""

    matched: bool
    match_mode: str
    negate: bool
    clauses: list[PolicyClauseTrace] = field(default_factory=list)
    deferred: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this policy explanation to a JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "matched": self.matched,
            "match_mode": self.match_mode,
            "negate": self.negate,
            "deferred": self.deferred,
            "clauses": [c.to_dict() for c in self.clauses],
        }
        if self.error:
            data["error"] = self.error
        return data


_STATIC_DEFER_SIMPLE_RULE_TYPES: frozenset[str] = frozenset(
    {"keyword", "action", "compliance", "unarchive", ""}
)


@dataclass(frozen=True)
class _ParsedPolicyRule:
    """Normalized rule attributes shared by ``match_policy`` and ``explain_policy``."""

    rule_type: str
    raw_expression: str
    expr_lower: str
    negate: bool
    is_regex: bool
    case_sensitive: bool
    raw_match_mode: str
    match_mode: str
    raw_conditions: Any
    has_conditions: bool
    has_action: bool
    effective_negate: bool


@dataclass(frozen=True)
class _PolicyEvalContext:
    """Normalized file path, text, and pass-state context for policy evaluation."""

    fp_str: str
    fp_str_lower: str
    basename_raw: str
    fn_only: str
    ext_bare: str
    ext_bare_lower: str
    path_norm: str
    path_norm_lower: str
    full_path_norm: str
    full_path_norm_lower: str
    doc_text_str: str
    get_doc_text_lower: Callable[[], str]
    is_static: bool
    has_extracted_text: bool


@dataclass(frozen=True, slots=True)
class _CompiledConditionLeaf:
    """Immutable pre-validated leaf condition clause for fast repeated evaluation."""

    field: str
    operator: str
    value: str
    negate: bool
    case_sensitive: bool
    compiled_regex: re.Pattern[str] | None
    regex_ext_dot_prefix: bool
    cmp_value: str
    filename_glob_mode: str


@dataclass(frozen=True, slots=True)
class _CompiledConditionGroup:
    """Immutable pre-validated nested condition group for fast repeated evaluation."""

    match_mode: str
    negate: bool
    conditions: tuple["_CompiledConditionLeaf | _CompiledConditionGroup", ...]


@dataclass(frozen=True, slots=True)
class CompiledPolicyRule:
    """Immutable pre-compiled policy rule for zero-recompilation batch evaluation."""

    raw_rule: Any
    enabled: bool
    halting: bool
    priority: int
    type: str
    expression: str
    expr_lower: str
    negate: bool
    regex: bool
    case_sensitive: bool
    match_mode: str
    effective_negate: bool
    has_action: bool
    action: str
    target_path: str | None
    parsed: _ParsedPolicyRule
    has_conditions: bool
    compiled_conditions: tuple[_CompiledConditionLeaf | _CompiledConditionGroup, ...]
    compiled_regex: re.Pattern[str] | None
    is_secret_rule: bool
    inspects_content: bool
    defers_static_compound: bool
    pattern_mode: str
    pattern_cmp: str
    compile_error: ValueError | None = None


@dataclass(frozen=True, slots=True)
class CompiledPolicySet:
    """Immutable priority-ordered collection of compiled policy rules."""

    rules: tuple[CompiledPolicyRule, ...]
    is_sorted: bool = True

    def __len__(self) -> int:
        """Return the number of compiled rules in this policy set."""
        return len(self.rules)

    def __iter__(self) -> Iterator[CompiledPolicyRule]:
        """Iterate over compiled rules in priority order."""
        return iter(self.rules)

    def __bool__(self) -> bool:
        """Return True when this policy set contains at least one rule."""
        return bool(self.rules)

    def __getitem__(self, index: int) -> CompiledPolicyRule:
        """Return the compiled rule at ``index``."""
        return self.rules[index]


@dataclass(frozen=True)
class _LeafConditionResult:
    """Evaluation result for a single leaf condition clause."""

    field: str
    operator: str
    value: str
    negate: bool
    case_sensitive: bool
    raw_matched: bool
    matched: bool
    observed: str = ""
    error: str | None = None


def _parse_policy_rule(rule: Any) -> _ParsedPolicyRule:
    """Extract and normalize common attributes from a policy rule dict or model."""
    rule_type = str(_rule_attr(rule, "type", "") or "").lower()
    raw_expression = str(_rule_attr(rule, "expression", "") or "")
    negate = bool(_rule_attr(rule, "negate", False))
    raw_match_mode = str(_rule_attr(rule, "match_mode", "all") or "all").strip().lower()
    match_mode = raw_match_mode if raw_match_mode in VALID_MATCH_MODES else "all"
    raw_conditions = _rule_attr(rule, "conditions", None)
    return _ParsedPolicyRule(
        rule_type=rule_type,
        raw_expression=raw_expression,
        expr_lower=raw_expression.lower(),
        negate=negate,
        is_regex=bool(_rule_attr(rule, "regex", False)),
        case_sensitive=bool(_rule_attr(rule, "case_sensitive", False)),
        raw_match_mode=raw_match_mode,
        match_mode=match_mode,
        raw_conditions=raw_conditions,
        has_conditions=isinstance(raw_conditions, list) and bool(raw_conditions),
        has_action=bool(_rule_attr(rule, "action")),
        effective_negate=negate ^ (match_mode == "none"),
    )


def _resolve_file_attributes(
    file_path: str,
    abs_file_path: str | None,
    attrs: _LazyFileAttributes | None,
) -> _LazyFileAttributes:
    """Return an existing ``_LazyFileAttributes`` cache or construct one for disk metadata."""
    if attrs is not None:
        return attrs
    disk_path = abs_file_path or (file_path or None)
    return _LazyFileAttributes(disk_path)


def _create_eval_context(
    file_path: str,
    doc_text: str,
    status_match: str | None,
    *,
    attrs: _LazyFileAttributes | None = None,
) -> _PolicyEvalContext:
    """Construct a normalized file path, text, and pass-state context."""
    fp_str = str(file_path or "")
    clean_fp = fp_str.split("::", 1)[1] if "::" in fp_str else fp_str
    basename_raw = os.path.basename(clean_fp)
    ext_bare = os.path.splitext(basename_raw)[1].lstrip(".")
    path_norm = clean_fp.replace("\\", "/")
    full_path_norm = fp_str.replace("\\", "/")
    doc_text_str = (
        doc_text if isinstance(doc_text, str) else (str(doc_text) if doc_text else "")
    )
    local_dl_lower: str | None = None

    def _get_doc_text_lower() -> str:
        if attrs is not None:
            return attrs.get_doc_text_lower(doc_text_str)
        nonlocal local_dl_lower
        if local_dl_lower is None:
            local_dl_lower = doc_text_str.lower()
        return local_dl_lower

    return _PolicyEvalContext(
        fp_str=fp_str,
        fp_str_lower=fp_str.lower(),
        basename_raw=basename_raw,
        fn_only=basename_raw.lower(),
        ext_bare=ext_bare,
        ext_bare_lower=ext_bare.lower(),
        path_norm=path_norm,
        path_norm_lower=path_norm.lower(),
        full_path_norm=full_path_norm,
        full_path_norm_lower=full_path_norm.lower(),
        doc_text_str=doc_text_str,
        get_doc_text_lower=_get_doc_text_lower,
        is_static=PolicyEngine.is_static_status(status_match),
        has_extracted_text=not bool(status_match),
    )


def _build_eval_context(
    file_path: str,
    doc_text: str,
    status_match: str | None,
    *,
    attrs: _LazyFileAttributes | None = None,
) -> _PolicyEvalContext:
    """Normalize file paths, lazy lowercased text, and static-pass flags."""
    if attrs is not None:
        return attrs.get_eval_context(file_path, doc_text, status_match)
    return _create_eval_context(file_path, doc_text, status_match, attrs=None)


def _combine_match_results(results: Iterable[bool], match_mode: str) -> bool:
    """Reduce boolean condition outcomes using normalized ``all``, ``any``, or ``none`` mode."""
    mode = match_mode if match_mode in VALID_MATCH_MODES else "all"
    if mode == "all":
        return all(results)
    if mode == "any":
        return any(results)
    # mode == "none"
    return not any(results)


def _match_condition_leaf(
    node: Mapping[str, Any],
    *,
    basename_raw: str,
    ext_bare: str,
    path_norm: str,
    full_path_norm: str,
    doc_text_str: str,
    has_extracted_text: bool,
    default_case_sensitive: bool,
    get_doc_text_lower: Callable[[], str] | None = None,
    include_observed: bool = False,
    capture_errors: bool = False,
    attrs: _LazyFileAttributes | Callable[[], _LazyFileAttributes] | None = None,
    now: datetime | None = None,
) -> _LeafConditionResult:
    """Evaluate a leaf ``PolicyCondition`` and optionally collect scrubbed observed text and errors."""
    fld = str(node.get("field", "name")).strip().lower()
    op = str(node.get("operator", "contains")).strip().lower()
    val = str(node.get("value", ""))
    clause_negate = bool(node.get("negate", False))
    eff_case = (
        bool(node["case_sensitive"])
        if "case_sensitive" in node and node["case_sensitive"] is not None
        else default_case_sensitive
    )

    observed = ""
    error_msg: str | None = None
    try:
        if fld == "name":
            if include_observed:
                observed = sanitize_observed_value(basename_raw)
            raw_matched = PolicyEngine._match_text_operator(
                op,
                val,
                basename_raw,
                case_sensitive=eff_case,
                is_filename=True,
            )
        elif fld == "extension":
            if include_observed:
                observed = ext_bare if ext_bare else "(none)"
            raw_matched = bool(ext_bare) and PolicyEngine._match_text_operator(
                op,
                val,
                ext_bare,
                case_sensitive=eff_case,
                is_extension=True,
            )
        elif fld == "content":
            if not has_extracted_text:
                if include_observed:
                    observed = "[not extracted]"
                raw_matched = False
            else:
                if include_observed:
                    observed = (
                        _extract_observed_snippet(doc_text_str, val)
                        if doc_text_str
                        else "(empty)"
                    )
                raw_matched = PolicyEngine._match_text_operator(
                    op,
                    val,
                    doc_text_str,
                    case_sensitive=eff_case,
                    candidate_lower=get_doc_text_lower,
                )
        elif fld == "path":
            if include_observed:
                observed = sanitize_observed_value(path_norm)
            raw_matched = PolicyEngine._match_text_operator(
                op,
                val,
                path_norm,
                case_sensitive=eff_case,
            ) or (
                full_path_norm != path_norm
                and PolicyEngine._match_text_operator(
                    op,
                    val,
                    full_path_norm,
                    case_sensitive=eff_case,
                )
            )
        elif fld == "any_text":
            name_hit = PolicyEngine._match_text_operator(
                op,
                val,
                basename_raw,
                case_sensitive=eff_case,
                is_filename=True,
            )
            if not include_observed:
                raw_matched = (
                    name_hit
                    or PolicyEngine._match_text_operator(
                        op,
                        val,
                        path_norm,
                        case_sensitive=eff_case,
                    )
                    or (
                        has_extracted_text
                        and PolicyEngine._match_text_operator(
                            op,
                            val,
                            doc_text_str,
                            case_sensitive=eff_case,
                            candidate_lower=get_doc_text_lower,
                        )
                    )
                )
            else:
                path_hit = PolicyEngine._match_text_operator(
                    op,
                    val,
                    path_norm,
                    case_sensitive=eff_case,
                )
                content_hit = has_extracted_text and PolicyEngine._match_text_operator(
                    op,
                    val,
                    doc_text_str,
                    case_sensitive=eff_case,
                    candidate_lower=get_doc_text_lower,
                )
                raw_matched = name_hit or path_hit or content_hit
                if content_hit and not name_hit:
                    observed = _extract_observed_snippet(doc_text_str, val)
                elif path_hit and not name_hit:
                    observed = sanitize_observed_value(path_norm)
                else:
                    base_clean = sanitize_observed_value(basename_raw, max_len=60)
                    if has_extracted_text and doc_text_str:
                        snippet = _extract_observed_snippet(
                            doc_text_str, val, max_len=56
                        )
                        observed = (
                            f"{base_clean} | {snippet}" if snippet else base_clean
                        )
                    else:
                        observed = base_clean
        elif fld in METADATA_POLICY_TYPES:
            if op != "metadata":
                raise ValueError(
                    f"Metadata policy condition field '{fld}' requires operator "
                    f"'metadata', got '{op}'."
                )
            resolved_attrs: _LazyFileAttributes | None
            if attrs is None or isinstance(attrs, _LazyFileAttributes):
                resolved_attrs = attrs
            else:
                resolved_attrs = attrs()
            if include_observed:
                observed = (
                    PolicyEngine._observe_metadata_value(fld, resolved_attrs, now=now)
                    if resolved_attrs is not None
                    else "(unavailable)"
                )
            validate_metadata_expression(fld, val)
            raw_matched = (
                PolicyEngine._match_metadata_rule(fld, val, resolved_attrs, now=now)
                if resolved_attrs is not None
                else False
            )
        else:
            if include_observed:
                observed = "(unknown field)"
            raw_matched = False
    except ValueError as exc:
        if not capture_errors:
            raise
        raw_matched = False
        error_msg = str(exc)

    final_matched = (not raw_matched) if clause_negate else raw_matched
    return _LeafConditionResult(
        field=fld,
        operator=op,
        value=val,
        negate=clause_negate,
        case_sensitive=eff_case,
        raw_matched=raw_matched,
        matched=final_matched,
        observed=observed,
        error=error_msg,
    )


def _is_secret_rule(parsed: _ParsedPolicyRule) -> bool:
    """Return True when a non-regex rule targets secret/credential detection."""
    return not parsed.is_regex and (
        parsed.rule_type in ("secret", "credential")
        or parsed.expr_lower in ("secret", "credential")
    )


def _should_defer_compound_conditions(
    parsed: _ParsedPolicyRule,
    ctx: _PolicyEvalContext,
    normalized_conditions: Sequence[Mapping[str, Any]],
) -> bool:
    """Return True when a negated content-inspecting condition tree must defer without extracted text."""
    top_neg = parsed.negate or parsed.match_mode == "none"
    return not ctx.has_extracted_text and PolicyEngine._conditions_inspect_content(
        normalized_conditions,
        under_negation=top_neg,
        require_static_defer=True,
    )


def _should_defer_secret_rule(
    parsed: _ParsedPolicyRule, ctx: _PolicyEvalContext
) -> bool:
    """Return True when a negated secret rule must defer during the static pass."""
    return ctx.is_static and parsed.effective_negate


def _should_defer_simple_rule(
    parsed: _ParsedPolicyRule, ctx: _PolicyEvalContext
) -> bool:
    """Return True when a negated simple content rule must defer during the static pass."""
    return (
        ctx.is_static
        and parsed.effective_negate
        and parsed.rule_type in _STATIC_DEFER_SIMPLE_RULE_TYPES
    )


def _match_secret_rule(ctx: _PolicyEvalContext) -> bool:
    """Return True when filename/path or extracted document text contains secrets."""
    return PolicyEngine.contains_secrets(ctx.fp_str) or (
        ctx.has_extracted_text and PolicyEngine.contains_secrets(ctx.doc_text_str)
    )


def _match_simple_rule(
    parsed: _ParsedPolicyRule,
    ctx: _PolicyEvalContext,
    *,
    compiled_regex: re.Pattern[str] | None,
) -> bool:
    """Evaluate a simple policy rule across duplicate, unarchive, keyword, action, compliance, pattern, and override."""
    rule_type = parsed.rule_type
    raw_expression = parsed.raw_expression
    if rule_type == "duplicate":
        return (
            True
            if not raw_expression or raw_expression == "*"
            else PolicyEngine._match_simple_text(
                raw_expression,
                parsed.expr_lower,
                ctx.basename_raw,
                ctx.fn_only,
                ctx.doc_text_str,
                ctx.get_doc_text_lower,
                compiled_regex=compiled_regex,
                case_sensitive=parsed.case_sensitive,
                has_extracted_text=ctx.has_extracted_text,
                allow_glob=True,
            )
        )
    if rule_type in ("unarchive", "keyword", "action", "compliance", ""):
        return (
            PolicyEngine._match_simple_text(
                raw_expression,
                parsed.expr_lower,
                ctx.basename_raw,
                ctx.fn_only,
                ctx.doc_text_str,
                ctx.get_doc_text_lower,
                compiled_regex=compiled_regex,
                case_sensitive=parsed.case_sensitive,
                has_extracted_text=ctx.has_extracted_text,
                allow_glob=(rule_type == "unarchive"),
            )
            if raw_expression
            else parsed.has_action
        )
    if rule_type == "pattern":
        return match_pattern_expression(
            raw_expression,
            ctx.basename_raw,
            regex=parsed.is_regex,
            case_sensitive=parsed.case_sensitive,
        )
    if rule_type == "override":
        if not raw_expression:
            return parsed.has_action
        if compiled_regex is not None:
            return bool(
                compiled_regex.search(ctx.basename_raw)
                or compiled_regex.search(ctx.path_norm)
                or compiled_regex.search(ctx.full_path_norm)
            )
        needle = raw_expression if parsed.case_sensitive else parsed.expr_lower
        candidates = (
            (ctx.basename_raw, ctx.fp_str, ctx.path_norm)
            if parsed.case_sensitive
            else (ctx.fn_only, ctx.fp_str.lower(), ctx.path_norm.lower())
        )
        return any(needle in candidate for candidate in candidates)
    return False


def _describe_simple_rule_trace(
    parsed: _ParsedPolicyRule, ctx: _PolicyEvalContext
) -> tuple[str, str, str]:
    """Return ``(field, operator, scrubbed_observed)`` metadata for a simple rule trace."""
    rule_type = parsed.rule_type
    if rule_type == "duplicate":
        return (
            "duplicate",
            "glob" if not parsed.is_regex else "regex",
            f"duplicate ({sanitize_observed_value(ctx.basename_raw, max_len=60)})",
        )
    if rule_type in ("unarchive", "keyword", "action", "compliance", ""):
        trace_op = (
            "regex"
            if parsed.is_regex
            else ("glob" if rule_type == "unarchive" else "contains")
        )
        if ctx.has_extracted_text and ctx.doc_text_str:
            snippet = _extract_observed_snippet(
                ctx.doc_text_str, parsed.raw_expression, max_len=56
            )
            base_clean = sanitize_observed_value(ctx.basename_raw, max_len=56)
            observed_val = f"{base_clean} | {snippet}" if snippet else base_clean
        else:
            observed_val = sanitize_observed_value(ctx.basename_raw)
        return ("any_text", trace_op, observed_val)
    if rule_type == "pattern":
        return (
            "name",
            "regex" if parsed.is_regex else "glob",
            sanitize_observed_value(ctx.basename_raw),
        )
    if rule_type == "override":
        return (
            "path",
            "regex" if parsed.is_regex else "contains",
            sanitize_observed_value(ctx.path_norm),
        )
    return (
        rule_type or "any_text",
        "regex" if parsed.is_regex else "contains",
        sanitize_observed_value(ctx.basename_raw),
    )


def _classify_pattern_expression(
    raw_expression: str,
    *,
    case_sensitive: bool,
) -> tuple[str, str]:
    """Pre-classify a filename pattern expression into ``(mode, comparison_value)``."""
    expr_clean = str(raw_expression).strip()
    if not expr_clean:
        return "empty", ""
    expr_cmp = expr_clean if case_sensitive else expr_clean.lower()
    if _has_glob_wildcard(expr_cmp):
        return "glob", expr_cmp
    if _is_extension_mask(expr_cmp):
        return "ext_mask", expr_cmp
    return "substring", expr_cmp


def _compile_condition_nodes(
    nodes: Sequence[Mapping[str, Any]],
    *,
    default_case_sensitive: bool,
    under_negation: bool,
) -> tuple[tuple[_CompiledConditionLeaf | _CompiledConditionGroup, ...], bool, bool]:
    """Compile validated condition nodes while computing content-inspection and static-defer flags."""
    compiled: list[_CompiledConditionLeaf | _CompiledConditionGroup] = []
    inspects_content = False
    defers_static = False

    for node in nodes:
        sub = node.get("conditions")
        if isinstance(sub, (list, tuple)):
            grp_mode_raw = str(node.get("match_mode", "all") or "all").strip().lower()
            grp_mode = grp_mode_raw if grp_mode_raw in VALID_MATCH_MODES else "all"
            grp_negate = bool(node.get("negate", False))
            child_under_neg = under_negation or grp_negate or grp_mode == "none"
            child_nodes, child_inspects, child_defers = _compile_condition_nodes(
                sub,
                default_case_sensitive=default_case_sensitive,
                under_negation=child_under_neg,
            )
            inspects_content = inspects_content or child_inspects
            defers_static = defers_static or child_defers
            compiled.append(
                _CompiledConditionGroup(
                    match_mode=grp_mode,
                    negate=grp_negate,
                    conditions=child_nodes,
                )
            )
            continue

        fld = str(node.get("field", "name")).strip().lower()
        op = str(node.get("operator", "contains")).strip().lower()
        val = str(node.get("value", ""))
        clause_negate = bool(node.get("negate", False))
        eff_case = (
            bool(node["case_sensitive"])
            if "case_sensitive" in node and node["case_sensitive"] is not None
            else default_case_sensitive
        )
        if fld in ("content", "any_text"):
            inspects_content = True
            if under_negation or clause_negate:
                defers_static = True

        compiled_regex: re.Pattern[str] | None = None
        regex_ext_dot_prefix = False
        cmp_value = val
        filename_glob_mode = ""

        if op == "regex":
            compiled_regex = validate_safe_regex(val, case_sensitive=eff_case)
            regex_ext_dot_prefix = fld == "extension" and val.startswith(r"\.")
        elif op == "metadata":
            cmp_value = val
        elif fld == "extension":
            val_ext = val.strip()
            if op == "glob":
                pat = (
                    val_ext.lstrip(".") if not val_ext.startswith("*.") else val_ext[2:]
                )
                cmp_value = pat if eff_case else pat.lower()
            else:
                stripped = val_ext.lstrip(".")
                cmp_value = stripped if eff_case else stripped.lower()
        elif op == "glob":
            filename_glob_mode, cmp_value = _classify_pattern_expression(
                val, case_sensitive=eff_case
            )
        else:
            cmp_value = val if eff_case else val.lower()

        compiled.append(
            _CompiledConditionLeaf(
                field=fld,
                operator=op,
                value=val,
                negate=clause_negate,
                case_sensitive=eff_case,
                compiled_regex=compiled_regex,
                regex_ext_dot_prefix=regex_ext_dot_prefix,
                cmp_value=cmp_value,
                filename_glob_mode=filename_glob_mode,
            )
        )

    return tuple(compiled), inspects_content, defers_static


def _resolve_candidate_text(
    candidate: str,
    candidate_lower: str | Callable[[], str],
    *,
    case_sensitive: bool,
) -> str:
    """Return candidate or its pre-computed/lazy lowercase form."""
    if case_sensitive:
        return candidate
    if isinstance(candidate_lower, str):
        return candidate_lower
    return candidate_lower()


def _match_compiled_text(
    leaf: _CompiledConditionLeaf,
    candidate: str,
    candidate_lower: str | Callable[[], str],
    *,
    is_filename: bool = False,
) -> bool:
    """Evaluate a compiled text leaf against a candidate string."""
    op = leaf.operator
    if op == "regex":
        return leaf.compiled_regex is not None and bool(
            leaf.compiled_regex.search(candidate)
        )
    if op == "glob":
        if is_filename:
            if not candidate or leaf.filename_glob_mode == "empty":
                return False
            target = _resolve_candidate_text(
                candidate, candidate_lower, case_sensitive=leaf.case_sensitive
            )
            if leaf.filename_glob_mode == "glob":
                return fnmatch.fnmatchcase(target, leaf.cmp_value)
            if leaf.filename_glob_mode == "ext_mask":
                return fnmatch.fnmatchcase(target, f"*{leaf.cmp_value}")
            return leaf.cmp_value in target
        if not leaf.cmp_value:
            return False
        lhs = _resolve_candidate_text(
            candidate, candidate_lower, case_sensitive=leaf.case_sensitive
        )
        return fnmatch.fnmatchcase(lhs, leaf.cmp_value)

    rhs = leaf.cmp_value
    if not rhs:
        return False
    lhs = _resolve_candidate_text(
        candidate, candidate_lower, case_sensitive=leaf.case_sensitive
    )
    if op == "equals":
        return lhs == rhs
    if op == "starts_with":
        return lhs.startswith(rhs)
    if op == "ends_with":
        return lhs.endswith(rhs)
    return rhs in lhs


def _match_compiled_extension(
    leaf: _CompiledConditionLeaf,
    ctx: _PolicyEvalContext,
) -> bool:
    """Evaluate a compiled extension leaf against the file's bare extension."""
    ext_bare = ctx.ext_bare
    if not ext_bare:
        return False
    op = leaf.operator
    if op == "regex":
        compiled = leaf.compiled_regex
        if compiled is None:
            return False
        if leaf.regex_ext_dot_prefix and not ext_bare.startswith("."):
            return bool(compiled.search(f".{ext_bare}") or compiled.search(ext_bare))
        return bool(compiled.search(ext_bare))
    lhs = ext_bare if leaf.case_sensitive else ctx.ext_bare_lower
    rhs = leaf.cmp_value
    if op == "glob":
        return bool(lhs) and fnmatch.fnmatchcase(lhs, rhs)
    if op == "equals":
        return lhs == rhs
    if op == "contains":
        return bool(rhs) and rhs in lhs
    if op == "starts_with":
        return bool(rhs) and lhs.startswith(rhs)
    return bool(rhs) and lhs.endswith(rhs)


def _match_compiled_leaf(
    leaf: _CompiledConditionLeaf,
    ctx: _PolicyEvalContext,
    *,
    attrs: Callable[[], _LazyFileAttributes],
    now: datetime | None = None,
) -> bool:
    """Evaluate a single pre-compiled leaf condition clause."""
    fld = leaf.field
    if fld == "name":
        raw_matched = _match_compiled_text(
            leaf, ctx.basename_raw, ctx.fn_only, is_filename=True
        )
    elif fld == "extension":
        raw_matched = _match_compiled_extension(leaf, ctx)
    elif fld == "content":
        raw_matched = ctx.has_extracted_text and _match_compiled_text(
            leaf, ctx.doc_text_str, ctx.get_doc_text_lower
        )
    elif fld == "path":
        raw_matched = _match_compiled_text(
            leaf, ctx.path_norm, ctx.path_norm_lower
        ) or (
            ctx.full_path_norm != ctx.path_norm
            and _match_compiled_text(leaf, ctx.full_path_norm, ctx.full_path_norm_lower)
        )
    elif fld == "any_text":
        raw_matched = (
            _match_compiled_text(leaf, ctx.basename_raw, ctx.fn_only, is_filename=True)
            or _match_compiled_text(leaf, ctx.path_norm, ctx.path_norm_lower)
            or (
                ctx.has_extracted_text
                and _match_compiled_text(leaf, ctx.doc_text_str, ctx.get_doc_text_lower)
            )
        )
    elif fld in METADATA_POLICY_TYPES:
        raw_matched = PolicyEngine._match_metadata_rule(
            fld, leaf.value, attrs(), now=now
        )
    else:
        raw_matched = False

    return (not raw_matched) if leaf.negate else raw_matched


def _evaluate_compiled_condition_node(
    node: _CompiledConditionLeaf | _CompiledConditionGroup,
    ctx: _PolicyEvalContext,
    *,
    attrs: Callable[[], _LazyFileAttributes],
    now: datetime | None = None,
) -> bool:
    """Evaluate a compiled leaf clause or nested group with short-circuiting."""
    if isinstance(node, _CompiledConditionGroup):
        res = _evaluate_compiled_condition_list(
            node.conditions,
            match_mode=node.match_mode,
            ctx=ctx,
            attrs=attrs,
            now=now,
        )
        return (not res) if node.negate else res
    return _match_compiled_leaf(node, ctx, attrs=attrs, now=now)


def _evaluate_compiled_condition_list(
    conditions: tuple[_CompiledConditionLeaf | _CompiledConditionGroup, ...],
    *,
    match_mode: str,
    ctx: _PolicyEvalContext,
    attrs: Callable[[], _LazyFileAttributes],
    now: datetime | None = None,
) -> bool:
    """Combine compiled condition node outcomes with short-circuiting."""
    results = (
        _evaluate_compiled_condition_node(item, ctx, attrs=attrs, now=now)
        for item in conditions
    )
    return _combine_match_results(results, match_mode)


def _match_compiled_simple_rule(
    rule: CompiledPolicyRule,
    ctx: _PolicyEvalContext,
) -> bool:
    """Evaluate a compiled non-compound, non-metadata, non-secret policy rule."""
    rule_type = rule.type
    raw_expression = rule.expression
    if rule_type == "duplicate":
        return (
            True
            if not raw_expression or raw_expression == "*"
            else PolicyEngine._match_simple_text(
                raw_expression,
                rule.expr_lower,
                ctx.basename_raw,
                ctx.fn_only,
                ctx.doc_text_str,
                ctx.get_doc_text_lower,
                compiled_regex=rule.compiled_regex,
                case_sensitive=rule.case_sensitive,
                has_extracted_text=ctx.has_extracted_text,
                allow_glob=True,
            )
        )
    if rule_type in ("unarchive", "keyword", "action", "compliance", ""):
        return (
            PolicyEngine._match_simple_text(
                raw_expression,
                rule.expr_lower,
                ctx.basename_raw,
                ctx.fn_only,
                ctx.doc_text_str,
                ctx.get_doc_text_lower,
                compiled_regex=rule.compiled_regex,
                case_sensitive=rule.case_sensitive,
                has_extracted_text=ctx.has_extracted_text,
                allow_glob=(rule_type == "unarchive"),
            )
            if raw_expression
            else rule.has_action
        )
    if rule_type == "pattern":
        if not ctx.basename_raw or rule.pattern_mode == "empty":
            return False
        if rule.compiled_regex is not None:
            return bool(rule.compiled_regex.search(ctx.basename_raw))
        target_fn = ctx.basename_raw if rule.case_sensitive else ctx.fn_only
        if rule.pattern_mode == "glob":
            return fnmatch.fnmatchcase(target_fn, rule.pattern_cmp)
        if rule.pattern_mode == "ext_mask":
            return fnmatch.fnmatchcase(target_fn, f"*{rule.pattern_cmp}")
        return rule.pattern_cmp in target_fn
    if rule_type == "override":
        if not raw_expression:
            return rule.has_action
        if rule.compiled_regex is not None:
            return bool(
                rule.compiled_regex.search(ctx.basename_raw)
                or rule.compiled_regex.search(ctx.path_norm)
                or rule.compiled_regex.search(ctx.full_path_norm)
            )
        if rule.case_sensitive:
            return (
                raw_expression in ctx.basename_raw
                or raw_expression in ctx.fp_str
                or raw_expression in ctx.path_norm
            )
        needle = rule.expr_lower
        return (
            needle in ctx.fn_only
            or needle in ctx.fp_str_lower
            or needle in ctx.path_norm_lower
        )
    return False


def _match_compiled_policy(
    rule: CompiledPolicyRule,
    file_path: str,
    doc_text: str,
    status_match: str | None,
    *,
    abs_file_path: str | None = None,
    now: datetime | None = None,
    _attrs: _LazyFileAttributes | None = None,
    is_duplicate: bool = False,
) -> bool:
    """Evaluate a pre-compiled policy rule against a file with per-file context reuse."""
    if rule.type in METADATA_POLICY_TYPES and not rule.has_conditions:
        attrs = _resolve_file_attributes(file_path, abs_file_path, _attrs)
        meta_matched = PolicyEngine._match_metadata_rule(
            rule.type, rule.expression, attrs, now=now
        )
        return (not meta_matched) if rule.effective_negate else meta_matched

    ctx = _build_eval_context(file_path, doc_text, status_match, attrs=_attrs)

    if rule.type == "duplicate" and not is_duplicate:
        return False

    if rule.compile_error is not None:
        raise rule.compile_error

    if rule.has_conditions:
        if not ctx.has_extracted_text and rule.defers_static_compound:
            return False

        lazy_attrs: _LazyFileAttributes | None = _attrs

        def _get_lazy_attrs() -> _LazyFileAttributes:
            nonlocal lazy_attrs
            if lazy_attrs is None:
                lazy_attrs = _resolve_file_attributes(file_path, abs_file_path, None)
            return lazy_attrs

        tree_matched = _evaluate_compiled_condition_list(
            rule.compiled_conditions,
            match_mode=rule.match_mode,
            ctx=ctx,
            attrs=_get_lazy_attrs,
            now=now,
        )
        return (not tree_matched) if rule.negate else tree_matched

    if rule.is_secret_rule:
        if ctx.is_static and rule.effective_negate:
            return False
        sec_match = _match_secret_rule(ctx)
        return (not sec_match) if rule.effective_negate else sec_match

    if (
        ctx.is_static
        and rule.effective_negate
        and rule.type in _STATIC_DEFER_SIMPLE_RULE_TYPES
    ):
        return False

    matched = _match_compiled_simple_rule(rule, ctx)
    return (not matched) if rule.effective_negate else matched


class PolicyEngine:
    """Standalone evaluation engine for enforcing compliance overrides on folder locks and lifecycle policy actions."""

    SUPPORTED_ACTIONS = {
        "archive",
        "retain",
        "quarantine",
        "redact",
        "unarchive",
        "trash",
    }
    METADATA_RULE_TYPES = METADATA_POLICY_TYPES

    @staticmethod
    def validate_policy_action(action: str) -> bool:
        """Validate whether an action directive is supported by the extended policy engine."""
        if not action or not isinstance(action, str):
            return False
        return action.lower() in PolicyEngine.SUPPORTED_ACTIONS

    @staticmethod
    def validate_metadata_expression(rule_type: str, expression: str) -> None:
        """Validate expression syntax for age, date, EXIF date, and size rules."""
        validate_metadata_expression(rule_type, expression)

    @staticmethod
    def contains_secrets(text: str) -> bool:
        """Check whether text contains secret tokens or credentials."""
        from smart_autosorter.core.text_utils import contains_secrets

        return contains_secrets(text)

    @staticmethod
    def is_static_status(status_match: str | None) -> bool:
        """Return True when ``status_match`` marks a pre-extraction static pass."""
        if not status_match:
            return False
        return str(status_match).strip().upper() in ("[STATUS:STATIC]", "STATIC")

    @classmethod
    def _conditions_inspect_content(
        cls,
        conditions: Any,
        *,
        under_negation: bool = False,
        require_static_defer: bool = False,
    ) -> bool:
        """Check whether a condition tree inspects document text content."""
        if not isinstance(conditions, (list, tuple)):
            return False
        for node in conditions:
            if not isinstance(node, Mapping):
                continue
            sub = node.get("conditions")
            if isinstance(sub, (list, tuple)):
                grp_mode = str(node.get("match_mode", "all")).strip().lower()
                grp_neg = (
                    under_negation
                    or bool(node.get("negate", False))
                    or grp_mode == "none"
                )
                if cls._conditions_inspect_content(
                    sub,
                    under_negation=grp_neg,
                    require_static_defer=require_static_defer,
                ):
                    return True
                continue
            fld = str(node.get("field", "")).strip().lower()
            clause_neg = under_negation or bool(node.get("negate", False))
            if fld in ("content", "any_text"):
                if not require_static_defer or clause_neg:
                    return True
        return False

    @staticmethod
    def _is_static_filename_glob(expression: str) -> bool:
        """Return True when ``expression`` is a filename wildcard or extension mask."""
        return _has_glob_wildcard(expression) or _is_extension_mask(expression)

    @classmethod
    def compile_rule(cls, rule: Any) -> CompiledPolicyRule:
        """Compile a single raw policy dict or model into an immutable ``CompiledPolicyRule``."""
        if isinstance(rule, CompiledPolicyRule):
            return rule

        parsed = _parse_policy_rule(rule)
        enabled = bool(_rule_attr(rule, "enabled", True))
        halting = bool(_rule_attr(rule, "halting", False))
        raw_priority = _rule_attr(rule, "priority", 0)
        try:
            priority = int(raw_priority or 0)
        except (TypeError, ValueError):
            priority = 0

        action = str(_rule_attr(rule, "action", "") or "").strip().lower()
        raw_target = _rule_attr(rule, "target_path", "")
        target_path = str(raw_target) if raw_target else None
        raw_expr_stripped = parsed.raw_expression.strip()
        expr_stripped_lower = raw_expr_stripped.lower()
        top_neg = parsed.negate or parsed.match_mode == "none"

        compiled_conditions: tuple[
            _CompiledConditionLeaf | _CompiledConditionGroup, ...
        ] = ()
        compiled_regex: re.Pattern[str] | None = None
        conds_inspect_content = False
        defers_static_compound = False
        compile_error: ValueError | None = None

        if parsed.has_conditions:
            try:
                normalized_conditions = validate_policy_conditions(
                    parsed.raw_conditions
                )
                (
                    compiled_conditions,
                    conds_inspect_content,
                    defers_static_compound,
                ) = _compile_condition_nodes(
                    normalized_conditions,
                    default_case_sensitive=parsed.case_sensitive,
                    under_negation=top_neg,
                )
            except ValueError as exc:
                if enabled:
                    raise
                compile_error = exc
        elif parsed.is_regex and parsed.raw_expression:
            try:
                compiled_regex = validate_safe_regex(
                    parsed.raw_expression, case_sensitive=parsed.case_sensitive
                )
            except ValueError as exc:
                if enabled:
                    raise
                compile_error = exc

        if not enabled or (
            parsed.rule_type in METADATA_POLICY_TYPES and not parsed.has_conditions
        ):
            inspects_content = False
        elif (
            parsed.rule_type in ("compliance", "secret", "credential")
            or (
                action in ("quarantine", "redact")
                and parsed.rule_type not in METADATA_POLICY_TYPES
            )
            or expr_stripped_lower in ("secret", "credential")
        ):
            inspects_content = True
        elif parsed.has_conditions:
            inspects_content = conds_inspect_content
        elif (
            top_neg
            and parsed.rule_type
            in (
                "keyword",
                "action",
                "compliance",
                "unarchive",
                "duplicate",
                "",
            )
        ) or parsed.rule_type == "keyword":
            inspects_content = True
        elif parsed.rule_type in ("action", ""):
            inspects_content = parsed.is_regex or bool(raw_expr_stripped)
        elif parsed.rule_type == "unarchive":
            inspects_content = parsed.is_regex or (
                bool(raw_expr_stripped)
                and not cls._is_static_filename_glob(raw_expr_stripped)
            )
        elif parsed.rule_type == "duplicate":
            inspects_content = parsed.is_regex or (
                bool(raw_expr_stripped)
                and raw_expr_stripped != "*"
                and not cls._is_static_filename_glob(raw_expr_stripped)
            )
        else:
            inspects_content = False

        pattern_mode, pattern_cmp = _classify_pattern_expression(
            parsed.raw_expression, case_sensitive=parsed.case_sensitive
        )

        return CompiledPolicyRule(
            raw_rule=rule,
            enabled=enabled,
            halting=halting,
            priority=priority,
            type=parsed.rule_type,
            expression=parsed.raw_expression,
            expr_lower=parsed.expr_lower,
            negate=parsed.negate,
            regex=parsed.is_regex,
            case_sensitive=parsed.case_sensitive,
            match_mode=parsed.match_mode,
            effective_negate=parsed.effective_negate,
            has_action=parsed.has_action,
            action=action,
            target_path=target_path,
            parsed=parsed,
            has_conditions=parsed.has_conditions,
            compiled_conditions=compiled_conditions,
            compiled_regex=compiled_regex,
            is_secret_rule=_is_secret_rule(parsed),
            inspects_content=inspects_content,
            defers_static_compound=defers_static_compound,
            pattern_mode=pattern_mode,
            pattern_cmp=pattern_cmp,
            compile_error=compile_error,
        )

    @classmethod
    def compile_policies(
        cls,
        policies: Sequence[Any] | CompiledPolicySet | None,
        *,
        is_sorted: bool = False,
    ) -> CompiledPolicySet:
        """Compile a sequence of policy rules into an immutable priority-ordered ``CompiledPolicySet``."""
        if isinstance(policies, CompiledPolicySet):
            if policies.is_sorted or is_sorted:
                return policies
            ordered_rules = tuple(
                sorted(policies.rules, key=lambda r: r.priority, reverse=True)
            )
            return CompiledPolicySet(rules=ordered_rules, is_sorted=True)
        if not policies:
            return CompiledPolicySet(rules=(), is_sorted=True)
        ordered = policies if is_sorted else cls.sort_policies(list(policies))
        compiled_rules = tuple(cls.compile_rule(rule) for rule in ordered)
        return CompiledPolicySet(rules=compiled_rules, is_sorted=True)

    @classmethod
    def rule_inspects_content(cls, rule: Any) -> bool:
        """Return True if an active policy rule inspects extracted text or enforces content compliance."""
        if isinstance(rule, CompiledPolicyRule):
            return rule.inspects_content
        if not (
            isinstance(rule, dict) or hasattr(rule, "get") or hasattr(rule, "type")
        ):
            return False
        enabled = _rule_attr(rule, "enabled", True)
        if enabled is False:
            return False

        rule_type = str(_rule_attr(rule, "type", "") or "").strip().lower()
        action = str(_rule_attr(rule, "action", "") or "").strip().lower()
        raw_expr = str(_rule_attr(rule, "expression", "") or "").strip()
        expr_lower = raw_expr.lower()
        is_regex = bool(_rule_attr(rule, "regex", False))

        if rule_type in METADATA_POLICY_TYPES:
            conditions = _rule_attr(rule, "conditions", None)
            if not (isinstance(conditions, list) and conditions):
                return False

        if (
            rule_type in ("compliance", "secret", "credential")
            or (
                action in ("quarantine", "redact")
                and rule_type not in METADATA_POLICY_TYPES
            )
            or expr_lower in ("secret", "credential")
        ):
            return True

        conditions = _rule_attr(rule, "conditions", None)
        match_mode = str(_rule_attr(rule, "match_mode", "all") or "all").strip().lower()
        negate = bool(_rule_attr(rule, "negate", False))
        top_neg = negate or match_mode == "none"

        if isinstance(conditions, list) and conditions:
            return cls._conditions_inspect_content(
                conditions, under_negation=top_neg, require_static_defer=False
            )

        if top_neg and rule_type in (
            "keyword",
            "action",
            "compliance",
            "unarchive",
            "duplicate",
            "",
        ):
            return True

        if rule_type == "keyword":
            return True

        if rule_type in ("action", ""):
            return is_regex or bool(raw_expr)

        if rule_type == "unarchive":
            return is_regex or (
                bool(raw_expr) and not cls._is_static_filename_glob(raw_expr)
            )

        if rule_type == "duplicate":
            return is_regex or (
                bool(raw_expr)
                and raw_expr != "*"
                and not cls._is_static_filename_glob(raw_expr)
            )

        return False

    @staticmethod
    def _match_text_operator(
        operator: str,
        value: str,
        candidate: str,
        *,
        case_sensitive: bool = False,
        is_filename: bool = False,
        is_extension: bool = False,
        candidate_lower: Callable[[], str] | None = None,
    ) -> bool:
        """Evaluate a single string comparison operator against ``candidate``."""
        if operator == "regex":
            compiled = validate_safe_regex(value, case_sensitive=case_sensitive)
            if (
                is_extension
                and value.startswith(r"\.")
                and not candidate.startswith(".")
            ):
                return bool(
                    compiled.search(f".{candidate}") or compiled.search(candidate)
                )
            return bool(compiled.search(candidate))

        if is_extension:
            cand_ext = candidate.lstrip(".")
            val_ext = value.strip()
            if operator in ("equals", "contains", "starts_with", "ends_with"):
                val_ext = val_ext.lstrip(".")
                lhs = cand_ext if case_sensitive else cand_ext.lower()
                rhs = val_ext if case_sensitive else val_ext.lower()
                if operator == "equals":
                    return lhs == rhs
                if operator == "contains":
                    return bool(rhs) and rhs in lhs
                if operator == "starts_with":
                    return bool(rhs) and lhs.startswith(rhs)
                return bool(rhs) and lhs.endswith(rhs)
            if operator == "glob":
                pat = (
                    val_ext.lstrip(".") if not val_ext.startswith("*.") else val_ext[2:]
                )
                lhs = cand_ext if case_sensitive else cand_ext.lower()
                rhs = pat if case_sensitive else pat.lower()
                return bool(lhs) and fnmatch.fnmatchcase(lhs, rhs)

        if operator == "glob":
            if is_filename:
                return match_pattern_expression(
                    value, candidate, regex=False, case_sensitive=case_sensitive
                )
            rhs = value.strip() if case_sensitive else value.strip().lower()
            if not rhs:
                return False
            lhs = (
                candidate
                if case_sensitive
                else (
                    candidate_lower()
                    if candidate_lower is not None
                    else candidate.lower()
                )
            )
            return fnmatch.fnmatchcase(lhs, rhs)

        rhs = value if case_sensitive else value.lower()
        if not rhs:
            return False
        lhs = (
            candidate
            if case_sensitive
            else (
                candidate_lower() if candidate_lower is not None else candidate.lower()
            )
        )
        if operator == "equals":
            return lhs == rhs
        if operator == "starts_with":
            return lhs.startswith(rhs)
        if operator == "ends_with":
            return lhs.endswith(rhs)
        return rhs in lhs

    @classmethod
    def _evaluate_condition_node(
        cls,
        node: Mapping[str, Any],
        *,
        basename_raw: str,
        ext_bare: str,
        path_norm: str,
        full_path_norm: str,
        doc_text_str: str,
        has_extracted_text: bool,
        default_case_sensitive: bool,
        get_doc_text_lower: Callable[[], str] | None = None,
        attrs: _LazyFileAttributes | Callable[[], _LazyFileAttributes] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Evaluate a leaf ``PolicyCondition`` or nested ``PolicyConditionGroup``."""
        sub = node.get("conditions")
        if isinstance(sub, (list, tuple)):
            grp_mode = str(node.get("match_mode", "all") or "all").strip().lower()
            grp_negate = bool(node.get("negate", False))
            res = cls._evaluate_condition_list(
                sub,
                match_mode=grp_mode,
                basename_raw=basename_raw,
                ext_bare=ext_bare,
                path_norm=path_norm,
                full_path_norm=full_path_norm,
                doc_text_str=doc_text_str,
                has_extracted_text=has_extracted_text,
                default_case_sensitive=default_case_sensitive,
                get_doc_text_lower=get_doc_text_lower,
                attrs=attrs,
                now=now,
            )
            return (not res) if grp_negate else res

        return _match_condition_leaf(
            node,
            basename_raw=basename_raw,
            ext_bare=ext_bare,
            path_norm=path_norm,
            full_path_norm=full_path_norm,
            doc_text_str=doc_text_str,
            has_extracted_text=has_extracted_text,
            default_case_sensitive=default_case_sensitive,
            get_doc_text_lower=get_doc_text_lower,
            include_observed=False,
            capture_errors=False,
            attrs=attrs,
            now=now,
        ).matched

    @classmethod
    def _evaluate_condition_list(
        cls,
        conditions: Sequence[Mapping[str, Any]],
        *,
        match_mode: str,
        basename_raw: str,
        ext_bare: str,
        path_norm: str,
        full_path_norm: str,
        doc_text_str: str,
        has_extracted_text: bool,
        default_case_sensitive: bool,
        get_doc_text_lower: Any = None,
        attrs: _LazyFileAttributes | Callable[[], _LazyFileAttributes] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Combine child condition results using ``all``, ``any``, or ``none``."""
        results = (
            cls._evaluate_condition_node(
                item,
                basename_raw=basename_raw,
                ext_bare=ext_bare,
                path_norm=path_norm,
                full_path_norm=full_path_norm,
                doc_text_str=doc_text_str,
                has_extracted_text=has_extracted_text,
                default_case_sensitive=default_case_sensitive,
                get_doc_text_lower=get_doc_text_lower,
                attrs=attrs,
                now=now,
            )
            for item in conditions
        )
        return _combine_match_results(results, match_mode)

    @staticmethod
    def _match_metadata_rule(
        rule_type: str,
        raw_expression: str,
        attrs: _LazyFileAttributes,
        now: datetime | None = None,
    ) -> bool:
        """Evaluate a metadata-based policy rule lazily using cached file attributes."""
        if not raw_expression or not raw_expression.strip():
            return False
        try:
            if rule_type == "size":
                st = attrs.get_stat()
                if st is None:
                    return False
                return evaluate_size_expression(raw_expression, int(st.st_size))
            if rule_type == "age":
                mtime = attrs.get_mtime()
                if mtime is None:
                    return False
                return evaluate_age_expression(raw_expression, mtime, now=now)
            if rule_type == "modified_date":
                mtime = attrs.get_mtime()
                if mtime is None:
                    return False
                return evaluate_date_expression(raw_expression, mtime, now=now)
            if rule_type == "created_date":
                ctime = attrs.get_ctime()
                if ctime is None:
                    return False
                return evaluate_date_expression(raw_expression, ctime, now=now)
            if rule_type == "exif_date":
                emb = attrs.get_embedded_date()
                if emb is None:
                    return False
                return evaluate_date_expression(raw_expression, emb, now=now)
        except ValueError:
            return False
        return False

    @staticmethod
    def _match_simple_text(
        raw_expression: str,
        expr_lower: str,
        basename_raw: str,
        fn_only: str,
        doc_text_str: str,
        dl_lower: str | Callable[[], str],
        *,
        compiled_regex: re.Pattern[str] | None,
        case_sensitive: bool,
        has_extracted_text: bool,
        allow_glob: bool,
    ) -> bool:
        """Match a simple policy expression against filename and optional extracted text."""
        if compiled_regex is not None:
            return bool(compiled_regex.search(basename_raw)) or (
                has_extracted_text and bool(compiled_regex.search(doc_text_str))
            )
        if allow_glob and match_pattern_expression(
            raw_expression,
            basename_raw,
            regex=False,
            case_sensitive=case_sensitive,
        ):
            return True
        needle = raw_expression if case_sensitive else expr_lower
        if not has_extracted_text:
            return needle in (basename_raw if case_sensitive else fn_only)
        if case_sensitive:
            return needle in f"{basename_raw} {doc_text_str}"
        if needle in fn_only:
            return True
        lowered_doc = dl_lower() if callable(dl_lower) else dl_lower
        return needle in f"{fn_only} {lowered_doc}"

    @staticmethod
    def match_policy(
        rule: dict | CompiledPolicyRule,
        file_path: str,
        doc_text: str,
        status_match: str | None,
        abs_file_path: str | None = None,
        now: datetime | None = None,
        _attrs: _LazyFileAttributes | None = None,
        *,
        is_duplicate: bool = False,
    ) -> bool:
        """Evaluate a single compliance or routing policy rule against a file."""
        if isinstance(rule, CompiledPolicyRule):
            return _match_compiled_policy(
                rule,
                file_path,
                doc_text,
                status_match,
                abs_file_path=abs_file_path,
                now=now,
                _attrs=_attrs,
                is_duplicate=is_duplicate,
            )

        parsed = _parse_policy_rule(rule)

        if parsed.rule_type in METADATA_POLICY_TYPES and not parsed.has_conditions:
            attrs = _resolve_file_attributes(file_path, abs_file_path, _attrs)
            meta_matched = PolicyEngine._match_metadata_rule(
                parsed.rule_type, parsed.raw_expression, attrs, now=now
            )
            return (not meta_matched) if parsed.effective_negate else meta_matched

        ctx = _build_eval_context(file_path, doc_text, status_match, attrs=_attrs)

        if parsed.rule_type == "duplicate" and not is_duplicate:
            return False

        # Compound condition tree evaluation
        if parsed.has_conditions:
            normalized_conditions = _get_validated_policy_conditions(
                parsed.raw_conditions
            )
            if _should_defer_compound_conditions(parsed, ctx, normalized_conditions):
                return False

            lazy_attrs: _LazyFileAttributes | None = _attrs

            def _get_lazy_attrs() -> _LazyFileAttributes:
                nonlocal lazy_attrs
                if lazy_attrs is None:
                    lazy_attrs = _resolve_file_attributes(
                        file_path, abs_file_path, None
                    )
                return lazy_attrs

            tree_matched = PolicyEngine._evaluate_condition_list(
                normalized_conditions,
                match_mode=parsed.match_mode,
                basename_raw=ctx.basename_raw,
                ext_bare=ctx.ext_bare,
                path_norm=ctx.path_norm,
                full_path_norm=ctx.full_path_norm,
                doc_text_str=ctx.doc_text_str,
                has_extracted_text=ctx.has_extracted_text,
                default_case_sensitive=parsed.case_sensitive,
                get_doc_text_lower=ctx.get_doc_text_lower,
                attrs=_get_lazy_attrs,
                now=now,
            )
            return (not tree_matched) if parsed.negate else tree_matched

        # Validate regex upfront when regex=True
        compiled_regex: re.Pattern[str] | None = None
        if parsed.is_regex and parsed.raw_expression:
            compiled_regex = validate_safe_regex(
                parsed.raw_expression, case_sensitive=parsed.case_sensitive
            )

        if _is_secret_rule(parsed):
            if _should_defer_secret_rule(parsed, ctx):
                return False
            sec_match = _match_secret_rule(ctx)
            return (not sec_match) if parsed.effective_negate else sec_match

        if _should_defer_simple_rule(parsed, ctx):
            return False

        matched = _match_simple_rule(parsed, ctx, compiled_regex=compiled_regex)
        return (not matched) if parsed.effective_negate else matched

    @classmethod
    def _explain_condition_node(
        cls,
        node: Mapping[str, Any],
        *,
        basename_raw: str,
        ext_bare: str,
        path_norm: str,
        full_path_norm: str,
        doc_text_str: str,
        has_extracted_text: bool,
        default_case_sensitive: bool,
        get_doc_text_lower: Callable[[], str] | None = None,
        attrs: _LazyFileAttributes | Callable[[], _LazyFileAttributes] | None = None,
        now: datetime | None = None,
    ) -> PolicyClauseTrace:
        """Evaluate a leaf ``PolicyCondition`` or nested group without short-circuiting."""
        sub = node.get("conditions")
        if isinstance(sub, (list, tuple)):
            grp_mode_raw = str(node.get("match_mode", "all") or "all").strip().lower()
            grp_mode = grp_mode_raw if grp_mode_raw in VALID_MATCH_MODES else "all"
            grp_negate = bool(node.get("negate", False))
            raw_matched, child_traces = cls._explain_condition_list(
                sub,
                match_mode=grp_mode,
                basename_raw=basename_raw,
                ext_bare=ext_bare,
                path_norm=path_norm,
                full_path_norm=full_path_norm,
                doc_text_str=doc_text_str,
                has_extracted_text=has_extracted_text,
                default_case_sensitive=default_case_sensitive,
                get_doc_text_lower=get_doc_text_lower,
                attrs=attrs,
                now=now,
            )
            final_matched = (not raw_matched) if grp_negate else raw_matched
            passed_cnt = sum(1 for c in child_traces if c.matched)
            return PolicyClauseTrace(
                node_type="group",
                field="group",
                operator=grp_mode,
                expected=f"{grp_mode}({len(child_traces)})",
                negate=grp_negate,
                raw_matched=raw_matched,
                matched=final_matched,
                observed=f"{passed_cnt}/{len(child_traces)} passed",
                children=child_traces,
            )

        leaf = _match_condition_leaf(
            node,
            basename_raw=basename_raw,
            ext_bare=ext_bare,
            path_norm=path_norm,
            full_path_norm=full_path_norm,
            doc_text_str=doc_text_str,
            has_extracted_text=has_extracted_text,
            default_case_sensitive=default_case_sensitive,
            get_doc_text_lower=get_doc_text_lower,
            include_observed=True,
            capture_errors=True,
            attrs=attrs,
            now=now,
        )
        return PolicyClauseTrace(
            node_type="clause",
            field=leaf.field,
            operator=leaf.operator,
            expected=leaf.value,
            negate=leaf.negate,
            case_sensitive=leaf.case_sensitive,
            raw_matched=leaf.raw_matched,
            matched=leaf.matched,
            observed=leaf.observed,
            error=leaf.error,
        )

    @classmethod
    def _explain_condition_list(
        cls,
        conditions: Sequence[Mapping[str, Any]],
        *,
        match_mode: str,
        basename_raw: str,
        ext_bare: str,
        path_norm: str,
        full_path_norm: str,
        doc_text_str: str,
        has_extracted_text: bool,
        default_case_sensitive: bool,
        get_doc_text_lower: Callable[[], str] | None = None,
        attrs: _LazyFileAttributes | Callable[[], _LazyFileAttributes] | None = None,
        now: datetime | None = None,
    ) -> tuple[bool, list[PolicyClauseTrace]]:
        """Evaluate every condition in ``conditions`` without short-circuiting."""
        child_traces = [
            cls._explain_condition_node(
                item,
                basename_raw=basename_raw,
                ext_bare=ext_bare,
                path_norm=path_norm,
                full_path_norm=full_path_norm,
                doc_text_str=doc_text_str,
                has_extracted_text=has_extracted_text,
                default_case_sensitive=default_case_sensitive,
                get_doc_text_lower=get_doc_text_lower,
                attrs=attrs,
                now=now,
            )
            for item in conditions
        ]
        combined = _combine_match_results((c.matched for c in child_traces), match_mode)
        return combined, child_traces

    @staticmethod
    def _observe_metadata_value(
        rule_type: str,
        attrs: _LazyFileAttributes,
        now: datetime | None = None,
    ) -> str:
        """Return a human-readable observed value for a metadata policy rule."""
        if rule_type == "size":
            st = attrs.get_stat()
            return (
                _format_byte_size(int(st.st_size))
                if st is not None
                else "(unavailable)"
            )
        if rule_type == "age":
            mtime = attrs.get_mtime()
            if mtime is None:
                return "(unavailable)"
            ref_now = _to_local_naive(now) if now is not None else datetime.now()
            norm_mtime = _to_local_naive(mtime)
            delta_sec = max(0.0, (ref_now - norm_mtime).total_seconds())
            days = delta_sec / 86400.0
            if days >= 1.0:
                return f"{days:.1f}d ({norm_mtime.strftime('%Y-%m-%d')})"
            hours = delta_sec / 3600.0
            return f"{hours:.1f}h ({norm_mtime.strftime('%Y-%m-%d %H:%M')})"
        if rule_type == "modified_date":
            mtime = attrs.get_mtime()
            return (
                mtime.strftime("%Y-%m-%d %H:%M")
                if mtime is not None
                else "(unavailable)"
            )
        if rule_type == "created_date":
            ctime = attrs.get_ctime()
            return (
                ctime.strftime("%Y-%m-%d %H:%M")
                if ctime is not None
                else "(unavailable)"
            )
        if rule_type == "exif_date":
            emb = attrs.get_embedded_date()
            return (
                emb.strftime("%Y-%m-%d %H:%M") if emb is not None else "(unavailable)"
            )
        return "(unavailable)"

    @classmethod
    def explain_policy(
        cls,
        rule: dict | CompiledPolicyRule,
        file_path: str,
        doc_text: str,
        status_match: str | None,
        abs_file_path: str | None = None,
        now: datetime | None = None,
        _attrs: _LazyFileAttributes | None = None,
        *,
        is_duplicate: bool = False,
    ) -> PolicyExplainResult:
        """Evaluate a policy rule without short-circuiting and return per-clause traces.

        Preserves exact boolean parity with :meth:`match_policy` for all valid
        simple, metadata, secret, duplicate, and compound rules (up to
        ``MAX_CONDITION_CLAUSES = 32``), while scrubbing secret tokens and user
        home directory paths from observed values.
        """
        raw_rule = rule.raw_rule if isinstance(rule, CompiledPolicyRule) else rule
        parsed = _parse_policy_rule(raw_rule)

        # 1. Metadata-based policy rule (size, age, modified_date, created_date, exif_date)
        if parsed.rule_type in METADATA_POLICY_TYPES and not parsed.has_conditions:
            attrs = _resolve_file_attributes(file_path, abs_file_path, _attrs)
            observed = cls._observe_metadata_value(parsed.rule_type, attrs, now=now)
            err_msg: str | None = None
            try:
                validate_metadata_expression(parsed.rule_type, parsed.raw_expression)
                raw_matched = cls._match_metadata_rule(
                    parsed.rule_type, parsed.raw_expression, attrs, now=now
                )
            except ValueError as exc:
                raw_matched = False
                err_msg = str(exc)
            final_matched = (
                (not raw_matched) if parsed.effective_negate else raw_matched
            )
            return PolicyExplainResult(
                matched=final_matched,
                match_mode="simple"
                if parsed.raw_match_mode not in VALID_MATCH_MODES
                else parsed.match_mode,
                negate=parsed.effective_negate,
                clauses=[
                    PolicyClauseTrace(
                        node_type="clause",
                        field=parsed.rule_type,
                        operator="metadata",
                        expected=parsed.raw_expression,
                        negate=parsed.effective_negate,
                        case_sensitive=False,
                        raw_matched=raw_matched,
                        matched=final_matched,
                        observed=observed,
                        error=err_msg,
                    )
                ],
                error=err_msg,
            )

        ctx = _build_eval_context(file_path, doc_text, status_match, attrs=_attrs)

        if parsed.rule_type == "duplicate" and not is_duplicate:
            return PolicyExplainResult(
                matched=False,
                match_mode="simple",
                negate=parsed.negate,
                clauses=[
                    PolicyClauseTrace(
                        node_type="clause",
                        field="duplicate",
                        operator="equals",
                        expected=parsed.raw_expression or "*",
                        negate=parsed.negate,
                        case_sensitive=parsed.case_sensitive,
                        raw_matched=False,
                        matched=False,
                        observed="not duplicate",
                    )
                ],
            )

        # 2. Compound condition tree (non-short-circuiting across all leaves & nested groups)
        if parsed.has_conditions:
            try:
                normalized_conditions = _get_validated_policy_conditions(
                    parsed.raw_conditions
                )
            except ValueError as exc:
                return PolicyExplainResult(
                    matched=False,
                    match_mode=parsed.match_mode,
                    negate=parsed.negate,
                    clauses=[],
                    error=str(exc),
                )
            deferred = _should_defer_compound_conditions(
                parsed, ctx, normalized_conditions
            )
            explain_attrs: _LazyFileAttributes | None = _attrs

            def _get_explain_attrs() -> _LazyFileAttributes:
                nonlocal explain_attrs
                if explain_attrs is None:
                    explain_attrs = _resolve_file_attributes(
                        file_path, abs_file_path, None
                    )
                return explain_attrs

            tree_matched, child_traces = cls._explain_condition_list(
                normalized_conditions,
                match_mode=parsed.match_mode,
                basename_raw=ctx.basename_raw,
                ext_bare=ctx.ext_bare,
                path_norm=ctx.path_norm,
                full_path_norm=ctx.full_path_norm,
                doc_text_str=ctx.doc_text_str,
                has_extracted_text=ctx.has_extracted_text,
                default_case_sensitive=parsed.case_sensitive,
                get_doc_text_lower=ctx.get_doc_text_lower,
                attrs=_get_explain_attrs,
                now=now,
            )
            final_matched = (
                False
                if deferred
                else ((not tree_matched) if parsed.negate else tree_matched)
            )
            return PolicyExplainResult(
                matched=final_matched,
                match_mode=parsed.match_mode,
                negate=parsed.negate,
                clauses=child_traces,
                deferred=deferred,
            )

        # 3. Simple / legacy policy rule
        compiled_regex: re.Pattern[str] | None = None
        if parsed.is_regex and parsed.raw_expression:
            try:
                compiled_regex = validate_safe_regex(
                    parsed.raw_expression, case_sensitive=parsed.case_sensitive
                )
            except ValueError as exc:
                return PolicyExplainResult(
                    matched=False,
                    match_mode="simple",
                    negate=parsed.effective_negate,
                    clauses=[
                        PolicyClauseTrace(
                            node_type="clause",
                            field=parsed.rule_type or "keyword",
                            operator="regex",
                            expected=parsed.raw_expression,
                            negate=parsed.effective_negate,
                            case_sensitive=parsed.case_sensitive,
                            raw_matched=False,
                            matched=False,
                            observed=sanitize_observed_value(ctx.basename_raw),
                            error=str(exc),
                        )
                    ],
                    error=str(exc),
                )

        if _is_secret_rule(parsed):
            deferred = _should_defer_secret_rule(parsed, ctx)
            sec_match = _match_secret_rule(ctx)
            final_matched = (
                False
                if deferred
                else ((not sec_match) if parsed.effective_negate else sec_match)
            )
            observed_sec = "[REDACTED]" if sec_match else "no secrets detected"
            return PolicyExplainResult(
                matched=final_matched,
                match_mode="simple",
                negate=parsed.effective_negate,
                deferred=deferred,
                clauses=[
                    PolicyClauseTrace(
                        node_type="clause",
                        field="secret",
                        operator="contains_secrets",
                        expected=parsed.raw_expression or "secret",
                        negate=parsed.effective_negate,
                        case_sensitive=False,
                        raw_matched=sec_match,
                        matched=final_matched,
                        observed=observed_sec,
                    )
                ],
            )

        deferred_static = _should_defer_simple_rule(parsed, ctx)
        raw_matched = _match_simple_rule(parsed, ctx, compiled_regex=compiled_regex)
        trace_field, trace_op, observed_val = _describe_simple_rule_trace(parsed, ctx)
        final_matched = (
            False
            if deferred_static
            else ((not raw_matched) if parsed.effective_negate else raw_matched)
        )
        return PolicyExplainResult(
            matched=final_matched,
            match_mode="simple",
            negate=parsed.effective_negate,
            deferred=deferred_static,
            clauses=[
                PolicyClauseTrace(
                    node_type="clause",
                    field=trace_field,
                    operator=trace_op,
                    expected=parsed.raw_expression,
                    negate=parsed.effective_negate,
                    case_sensitive=parsed.case_sensitive,
                    raw_matched=raw_matched,
                    matched=final_matched,
                    observed=observed_val,
                )
            ],
        )

    @staticmethod
    def sort_policies(
        policies: Sequence[Any] | CompiledPolicySet | None,
    ) -> list[Any]:
        """Sort policy rule list by priority descending."""
        if not policies:
            return []
        if isinstance(policies, CompiledPolicySet):
            if policies.is_sorted:
                return list(policies.rules)
            return sorted(
                policies.rules,
                key=lambda x: x.priority,
                reverse=True,
            )
        return sorted(
            policies,
            key=lambda x: (
                x.get("priority", 0)
                if isinstance(x, dict)
                else getattr(x, "priority", 0)
            ),
            reverse=True,
        )

    @classmethod
    def evaluate_policies(
        cls,
        file_path: str,
        doc_text: str,
        status_match: str | None,
        policies: Sequence[Any] | CompiledPolicySet,
        return_halting: bool = False,
        is_sorted: bool = False,
        abs_file_path: str | None = None,
        now: datetime | None = None,
        *,
        is_duplicate: bool = False,
    ) -> PolicyEvaluationResult | None | tuple[PolicyEvaluationResult | None, bool]:
        """Find the highest priority matching compliance or routing policy rule for a file."""
        if not policies:
            return (None, False) if return_halting else None
        sorted_policies: Sequence[Any]
        if isinstance(policies, CompiledPolicySet):
            sorted_policies = (
                policies.rules
                if (policies.is_sorted or is_sorted)
                else sorted(policies.rules, key=lambda r: r.priority, reverse=True)
            )
        elif is_sorted:
            sorted_policies = policies
        else:
            sorted_policies = cls.sort_policies(policies)

        disk_path = abs_file_path or (file_path or None)
        attrs = _LazyFileAttributes(disk_path)

        matched_policy: Any = None
        halt_evaluation = False
        is_static = cls.is_static_status(status_match)
        for rule in sorted_policies:
            if isinstance(rule, CompiledPolicyRule):
                if not rule.enabled:
                    continue
                if _match_compiled_policy(
                    rule,
                    file_path,
                    doc_text,
                    status_match,
                    abs_file_path=disk_path,
                    now=now,
                    _attrs=attrs,
                    is_duplicate=is_duplicate,
                ):
                    matched_policy = rule
                    break
                if rule.halting:
                    halt_evaluation = True
                    break
                if is_static and rule.inspects_content:
                    halt_evaluation = True
                    break
                continue

            is_enabled = _rule_attr(rule, "enabled", True)
            if not is_enabled:
                continue
            if cls.match_policy(
                rule,
                file_path,
                doc_text,
                status_match,
                abs_file_path=disk_path,
                now=now,
                _attrs=attrs,
                is_duplicate=is_duplicate,
            ):
                matched_policy = rule
                break
            else:
                is_halting = bool(_rule_attr(rule, "halting", False))
                if is_halting:
                    # During static pre-pass, if a rule deferred solely because it inspects
                    # content, still halt static fallback so lower-priority rules cannot bypass.
                    halt_evaluation = True
                    break
                if is_static and cls.rule_inspects_content(rule):
                    # Do not allow lower-priority static rules to shadow a higher-priority
                    # content-inspecting rule before text extraction occurs.
                    halt_evaluation = True
                    break

        matched_result = None
        if matched_policy:
            raw_source = (
                matched_policy.raw_rule
                if isinstance(matched_policy, CompiledPolicyRule)
                else matched_policy
            )
            raw_data = (
                dict(raw_source)
                if isinstance(raw_source, dict)
                else raw_source.model_dump()
            )
            raw_data["halt_evaluation"] = halt_evaluation
            if "rename_pattern" not in raw_data or raw_data["rename_pattern"] is None:
                raw_data["rename_pattern"] = ""
            resolved_dt = attrs.resolve_date_str(str(raw_data.get("type", "")))
            if resolved_dt:
                raw_data["resolved_date"] = resolved_dt
            matched_result = PolicyEvaluationResult.model_validate(raw_data)

        if return_halting:
            return matched_result, halt_evaluation
        return matched_result

    @staticmethod
    def validate_lock_path_safe(
        lock_path: Any, file_path: str | None = None
    ) -> tuple[bool, str | None]:
        """Validate a folder lock path safely without raising exceptions.

        Returns
        -------
            tuple[bool, str | None]: (is_valid, error_message)
            (True, None) if valid, (False, error_message) if invalid.
        """
        if not isinstance(lock_path, str):
            return False, f"Lock path must be a string. Got {type(lock_path)}"
        try:
            validate_target_path(
                lock_path, keyword=os.path.basename(file_path) if file_path else None
            )
            return True, None
        except ValueError as err:
            return False, str(err)

    @staticmethod
    def validate_lock_path(lock_path: str, file_path: str | None = None) -> None:
        """Validate a folder lock path against the established policy schema (path rules).

        Raises ValueError if invalid.
        """
        is_valid, error_msg = PolicyEngine.validate_lock_path_safe(
            lock_path, file_path=file_path
        )
        if not is_valid:
            raise ValueError(error_msg)


def canonicalize_condition_node(
    node: dict[str, Any], default_case: bool = False
) -> tuple[Any, ...]:
    """Return a hashable canonical tuple for a condition clause or group."""
    sub = node.get("conditions")
    if isinstance(sub, list):
        mode = str(node.get("match_mode", "all") or "all").strip().lower()
        neg = bool(node.get("negate", False))
        children = tuple(
            sorted(
                canonicalize_condition_node(c, default_case)
                for c in sub
                if isinstance(c, dict)
            )
        )
        return ("group", mode, neg, children)

    fld = str(node.get("field", "name")).strip().lower()
    op = str(node.get("operator", "contains")).strip().lower()
    eff_case = (
        bool(node["case_sensitive"])
        if "case_sensitive" in node and node["case_sensitive"] is not None
        else default_case
    )
    raw_val = str(node.get("value", ""))
    val = raw_val if (eff_case or op == "regex") else raw_val.lower()
    if fld == "extension" and op in ("equals", "contains", "starts_with", "ends_with"):
        val = val.lstrip(".")
    neg = bool(node.get("negate", False))
    return ("leaf", fld, op, val, neg, eff_case)


COMPLIANCE_POLICY_ACTIONS: frozenset[str] = frozenset(
    {"quarantine", "redact", "trash", "retain"}
)
COMPLIANCE_POLICY_TYPES: frozenset[str] = frozenset(
    {"compliance", "secret", "credential"}
)
_MASK_SEP_RE = re.compile(r"[_\-\s]+")


def is_pre_learned_policy(rule: Any) -> bool:
    """Return True when ``rule`` evaluates ahead of priority-90 ``LEARNED_RULES``."""
    action = str(_rule_attr(rule, "action", "") or "").strip().lower()
    rtype = str(_rule_attr(rule, "type", "") or "").strip().lower()
    expr = str(_rule_attr(rule, "expression", "") or "").strip().lower()
    halting = bool(_rule_attr(rule, "halting", False))
    try:
        priority = int(_rule_attr(rule, "priority", 0) or 0)
    except (TypeError, ValueError):
        priority = 0
    if action in COMPLIANCE_POLICY_ACTIONS or rtype in COMPLIANCE_POLICY_TYPES:
        return True
    if rtype == "action" and expr in ("secret", "credential"):
        return True
    if halting:
        return True
    return priority >= 90


def _type_subsumes(ha_type: str, lo_type: str) -> bool:
    """Return True if ``ha_type`` covers at least the same match surface as ``lo_type``."""
    if ha_type == lo_type:
        return True
    if ha_type == "keyword":
        return True
    if ha_type == "learned" and lo_type in ("learned", "pattern", "override"):
        return True
    if ha_type == "pattern" and lo_type in ("pattern", "override", "learned"):
        return True
    return False


def _extract_rule_match_flags(rule: Any) -> tuple[str, bool, bool, bool]:
    """Return normalized ``(match_mode, negate, regex, case_sensitive)`` flags for ``rule``."""
    mode = str(_rule_attr(rule, "match_mode", "all") or "all").strip().lower()
    negate = bool(_rule_attr(rule, "negate", False))
    is_regex = bool(_rule_attr(rule, "regex", False))
    case_sensitive = bool(_rule_attr(rule, "case_sensitive", False))
    return mode, negate, is_regex, case_sensitive


def _canonical_condition_set(
    conditions: Any, *, default_case: bool
) -> set[tuple[Any, ...]]:
    """Build a set of canonical condition tuples from a rule's ``conditions`` list."""
    if not isinstance(conditions, list):
        return set()
    return {
        canonicalize_condition_node(c, default_case=default_case)
        for c in conditions
        if isinstance(c, dict)
    }


_GLOB_STAR = ("star",)
_GLOB_ANY = ("any",)
_GLOB_SUBSUME_MAX_STATES = 2048


def _parse_glob_tokens(pattern: str) -> list[tuple[Any, ...]]:
    """Parse an ``fnmatch`` glob expression into normalized match tokens.

    Each token is one of:
    - ``("star",)`` for ``*`` (consecutive ``*`` tokens are collapsed)
    - ``("any",)`` for ``?``
    - ``("lit", ch)`` for a literal character
    - ``("cls", negated, singles, ranges)`` for a ``[...]`` / ``[!...]`` character class
    """
    tokens: list[tuple[Any, ...]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if not tokens or tokens[-1] != _GLOB_STAR:
                tokens.append(_GLOB_STAR)
            i += 1
        elif ch == "?":
            tokens.append(_GLOB_ANY)
            i += 1
        elif ch == "[":
            j = i + 1
            negated = False
            if j < n and pattern[j] == "!":
                negated = True
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                tokens.append(("lit", "["))
                i += 1
            else:
                body = pattern[i + 1 + (1 if negated else 0) : j]
                singles: set[str] = set()
                ranges: list[tuple[str, str]] = []
                k = 0
                blen = len(body)
                while k < blen:
                    if k + 2 < blen and body[k + 1] == "-":
                        lo_c, hi_c = body[k], body[k + 2]
                        if lo_c <= hi_c:
                            ranges.append((lo_c, hi_c))
                        k += 3
                    else:
                        singles.add(body[k])
                        k += 1
                tokens.append(
                    (
                        "cls",
                        negated,
                        frozenset(singles),
                        tuple(sorted(set(ranges))),
                    )
                )
                i = j + 1
        else:
            tokens.append(("lit", ch))
            i += 1
    return tokens


def _literal_glob_tokens(text: str) -> list[tuple[Any, ...]]:
    """Convert raw text into a sequence of literal character tokens."""
    return [("lit", ch) for ch in text]


def _token_matches_char(token: tuple[Any, ...], ch: str | None) -> bool:
    """Return True if a single-character glob token matches ``ch`` (``None`` = unmentioned char)."""
    kind = token[0]
    if kind == "any":
        return True
    if kind == "lit":
        return ch is not None and ch == token[1]
    if kind == "cls":
        negated, singles, ranges = token[1], token[2], token[3]
        if ch is None:
            return bool(negated)
        in_set = ch in singles or any(lo <= ch <= hi for lo, hi in ranges)
        return (not in_set) if negated else in_set
    return False


def _collect_glob_probe_chars(
    tokens_a: list[tuple[Any, ...]], tokens_b: list[tuple[Any, ...]]
) -> list[str | None]:
    """Build representative character probes partitioning the alphabet for two glob token lists.

    Includes one representative per distinct character-equivalence interval plus ``None``
    representing any character outside all explicitly mentioned literals and ranges.
    """
    points: set[int] = set()
    for tok in (*tokens_a, *tokens_b):
        if tok[0] == "lit":
            cp = ord(tok[1])
            points.add(cp)
            points.add(cp + 1)
        elif tok[0] == "cls":
            for ch in tok[2]:
                cp = ord(ch)
                points.add(cp)
                points.add(cp + 1)
            for lo_c, hi_c in tok[3]:
                points.add(ord(lo_c))
                points.add(ord(hi_c) + 1)

    sorted_pts = sorted(points)
    probes: list[str | None] = [None]
    for idx in range(len(sorted_pts) - 1):
        start = sorted_pts[idx]
        if 0 <= start <= 0x10FFFF:
            probes.append(chr(start))
    return probes


def _glob_subsumes(
    higher_tokens: list[tuple[Any, ...]], lower_tokens: list[tuple[Any, ...]]
) -> bool:
    """Return True iff every string matched by ``lower_tokens`` is also matched by ``higher_tokens``.

    Uses bounded subset-BFS over ``(lower_pos, higher_nfa_states)`` on alphabet equivalence
    classes so wildcard containment for ``*``, ``?``, and ``[...]`` is exact and fast.
    """
    m = len(higher_tokens)
    n = len(lower_tokens)

    def _eps_closure_h(states: set[int]) -> frozenset[int]:
        out = set(states)
        stack = list(states)
        while stack:
            s = stack.pop()
            if s < m and higher_tokens[s] == _GLOB_STAR and (s + 1) not in out:
                out.add(s + 1)
                stack.append(s + 1)
        return frozenset(out)

    def _step_h(states: frozenset[int], ch: str | None) -> frozenset[int]:
        nxt: set[int] = set()
        for s in states:
            if s >= m:
                continue
            tok = higher_tokens[s]
            if tok == _GLOB_STAR:
                nxt.add(s)
            elif _token_matches_char(tok, ch):
                nxt.add(s + 1)
        return _eps_closure_h(nxt)

    probes = _collect_glob_probe_chars(higher_tokens, lower_tokens)

    def _is_l_accepting(pos: int) -> bool:
        return all(lower_tokens[k] == _GLOB_STAR for k in range(pos, n))

    start = (0, _eps_closure_h({0}))
    visited: set[tuple[int, frozenset[int]]] = {start}
    queue: list[tuple[int, frozenset[int]]] = [start]
    head = 0

    while head < len(queue):
        l_pos, h_states = queue[head]
        head += 1

        if _is_l_accepting(l_pos) and m not in h_states:
            return False

        if l_pos >= n:
            continue

        l_tok = lower_tokens[l_pos]
        if l_tok == _GLOB_STAR:
            # Epsilon transition: match 0 characters for lower '*'
            eps_state = (l_pos + 1, h_states)
            if eps_state not in visited:
                if len(visited) >= _GLOB_SUBSUME_MAX_STATES:
                    return False
                visited.add(eps_state)
                queue.append(eps_state)
            # Consume 1 arbitrary character while staying on lower '*'
            for ch in probes:
                nxt_h = _step_h(h_states, ch)
                nxt_state = (l_pos, nxt_h)
                if nxt_state not in visited:
                    if len(visited) >= _GLOB_SUBSUME_MAX_STATES:
                        return False
                    visited.add(nxt_state)
                    queue.append(nxt_state)
        else:
            for ch in probes:
                if not _token_matches_char(l_tok, ch):
                    continue
                nxt_h = _step_h(h_states, ch)
                nxt_state = (l_pos + 1, nxt_h)
                if nxt_state not in visited:
                    if len(visited) >= _GLOB_SUBSUME_MAX_STATES:
                        return False
                    visited.add(nxt_state)
                    queue.append(nxt_state)

    return True


def _higher_pattern_to_glob_tokens(expr: str) -> list[tuple[Any, ...]]:
    """Compile a higher-priority pattern expression into glob tokens matching runtime semantics."""
    if _has_glob_wildcard(expr):
        return _parse_glob_tokens(expr)
    if _is_extension_mask(expr):
        return [_GLOB_STAR, *_literal_glob_tokens(expr)]
    return [_GLOB_STAR, *_literal_glob_tokens(expr), _GLOB_STAR]


def _lower_pattern_to_glob_tokens(
    expr: str, *, allow_glob: bool
) -> list[tuple[Any, ...]]:
    """Compile a lower-priority pattern or override expression into glob tokens."""
    if allow_glob:
        if _has_glob_wildcard(expr):
            return _parse_glob_tokens(expr)
        if _is_extension_mask(expr):
            return [_GLOB_STAR, *_literal_glob_tokens(expr)]
    return _literal_glob_tokens(expr)


def is_masked_by(higher_rule: Any, lower_rule: Any) -> bool:
    """Check if a lower priority policy or rule is masked by a higher priority rule."""
    ha_type = str(_rule_attr(higher_rule, "type", "") or "").lower()
    lo_type = str(_rule_attr(lower_rule, "type", "") or "").lower()
    if not _type_subsumes(ha_type, lo_type):
        return False

    ha_conds = _rule_attr(higher_rule, "conditions", None)
    lo_conds = _rule_attr(lower_rule, "conditions", None)
    ha_has_conds = isinstance(ha_conds, list) and len(ha_conds) > 0
    lo_has_conds = isinstance(lo_conds, list) and len(lo_conds) > 0

    ha_mode, ha_neg, ha_regex, ha_case = _extract_rule_match_flags(higher_rule)
    lo_mode, lo_neg, lo_regex, lo_case = _extract_rule_match_flags(lower_rule)

    if ha_has_conds or lo_has_conds:
        if not (ha_has_conds and lo_has_conds):
            return False
        ha_set = _canonical_condition_set(ha_conds, default_case=ha_case)
        lo_set = _canonical_condition_set(lo_conds, default_case=lo_case)
        if not ha_set or not lo_set:
            return False
        if ha_mode == lo_mode and ha_neg == lo_neg and ha_set == lo_set:
            return True
        if not ha_neg and not lo_neg:
            if ha_mode == "all" and lo_mode == "all" and ha_set.issubset(lo_set):
                return True
            if ha_mode == "any" and lo_mode == "any" and lo_set.issubset(ha_set):
                return True
        return False

    ha_raw = _rule_attr(higher_rule, "expression", "")
    lo_raw = _rule_attr(lower_rule, "expression", "")
    if ha_raw is None or lo_raw is None:
        return False
    if not str(ha_raw).strip() or not str(lo_raw).strip():
        return False

    ha_eff_neg = ha_neg ^ (ha_mode == "none")
    lo_eff_neg = lo_neg ^ (lo_mode == "none")

    if ha_type in METADATA_POLICY_TYPES or lo_type in METADATA_POLICY_TYPES:
        return (
            ha_type == lo_type
            and ha_eff_neg == lo_eff_neg
            and re.sub(r"\s+", "", str(ha_raw).lower().strip())
            == re.sub(r"\s+", "", str(lo_raw).lower().strip())
        )

    if ha_regex or lo_regex:
        if ha_regex != lo_regex or ha_eff_neg != lo_eff_neg:
            return False
        if ha_case and not lo_case:
            return False
        return (
            (str(ha_raw) == str(lo_raw))
            if ha_case
            else (ha_raw.lower() == lo_raw.lower())
        )

    if ha_eff_neg != lo_eff_neg:
        return False

    if ha_case and not lo_case:
        return False

    ha_cmp = str(ha_raw).strip() if ha_case else ha_raw.lower().strip()
    lo_cmp = str(lo_raw).strip() if ha_case else lo_raw.lower().strip()
    if not ha_cmp or not lo_cmp:
        return False

    if ha_eff_neg:
        return ha_cmp == lo_cmp

    if ha_type == "pattern" and lo_type == "learned":
        if any(ch in ha_cmp for ch in "*? _-"):
            return False
        return ha_cmp in lo_cmp

    if ha_type == "keyword" and lo_type == "learned":
        if any(ch in ha_cmp for ch in " _-"):
            return False
        return ha_cmp in lo_cmp

    if ha_type == "learned":
        ha_norm = _MASK_SEP_RE.sub(" ", ha_cmp).strip()
        lo_norm = _MASK_SEP_RE.sub(" ", lo_cmp).strip()
        if not ha_norm or not lo_norm:
            return False
        if ha_cmp in lo_cmp or ha_norm in lo_norm:
            return True
        ha_tokens = [tok for tok in ha_norm.split() if tok]
        if len(ha_tokens) >= 2 and all(tok in lo_norm for tok in ha_tokens):
            return True
        return False

    if ha_type == "pattern" and lo_type in ("pattern", "override"):
        ha_tokens = _higher_pattern_to_glob_tokens(ha_cmp)
        lo_tokens = _lower_pattern_to_glob_tokens(
            lo_cmp, allow_glob=(lo_type == "pattern")
        )
        return _glob_subsumes(ha_tokens, lo_tokens)

    if ha_type == "keyword" and lo_type == "pattern":
        ha_tokens = [_GLOB_STAR, *_literal_glob_tokens(ha_cmp), _GLOB_STAR]
        lo_tokens = _lower_pattern_to_glob_tokens(lo_cmp, allow_glob=True)
        return _glob_subsumes(ha_tokens, lo_tokens)

    return ha_cmp in lo_cmp


def _ordered_policy_mask_entries(
    enabled_policies: list[tuple[int, dict[str, Any]]],
    *,
    pre_learned: bool,
) -> list[tuple[tuple[str, Any], dict[str, Any], str, bool]]:
    """Filter, priority-sort, and format pre- or post-learned policies for masking."""
    selected = sorted(
        (
            (idx, pol)
            for idx, pol in enabled_policies
            if is_pre_learned_policy(pol) is pre_learned
        ),
        key=lambda pair: int(pair[1].get("priority", 0) or 0),
        reverse=True,
    )
    return [
        (
            ("policy", idx),
            pol,
            str(pol.get("expression", "")),
            bool(pol.get("halting", False)),
        )
        for idx, pol in selected
    ]


def _build_rule_table_mask_entries(
    rules: Any,
    rule_type: str,
    priority: int,
) -> list[tuple[tuple[str, Any], dict[str, Any], str, bool]]:
    """Convert a learned or keyword rule mapping into ordered masking tuples."""
    if not isinstance(rules, dict):
        return []
    return [
        (
            (rule_type, kw),
            {"type": rule_type, "expression": str(kw), "priority": priority},
            str(kw),
            False,
        )
        for kw in rules
    ]


def compute_active_rule_masking_details(
    view: Any,
) -> tuple[dict[tuple[str, Any], str], dict[tuple[str, Any], list[tuple[str, Any]]]]:
    """Compute ``masked_by`` labels and ``shadows`` rule IDs in one pairwise pass.

    Evaluates rules in exact runtime precedence order:
    1. Pre-learned policies (compliance / safety or ``priority >= 90``), sorted by priority desc
    2. Active ``LEARNED_RULES`` (priority ``90``)
    3. Post-learned policies (``priority < 90`` non-compliance), sorted by priority desc
    4. Active ``KEYWORD_RULES`` (priority ``80``)

    Returns a ``(masked_by, shadows)`` tuple where ``masked_by`` maps each shadowed
    rule ID to its masking rule label and ``shadows`` maps each masking rule ID to
    the shadowed rule IDs in runtime evaluation order.
    """
    policies = getattr(view, "POLICIES", []) or []
    learned_rules = getattr(view, "LEARNED_RULES", {}) or {}
    keyword_rules = getattr(view, "KEYWORD_RULES", {}) or {}

    enabled_policies: list[tuple[int, dict[str, Any]]] = [
        (idx, pol)
        for idx, pol in enumerate(policies)
        if isinstance(pol, dict) and pol.get("enabled", True) is not False
    ]
    ordered_active: list[tuple[tuple[str, Any], dict[str, Any], str, bool]] = [
        *_ordered_policy_mask_entries(enabled_policies, pre_learned=True),
        *_build_rule_table_mask_entries(learned_rules, "learned", 90),
        *_ordered_policy_mask_entries(enabled_policies, pre_learned=False),
        *_build_rule_table_mask_entries(keyword_rules, "keyword", 80),
    ]

    masked: dict[tuple[str, Any], str] = {}
    shadows: dict[tuple[str, Any], list[tuple[str, Any]]] = {}
    for pos, (low_id, low_rule, _low_label, _low_halt) in enumerate(ordered_active):
        for high_id, high_rule, high_label, high_halt in ordered_active[:pos]:
            if high_halt or is_masked_by(high_rule, low_rule):
                masked[low_id] = high_label
                shadows.setdefault(high_id, []).append(low_id)
                break
    return masked, shadows


def compute_active_rule_masking(view: Any) -> dict[tuple[str, Any], str]:
    """Compute ``masked_by`` labels across active policies, learned rules, and keyword rules.

    Evaluates rules in exact runtime precedence order:
    1. Pre-learned policies (compliance / safety or ``priority >= 90``), sorted by priority desc
    2. Active ``LEARNED_RULES`` (priority ``90``)
    3. Post-learned policies (``priority < 90`` non-compliance), sorted by priority desc
    4. Active ``KEYWORD_RULES`` (priority ``80``)
    """
    masked, _shadows = compute_active_rule_masking_details(view)
    return masked
