"""样组替代登记与汇总解析的端到端测试。

可用 pytest 运行，也可直接执行：python3 tests/test_replacements.py

覆盖：
- 替代登记校验：样组须已登记、指标/单位一致、复测组测量次数之和等于原组、
  每个原组只一套替代、每个复测组只归入一笔替代、防成环、失败整笔不生效；
- 替代链：复测组可再由其他组替代；
- 汇总解析：直接选的样组和从旧汇总展开的样组都沿替代关系找到最终采用的组，
  重叠只算一次；详情按生成时记录返回各输入组实际采用的样组；
- 并发登记：归属冲突与成环同样被拦截；
- 核算期间新的替代登记可完成并生效，登记成功后发起的汇总即纳入该笔替代。

与 tests/test_api.py 共用应用进程；run() 开始时先重置数据库，
因此与 test_api 以任意顺序组合运行互不影响。
"""
import math
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# 必须在导入应用之前指定独立数据库（若应用已被其他测试导入则共用其库，
# run() 开头的 reset_db() 保证本文件在干净状态下运行）
_fd, _db_path = tempfile.mkstemp(suffix=".db")
os.close(_fd)
os.remove(_db_path)
os.environ["DB_PATH"] = _db_path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect, init_db  # noqa: E402
from app.main import app  # noqa: E402

init_db()
client = TestClient(app)

TABLES = (
    "summary_resolutions", "summary_blanks", "summary_groups", "summaries",
    "replacement_groups", "replacements",
    "group_blank_usages", "sample_groups", "blanks",
)


def reset_db():
    with connect() as conn:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")


def check(cond, msg):
    assert cond, msg


def approx(a, b, tol=1e-9):
    return math.isclose(a, b, rel_tol=tol, abs_tol=tol)


def register_group(group_id, reading_sum, variance_sum, usages,
                   analyte="lead", unit="ug/L"):
    r = client.post("/groups", json={
        "group_id": group_id, "analyte": analyte, "unit": unit,
        "reading_sum": reading_sum, "variance_sum": variance_sum,
        "blank_usages": usages,
    })
    check(r.status_code == 201, f"register {group_id}: {r.text}")


