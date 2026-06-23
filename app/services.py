"""Business logic kept separate from the web layer so it's testable in isolation."""
from __future__ import annotations

import csv
import hashlib
import io
import calendar
from datetime import date, datetime, timedelta
from fnmatch import fnmatch

from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from .models import Category, Rule, Transaction, Plan, BudgetLine


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------
def _parse_date(raw: str) -> date:
    raw = raw.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date: {raw!r}")


def _hash_row(d: date, amount: float, desc: str, balance: float | None, contributor_id: int | None = None) -> str:
    key = f"{d.isoformat()}|{amount:.2f}|{desc.strip().lower()}|{balance}|{contributor_id}"
    return hashlib.sha256(key.encode()).hexdigest()


def import_csv(session: Session, raw_bytes: bytes, contributor_id: int | None = None) -> dict:
    """Parse a bank CSV (Date,Amount,Description,Balance) and insert new rows only.

    Idempotent: re-uploading an overlapping export skips already-seen rows via
    the dedup hash + unique constraint. Returns counts for the UI.
    """
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return {"inserted": 0, "skipped": 0, "errors": 0}

    # Detect + drop a header row if present
    header = [c.strip().lower() for c in rows[0]]
    if "date" in header and "amount" in header:
        rows = rows[1:]

    inserted = skipped = errors = 0
    seen_in_batch: set[str] = set()
    new_objs: list[Transaction] = []

    for row in rows:
        if not row or all(not c.strip() for c in row):
            continue  # blank / trailing line
        try:
            d = _parse_date(row[0])
            amount = float(row[1].replace(",", "").strip())
            desc = row[2].strip()
            balance = float(row[3].replace(",", "").strip()) if len(row) > 3 and row[3].strip() else None
        except (ValueError, IndexError):
            errors += 1
            continue

        h = _hash_row(d, amount, desc, balance, contributor_id)
        if h in seen_in_batch:
            skipped += 1
            continue
        seen_in_batch.add(h)
        new_objs.append(Transaction(date=d, amount=amount, description=desc, balance=balance, dedup_hash=h, contributor_id=contributor_id))

    # Filter out rows that already exist in the DB
    existing = set(
        session.scalars(
            select(Transaction.dedup_hash).where(
                Transaction.dedup_hash.in_([o.dedup_hash for o in new_objs])
            )
        )
    )
    to_add = []
    for o in new_objs:
        if o.dedup_hash in existing:
            skipped += 1
        else:
            to_add.append(o)
            inserted += 1

    session.add_all(to_add)
    session.flush()

    # Auto-apply rules to the freshly imported rows
    applied = apply_rules(session, only_ids=[o.id for o in to_add], auto_only=True)
    session.commit()
    return {"inserted": inserted, "skipped": skipped, "errors": errors, "auto_categorised": applied}


# ---------------------------------------------------------------------------
# Wildcard rules
# ---------------------------------------------------------------------------
def rule_matches(pattern: str, description: str) -> bool:
    """Case-insensitive wildcard match. Supports * and ?.
    A bare pattern with no wildcards is treated as a 'contains' match."""
    p = pattern.strip().lower()
    d = description.lower()
    if "*" not in p and "?" not in p:
        return p in d
    return fnmatch(d, p)


def preview_rule(session: Session, pattern: str) -> int:
    """How many transactions a pattern would hit — powers the 'apply automatically?' prompt."""
    txns = session.scalars(select(Transaction)).all()
    return sum(1 for t in txns if rule_matches(pattern, t.description))


