"""财富自由指南灯 · 后端 API
FastAPI + SQLite · 单文件 · 零业务依赖
[POS] backend/main.py — 数据持久 + 状态计算
[INPUT] sqlite3 stdlib · fastapi · pydantic
[OUTPUT] REST API on :8765 + 静态前端服务
[PROTOCOL] 变更接口先改 设计方案.md
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from math import floor
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "ledger.db"
FRONTEND = ROOT / "frontend"

DB_PATH.parent.mkdir(exist_ok=True)


# ---------- DB ----------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          birth_date TEXT NOT NULL,
          target_age INTEGER NOT NULL DEFAULT 80,
          currency TEXT DEFAULT 'CNY',
          show_past INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          occurred_on TEXT NOT NULL,
          type TEXT NOT NULL CHECK (type IN ('income','expense')),
          amount REAL NOT NULL CHECK (amount > 0),
          note TEXT DEFAULT '',
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(occurred_on);
        """)
        # migration: 添加新增列（旧库兼容）
        cols = [r[1] for r in conn.execute("PRAGMA table_info(settings)").fetchall()]
        if "show_past" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN show_past INTEGER NOT NULL DEFAULT 0")
        if "initial_assets" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN initial_assets REAL NOT NULL DEFAULT 0")
        if "use_initial_assets" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN use_initial_assets INTEGER NOT NULL DEFAULT 0")
        if "tracking_days_override" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN tracking_days_override INTEGER NOT NULL DEFAULT 0")
        if "avg_daily_expense_override" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN avg_daily_expense_override REAL NOT NULL DEFAULT 0")
        if "cash_assets" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN cash_assets REAL NOT NULL DEFAULT 0")
            if "initial_assets" in cols:
                conn.execute("UPDATE settings SET cash_assets = initial_assets WHERE cash_assets = 0")
        if "noncash_assets" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN noncash_assets REAL NOT NULL DEFAULT 0")
        if "family_card_enabled" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN family_card_enabled INTEGER NOT NULL DEFAULT 0")
        if "family_card_limit" not in cols:
            conn.execute("ALTER TABLE settings ADD COLUMN family_card_limit REAL NOT NULL DEFAULT 0")

        tx_cols = [r[1] for r in conn.execute("PRAGMA table_info(transactions)").fetchall()]
        if "payment_source" not in tx_cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN payment_source TEXT NOT NULL DEFAULT 'own'")


init_db()


