"""河段水质报告 · 浓度汇总 API。

业务规则
--------
- 只处理同一指标（analyte）、同一单位（unit）的读数。
- 样组按唯一编号登记后固定：提交读数总和、独立测量方差之和、
  各空白样的使用次数。每次测量只用一份空白样，
  因此空白样使用次数之和 = 测量总数。
- 空白样的扣减值与方差可另行登记、更正。
- 留样复测可能分几组完成，后续报告要用复测值：可登记样组替代
  （一个原样组号 + 一组复测样组号）。样组须已登记且指标、单位一致，
  复测组测量次数之和须等于原组。每个原组只登记一套替代，
  每个复测组只归入一笔替代，复测组也可再由其他组替代（形成替代链）。
  并发登记同样防止成环与归属冲突；任一校验失败，整笔登记不生效。
- 新汇总可凭样组号、已有汇总号或两者组合生成。直接选的样组和从旧汇总
  展开的样组都沿替代关系找到最终采用的组，重叠样组只计一次。
  引用旧汇总时展开为其样组集合，按**当前**空白样数据重算。
- 每份汇总的样组、输入组→采用组对应关系和结果取自同一份已生效的
  替代状态（同一读快照）；核算期间不持锁，新的替代登记可完成并生效，
  登记成功后发起的汇总即纳入该笔替代。
- 校正均值 = (读数总和 − Σ 空白扣减值 × 该空白总使用次数) / 测量总数
- 标准误   = sqrt(Σ 空白方差 × 该空白总使用次数² + 独立测量方差之和) / 测量总数
- 查询旧汇总时返回生成时记录的核算结果、各输入组实际采用的样组，
  以及当时采用的空白样数据（快照）。
- 资料缺失（样组号 / 汇总号 / 空白样）时列出所缺编号，本次不生成汇总。
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field, PositiveInt, model_validator

from .db import connect, init_db


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 请求模型

class GroupCreate(BaseModel):
    """样组登记（登记后固定，不可修改）。"""

    group_id: str = Field(min_length=1, description="样组唯一编号")
    analyte: str = Field(min_length=1, description="指标，如 lead")
    unit: str = Field(min_length=1, description="单位，如 ug/L")
    reading_sum: float = Field(description="读数总和")
    variance_sum: float = Field(ge=0, description="独立测量方差之和")
    blank_usages: dict[str, PositiveInt] = Field(
        min_length=1, description="各空白样的使用次数：{空白样编号: 次数}"
    )


class BlankCreate(BaseModel):
    """空白样登记。"""

    blank_id: str = Field(min_length=1, description="空白样唯一编号")
    deduction: float = Field(description="扣减值")
    variance: float = Field(ge=0, description="方差")


class BlankUpdate(BaseModel):
    """空白样更正（扣减值与方差整体替换）。"""

    deduction: float = Field(description="扣减值")
    variance: float = Field(ge=0, description="方差")


class SummaryRequest(BaseModel):
    """生成汇总：凭样组号、已有汇总号或两者组合。"""

    group_ids: list[str] = Field(default_factory=list, description="样组编号列表")
    summary_ids: list[int] = Field(default_factory=list, description="已有汇总号列表")

    @model_validator(mode="after")
    def _need_at_least_one_input(self) -> "SummaryRequest":
        if not self.group_ids and not self.summary_ids:
            raise ValueError("group_ids 与 summary_ids 至少提供一项")
        return self


class ReplacementCreate(BaseModel):
    """样组替代登记：一个原样组号 + 一组复测样组号。

    - 全部样组须已登记，且指标、单位一致；
    - 复测组测量次数之和须等于原组测量次数；
    - 每个原组只登记一套替代，每个复测组只归入一笔替代；
    - 复测组可再由其他组替代，但不得成环；
    - 任一校验失败，整笔登记不生效。
    """

    original_group_id: str = Field(min_length=1, description="原样组编号")
    replacement_group_ids: list[str] = Field(
        min_length=1, description="复测样组编号列表（至少一个）"
    )


# ---------------------------------------------------------------- 应用初始化

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="浓度汇总 API",
    version="1.1.0",
    description="河段水质报告浓度汇总：样组登记、空白样登记/更正、样组替代登记、"
    "汇总生成与查询。",
    lifespan=lifespan,
)


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


Db = Annotated[sqlite3.Connection, Depends(get_db)]


# ---------------------------------------------------------------- 读取辅助

def group_payload(db: sqlite3.Connection, group_id: str) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT * FROM sample_groups WHERE group_id = ?", (group_id,)
    ).fetchone()
    if row is None:
        return None
    usages = db.execute(
        "SELECT blank_id, usage_count FROM group_blank_usages "
        "WHERE group_id = ? ORDER BY blank_id",
        (group_id,),
    ).fetchall()
    return {
        "group_id": row["group_id"],
        "analyte": row["analyte"],
        "unit": row["unit"],
        "reading_sum": row["reading_sum"],
        "variance_sum": row["variance_sum"],
        "blank_usages": {r["blank_id"]: r["usage_count"] for r in usages},
        "measurement_count": sum(r["usage_count"] for r in usages),
        "created_at": row["created_at"],
    }


def blank_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "blank_id": row["blank_id"],
        "deduction": row["deduction"],
        "variance": row["variance"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def summary_payload(db: sqlite3.Connection, summary_id: int) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT * FROM summaries WHERE summary_id = ?", (summary_id,)
    ).fetchone()
    if row is None:
        return None
    group_ids = [
        r["group_id"]
        for r in db.execute(
            "SELECT group_id FROM summary_groups WHERE summary_id = ? ORDER BY group_id",
            (summary_id,),
        )
    ]
    blanks = [
        {
            "blank_id": r["blank_id"],
            "usage_count": r["usage_count"],
            "deduction": r["deduction"],
            "variance": r["variance"],
        }
        for r in db.execute(
            "SELECT blank_id, usage_count, deduction, variance "
            "FROM summary_blanks WHERE summary_id = ? ORDER BY blank_id",
            (summary_id,),
        )
    ]
    # 生成时记录的各输入组（直接选的 + 旧汇总展开的）实际采用的样组
    resolutions: dict[str, list[str]] = {}
    for r in db.execute(
        "SELECT input_group_id, adopted_group_id FROM summary_resolutions "
        "WHERE summary_id = ? ORDER BY input_group_id, adopted_group_id",
        (summary_id,),
    ):
        resolutions.setdefault(r["input_group_id"], []).append(r["adopted_group_id"])
    return {
        "summary_id": row["summary_id"],
        "analyte": row["analyte"],
        "unit": row["unit"],
        "group_ids": group_ids,
        "source_group_ids": json.loads(row["source_group_ids"]),
        "source_summary_ids": json.loads(row["source_summary_ids"]),
        "resolutions": resolutions,
        "total_measurements": row["total_measurements"],
        "reading_sum": row["reading_sum"],
        "variance_sum": row["variance_sum"],
        "blank_deduction_total": row["blank_deduction_total"],
        "corrected_mean": row["corrected_mean"],
        "standard_error": row["standard_error"],
        # 生成该汇总时采用的空白样数据（快照，不随后续更正改变）
        "blanks": blanks,
        "created_at": row["created_at"],
    }


def missing_data_error(
    message: str = "资料缺失，本次不生成汇总。", **missing: list
) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "error": "missing_data",
            "message": message,
            "missing": {k: v for k, v in missing.items() if v},
        },
    )


# ---------------------------------------------------------------- 替代关系辅助

def load_replacement_map(db: sqlite3.Connection) -> dict[str, list[str]]:
    """当前已生效的全部替代关系：{原样组号: [复测样组号, ...]}（按编号排序）。"""
    rows = db.execute(
        "SELECT r.original_group_id AS orig, g.group_id AS repl "
        "FROM replacements r "
        "JOIN replacement_groups g ON g.replacement_id = r.replacement_id "
        "ORDER BY r.original_group_id, g.group_id"
    ).fetchall()
    repl_map: dict[str, list[str]] = {}
    for r in rows:
        repl_map.setdefault(r["orig"], []).append(r["repl"])
    return repl_map


def reachable_groups(repl_map: dict[str, list[str]], start: str) -> set[str]:
    """从 start 沿替代关系可达的全部样组（含 start 自身）。"""
    seen: set[str] = set()
    stack = [start]
    while stack:
        g = stack.pop()
        if g in seen:
            continue
        seen.add(g)
        stack.extend(repl_map.get(g, ()))
    return seen


def resolve_final_groups(repl_map: dict[str, list[str]], start: str) -> list[str]:
    """沿替代关系找到最终采用的样组（自身无替代登记的叶子组），按编号排序。"""
    leaves: set[str] = set()
    stack = [start]
    seen: set[str] = set()
    while stack:
        g = stack.pop()
        if g in seen:
            continue
        seen.add(g)
        children = repl_map.get(g)
        if children:
            stack.extend(children)
        else:
            leaves.add(g)
    return sorted(leaves)


def replacement_payload(
    db: sqlite3.Connection, replacement_id: int
) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT * FROM replacements WHERE replacement_id = ?", (replacement_id,)
    ).fetchone()
    if row is None:
        return None
    group_ids = [
        r["group_id"]
        for r in db.execute(
            "SELECT group_id FROM replacement_groups "
            "WHERE replacement_id = ? ORDER BY group_id",
            (replacement_id,),
        )
    ]
    original = group_payload(db, row["original_group_id"])
    return {
        "replacement_id": row["replacement_id"],
        "original_group_id": row["original_group_id"],
        "replacement_group_ids": group_ids,
        "analyte": original["analyte"],
        "unit": original["unit"],
        "measurement_count": original["measurement_count"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------- 基础接口

@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", tags=["meta"])
def root() -> dict[str, str]:
    return {"service": "浓度汇总 API", "docs": "/docs", "health": "/health"}


# ---------------------------------------------------------------- 样组

@app.post("/groups", status_code=201, tags=["groups"], summary="登记样组（登记后固定）")
def create_group(body: GroupCreate, db: Db) -> dict[str, Any]:
    exists = db.execute(
        "SELECT 1 FROM sample_groups WHERE group_id = ?", (body.group_id,)
    ).fetchone()
    if exists:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "group_exists",
                "message": f"样组 {body.group_id} 已登记；样组登记后固定，不可修改。",
            },
        )
    with db:
        db.execute(
            "INSERT INTO sample_groups "
            "(group_id, analyte, unit, reading_sum, variance_sum, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (body.group_id, body.analyte, body.unit,
             body.reading_sum, body.variance_sum, utcnow()),
        )
        db.executemany(
            "INSERT INTO group_blank_usages (group_id, blank_id, usage_count) "
            "VALUES (?, ?, ?)",
            [(body.group_id, b, c) for b, c in sorted(body.blank_usages.items())],
        )
    return group_payload(db, body.group_id)


@app.get("/groups/{group_id}", tags=["groups"], summary="查询样组")
def get_group(group_id: str, db: Db) -> dict[str, Any]:
    payload = group_payload(db, group_id)
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "group_not_found", "message": f"样组 {group_id} 不存在。"},
        )
    return payload


@app.get("/groups", tags=["groups"], summary="列出全部样组")
def list_groups(db: Db) -> list[dict[str, Any]]:
    ids = [
        r["group_id"]
        for r in db.execute("SELECT group_id FROM sample_groups ORDER BY group_id")
    ]
    return [group_payload(db, g) for g in ids]


# ---------------------------------------------------------------- 空白样

@app.post("/blanks", status_code=201, tags=["blanks"], summary="登记空白样")
def create_blank(body: BlankCreate, db: Db) -> dict[str, Any]:
    exists = db.execute(
        "SELECT 1 FROM blanks WHERE blank_id = ?", (body.blank_id,)
    ).fetchone()
    if exists:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "blank_exists",
                "message": f"空白样 {body.blank_id} 已登记；如需更正请使用 PUT /blanks/{body.blank_id}。",
            },
        )
    now = utcnow()
    with db:
        db.execute(
            "INSERT INTO blanks (blank_id, deduction, variance, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (body.blank_id, body.deduction, body.variance, now, now),
        )
    row = db.execute("SELECT * FROM blanks WHERE blank_id = ?", (body.blank_id,)).fetchone()
    return blank_payload(row)


@app.put("/blanks/{blank_id}", tags=["blanks"], summary="更正空白样的扣减值与方差")
def update_blank(blank_id: str, body: BlankUpdate, db: Db) -> dict[str, Any]:
    row = db.execute("SELECT * FROM blanks WHERE blank_id = ?", (blank_id,)).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "blank_not_found", "message": f"空白样 {blank_id} 尚未登记。"},
        )
    with db:
        db.execute(
            "UPDATE blanks SET deduction = ?, variance = ?, updated_at = ? "
            "WHERE blank_id = ?",
            (body.deduction, body.variance, utcnow(), blank_id),
        )
    row = db.execute("SELECT * FROM blanks WHERE blank_id = ?", (blank_id,)).fetchone()
    return blank_payload(row)


@app.get("/blanks/{blank_id}", tags=["blanks"], summary="查询空白样当前数据")
def get_blank(blank_id: str, db: Db) -> dict[str, Any]:
    row = db.execute("SELECT * FROM blanks WHERE blank_id = ?", (blank_id,)).fetchone()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "blank_not_found", "message": f"空白样 {blank_id} 尚未登记。"},
        )
    return blank_payload(row)


@app.get("/blanks", tags=["blanks"], summary="列出全部空白样")
def list_blanks(db: Db) -> list[dict[str, Any]]:
    rows = db.execute("SELECT * FROM blanks ORDER BY blank_id").fetchall()
    return [blank_payload(r) for r in rows]


# ---------------------------------------------------------------- 样组替代

@app.post(
    "/replacements",
    status_code=201,
    tags=["replacements"],
    summary="登记样组替代（原组 → 一组复测组，整笔生效或整笔不生效）",
)
def create_replacement(body: ReplacementCreate, db: Db) -> dict[str, Any]:
    """登记一笔样组替代：原样组今后由这组复测样组替代。

    校验（任一失败则整笔不生效）：
    - 原组与复测组均已登记（404 列出所缺编号）；
    - 指标、单位一致（409）；
    - 复测组测量次数之和等于原组测量次数（409）；
    - 每个原组只登记一套替代（409）；每个复测组只归入一笔替代（409）；
    - 不得形成替代环（409）。

    整个校验与写入在 BEGIN IMMEDIATE 事务内完成：并发登记被串行化，
    后到者基于先到者已提交的状态判定，归属冲突与成环同样被拦截。
    """
    original = body.original_group_id
    replacements = sorted(set(body.replacement_group_ids))
    involved = list(dict.fromkeys([original, *replacements]))

    db.execute("BEGIN IMMEDIATE")
    try:
        # 1) 样组须已登记
        payloads: dict[str, dict[str, Any]] = {}
        missing_group_ids: list[str] = []
        for g in involved:
            payload = group_payload(db, g)
            if payload is None:
                missing_group_ids.append(g)
            else:
                payloads[g] = payload
        if missing_group_ids:
            raise missing_data_error(
                "资料缺失，本次不登记替代。", group_ids=missing_group_ids
            )

        # 2) 每个原组只登记一套替代
        existing = db.execute(
            "SELECT replacement_id FROM replacements WHERE original_group_id = ?",
            (original,),
        ).fetchone()
        if existing:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "original_already_replaced",
                    "message": f"原样组 {original} 已登记替代 "
                    f"{existing['replacement_id']}；每个原组只登记一套替代。",
                    "replacement_id": existing["replacement_id"],
                },
            )

        # 3) 每个复测组只归入一笔替代
        marks = ",".join("?" for _ in replacements)
        used = db.execute(
            f"SELECT group_id, replacement_id FROM replacement_groups "
            f"WHERE group_id IN ({marks}) ORDER BY group_id",
            replacements,
        ).fetchall()
        if used:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "replacement_group_already_used",
                    "message": "复测组已归入其他替代；每个复测组只归入一笔替代。",
                    "conflicts": [
                        {"group_id": r["group_id"], "replacement_id": r["replacement_id"]}
                        for r in used
                    ],
                },
            )

        # 4) 不得成环：原组不得出现在任一复测组的替代链下游（含复测组自身）
        repl_map = load_replacement_map(db)
        for r in replacements:
            if original in reachable_groups(repl_map, r):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "replacement_cycle",
                        "message": f"登记后原组 {original} 会出现在复测组 {r} "
                        "的替代链下游，形成替代环。",
                        "original_group_id": original,
                        "via_group_id": r,
                    },
                )

        # 5) 指标、单位一致
        combos: dict[tuple[str, str], list[str]] = {}
        for g in involved:
            p = payloads[g]
            combos.setdefault((p["analyte"], p["unit"]), []).append(g)
        if len(combos) > 1:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "inconsistent_analyte_or_unit",
                    "message": "原组与复测组的指标、单位须一致。",
                    "combinations": [
                        {"analyte": a, "unit": u, "group_ids": ids}
                        for (a, u), ids in sorted(combos.items())
                    ],
                },
            )

        # 6) 复测组测量次数之和须等于原组测量次数
        expected = payloads[original]["measurement_count"]
        actual = sum(payloads[r]["measurement_count"] for r in replacements)
        if actual != expected:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "measurement_count_mismatch",
                    "message": f"复测组测量次数之和 {actual} 不等于原组测量次数 {expected}。",
                    "expected": expected,
                    "actual": actual,
                },
            )

        # 7) 整笔写入
        cur = db.execute(
            "INSERT INTO replacements (original_group_id, created_at) VALUES (?, ?)",
            (original, utcnow()),
        )
        replacement_id = cur.lastrowid
        db.executemany(
            "INSERT INTO replacement_groups (replacement_id, group_id) VALUES (?, ?)",
            [(replacement_id, g) for g in replacements],
        )
        db.commit()
    except BaseException:
        db.rollback()  # 失败时整笔不生效
        raise
    return replacement_payload(db, replacement_id)


@app.get("/replacements/{replacement_id}", tags=["replacements"], summary="查询替代登记")
def get_replacement(replacement_id: int, db: Db) -> dict[str, Any]:
    payload = replacement_payload(db, replacement_id)
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "replacement_not_found",
                "message": f"替代登记 {replacement_id} 不存在。",
            },
        )
    return payload


@app.get("/replacements", tags=["replacements"], summary="列出全部替代登记")
def list_replacements(db: Db) -> list[dict[str, Any]]:
    ids = [
        r["replacement_id"]
        for r in db.execute(
            "SELECT replacement_id FROM replacements ORDER BY replacement_id"
        )
    ]
    return [replacement_payload(db, r) for r in ids]


# ---------------------------------------------------------------- 汇总

@app.post("/summaries", status_code=201, tags=["summaries"], summary="生成新汇总")
def create_summary(body: SummaryRequest, db: Db) -> dict[str, Any]:
    """凭样组号、已有汇总号或两者组合生成汇总。

    - 直接选的样组和从旧汇总展开的样组，都沿替代关系找到最终采用的组，
      重叠样组只计一次；
    - 引用旧汇总时展开为其样组集合，按**当前**空白样数据重算；
    - 每份汇总的样组、输入组→采用组对应关系和结果，取自同一份已生效的
      替代状态（读取阶段在同一事务快照内完成）；核算阶段不持有数据库锁，
      期间新的替代登记可完成并生效；登记成功后发起的汇总即纳入该笔替代；
    - 资料缺失时返回所缺编号（404），本次不生成汇总；
    - 指标 / 单位不一致时返回 409。
    """
    summary_ids = list(dict.fromkeys(body.summary_ids))
    direct_group_ids = list(dict.fromkeys(body.group_ids))

    # ---- 读取阶段：同一事务内取同一份已生效状态（WAL 读快照，不阻塞并发写入）----
    db.execute("BEGIN")
    try:
        # 1) 校验已有汇总号
        missing_summary_ids = [
            s for s in summary_ids
            if not db.execute(
                "SELECT 1 FROM summaries WHERE summary_id = ?", (s,)
            ).fetchone()
        ]

        # 2) 校验直接给出的样组号
        missing_group_ids = [
            g for g in direct_group_ids
            if not db.execute(
                "SELECT 1 FROM sample_groups WHERE group_id = ?", (g,)
            ).fetchone()
        ]

        if missing_summary_ids or missing_group_ids:
            raise missing_data_error(
                summary_ids=missing_summary_ids, group_ids=missing_group_ids
            )

        # 3) 展开旧汇总为其样组集合，与直接样组合并为输入组集合
        input_group_ids: set[str] = set(direct_group_ids)
        for sid in summary_ids:
            rows = db.execute(
                "SELECT group_id FROM summary_groups WHERE summary_id = ?", (sid,)
            ).fetchall()
            input_group_ids.update(r["group_id"] for r in rows)

        # 4) 每个输入组沿替代关系解析到最终采用的组；并集去重 —— 重叠只计一次
        repl_map = load_replacement_map(db)
        resolutions = {
            g: resolve_final_groups(repl_map, g) for g in sorted(input_group_ids)
        }
        group_ids = sorted({a for adopted in resolutions.values() for a in adopted})
        groups = [group_payload(db, g) for g in group_ids]

        # 5) 只处理同一指标、同一单位的读数
        combos: dict[tuple[str, str], list[str]] = {}
        for g in groups:
            combos.setdefault((g["analyte"], g["unit"]), []).append(g["group_id"])
        if len(combos) > 1:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "inconsistent_analyte_or_unit",
                    "message": "只能汇总同一指标、同一单位的读数。",
                    "combinations": [
                        {"analyte": a, "unit": u, "group_ids": ids}
                        for (a, u), ids in sorted(combos.items())
                    ],
                },
            )
        (analyte, unit), _ = next(iter(combos.items()))

        # 6) 汇总各空白样的总使用次数
        usage: dict[str, int] = {}
        for g in groups:
            for b, c in g["blank_usages"].items():
                usage[b] = usage.get(b, 0) + c

        # 7) 取当前空白样资料；缺失则列出所缺编号，本次不生成汇总
        blanks: dict[str, sqlite3.Row] = {}
        missing_blank_ids: list[str] = []
        for b in sorted(usage):
            row = db.execute(
                "SELECT blank_id, deduction, variance FROM blanks WHERE blank_id = ?",
                (b,),
            ).fetchone()
            if row is None:
                missing_blank_ids.append(b)
            else:
                blanks[b] = row
        if missing_blank_ids:
            raise missing_data_error(blank_ids=missing_blank_ids)
        db.commit()
    except BaseException:
        db.rollback()
        raise

    # ---- 核算阶段：不持有任何数据库锁，新的替代登记可并发完成并生效 ----
    reading_sum = math.fsum(g["reading_sum"] for g in groups)
    variance_sum = math.fsum(g["variance_sum"] for g in groups)
    total_measurements = sum(usage.values())  # 每次测量只用一份空白样
    if total_measurements <= 0:
        raise HTTPException(
            status_code=422,
            detail={"error": "no_measurements", "message": "测量总数为零，无法汇总。"},
        )
    blank_deduction_total = math.fsum(
        blanks[b]["deduction"] * n for b, n in usage.items()
    )
    corrected_mean = (reading_sum - blank_deduction_total) / total_measurements
    total_variance = variance_sum + math.fsum(
        blanks[b]["variance"] * n * n for b, n in usage.items()
    )
    standard_error = math.sqrt(total_variance) / total_measurements

    # ---- 写入阶段：汇总结果、最终采用的样组、空白样快照、输入组对应关系 ----
    with db:
        cur = db.execute(
            "INSERT INTO summaries "
            "(analyte, unit, total_measurements, reading_sum, variance_sum, "
            " blank_deduction_total, corrected_mean, standard_error, "
            " source_group_ids, source_summary_ids, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                analyte, unit, total_measurements, reading_sum, variance_sum,
                blank_deduction_total, corrected_mean, standard_error,
                json.dumps(direct_group_ids), json.dumps(summary_ids), utcnow(),
            ),
        )
        summary_id = cur.lastrowid
        db.executemany(
            "INSERT INTO summary_groups (summary_id, group_id) VALUES (?, ?)",
            [(summary_id, g) for g in group_ids],
        )
        db.executemany(
            "INSERT INTO summary_blanks "
            "(summary_id, blank_id, usage_count, deduction, variance) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (summary_id, b, usage[b], blanks[b]["deduction"], blanks[b]["variance"])
                for b in sorted(usage)
            ],
        )
        db.executemany(
            "INSERT INTO summary_resolutions "
            "(summary_id, input_group_id, adopted_group_id) VALUES (?, ?, ?)",
            [
                (summary_id, g, a)
                for g, adopted in resolutions.items()
                for a in adopted
            ],
        )
    return summary_payload(db, summary_id)


@app.get("/summaries/{summary_id}", tags=["summaries"], summary="查询旧汇总（原结果与当时空白样数据）")
def get_summary(summary_id: int, db: Db) -> dict[str, Any]:
    payload = summary_payload(db, summary_id)
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "summary_not_found", "message": f"汇总 {summary_id} 不存在。"},
        )
    return payload


@app.get("/summaries", tags=["summaries"], summary="列出全部汇总")
def list_summaries(db: Db) -> list[dict[str, Any]]:
    ids = [
        r["summary_id"]
        for r in db.execute("SELECT summary_id FROM summaries ORDER BY summary_id")
    ]
    return [summary_payload(db, s) for s in ids]