def apply_rules(
    session: Session,
    only_ids: list[int] | None = None,
    auto_only: bool = False,
    overwrite: bool = False,
) -> int:
    """Run active rules over transactions. First matching rule (by priority) wins.

    only_ids   – restrict to specific transactions (used right after import)
    auto_only  – only rules flagged auto_apply (used on import)
    overwrite  – re-categorise rows that already have a category
    """
    rule_q = select(Rule).where(Rule.active == True).order_by(Rule.priority)  # noqa: E712
    if auto_only:
        rule_q = rule_q.where(Rule.auto_apply == True)  # noqa: E712
    rules = session.scalars(rule_q).all()
    if not rules:
        return 0

    tx_q = select(Transaction)
    if only_ids is not None:
        if not only_ids:
            return 0
        tx_q = tx_q.where(Transaction.id.in_(only_ids))
    if not overwrite:
        tx_q = tx_q.where(Transaction.category_id.is_(None))
    txns = session.scalars(tx_q).all()

    changed = 0
    for t in txns:
        for r in rules:
            if rule_matches(r.pattern, t.description):
                changed_cat = (t.category_id != r.category_id)
                changed_sub = (t.subcategory_id != r.subcategory_id)
                if changed_cat or changed_sub:
                    t.category_id = r.category_id
                    t.subcategory_id = r.subcategory_id
                    changed += 1
                break
    session.commit()
    return changed
# ---------------------------------------------------------------------------
# Sankey aggregation
# ---------------------------------------------------------------------------
def sankey_data(session: Session, start: date, end: date, contributor_id: int | None = None) -> dict:
    """Build {nodes, links} for a Plotly Sankey over [start, end].

    Layout:  income categories -> [Total Income] -> expense categories
                                              \\-> Net saved (if income > spend)
    """
    stmt = select(Transaction).where(Transaction.date >= start, Transaction.date <= end)
    if contributor_id is not None:
        stmt = stmt.where(Transaction.contributor_id == contributor_id)
    txns = session.scalars(stmt).all()

    income: dict[str, float] = {}
    expense: dict[str, float] = {}
    colors: dict[str, str] = {}

    for t in txns:
        if t.category:
            if t.subcategory:
                cat = f"{t.category.name} - {t.subcategory.name}"
            else:
                cat = t.category.name
            colors[cat] = t.category.color
        else:
            cat = "Uncategorised income" if t.amount > 0 else "Uncategorised"

        if t.amount > 0:
            income[cat] = income.get(cat, 0) + t.amount
        elif t.amount < 0:
            expense[cat] = expense.get(cat, 0) + abs(t.amount)

    HUB = "Total income"
    nodes: list[str] = []
    node_color: list[str] = []

    def node_idx(label: str, color: str) -> int:
        if label not in nodes:
            nodes.append(label)
            node_color.append(color)
        return nodes.index(label)

    links = []
    hub = node_idx(HUB, "#C9A24B")
    for name, val in sorted(income.items(), key=lambda kv: -kv[1]):
        links.append({"source": node_idx(name, colors.get(name, "#3FB68B")), "target": hub, "value": round(val, 2)})
    for name, val in sorted(expense.items(), key=lambda kv: -kv[1]):
        links.append({"source": hub, "target": node_idx(name, colors.get(name, "#E8765A")), "value": round(val, 2)})

    total_in = sum(income.values())
    total_out = sum(expense.values())
    net = round(total_in - total_out, 2)
    if net > 0:
        links.append({"source": hub, "target": node_idx("Net saved", "#3FB68B"), "value": net})

    return {
        "nodes": nodes,
        "node_color": node_color,
        "links": links,
        "summary": {"income": round(total_in, 2), "expense": round(total_out, 2), "net": net},
    }


# ---------------------------------------------------------------------------
# Filtering / pagination / summary  (all aggregate in SQL — never loads the table)
# ---------------------------------------------------------------------------
def available_years(session: Session) -> list[int]:
    rows = session.execute(
        select(extract("year", Transaction.date)).distinct()
        .order_by(extract("year", Transaction.date).desc())
    ).all()
    return [int(r[0]) for r in rows if r[0] is not None]


def month_summary(session: Session) -> dict[int, dict[int, int]]:
    """{year: {month: count}} — a compact overview without pulling any rows."""
    rows = session.execute(
        select(
            extract("year", Transaction.date),
            extract("month", Transaction.date),
            func.count(),
        ).group_by(extract("year", Transaction.date), extract("month", Transaction.date))
    ).all()
    out: dict[int, dict[int, int]] = {}
    for y, m, n in rows:
        out.setdefault(int(y), {})[int(m)] = int(n)
    return out