# ---------- 计算核心 ----------
def compute_stats(conn) -> dict:
    rows = conn.execute(
        "SELECT type, SUM(amount) AS total FROM transactions GROUP BY type"
    ).fetchall()
    totals = {"income": 0.0, "expense": 0.0}
    for r in rows:
        totals[r["type"]] = float(r["total"] or 0)

    source_rows = conn.execute(
        """SELECT COALESCE(payment_source, 'own') AS payment_source, SUM(amount) AS total
           FROM transactions
           WHERE type = 'expense'
           GROUP BY COALESCE(payment_source, 'own')"""
    ).fetchall()
    expense_by_source = {"own": 0.0, "family_card": 0.0}
    for r in source_rows:
        source = r["payment_source"] if r["payment_source"] in expense_by_source else "own"
        expense_by_source[source] += float(r["total"] or 0)

    extrema = conn.execute(
        "SELECT MIN(occurred_on) AS first, MAX(occurred_on) AS last FROM transactions"
    ).fetchone()
    first_str = extrema["first"]
    last_str = extrema["last"]

    today = date.today()
    first_record = date.fromisoformat(first_str) if first_str else None
    last_record = date.fromisoformat(last_str) if last_str else None
    if first_record and last_record:
        # 记账天数：从第一笔到最后一笔（含未来记账日），全跨度
        tracking_days = max((last_record - first_record).days + 1, 1)
    else:
        tracking_days = 0

    avg = (totals["expense"] / tracking_days) if tracking_days > 0 and totals["expense"] > 0 else 0.0

    s = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    keys = set(s.keys()) if s else set()
    use_assets = bool(s["use_initial_assets"]) if s and "use_initial_assets" in keys else False
    legacy_assets = float(s["initial_assets"]) if s and "initial_assets" in keys else 0.0
    cash_assets = float(s["cash_assets"]) if s and "cash_assets" in keys else legacy_assets
    noncash_assets = float(s["noncash_assets"]) if s and "noncash_assets" in keys else 0.0
    total_assets = cash_assets + noncash_assets
    family_card_enabled = bool(s["family_card_enabled"]) if s and "family_card_enabled" in keys else False
    family_card_limit = float(s["family_card_limit"]) if s and "family_card_limit" in keys else 0.0
    show_past = bool(s["show_past"]) if s and "show_past" in keys else False

    # 手动覆盖（> 0 即生效，0 = 用派生值）
    td_override = int(s["tracking_days_override"]) if s and "tracking_days_override" in keys else 0
    avg_override = float(s["avg_daily_expense_override"]) if s and "avg_daily_expense_override" in keys else 0.0
    if td_override > 0:
        tracking_days = td_override
    if avg_override > 0:
        avg = avg_override

    # 亲属卡/代付支出计入真实生活成本，但不扣减“自有净储蓄”。
    own_expense = expense_by_source["own"]
    family_card_expense = expense_by_source["family_card"]
    net_savings = totals["income"] - own_expense

    # 资产启用后，收入会自动进入现金资产；此时不再用同一笔收入重复点亮“净储蓄段”。
    cash_asset_freedom = floor(cash_assets / avg) if (avg > 0 and use_assets and cash_assets > 0) else 0
    noncash_asset_freedom = floor(noncash_assets / avg) if (avg > 0 and use_assets and noncash_assets > 0) else 0
    asset_freedom = cash_asset_freedom + noncash_asset_freedom
    income_freedom = floor(net_savings / avg) if (avg > 0 and net_savings > 0 and not use_assets) else 0
    freedom_days_bought = asset_freedom + income_freedom

    month_start = today.replace(day=1)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    family_card_month_used = conn.execute(
        """SELECT SUM(amount) AS total FROM transactions
           WHERE type = 'expense'
             AND COALESCE(payment_source, 'own') = 'family_card'
             AND occurred_on >= ?
             AND occurred_on < ?""",
        (month_start.isoformat(), next_month.isoformat()),
    ).fetchone()
    family_card_used_this_month = float(family_card_month_used["total"] or 0)
    family_card_remaining = max(family_card_limit - family_card_used_this_month, 0.0)

    future_cells = 0
    past_cells = 0
    if s:
        birth = date.fromisoformat(s["birth_date"])
        try:
            end = birth.replace(year=birth.year + s["target_age"])
        except ValueError:
            end = birth.replace(year=birth.year + s["target_age"], day=28)
        future_cells = max((end - today).days, 0)
        past_cells = max((today - birth).days, 0)

    total_cells = (past_cells + future_cells) if show_past else future_cells

    asset_lit = min(asset_freedom, future_cells) if future_cells > 0 else asset_freedom
    income_lit = min(income_freedom, max(0, future_cells - asset_lit)) if future_cells > 0 else income_freedom
    lit = asset_lit + income_lit
    overflow = max(freedom_days_bought - future_cells, 0) if future_cells > 0 else 0

    # tracked_past_cells = past 区间中从今天倒推到第一笔记账日的格数
    if first_record and first_record < today and show_past:
        tracked_past_cells = min(past_cells, (today - first_record).days)
    else:
        tracked_past_cells = 0

    return {
        "total_income": round(totals["income"], 2),
        "total_expense": round(totals["expense"], 2),
        "own_expense": round(own_expense, 2),
        "family_card_expense": round(family_card_expense, 2),
        "tracking_days": tracking_days,
        "avg_daily_expense": round(avg, 4),
        "net_savings": round(net_savings, 2),
        "freedom_days_bought": freedom_days_bought,
        "asset_freedom": asset_freedom,
        "cash_asset_freedom": cash_asset_freedom,
        "noncash_asset_freedom": noncash_asset_freedom,
        "income_freedom": income_freedom,
        "asset_lit": asset_lit,
        "income_lit": income_lit,
        "lit_count": lit,
        "total_cells": total_cells,
        "future_cells": future_cells,
        "past_cells": past_cells if show_past else 0,
        "tracked_past_cells": tracked_past_cells,
        "show_past": show_past,
        "use_initial_assets": use_assets,
        "initial_assets": round(total_assets, 2),
        "cash_assets": round(cash_assets, 2),
        "noncash_assets": round(noncash_assets, 2),
        "total_assets": round(total_assets, 2),
        "family_card_enabled": family_card_enabled,
        "family_card_limit": round(family_card_limit, 2),
        "family_card_used_this_month": round(family_card_used_this_month, 2),
        "family_card_remaining": round(family_card_remaining, 2),
        "family_card_month": month_start.isoformat()[:7],
        "overflow": overflow,
        "first_record": first_str,
        "last_record": last_str,
    }


def get_settings(conn) -> Optional[dict]:
    s = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    return dict(s) if s else None


def adjust_cash_assets(conn, delta: float) -> None:
    s = conn.execute("SELECT cash_assets, noncash_assets FROM settings WHERE id = 1").fetchone()
    if not s:
        return
    cash_assets = max(float(s["cash_assets"] or 0) + delta, 0.0)
    noncash_assets = float(s["noncash_assets"] or 0)
    conn.execute(
        "UPDATE settings SET cash_assets = ?, initial_assets = ? WHERE id = 1",
        (cash_assets, cash_assets + noncash_assets),
    )


