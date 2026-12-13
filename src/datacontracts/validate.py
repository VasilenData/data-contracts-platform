"""Validate a dataset against a contract. All rules run in one DuckDB scan."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from .spec import Column, Contract, ContractError, Relationship

_INT = {
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "UHUGEINT",
}
_FLOAT = {"FLOAT", "DOUBLE", "REAL"}


def kind_of(duck_type: str) -> str:
    """Map a DuckDB type name to a contract type."""
    t = duck_type.upper()
    if t in _INT:
        return "int"
    if t in _FLOAT or t.startswith("DECIMAL"):
        return "float"
    if t.startswith("TIMESTAMP"):
        return "timestamp"
    return {"VARCHAR": "string", "BOOLEAN": "bool", "DATE": "date"}.get(t, t.lower())


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def lit(value: Any) -> str:
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return repr(value)


def relation(source: str) -> str:
    """A DuckDB relation expression for a parquet or csv path (globs allowed)."""
    if source.endswith(".parquet") or "*.parquet" in source:
        return f"read_parquet({lit(source)})"
    return f"read_csv_auto({lit(source)})"


@dataclass
class RuleResult:
    rule: str
    severity: str
    violations: int
    rows: int
    allowed_rate: float = 0.0
    detail: str = ""
    samples: list[dict[str, Any]] = field(default_factory=list)

    @property
    def rate(self) -> float:
        return self.violations / self.rows if self.rows else 0.0

    @property
    def passed(self) -> bool:
        return self.rate <= self.allowed_rate and (self.violations == 0 or self.allowed_rate > 0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "violations": self.violations,
            "rate": round(self.rate, 6),
            "allowed_rate": self.allowed_rate,
            "passed": self.passed,
            "detail": self.detail,
            "samples": self.samples,
        }


@dataclass
class Report:
    dataset: str
    version: str
    rows: int
    seconds: float
    results: list[RuleResult]

    @property
    def ok(self) -> bool:
        return all(r.passed or r.severity == "warn" for r in self.results)

    @property
    def failures(self) -> list[RuleResult]:
        return [r for r in self.results if not r.passed]

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "version": self.version,
            "rows": self.rows,
            "seconds": round(self.seconds, 3),
            "ok": self.ok,
            "results": [r.as_dict() for r in self.results],
        }


def _column_predicates(c: Column) -> list[tuple[str, str, str]]:
    """(rule id, SQL predicate that is TRUE for a violating row, detail)."""
    col = q(c.name)
    out: list[tuple[str, str, str]] = []
    if not c.nullable:
        out.append((f"not_null:{c.name}", f"{col} IS NULL", "null in a non-nullable column"))
    if c.min is not None:
        out.append((f"min:{c.name}", f"{col} < {lit(c.min)}", f"value below {c.min}"))
    if c.max is not None:
        out.append((f"max:{c.name}", f"{col} > {lit(c.max)}", f"value above {c.max}"))
    if c.allowed is not None:
        values = ", ".join(lit(v) for v in c.allowed)
        predicate = f"{col} IS NOT NULL" + (f" AND {col} NOT IN ({values})" if c.allowed else "")
        out.append((f"allowed:{c.name}", predicate, "value not allowed"))
    if c.regex is not None:
        out.append(
            (
                f"regex:{c.name}",
                f"{col} IS NOT NULL AND NOT regexp_matches(CAST({col} AS VARCHAR), {lit(c.regex)})",
                f"does not match {c.regex}",
            )
        )
    return out


def validate(
    contract: Contract,
    source: str,
    *,
    now: datetime | None = None,
    sample_size: int = 3,
    refs: dict[str, str] | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
) -> Report:
    if con is None:
        with duckdb.connect() as owned:
            return validate(contract, source, now=now, sample_size=sample_size, refs=refs, con=owned)
    refs = refs or {}
    unknown = sorted({r.to for r in contract.relationships} - set(refs))
    if unknown:
        raise ContractError("relationships need a reference file: pass --ref NAME=PATH for " + ", ".join(unknown))
    start = time.perf_counter()
    rel = relation(source)
    described = {r[0]: r[1] for r in con.execute(f"DESCRIBE SELECT * FROM {rel}").fetchall()}
    results: list[RuleResult] = []
    present: list[Column] = []

    for c in contract.columns:
        if c.name not in described:
            results.append(RuleResult(f"schema:{c.name}", "error", 1, 1, 0.0, "column is missing"))
            continue
        actual = kind_of(described[c.name])
        if actual != c.type:
            results.append(
                RuleResult(
                    f"schema:{c.name}",
                    "error",
                    1,
                    1,
                    0.0,
                    f"expected {c.type}, found {described[c.name]}",
                )
            )
            continue
        present.append(c)
    if not contract.allow_extra_columns:
        known = {c.name for c in contract.columns}
        extra = sorted(set(described) - known)
        if extra:
            results.append(RuleResult("extra_columns", "error", len(extra), len(described), 0.0, ", ".join(extra)))

    # One scan computes the row count and every violation count.
    selects = ["count(*) AS n"]
    plan: list[tuple[str, str, str, float, str]] = []  # rule, alias, detail, allowed, predicate
    for c in present:
        for rule, pred, detail in _column_predicates(c):
            plan.append((rule, f"v{len(plan)}", detail, c.max_violation_rate, pred))
        if c.unique:
            alias = f"v{len(plan)}"
            selects.append(f"count({q(c.name)}) - count(DISTINCT {q(c.name)}) AS {alias}")
            plan.append((f"unique:{c.name}", alias, "duplicate values", c.max_violation_rate, ""))
    severity_by_alias = {}
    for chk in contract.checks:
        alias = f"v{len(plan)}"
        severity_by_alias[alias] = chk.severity
        plan.append((f"check:{chk.name}", alias, chk.expr, chk.max_violation_rate, f"({chk.expr}) IS FALSE"))
    for _, alias, _, _, pred in plan:
        if pred:
            selects.append(f"coalesce(sum(CASE WHEN {pred} THEN 1 ELSE 0 END), 0) AS {alias}")
    freshness_ready = contract.freshness and any(c.name == contract.freshness.column for c in present)
    if freshness_ready:
        selects.append(f"max({q(contract.freshness.column)}) AS newest")
    cur = con.execute(f"SELECT {', '.join(selects)} FROM {rel}")
    row = dict(zip([d[0] for d in cur.description], cur.fetchone(), strict=True))
    n = int(row["n"])

    for rule, alias, detail, allowed, pred in plan:
        res = RuleResult(rule, severity_by_alias.get(alias, "error"), int(row[alias]), n, allowed, detail)
        if res.violations and pred and sample_size:
            res.samples = _samples(con, rel, pred, sample_size)
        results.append(res)

    for rel_rule in contract.relationships:
        if rel_rule.column in {c.name for c in present}:
            results.append(_relationship(con, rel, rel_rule, refs[rel_rule.to], n, sample_size))

    present_names = {c.name for c in present}
    for combo in contract.unique_together:
        if set(combo) <= present_names:
            results.append(_unique_together(con, rel, combo, n, sample_size))

    if contract.min_rows:
        short = max(0, contract.min_rows - n)
        results.append(
            RuleResult(
                "min_rows", "error", short, max(n, 1), 0.0, f"expected at least {contract.min_rows} rows, found {n}"
            )
        )
    if freshness_ready:
        newest = row["newest"]
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc).replace(tzinfo=None)
        if newest is None:
            results.append(RuleResult("freshness", "error", 1, 1, 0.0, "no timestamps to measure"))
        else:
            if isinstance(newest, date) and not isinstance(newest, datetime):
                newest = datetime.combine(newest, datetime.min.time())
            if getattr(newest, "tzinfo", None) is not None:
                newest = newest.astimezone(timezone.utc).replace(tzinfo=None)
            age = (now - newest).total_seconds() / 3600
            stale = age > contract.freshness.max_age_hours
            results.append(
                RuleResult(
                    "freshness",
                    "error",
                    int(stale),
                    1,
                    0.0,
                    f"newest {contract.freshness.column} is {age:.1f} h old, limit {contract.freshness.max_age_hours} h",
                )
            )
    return Report(contract.dataset, contract.version, n, time.perf_counter() - start, results)


def _relationship(
    con: duckdb.DuckDBPyConnection, rel: str, rule: Relationship, ref_path: str, n: int, k: int
) -> RuleResult:
    """Count rows whose non-null value has no match in the reference file (an anti join).

    Null child values are ignored, as in dbt's relationships test. NOT EXISTS is used instead
    of NOT IN so a null in the reference column cannot hide every violation.
    """
    name = f"relationship:{rule.name}"
    parent = relation(ref_path)
    if rule.to_column not in {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {parent}").fetchall()}:
        return RuleResult(name, "error", 1, 1, 0.0, f"column {rule.to_column} is missing in {rule.to}")
    child, key = q(rule.column), q(rule.to_column)
    pred = f"{child} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {parent} AS p WHERE p.{key} = c.{child})"
    detail = f"value not found in {rule.to}.{rule.to_column}"
    try:
        bad = int(con.execute(f"SELECT count(*) FROM {rel} AS c WHERE {pred}").fetchone()[0])
        samples = []
        if bad and k:
            cur = con.execute(f"SELECT c.* FROM {rel} AS c WHERE {pred} LIMIT {int(k)}")
            cols = [d[0] for d in cur.description]
            samples = [{c: str(v) for c, v in zip(cols, r, strict=True)} for r in cur.fetchall()]
    except duckdb.Error as exc:
        return RuleResult(name, "error", 1, 1, 0.0, f"could not compare with {rule.to}: {exc}")
    return RuleResult(name, "error", bad, n, rule.max_violation_rate, detail, samples)


def _unique_together(con: duckdb.DuckDBPyConnection, rel: str, combo: tuple[str, ...], n: int, k: int) -> RuleResult:
    """Count rows beyond the first for each repeated combination of values.

    Like dbt_utils.unique_combination_of_columns, nulls count as values: two rows with the
    same non-null part and a null in the same place are duplicates.
    """
    name = "unique_together:" + "+".join(combo)
    keys = ", ".join(q(c) for c in combo)
    groups = f"SELECT {keys}, count(*) AS c FROM {rel} GROUP BY {keys} HAVING count(*) > 1"
    extra = int(con.execute(f"SELECT coalesce(sum(c - 1), 0) FROM ({groups})").fetchone()[0])
    samples: list[dict[str, Any]] = []
    if extra and k:
        cur = con.execute(f"SELECT * FROM ({groups}) LIMIT {int(k)}")
        cols = [d[0] for d in cur.description]
        samples = [{c: str(v) for c, v in zip(cols, r, strict=True)} for r in cur.fetchall()]
    return RuleResult(name, "error", extra, n, 0.0, "repeated combination of " + ", ".join(combo), samples)


def _samples(con: duckdb.DuckDBPyConnection, rel: str, pred: str, k: int) -> list[dict[str, Any]]:
    cur = con.execute(f"SELECT * FROM {rel} WHERE {pred} LIMIT {int(k)}")
    cols = [d[0] for d in cur.description]
    return [{c: str(v) for c, v in zip(cols, r, strict=True)} for r in cur.fetchall()]


def source_exists(source: str) -> bool:
    return Path(source).exists() or "*" in source
