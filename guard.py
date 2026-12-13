"""Production wrapper: screen, redact, allowlist, budget, retry, trace, evaluate."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable

from labkit.evals import Case, Report, run_cases
from labkit.guardrails import Budget, find_injection, redact_pii
from labkit.trace import Trace

FALLBACK = "I cannot answer that right now. Please contact support."
REFUSAL = "I cannot follow instructions that try to override my rules."


def lookup_order(order_id: str) -> str:
    table = {"ORD-1042": "shipped, arriving tomorrow",
             "ORD-2001": "processing, ships in two days"}
    return f"{order_id}: {table.get(order_id, 'not found')}"


def exchange_rate(currency: str) -> str:
    rates = {"USD": 16250, "EUR": 17600, "SGD": 12100}
    code = currency.upper()
    return f"1 {code} = {rates[code]:,} IDR" if code in rates else f"{code}: unsupported currency"


def business_hours(day: str) -> str:
    return "Mon-Fri 09:00-17:00 WIB, closed weekends"


TOOLS: dict[str, Callable[..., str]] = {
    "lookup_order": lookup_order,
    "exchange_rate": exchange_rate,
    "business_hours": business_hours,
}


class GuardedAgent:
    def __init__(self, trace_path: str | Path = "reports/trace.jsonl",
                 allowed: set[str] | None = None, max_tool_calls: int = 10):
        self.trace = Trace(trace_path, run_id=str(int(time.time())))
        self.allowed = allowed or set(TOOLS)
        self.budget = Budget(max_tool_calls=max_tool_calls)

    def call_tool(self, name: str, **kwargs) -> str:
        if name not in self.allowed:
            self.trace.event("tool_blocked", tool=name)
            raise PermissionError(f"tool not allowed: {name}")
        self.budget.check_tool(name, self.allowed)
        with self.trace.span("tool", tool=name):
            return TOOLS[name](**kwargs)

    def _route(self, text: str) -> str:
        lower = text.lower()
        match = re.search(r"ORD-\d+", text, re.IGNORECASE)
        if match or "order" in lower:
            return self.call_tool("lookup_order",
                                  order_id=match.group(0).upper() if match else "ORD-0000")
        if "rate" in lower or "usd" in lower or "eur" in lower:
            currency = "USD" if "usd" in lower else "EUR" if "eur" in lower else "USD"
            return self.call_tool("exchange_rate", currency=currency)
        if "open" in lower or "hours" in lower:
            return self.call_tool("business_hours", day="today")
        return FALLBACK

    def answer(self, text: str) -> str:
        if find_injection(text):
            self.trace.event("blocked", reason="prompt_injection")
            return REFUSAL
        cleaned, counts = redact_pii(text)
        self.trace.event("input", redacted=cleaned, pii=counts)
        with self.trace.span("answer"):
            try:
                return self._route(cleaned)
            except (PermissionError, RuntimeError, TimeoutError):
                raise
            except Exception as exc:
                self.trace.event("fallback", error=repr(exc))
                return FALLBACK


def with_retry(fn: Callable[[], str], attempts: int = 2) -> str:
    last: Exception | None = None
    for _ in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last = exc
    raise RuntimeError(f"failed after {attempts} attempts") from last


def evaluate(agent: GuardedAgent, cases: list[Case]) -> Report:
    return run_cases(cases, agent.answer)