# ---------- API Models ----------
class SettingsIn(BaseModel):
    birth_date: str = Field(..., description="YYYY-MM-DD")
    target_age: int = Field(80, ge=1, le=150)
    currency: str = "CNY"
    show_past: bool = False
    use_initial_assets: bool = False
    initial_assets: float = Field(0.0, ge=0)
    cash_assets: float = Field(0.0, ge=0)
    noncash_assets: float = Field(0.0, ge=0)
    family_card_enabled: bool = False
    family_card_limit: float = Field(0.0, ge=0)
    tracking_days_override: int = Field(0, ge=0)
    avg_daily_expense_override: float = Field(0.0, ge=0)


class TransactionIn(BaseModel):
    occurred_on: Optional[str] = None
    type: Literal["income", "expense"]
    amount: float = Field(..., gt=0)
    note: str = ""
    payment_source: Literal["own", "family_card"] = "own"


# ---------- App ----------
app = FastAPI(title="财富自由指南灯", docs_url="/api/docs")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


@app.get("/api/state")
def get_state():
    with db() as conn:
        s = get_settings(conn)
        stats = compute_stats(conn)
        txs = conn.execute(
            "SELECT * FROM transactions ORDER BY occurred_on DESC, id DESC LIMIT 50"
        ).fetchall()
        return {
            "settings": s,
            "stats": stats,
            "transactions": [dict(t) for t in txs],
        }


@app.post("/api/settings")
def set_settings(body: SettingsIn):
    date.fromisoformat(body.birth_date)  # validate
    now = datetime.now().isoformat()
    with db() as conn:
        cash_assets = body.cash_assets if body.cash_assets > 0 else body.initial_assets
        total_assets = cash_assets + body.noncash_assets
        conn.execute(
            """INSERT INTO settings (
                 id, birth_date, target_age, currency, show_past,
                 use_initial_assets, initial_assets, cash_assets, noncash_assets,
                 family_card_enabled, family_card_limit,
                 tracking_days_override, avg_daily_expense_override, created_at
               )
               VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 birth_date                  = excluded.birth_date,
                 target_age                  = excluded.target_age,
                 currency                    = excluded.currency,
                 show_past                   = excluded.show_past,
                 use_initial_assets          = excluded.use_initial_assets,
                 initial_assets              = excluded.initial_assets,
                 cash_assets                 = excluded.cash_assets,
                 noncash_assets              = excluded.noncash_assets,
                 family_card_enabled         = excluded.family_card_enabled,
                 family_card_limit           = excluded.family_card_limit,
                 tracking_days_override      = excluded.tracking_days_override,
                 avg_daily_expense_override  = excluded.avg_daily_expense_override""",
            (body.birth_date, body.target_age, body.currency,
             int(body.show_past), int(body.use_initial_assets), float(total_assets),
             float(cash_assets), float(body.noncash_assets),
             int(body.family_card_enabled), float(body.family_card_limit),
             int(body.tracking_days_override), float(body.avg_daily_expense_override), now),
        )
        return {"settings": get_settings(conn), "stats": compute_stats(conn)}


@app.post("/api/transactions")
def add_transaction(body: TransactionIn):
    with db() as conn:
        before = compute_stats(conn)
        when = body.occurred_on or date.today().isoformat()
        date.fromisoformat(when)
        payment_source = body.payment_source if body.type == "expense" else "own"
        cur = conn.execute(
            """INSERT INTO transactions (occurred_on, type, amount, note, payment_source, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (when, body.type, body.amount, body.note, payment_source, datetime.now().isoformat()),
        )
        tx_id = cur.lastrowid
        if body.type == "income":
            adjust_cash_assets(conn, float(body.amount))
        after = compute_stats(conn)
        delta = after["lit_count"] - before["lit_count"]
        animation = "light_up" if delta > 0 else ("extinguish" if delta < 0 else "none")
        tx = dict(conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone())
        return {
            "transaction": tx,
            "settings": get_settings(conn),
            "stats": after,
            "lit_before": before["lit_count"],
            "lit_after": after["lit_count"],
            "delta": delta,
            "animation": animation,
        }


@app.delete("/api/transactions/{tx_id}")
def delete_transaction(tx_id: int):
    with db() as conn:
        tx_before = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if not tx_before:
            raise HTTPException(404, "transaction not found")
        before = compute_stats(conn)
        conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        if tx_before["type"] == "income":
            adjust_cash_assets(conn, -float(tx_before["amount"]))
        after = compute_stats(conn)
        delta = after["lit_count"] - before["lit_count"]
        animation = "light_up" if delta > 0 else ("extinguish" if delta < 0 else "none")
        return {
            "deleted": tx_id,
            "settings": get_settings(conn),
            "stats": after,
            "lit_before": before["lit_count"],
            "lit_after": after["lit_count"],
            "delta": delta,
            "animation": animation,
        }


@app.get("/api/transactions")
def list_transactions(limit: int = 200, offset: int = 0):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM transactions ORDER BY occurred_on DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return {"transactions": [dict(r) for r in rows]}


# ---------- Static ----------
@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


app.mount("/", StaticFiles(directory=str(FRONTEND), html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8766)
