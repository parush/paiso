"""Web layer. Single FastAPI process serving HTMX-driven pages + a JSON
endpoint for the Sankey. Run with:  python -m app.main"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date, timedelta
from math import ceil
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from starlette.middleware.base import BaseHTTPMiddleware

from . import services
from .models import Category, Rule, Transaction, SessionLocal, init_db, Contributor, Subcategory, Plan, BudgetLine

PAGE_SIZE = 100


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


BASE = Path(__file__).parent
app = FastAPI(title="Ledger", lifespan=lifespan)

# Add Cookie Auth Middleware
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "admin")

class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith("/static") or path in ("/login", "/login/submit", "/logout"):
            return await call_next(request)
        
        session = request.cookies.get("session")
        if not session:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
            
        response = await call_next(request)
        return response

app.add_middleware(AuthMiddleware)

app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

def global_context(request: Request):
    with SessionLocal() as s:
        contribs = s.scalars(select(Contributor).order_by(Contributor.name)).all()
        subcats = s.scalars(select(Subcategory).order_by(Subcategory.name)).all()
        subcats_by_cat = {}
        for sub in subcats:
            subcats_by_cat.setdefault(sub.category_id, []).append(sub)
        return {
            "contributors": contribs,
            "subcats_by_cat": subcats_by_cat,
            "is_authenticated": bool(request.cookies.get("session")),
        }

templates = Jinja2Templates(directory=BASE / "templates", context_processors=[global_context])


def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()
# ---------------------------------------------------------------- dashboard
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, start: str | None = None, end: str | None = None):
    today = date.today()
    end_d = date.fromisoformat(end) if end else today
    start_d = date.fromisoformat(start) if start else (end_d - timedelta(days=90))
    return templates.TemplateResponse(request, "dashboard.html", {
            "start": start_d.isoformat(), "end": end_d.isoformat(),
        "active": "dashboard",
    })


@app.get("/api/sankey")
def api_sankey(start: str, end: str, contributor_id: str | None = Query(None)):
    contrib_id = int(contributor_id) if contributor_id and contributor_id.strip() else None
    with SessionLocal() as s:
        return JSONResponse(services.sankey_data(s, date.fromisoformat(start), date.fromisoformat(end), contrib_id))


@app.get("/api/dashboard")
def api_dashboard(start: str, end: str, contributor_id: str | None = Query(None)):
    contrib_id = int(contributor_id) if contributor_id and contributor_id.strip() else None
    with SessionLocal() as s:
        return JSONResponse(services.dashboard_data(s, date.fromisoformat(start), date.fromisoformat(end), contrib_id))


# ---------------------------------------------------------------- import
@app.post("/import")
async def do_import(file: UploadFile, contributor_id: int | None = Form(None)):
    raw = await file.read()
    with SessionLocal() as s:
        result = services.import_csv(s, raw, contributor_id)
    return JSONResponse(result)


# ---------------------------------------------------------------- transactions
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


@app.get("/transactions", response_class=HTMLResponse)
def transactions(
    request: Request,
    year: str | None = Query(None),
    month: list[int] = Query(default=[]),
    category_id: str | None = Query(None),
    uncategorised: bool = False,
    contributor_id: str | None = Query(None),
    q: str | None = None,
    page: int = 1,
):
    with SessionLocal() as s:
        years = services.available_years(s)
        summary = services.month_summary(s)

        # Parse string parameters safely to handle empty string filters
        year_val = int(year) if year and year.strip() else None
        cat_id = int(category_id) if category_id and category_id.strip() else None
        contrib_id = int(contributor_id) if contributor_id and contributor_id.strip() else None

        if year_val is None and years:
            year_val = years[0]

        rows, total = services.query_transactions(
            s, year=year_val, months=month, category_id=cat_id,
            uncategorised=uncategorised, contributor_id=contrib_id,
            page=page, page_size=PAGE_SIZE,
        )
        if q:  # optional text search applied on top of the page filters
            rows = [t for t in rows if q.lower() in t.description.lower()]

        cats = s.scalars(select(Category).order_by(Category.name)).all()
        pages = max(1, ceil(total / PAGE_SIZE))

        # query string carrying the active filters (minus page) for links + forms
        qs_parts: list[tuple[str, object]] = []
        if year_val:
            qs_parts.append(("year", year_val))
        for m in month:
            qs_parts.append(("month", m))
        if cat_id is not None:
            qs_parts.append(("category_id", cat_id))
        if uncategorised:
            qs_parts.append(("uncategorised", "true"))
        if contrib_id is not None:
            qs_parts.append(("contributor_id", contrib_id))
        base_qs = urlencode(qs_parts)
        summary_max = max((n for mc in summary.values() for n in mc.values()), default=0)

        return templates.TemplateResponse(request, "transactions.html", {
            "rows": rows, "cats": cats, "years": years, "year": year_val,
            "selected_months": month, "month_names": MONTH_NAMES,
            "month_counts": summary.get(year_val, {}) if year_val else {},
            "summary": summary, "summary_max": summary_max, "category_id": cat_id,
            "uncategorised": uncategorised, "contributor_id": contrib_id, "q": q or "",
            "total": total, "page": page, "pages": pages,
            "base_qs": base_qs, "active": "transactions",
        })


def _back(next_qs: str) -> str:
    return f"/transactions?{next_qs}" if next_qs else "/transactions"


@app.post("/transactions/{tx_id}/category")
def set_tx_category(
    tx_id: int,
    cat_sub_val: str = Form(None),
    contributor_id: str = Form(None),
    next: str = Form("")
):
    with SessionLocal() as s:
        tx = s.get(Transaction, tx_id)
        if tx:
            if cat_sub_val is not None:
                if not cat_sub_val:
                    tx.category_id = None
                    tx.subcategory_id = None
                elif cat_sub_val.startswith("cat:"):
                    tx.category_id = int(cat_sub_val.split(":")[1])
                    tx.subcategory_id = None
                elif cat_sub_val.startswith("sub:"):
                    sub_id = int(cat_sub_val.split(":")[1])
                    sub = s.get(Subcategory, sub_id)
                    if sub:
                        tx.category_id = sub.category_id
                        tx.subcategory_id = sub_id
            if contributor_id is not None:
                tx.contributor_id = int(contributor_id) if contributor_id else None
            s.commit()
    return RedirectResponse(_back(next), status_code=303)





@app.post("/transactions/{tx_id}/delete")
def delete_transaction(tx_id: int, next: str = Form("")):
    with SessionLocal() as s:
        tx = s.get(Transaction, tx_id)
        if tx:
            s.delete(tx)
            s.commit()
    return RedirectResponse(_back(next), status_code=303)


# ---------------------------------------------------------------- rules
@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    with SessionLocal() as s:
        rules = s.scalars(select(Rule).order_by(Rule.priority)).all()
        cats = s.scalars(select(Category).order_by(Category.name)).all()
        return templates.TemplateResponse(request, "rules.html", {
            "rules": rules, "cats": cats, "active": "rules",
        })


@app.get("/rules/preview")
def rules_preview(pattern: str):
    with SessionLocal() as s:
        return {"matches": services.preview_rule(s, pattern)}


@app.post("/rules")
def create_rule(
    pattern: str = Form(...),
    cat_sub_val: str = Form(...),
    priority: int = Form(100),
    auto_apply: bool = Form(False),
    apply_now: bool = Form(False),
):
    with SessionLocal() as s:
        cat_id = None
        sub_id = None
        if cat_sub_val.startswith("cat:"):
            cat_id = int(cat_sub_val.split(":")[1])
        elif cat_sub_val.startswith("sub:"):
            sub_id = int(cat_sub_val.split(":")[1])
            sub = s.get(Subcategory, sub_id)
            if sub:
                cat_id = sub.category_id
        r = Rule(pattern=pattern.strip(), category_id=cat_id, subcategory_id=sub_id,
                 priority=priority, auto_apply=auto_apply, active=True)
        s.add(r)
        s.commit()
        if apply_now:
            services.apply_rules(s, overwrite=True)
    return RedirectResponse("/rules", status_code=303)


@app.post("/rules/{rule_id}/edit")
def edit_rule(
    rule_id: int, pattern: str = Form(...),
    cat_sub_val: str = Form(...),
    priority: int = Form(100), auto_apply: bool = Form(False), active: bool = Form(False),
):
    with SessionLocal() as s:
        r = s.get(Rule, rule_id)
        if r:
            cat_id = None
            sub_id = None
            if cat_sub_val.startswith("cat:"):
                cat_id = int(cat_sub_val.split(":")[1])
            elif cat_sub_val.startswith("sub:"):
                sub_id = int(cat_sub_val.split(":")[1])
                sub = s.get(Subcategory, sub_id)
                if sub:
                    cat_id = sub.category_id
            r.pattern = pattern.strip()
            r.category_id = cat_id
            r.subcategory_id = sub_id
            r.priority = priority
            r.auto_apply = auto_apply
            r.active = active
            s.commit()
    return RedirectResponse("/rules", status_code=303)


@app.post("/rules/{rule_id}/delete")
def delete_rule(rule_id: int):
    with SessionLocal() as s:
        r = s.get(Rule, rule_id)
        if r:
            s.delete(r)
            s.commit()
    return RedirectResponse("/rules", status_code=303)


@app.post("/rules/apply")
def apply_all_rules(overwrite: bool = Form(False)):
    with SessionLocal() as s:
        n = services.apply_rules(s, overwrite=overwrite)
    return JSONResponse({"categorised": n})


# ---------------------------------------------------------------- setup
@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    with SessionLocal() as s:
        cat_rows = s.execute(
            select(Category, func.count(Transaction.id))
            .outerjoin(Transaction, Transaction.category_id == Category.id)
            .group_by(Category.id).order_by(Category.name)
        ).all()
        subcat_rows = s.execute(
            select(Subcategory, func.count(Transaction.id))
            .outerjoin(Transaction, Transaction.subcategory_id == Subcategory.id)
            .group_by(Subcategory.id).order_by(Subcategory.name)
        ).all()
        contrib_rows = s.execute(
            select(Contributor, func.count(Transaction.id))
            .outerjoin(Transaction, Transaction.contributor_id == Contributor.id)
            .group_by(Contributor.id).order_by(Contributor.name)
        ).all()
        cats = s.scalars(select(Category).order_by(Category.name)).all()
        return templates.TemplateResponse(request, "setup.html", {
            "cat_rows": cat_rows,
            "subcat_rows": subcat_rows,
            "contrib_rows": contrib_rows,
            "cats": cats,
            "active": "setup",
        })


@app.post("/categories")
def create_category(name: str = Form(...), kind: str = Form("expense"), color: str = Form("#8A909B")):
    with SessionLocal() as s:
        if not s.scalar(select(Category).where(Category.name == name.strip())):
            s.add(Category(name=name.strip(), kind=kind, color=color))
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/categories/{cat_id}/edit")
def edit_category(cat_id: int, name: str = Form(...), kind: str = Form("expense"), color: str = Form("#8A909B")):
    with SessionLocal() as s:
        c = s.get(Category, cat_id)
        if c:
            clash = s.scalar(select(Category).where(Category.name == name.strip(), Category.id != cat_id))
            if not clash:
                c.name = name.strip()
            c.kind = kind
            c.color = color
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/categories/{cat_id}/delete")
def delete_category(cat_id: int):
    with SessionLocal() as s:
        c = s.get(Category, cat_id)
        if c:
            # transactions in this category become uncategorised...
            s.query(Transaction).filter(Transaction.category_id == cat_id).update({"category_id": None, "subcategory_id": None})
            # ...and any rules that target it are removed (a rule with no category is meaningless)
            s.query(Rule).filter(Rule.category_id == cat_id).delete()
            s.delete(c)
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/subcategories")
def create_subcategory(name: str = Form(...), category_id: int = Form(...)):
    with SessionLocal() as s:
        existing = s.scalar(select(Subcategory).where(Subcategory.name == name.strip(), Subcategory.category_id == category_id))
        if not existing:
            s.add(Subcategory(name=name.strip(), category_id=category_id))
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/subcategories/{sub_id}/edit")
def edit_subcategory(sub_id: int, name: str = Form(...), category_id: int = Form(...)):
    with SessionLocal() as s:
        sub = s.get(Subcategory, sub_id)
        if sub:
            clash = s.scalar(select(Subcategory).where(Subcategory.name == name.strip(), Subcategory.category_id == category_id, Subcategory.id != sub_id))
            if not clash:
                sub.name = name.strip()
            sub.category_id = category_id
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/subcategories/{sub_id}/delete")
def delete_subcategory(sub_id: int):
    with SessionLocal() as s:
        sub = s.get(Subcategory, sub_id)
        if sub:
            s.query(Transaction).filter(Transaction.subcategory_id == sub_id).update({"subcategory_id": None})
            s.query(Rule).filter(Rule.subcategory_id == sub_id).update({"subcategory_id": None})
            s.delete(sub)
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/contributors")
def create_contributor(name: str = Form(...), email: str = Form(""), relationship: str = Form("")):
    with SessionLocal() as s:
        if not s.scalar(select(Contributor).where(Contributor.name == name.strip())):
            s.add(Contributor(name=name.strip(), email=email.strip() or None, relationship=relationship.strip() or None))
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/contributors/{contrib_id}/edit")
def edit_contributor(contrib_id: int, name: str = Form(...), email: str = Form(""), relationship: str = Form("")):
    with SessionLocal() as s:
        c = s.get(Contributor, contrib_id)
        if c:
            clash = s.scalar(select(Contributor).where(Contributor.name == name.strip(), Contributor.id != contrib_id))
            if not clash:
                c.name = name.strip()
            c.email = email.strip() or None
            c.relationship = relationship.strip() or None
            s.commit()
    return RedirectResponse("/setup", status_code=303)


@app.post("/contributors/{contrib_id}/delete")
def delete_contributor(contrib_id: int):
    with SessionLocal() as s:
        c = s.get(Contributor, contrib_id)
        if c:
            s.query(Transaction).filter(Transaction.contributor_id == contrib_id).update({"contributor_id": None})
            s.delete(c)
            s.commit()
    return RedirectResponse("/setup", status_code=303)


# ---------------------------------------------------------------- plans
@app.get("/plans", response_class=HTMLResponse)
def plans_page(request: Request, month: str | None = Query(None)):
    with SessionLocal() as s:
        all_plans = services.list_plans(s)

        # Default to the next calendar month if there are no plans, or latest planned month
        today = date.today()
        # Safe way to add 1 month: go to day 28 of current month, then add 5 days.
        next_month_date = (today.replace(day=28) + timedelta(days=5))
        next_month_str = next_month_date.strftime("%Y-%m")

        if month and month.strip():
            active_month = month.strip()
        elif all_plans:
            active_month = all_plans[0].month
        else:
            active_month = next_month_str

        tracking = services.get_plan_tracking_data(s, active_month)

        return templates.TemplateResponse(request, "plans.html", {
            "plans": all_plans,
            "active_month": active_month,
            "tracking": tracking,
            "next_month_str": next_month_str,
            "active": "plans",
        })


@app.post("/plans")
def create_plan(month: str = Form(...)):
    month = month.strip()
    # Simple validation for YYYY-MM format
    if len(month) == 7 and month[4] == "-":
        with SessionLocal() as s:
            services.create_plan_for_month(s, month)
    return RedirectResponse(f"/plans?month={month}", status_code=303)


@app.post("/plans/{plan_id}/budget")
def set_budget_amount(
    plan_id: int,
    category_id: int = Form(...),
    amount: float = Form(...)
):
    with SessionLocal() as s:
        plan = s.get(Plan, plan_id)
        if plan:
            services.update_budget_line(s, plan_id, category_id, amount)
            return RedirectResponse(f"/plans?month={plan.month}", status_code=303)
    return RedirectResponse("/plans", status_code=303)


@app.post("/plans/{plan_id}/categories")
def add_plan_category(
    plan_id: int,
    category_id: int = Form(...),
    amount: float = Form(0.0)
):
    with SessionLocal() as s:
        plan = s.get(Plan, plan_id)
        if plan:
            services.update_budget_line(s, plan_id, category_id, amount)
            return RedirectResponse(f"/plans?month={plan.month}", status_code=303)
    return RedirectResponse("/plans", status_code=303)


@app.post("/plans/{plan_id}/categories/{category_id}/delete")
def delete_plan_category(plan_id: int, category_id: int):
    with SessionLocal() as s:
        plan = s.get(Plan, plan_id)
        if plan:
            services.delete_budget_line(s, plan_id, category_id)
            return RedirectResponse(f"/plans?month={plan.month}", status_code=303)
    return RedirectResponse("/plans", status_code=303)


@app.post("/plans/{plan_id}/delete")
def delete_plan(plan_id: int):
    with SessionLocal() as s:
        plan = s.get(Plan, plan_id)
        if plan:
            month = plan.month
            s.delete(plan)
            s.commit()
            return RedirectResponse("/plans", status_code=303)
    return RedirectResponse("/plans", status_code=303)


# ---------------------------------------------------------------- authentication
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str | None = None):
    if request.cookies.get("session"):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.post("/login/submit")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...)
):
    if username == ADMIN_USER and password == ADMIN_PASS:
        res = RedirectResponse("/", status_code=303)
        res.set_cookie(key="session", value=username, httponly=True, secure=False)
        return res
    return templates.TemplateResponse(request, "login.html", {"error": "Invalid username or password"})


@app.get("/logout")
def logout():
    res = RedirectResponse("/login", status_code=303)
    res.delete_cookie(key="session")
    return res


# ---------------------------------------------------------------- dashboard api
@app.get("/api/budget_vs_actual")
def api_budget_vs_actual(month: str | None = None):
    with SessionLocal() as s:
        today = date.today()
        next_month_date = (today.replace(day=28) + timedelta(days=5))
        next_month_str = next_month_date.strftime("%Y-%m")
        
        target_month = month or next_month_str
        
        if not month:
            plan = services.get_plan_by_month(s, target_month)
            if not plan:
                all_plans = services.list_plans(s)
                if all_plans:
                    target_month = all_plans[0].month
                    
        tracking = services.get_plan_tracking_data(s, target_month)
        return JSONResponse(tracking)


@app.get("/api/category_trends")
def api_category_trends():
    with SessionLocal() as s:
        return JSONResponse(services.category_trends(s))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)