def query_transactions(
    session: Session,
    year: int | None = None,
    months: list[int] | None = None,
    category_id: int | None = None,
    uncategorised: bool = False,
    contributor_id: int | None = None,
    page: int = 1,
    page_size: int = 100,
) -> tuple[list[Transaction], int]:
    """Return (page_of_rows, total_matching_count). Only page_size rows are loaded."""
    conds = []
    if year:
        conds.append(extract("year", Transaction.date) == year)
    if months:
        conds.append(extract("month", Transaction.date).in_(months))
    if uncategorised:
        conds.append(Transaction.category_id.is_(None))
    elif category_id:
        conds.append(Transaction.category_id == category_id)

    if contributor_id == -1:
        conds.append(Transaction.contributor_id.is_(None))
    elif contributor_id is not None:
        conds.append(Transaction.contributor_id == contributor_id)

    count_stmt = select(func.count()).select_from(Transaction)
    list_stmt = select(Transaction)
    for c in conds:
        count_stmt = count_stmt.where(c)
        list_stmt = list_stmt.where(c)

    total = session.scalar(count_stmt) or 0
    rows = session.scalars(
        list_stmt.order_by(Transaction.date.desc(), Transaction.id.desc())
        .limit(page_size).offset((page - 1) * page_size)
    ).all()
    return rows, total


def dashboard_data(session: Session, start: date, end: date, contributor_id: int | None = None) -> dict:
    """Everything the Flow page needs in one payload: Sankey + summary +
    category breakdowns + a monthly income/spending series."""
    sk = sankey_data(session, start, end, contributor_id=contributor_id)
    stmt = select(Transaction).where(Transaction.date >= start, Transaction.date <= end)
    if contributor_id is not None:
        stmt = stmt.where(Transaction.contributor_id == contributor_id)
    txns = session.scalars(stmt).all()

    exp: dict[str, float] = {}
    inc: dict[str, float] = {}
    colors: dict[str, str] = {}
    monthly: dict[str, list[float]] = {}  # ym -> [income, expense]

    for t in txns:
        if t.category:
            if t.subcategory:
                cat = f"{t.category.name} - {t.subcategory.name}"
            else:
                cat = t.category.name
            colors[cat] = t.category.color
        else:
            cat = "Uncategorised income" if t.amount > 0 else "Uncategorised"
        ym = t.date.strftime("%Y-%m")
        m = monthly.setdefault(ym, [0.0, 0.0])
        if t.amount > 0:
            inc[cat] = inc.get(cat, 0) + t.amount
            m[0] += t.amount
        elif t.amount < 0:
            exp[cat] = exp.get(cat, 0) + abs(t.amount)
            m[1] += abs(t.amount)

    expense_by_category = [
        {"name": k, "value": round(v, 2), "color": colors.get(k, "#E8765A")}
        for k, v in sorted(exp.items(), key=lambda kv: -kv[1])
    ]
    income_by_category = [
        {"name": k, "value": round(v, 2), "color": colors.get(k, "#3FB68B")}
        for k, v in sorted(inc.items(), key=lambda kv: -kv[1])
    ]
    monthly_list = [
        {"ym": k, "income": round(v[0], 2), "expense": round(v[1], 2), "net": round(v[0] - v[1], 2)}
        for k, v in sorted(monthly.items())
    ]

    total_in = sk["summary"]["income"]
    total_out = sk["summary"]["expense"]
    savings_rate = round((total_in - total_out) / total_in * 100, 1) if total_in > 0 else 0.0

    return {
        "sankey": {"nodes": sk["nodes"], "node_color": sk["node_color"], "links": sk["links"]},
        "summary": {**sk["summary"], "savings_rate": savings_rate, "txn_count": len(txns)},
        "expense_by_category": expense_by_category,
        "income_by_category": income_by_category,
        "monthly": monthly_list,
    }


# ---------------------------------------------------------------------------
# Bandwidth Planning & Tracking
# ---------------------------------------------------------------------------
def list_plans(session: Session) -> list[Plan]:
    """Return all plans ordered by month descending."""
    return list(session.scalars(select(Plan).order_by(Plan.month.desc())).all())