def run():
    reset_db()

    # ---- 基础数据 ----
    r = client.post("/blanks", json={"blank_id": "RB1", "deduction": 2.0, "variance": 0.04})
    check(r.status_code == 201, f"register RB1: {r.text}")
    r = client.post("/blanks", json={"blank_id": "RB2", "deduction": 1.0, "variance": 0.09})
    check(r.status_code == 201, f"register RB2: {r.text}")

    register_group("RG1", 100.0, 5.0, {"RB1": 10})          # 10 次
    register_group("RG2", 60.0, 3.0, {"RB1": 6})            # 6 次
    register_group("RG3", 40.0, 2.0, {"RB2": 4})            # 4 次
    register_group("RG4", 66.0, 3.3, {"RB1": 6})            # 6 次
    register_group("RG5", 25.0, 1.0, {"RB1": 5})            # 5 次
    register_group("RG6", 1.0, 0.1, {"RB1": 6}, unit="mg/L")  # 单位不同
    register_group("RG7", 12.0, 0.6, {"RB1": 6})            # 6 次
    register_group("RG8", 12.0, 0.6, {"RB1": 6})            # 6 次
    register_group("RG9", 12.0, 0.6, {"RB1": 6})            # 6 次

    # ---- 替代登记前的汇总 S0 = RG1 + RG5（恒等对应关系）----
    # N=15, 读数和=125, 扣减=2*15=30, 均值=95/15, V=0.04*15^2+6=15
    r = client.post("/summaries", json={"group_ids": ["RG1", "RG5"]})
    check(r.status_code == 201, f"create S0: {r.text}")
    s0 = r.json()
    check(s0["summary_id"] == 1, "S0 id")
    check(s0["group_ids"] == ["RG1", "RG5"], "S0 groups")
    check(s0["resolutions"] == {"RG1": ["RG1"], "RG5": ["RG5"]},
          "S0 identity resolutions")
    check(approx(s0["corrected_mean"], 95.0 / 15), "S0 mean")
    check(approx(s0["standard_error"], math.sqrt(15.0) / 15), "S0 SE")

    # ================= 替代登记校验 =================

    # ---- 登记替代 1：RG1 -> {RG2, RG3}（6+4=10，整笔生效）----
    r = client.post("/replacements", json={
        "original_group_id": "RG1", "replacement_group_ids": ["RG2", "RG3"],
    })
    check(r.status_code == 201, f"register rep1: {r.text}")
    rep1 = r.json()
    check(rep1["replacement_id"] == 1, "rep1 id")
    check(rep1["original_group_id"] == "RG1", "rep1 original")
    check(rep1["replacement_group_ids"] == ["RG2", "RG3"], "rep1 replacements")
    check(rep1["analyte"] == "lead" and rep1["unit"] == "ug/L", "rep1 analyte/unit")
    check(rep1["measurement_count"] == 10, "rep1 measurement_count")

    # ---- 登记成功后发起的汇总即纳入该笔替代：S1 = RG1 -> {RG2, RG3} ----
    # N=10, 读数和=100, 扣减=2*6+1*4=16, 均值=8.4
    # V=0.04*6^2+0.09*4^2+5=7.88
    r = client.post("/summaries", json={"group_ids": ["RG1"]})
    check(r.status_code == 201, f"create S1: {r.text}")
    s1 = r.json()
    check(s1["group_ids"] == ["RG2", "RG3"], "S1 adopted groups")
    check(s1["source_group_ids"] == ["RG1"], "S1 source groups")
    check(s1["resolutions"] == {"RG1": ["RG2", "RG3"]}, "S1 resolutions")
    check(s1["total_measurements"] == 10, "S1 N")
    check(approx(s1["corrected_mean"], 8.4), "S1 mean")
    check(approx(s1["standard_error"], math.sqrt(7.88) / 10), "S1 SE")

    # ---- 从旧汇总展开的样组也沿替代关系解析：S1b = expand(S0) ----
    # S0 收录 {RG1, RG5} -> {RG2, RG3, RG5}
    # N=15, 读数和=125, 扣减=2*11+1*4=26, 均值=99/15=6.6
    # V=0.04*11^2+0.09*4^2+6=12.28
    r = client.post("/summaries", json={"summary_ids": [s0["summary_id"]]})
    check(r.status_code == 201, f"create S1b: {r.text}")
    s1b = r.json()
    check(s1b["group_ids"] == ["RG2", "RG3", "RG5"], "S1b adopted groups")
    check(s1b["resolutions"] == {"RG1": ["RG2", "RG3"], "RG5": ["RG5"]},
          "S1b resolutions")
    check(approx(s1b["corrected_mean"], 6.6), "S1b mean")
    check(approx(s1b["standard_error"], math.sqrt(12.28) / 15), "S1b SE")

    # ---- 复测组可再由其他组替代：RG2 -> {RG4}（6=6）----
    r = client.post("/replacements", json={
        "original_group_id": "RG2", "replacement_group_ids": ["RG4"],
    })
    check(r.status_code == 201, f"register rep2: {r.text}")
    check(r.json()["replacement_id"] == 2, "rep2 id")

    # ---- 沿替代链解析到最终采用的组：S2 = RG1 -> {RG3, RG4} ----
    # N=10, 读数和=106, 扣减=16, 均值=9.0, V=1.44+1.44+5.3=8.18
    r = client.post("/summaries", json={"group_ids": ["RG1"]})
    check(r.status_code == 201, f"create S2: {r.text}")
    s2 = r.json()
    check(s2["group_ids"] == ["RG3", "RG4"], "S2 adopted groups")
    check(s2["resolutions"] == {"RG1": ["RG3", "RG4"]}, "S2 resolutions")
    check(approx(s2["corrected_mean"], 9.0), "S2 mean")
    check(approx(s2["standard_error"], math.sqrt(8.18) / 10), "S2 SE")

    # ---- 重叠只算一次：S3 = RG1 + RG2 -> {RG3, RG4}（RG4 不重复计）----
    r = client.post("/summaries", json={"group_ids": ["RG1", "RG2"]})
    check(r.status_code == 201, f"create S3: {r.text}")
    s3 = r.json()
    check(s3["group_ids"] == ["RG3", "RG4"], "S3 overlap deduped")
    check(s3["resolutions"] == {"RG1": ["RG3", "RG4"], "RG2": ["RG4"]},
          "S3 resolutions")
    check(s3["total_measurements"] == 10 and approx(s3["corrected_mean"], 9.0),
          "S3 overlap counted once")

    # ---- 旧汇总展开后再沿当前替代链解析：S4 = expand(S1={RG2,RG3}) ----
    # RG2 -> {RG4}, RG3 未替代 -> {RG3, RG4}，数值同 S2
    r = client.post("/summaries", json={"summary_ids": [s1["summary_id"]]})
    check(r.status_code == 201, f"create S4: {r.text}")
    s4 = r.json()
    check(s4["group_ids"] == ["RG3", "RG4"], "S4 adopted groups")
    check(s4["resolutions"] == {"RG2": ["RG4"], "RG3": ["RG3"]}, "S4 resolutions")
    check(approx(s4["corrected_mean"], 9.0), "S4 mean")

    # ---- 跨两代汇总展开：S5 = expand(S1b={RG2,RG3,RG5}) -> {RG3,RG4,RG5} ----
    # N=15, 读数和=131, 扣减=2*11+1*4=26, 均值=105/15=7.0
    # V=0.04*11^2+0.09*4^2+6.3=12.58
    r = client.post("/summaries", json={"summary_ids": [s1b["summary_id"]]})
    check(r.status_code == 201, f"create S5: {r.text}")
    s5 = r.json()
    check(s5["group_ids"] == ["RG3", "RG4", "RG5"], "S5 adopted groups")
    check(s5["resolutions"] == {"RG2": ["RG4"], "RG3": ["RG3"], "RG5": ["RG5"]},
          "S5 resolutions")
    check(approx(s5["corrected_mean"], 7.0), "S5 mean")
    check(approx(s5["standard_error"], math.sqrt(12.58) / 15), "S5 SE")

    # ---- 直接选替代链中间的组：S6 = RG2 -> {RG4} ----
    # N=6, 读数和=66, 扣减=2*6=12, 均值=9.0, V=0.04*6^2+3.3=4.74
    r = client.post("/summaries", json={"group_ids": ["RG2"]})
    check(r.status_code == 201, f"create S6: {r.text}")
    s6 = r.json()
    check(s6["group_ids"] == ["RG4"] and s6["resolutions"] == {"RG2": ["RG4"]},
          "S6 resolutions")
    check(approx(s6["corrected_mean"], 9.0), "S6 mean")
    check(approx(s6["standard_error"], math.sqrt(4.74) / 6), "S6 SE")

    # ---- 详情按生成时的记录返回：旧汇总不随后续替代登记改变 ----
    r = client.get(f"/summaries/{s0['summary_id']}")
    check(approx(r.json()["corrected_mean"], 95.0 / 15), "S0 keeps original mean")
    check(r.json()["resolutions"] == {"RG1": ["RG1"], "RG5": ["RG5"]},
          "S0 keeps original resolutions")
    r = client.get(f"/summaries/{s1['summary_id']}")
    check(approx(r.json()["corrected_mean"], 8.4), "S1 keeps original mean")
    check(r.json()["group_ids"] == ["RG2", "RG3"], "S1 keeps original groups")
    check(r.json()["resolutions"] == {"RG1": ["RG2", "RG3"]},
          "S1 keeps original resolutions")

    # ================= 替代登记错误与原子性 =================

    # 样组须已登记（404 列出所缺编号）
    r = client.post("/replacements", json={
        "original_group_id": "RGX", "replacement_group_ids": ["RG7"],
    })
    check(r.status_code == 404 and r.json()["detail"]["missing"] == {"group_ids": ["RGX"]},
          "missing original -> 404")
    r = client.post("/replacements", json={
        "original_group_id": "RG5", "replacement_group_ids": ["RG7", "RGX"],
    })
    check(r.status_code == 404 and r.json()["detail"]["missing"] == {"group_ids": ["RGX"]},
          "missing replacement -> 404")

    # 每个原组只登记一套替代
    r = client.post("/replacements", json={
        "original_group_id": "RG1", "replacement_group_ids": ["RG7"],
    })
    check(r.status_code == 409
          and r.json()["detail"]["error"] == "original_already_replaced"
          and r.json()["detail"]["replacement_id"] == 1,
          "original already replaced -> 409")

    # 每个复测组只归入一笔替代
    r = client.post("/replacements", json={
        "original_group_id": "RG8", "replacement_group_ids": ["RG2"],
    })
    detail = r.json()["detail"]
    check(r.status_code == 409 and detail["error"] == "replacement_group_already_used",
          "replacement already used -> 409")
    check(detail["conflicts"] == [{"group_id": "RG2", "replacement_id": 1}],
          "conflict points to owning record")

    # 防成环：链尾 -> 链首 / 链中 / 自身
    r = client.post("/replacements", json={
        "original_group_id": "RG4", "replacement_group_ids": ["RG1"],
    })
    check(r.status_code == 409 and r.json()["detail"]["error"] == "replacement_cycle",
          "tail -> head cycle -> 409")
    r = client.post("/replacements", json={
        "original_group_id": "RG3", "replacement_group_ids": ["RG1"],
    })
    check(r.status_code == 409 and r.json()["detail"]["error"] == "replacement_cycle",
          "mid-chain cycle -> 409")
    r = client.post("/replacements", json={
        "original_group_id": "RG5", "replacement_group_ids": ["RG5"],
    })
    check(r.status_code == 409 and r.json()["detail"]["error"] == "replacement_cycle",
          "self cycle -> 409")

    # 指标、单位一致
    r = client.post("/replacements", json={
        "original_group_id": "RG9", "replacement_group_ids": ["RG6"],
    })
    check(r.status_code == 409
          and r.json()["detail"]["error"] == "inconsistent_analyte_or_unit",
          "unit mismatch -> 409")

    # 复测组测量次数之和须等于原组
    r = client.post("/replacements", json={
        "original_group_id": "RG5", "replacement_group_ids": ["RG7"],
    })
    detail = r.json()["detail"]
    check(r.status_code == 409 and detail["error"] == "measurement_count_mismatch"
          and detail["expected"] == 5 and detail["actual"] == 6,
          "measurement count mismatch -> 409")

    # 入参校验
    r = client.post("/replacements", json={
        "original_group_id": "RG5", "replacement_group_ids": [],
    })
    check(r.status_code == 422, "empty replacement list -> 422")
    r = client.post("/replacements", json={"replacement_group_ids": ["RG7"]})
    check(r.status_code == 422, "missing original -> 422")

    # 失败整笔不生效：以上失败均未留下任何记录
    reps = client.get("/replacements").json()
    check([p["replacement_id"] for p in reps] == [1, 2], "failed attempts left nothing")
    # 失败尝试未占用任何样组：RG8 -> {RG7} 现在可以登记成功
    r = client.post("/replacements", json={
        "original_group_id": "RG8", "replacement_group_ids": ["RG7"],
    })
    check(r.status_code == 201 and r.json()["replacement_id"] == 3,
          "failed attempts consumed nothing")

    # 复测组列表内重复编号按一组处理
    register_group("RGD1", 12.0, 0.6, {"RB1": 6})
    register_group("RGD2", 12.0, 0.6, {"RB1": 6})
    r = client.post("/replacements", json={
        "original_group_id": "RGD1", "replacement_group_ids": ["RGD2", "RGD2"],
    })
    check(r.status_code == 201 and r.json()["replacement_group_ids"] == ["RGD2"],
          "duplicate replacement ids deduped")

    # 查询接口
    check(client.get("/replacements/1").status_code == 200, "get replacement")
    check(client.get("/replacements/999").status_code == 404, "get missing replacement")
    check(len(client.get("/replacements").json()) == 4, "list replacements")

    # ================= 并发登记 =================

    def post_replacement(payload):
        # 每线程独立 TestClient，模拟并发请求
        c = TestClient(app)
        return c.post("/replacements", json=payload)

    def post_summary(payload):
        c = TestClient(app)
        return c.post("/summaries", json=payload)

    # 同一原组并发登记：恰好一笔生效
    register_group("RCA", 12.0, 0.6, {"RB1": 6})
    register_group("RCB", 12.0, 0.6, {"RB1": 6})
    payload = {"original_group_id": "RCA", "replacement_group_ids": ["RCB"]}
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: post_replacement(payload), range(8)))
    ok = [r for r in results if r.status_code == 201]
    check(len(ok) == 1, f"exactly one concurrent registration wins: "
                        f"{[r.status_code for r in results]}")
    check(all(r.status_code == 409 for r in results if r.status_code != 201),
          "losers get 409")
    mine = [p for p in client.get("/replacements").json()
            if p["original_group_id"] == "RCA"]
    check(len(mine) == 1, "exactly one record for RCA")

    # 双向并发登记：不得成环，恰好一个方向生效
    register_group("RCM", 12.0, 0.6, {"RB1": 6})
    register_group("RCN", 12.0, 0.6, {"RB1": 6})
    payloads = ([{"original_group_id": "RCM", "replacement_group_ids": ["RCN"]}] * 4
                + [{"original_group_id": "RCN", "replacement_group_ids": ["RCM"]}] * 4)
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(post_replacement, payloads))
    ok = [r for r in results if r.status_code == 201]
    check(len(ok) == 1, f"exactly one direction wins: "
                        f"{[r.status_code for r in results]}")
    check(all(r.status_code == 409 for r in results if r.status_code != 201),
          "cycle losers get 409")
    # 汇总解析沿唯一方向走到底，不因并发出现环
    winner = ok[0].json()["original_group_id"]
    r = client.post("/summaries", json={"group_ids": [winner]})
    check(r.status_code == 201, f"summary over race winner: {r.text}")
    check(len(r.json()["resolutions"][winner]) == 1, "no cycle after race")

    # 不同原组争抢同一复测组：恰好一笔生效
    for g in ("RCO1", "RCO2", "RCO3", "RCO4", "RCS"):
        register_group(g, 12.0, 0.6, {"RB1": 6})
    payloads = [{"original_group_id": f"RCO{i}", "replacement_group_ids": ["RCS"]}
                for i in range(1, 5)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(post_replacement, payloads))
    ok = [r for r in results if r.status_code == 201]
    check(len(ok) == 1, f"shared replacement claimed once: "
                        f"{[r.status_code for r in results]}")
    check(all(r.json()["detail"]["error"] == "replacement_group_already_used"
              for r in results if r.status_code != 201),
          "shared replacement losers -> already_used")

    # ================= 核算期间替代登记可完成并生效 =================

    # 一个线程沿链逐笔登记替代，其他线程同时不断生成汇总；
    # 每份汇总自身须一致（对应关系、样组、结果取自同一份已生效状态）。
    for i in range(6):
        register_group(f"RCH{i}", 400.0 + 10 * i, 0.5 * i, {"RB1": 4})

    summaries_seen = []
    errors = []

    def register_chain():
        c = TestClient(app)
        for i in range(5):
            r = c.post("/replacements", json={
                "original_group_id": f"RCH{i}",
                "replacement_group_ids": [f"RCH{i+1}"],
            })
            if r.status_code != 201:
                errors.append(f"chain link {i}: {r.status_code} {r.text}")
                return
            time.sleep(0.02)

    def summarize_loop():
        c = TestClient(app)
        for _ in range(15):
            r = c.post("/summaries", json={"group_ids": ["RCH0"]})
            if r.status_code != 201:
                errors.append(f"summary: {r.status_code} {r.text}")
                return
            summaries_seen.append(r.json())

    threads = [threading.Thread(target=register_chain)]
    threads += [threading.Thread(target=summarize_loop) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        check(not t.is_alive(), "no deadlock: all threads finished")
    check(not errors, f"no errors during concurrent phase: {errors}")
    check(len(summaries_seen) == 45, "all summaries created")

    for s in summaries_seen:
        check(list(s["resolutions"].keys()) == ["RCH0"], "single input group")
        adopted = s["resolutions"]["RCH0"]
        check(len(adopted) == 1 and adopted[0].startswith("RCH"),
              f"chain resolves to one leaf: {adopted}")
        check(s["group_ids"] == adopted, "groups match resolutions")
        idx = int(adopted[0][3:])
        check(0 <= idx <= 5, "leaf within chain")
        check(s["total_measurements"] == 4, "leaf measurement count")
        check(approx(s["reading_sum"], 400.0 + 10 * idx), "leaf reading sum")
        check(approx(s["corrected_mean"], (400.0 + 10 * idx - 8.0) / 4),
              "result consistent with adopted leaf")
        # 详情按生成时的记录返回：回查结果不变
        again = client.get(f"/summaries/{s['summary_id']}").json()
        check(again["resolutions"] == s["resolutions"]
              and again["corrected_mean"] == s["corrected_mean"],
              "stored record stable")

    # 链全部登记完成后发起的汇总，解析到最终叶子 RCH5
    r = client.post("/summaries", json={"group_ids": ["RCH0"]})
    check(r.status_code == 201, "final summary")
    check(r.json()["resolutions"] == {"RCH0": ["RCH5"]},
          "final summary adopts chain tail")
    check(approx(r.json()["corrected_mean"], (450.0 - 8.0) / 4), "final mean")

    print("ALL REPLACEMENT TESTS PASSED")


def test_replacements():
    run()


if __name__ == "__main__":
    run()
