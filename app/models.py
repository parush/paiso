"""Data model. Everything lives in one SQLite file so it can sit in a
Google Drive folder. See README for the Drive sync caveat."""
from __future__ import annotations

import os
from datetime import date, datetime

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Integer, String,
    UniqueConstraint, create_engine, event, text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship as orm_relationship, sessionmaker

# DB path is configurable so you can point it straight at a Drive folder, e.g.
#   FINANCE_DB=~/Google\ Drive/finance/finance.db python -m app.main
DB_PATH = os.path.expanduser(os.environ.get("FINANCE_DB", "finance.db"))


class Base(DeclarativeBase):
    pass


class Contributor(Base):
    __tablename__ = "contributors"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    relationship: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    transactions: Mapped[list["Transaction"]] = orm_relationship(back_populates="contributor")


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    # 'income' | 'expense' | 'transfer' — drives which side of the Sankey it sits on
    kind: Mapped[str] = mapped_column(String, default="expense", nullable=False)
    color: Mapped[str] = mapped_column(String, default="#8A909B")
    transactions: Mapped[list["Transaction"]] = orm_relationship(back_populates="category")
    rules: Mapped[list["Rule"]] = orm_relationship(back_populates="category")
    subcategories: Mapped[list["Subcategory"]] = orm_relationship(back_populates="category", cascade="all, delete-orphan")


class Subcategory(Base):
    __tablename__ = "subcategories"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), nullable=False)
    category: Mapped[Category] = orm_relationship(back_populates="subcategories")
    transactions: Mapped[list["Transaction"]] = orm_relationship(back_populates="subcategory")
    rules: Mapped[list["Rule"]] = orm_relationship(back_populates="subcategory")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("category_id", "name", name="uq_subcat_name_cat"),)


class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)  # +income / -expense
    description: Mapped[str] = mapped_column(String, nullable=False)
    balance: Mapped[float | None] = mapped_column(Float, nullable=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), index=True)
    subcategory_id: Mapped[int | None] = mapped_column(ForeignKey("subcategories.id"), index=True)
    contributor_id: Mapped[int | None] = mapped_column(ForeignKey("contributors.id"), index=True)
    # dedup key: re-uploading overlapping date ranges must NOT create duplicates
    dedup_hash: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    category: Mapped[Category | None] = orm_relationship(back_populates="transactions")
    subcategory: Mapped[Subcategory | None] = orm_relationship(back_populates="transactions")
    contributor: Mapped[Contributor | None] = orm_relationship(back_populates="transactions")
    __table_args__ = (UniqueConstraint("dedup_hash", name="uq_tx_dedup"),)


class Rule(Base):
    __tablename__ = "rules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # wildcard pattern matched against description, e.g. *CHEESECAKE*, ZLR*, *CRAIGIEBURN*
    pattern: Mapped[str] = mapped_column(String, nullable=False)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), nullable=False)
    subcategory_id: Mapped[int | None] = mapped_column(ForeignKey("subcategories.id"), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)  # lower = evaluated first
    auto_apply: Mapped[bool] = mapped_column(Boolean, default=True)   # apply on import
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    category: Mapped[Category] = orm_relationship(back_populates="rules")
    subcategory: Mapped[Subcategory | None] = orm_relationship(back_populates="rules")

class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    month: Mapped[str] = mapped_column(String, unique=True, nullable=False)  # format: YYYY-MM
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    budget_lines: Mapped[list["BudgetLine"]] = orm_relationship(back_populates="plan", cascade="all, delete-orphan")


class BudgetLine(Base):
    __tablename__ = "budget_lines"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), nullable=False)
    amount: Mapped[float] = mapped_column(Float, default=0.0)

    plan: Mapped[Plan] = orm_relationship(back_populates="budget_lines")
    category: Mapped[Category] = orm_relationship()

    __table_args__ = (UniqueConstraint("plan_id", "category_id", name="uq_plan_category"),)


# Enforce FK constraints + WAL off (single-file friendly for Drive sync)
@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_conn, _):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


engine = create_engine(f"sqlite:///{DB_PATH}", future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db() -> None:
    Base.metadata.create_all(engine)
    # Run inline migrations for transactions and rules columns if they don't exist
    with engine.begin() as conn:
        # Transactions migrations
        res_tx = conn.execute(text("PRAGMA table_info(transactions)")).all()
        columns_tx = [row[1] for row in res_tx]
        if "contributor_id" not in columns_tx:
            conn.execute(text("ALTER TABLE transactions ADD COLUMN contributor_id INTEGER REFERENCES contributors(id)"))
        if "subcategory_id" not in columns_tx:
            conn.execute(text("ALTER TABLE transactions ADD COLUMN subcategory_id INTEGER REFERENCES subcategories(id)"))

        # Rules migrations
        res_rule = conn.execute(text("PRAGMA table_info(rules)")).all()
        columns_rule = [row[1] for row in res_rule]
        if "subcategory_id" not in columns_rule:
            conn.execute(text("ALTER TABLE rules ADD COLUMN subcategory_id INTEGER REFERENCES subcategories(id)"))
    # seed a couple of useful defaults on first run
    with SessionLocal() as s:
        if not s.query(Category).first():
            s.add_all([
                Category(name="Uncategorised", kind="expense", color="#8A909B"),
                Category(name="Income", kind="income", color="#3FB68B"),
            ])
            s.commit()