def get_plan_by_month(session: Session, month_str: str) -> Plan | None:
    """Return the plan for a specific month (YYYY-MM)."""
    return session.scalar(select(Plan).where(Plan.month == month_str))


def create_plan_for_month(session: Session, month_str: str) -> Plan:
    """Create a plan for the given month.

    Prefills budget line amounts with the 3-month average of historical categories.
    """
    existing = get_plan_by_month(session, month_str)
    if existing:
        return existing

    plan_year, plan_month = map(int, month_str.split("-"))
    plan_start_date = date(plan_year, plan_month, 1)

    # 90 days of history ending the day before the plan start
    history_start = plan_start_date - timedelta(days=90)
    history_end = plan_start_date - timedelta(days=1)

    categories = session.scalars(select(Category)).all()
    txns = session.scalars(
        select(Transaction).where(Transaction.date >= history_start, Transaction.date <= history_end)
    ).all()

    # Sum absolute transaction values per category (or real value for income)
    cat_sums: dict[int, float] = {}
    for t in txns:
        if t.category_id is not None:
            kind = t.category.kind if t.category else "expense"
            val = t.amount
            if kind in ("expense", "transfer"):
                val = abs(val)
            cat_sums[t.category_id] = cat_sums.get(t.category_id, 0.0) + val

    plan = Plan(month=month_str)
    session.add(plan)
    session.flush()

    for cat in categories:
        # Calculate monthly average across the 90 days (approx. 3 months)
        avg_amount = round(cat_sums.get(cat.id, 0.0) / 3.0, 2)
        bl = BudgetLine(plan_id=plan.id, category_id=cat.id, amount=avg_amount)
        session.add(bl)

    session.commit()
    return plan


def update_budget_line(session: Session, plan_id: int, category_id: int, amount: float) -> BudgetLine:
    """Update or create a budget line for a specific category in a plan."""
    line = session.scalar(
        select(BudgetLine).where(BudgetLine.plan_id == plan_id, BudgetLine.category_id == category_id)
    )
    if line:
        line.amount = max(0.0, round(amount, 2))
    else:
        line = BudgetLine(plan_id=plan_id, category_id=category_id, amount=max(0.0, round(amount, 2)))
        session.add(line)
    session.commit()
    return line


def delete_budget_line(session: Session, plan_id: int, category_id: int) -> bool:
    """Delete a budget line from a plan."""
    line = session.scalar(
        select(BudgetLine).where(BudgetLine.plan_id == plan_id, BudgetLine.category_id == category_id)
    )
    if line:
        session.delete(line)
        session.commit()
        return True
    return False


def get_plan_tracking_data(session: Session, month_str: str) -> dict:
    """Retrieve full tracking details (planned vs actual) for a month."""
    plan = get_plan_by_month(session, month_str)

    y, m = map(int, month_str.split("-"))
    last_day = calendar.monthrange(y, m)[1]
    start_date = date(y, m, 1)
    end_date = date(y, m, last_day)

    # Fetch actual transactions in that month
    txns = session.scalars(
        select(Transaction).where(Transaction.date >= start_date, Transaction.date <= end_date)
    ).all()

    actual_sums: dict[int, float] = {}
    for t in txns:
        if t.category_id is not None:
            kind = t.category.kind if t.category else "expense"
            val = t.amount
            if kind in ("expense", "transfer"):
                val = abs(val)
            actual_sums[t.category_id] = actual_sums.get(t.category_id, 0.0) + val

    all_categories = session.scalars(select(Category).order_by(Category.name)).all()

    budget_dict: dict[int, float] = {}
    if plan:
        for bl in plan.budget_lines:
            budget_dict[bl.category_id] = bl.amount

    # If a plan exists, only display categories that have budget lines.
    # Otherwise, fallback to all categories.
    if plan:
        categories = [cat for cat in all_categories if cat.id in budget_dict]
        unused_categories = [cat for cat in all_categories if cat.id not in budget_dict]
    else:
        categories = all_categories
        unused_categories = []

    lines = []
    total_planned_income = 0.0
    total_actual_income = 0.0
    total_planned_expense = 0.0
    total_actual_expense = 0.0

    for cat in categories:
        planned = budget_dict.get(cat.id, 0.0)
        actual = actual_sums.get(cat.id, 0.0)

        if cat.kind == "income":
            total_planned_income += planned
            total_actual_income += actual
            remaining = planned - actual  # positive means short of goal, negative means surplus
        else:
            total_planned_expense += planned
            total_actual_expense += actual
            remaining = planned - actual  # positive means under budget, negative means over budget

        pct = round((actual / planned * 100.0), 1) if planned > 0.0 else 0.0

        lines.append({
            "category_id": cat.id,
            "name": cat.name,
            "kind": cat.kind,
            "color": cat.color,
            "planned": planned,
            "actual": round(actual, 2),
            "remaining": round(remaining, 2),
            "pct": pct
        })

    planned_savings = total_planned_income - total_planned_expense
    actual_savings = total_actual_income - total_actual_expense

    return {
        "plan_id": plan.id if plan else None,
        "month": month_str,
        "lines": lines,
        "unused_categories": unused_categories,
        "summary": {
            "planned_income": round(total_planned_income, 2),
            "actual_income": round(total_actual_income, 2),
            "planned_expense": round(total_planned_expense, 2),
            "actual_expense": round(total_actual_expense, 2),
            "planned_savings": round(planned_savings, 2),
            "actual_savings": round(actual_savings, 2),
        }
    }


def category_trends(session: Session) -> dict:
    """Track how each category changes from month to month.

    Returns:
      {
        "months": ["2026-02", "2026-03", ...],
        "categories": [
          {"id": 1, "name": "Groceries", "color": "#0dbf7e", "kind": "expense", "values": [120.0, 150.0, ...]},
          ...
        ]
      }
    """
    rows = session.execute(
        select(
            func.strftime("%Y-%m", Transaction.date).label("ym"),
            Transaction.category_id,
            func.sum(Transaction.amount).label("total")
        )
        .where(Transaction.category_id.is_not(None))
        .group_by("ym", Transaction.category_id)
        .order_by("ym")
    ).all()

    # Query uncategorised monthly totals
    uncat_rows = session.execute(
        select(
            func.strftime("%Y-%m", Transaction.date).label("ym"),
            func.sum(Transaction.amount).label("total")
        )
        .where(Transaction.category_id.is_(None))
        .group_by("ym")
        .order_by("ym")
    ).all()

    months = sorted(list(set([r[0] for r in rows if r[0] is not None] + [r[0] for r in uncat_rows if r[0] is not None])))

    categories = session.scalars(select(Category)).all()
    category_data = {}
    for cat in categories:
        category_data[cat.id] = {
            "id": cat.id,
            "name": cat.name,
            "color": cat.color,
            "kind": cat.kind,
            "history": {m: 0.0 for m in months}
        }

    # Add Uncategorised category representation
    category_data[0] = {
        "id": 0,
        "name": "Uncategorised",
        "color": "#8A909B",
        "kind": "expense",
        "history": {m: 0.0 for m in months}
    }

    for ym, cat_id, total in rows:
        if ym in months and cat_id in category_data:
            kind = category_data[cat_id]["kind"]
            val = abs(total) if kind in ("expense", "transfer") else total
            category_data[cat_id]["history"][ym] = round(val, 2)

    for ym, total in uncat_rows:
        if ym in months:
            val = abs(total) if total < 0 else total
            category_data[0]["history"][ym] = round(val, 2)

    categories_list = []
    for cat_id, info in category_data.items():
        values = [info["history"][m] for m in months]
        if any(v != 0 for v in values):
            categories_list.append({
                "id": info["id"],
                "name": info["name"],
                "color": info["color"],
                "kind": info["kind"],
                "values": values
            })

    categories_list.sort(key=lambda c: c["name"])

    return {
        "months": months,
        "categories": categories_list
    }








