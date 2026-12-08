"""勘误领读页测试：排稿算法单测 + Flask 集成测试（交错题序、合念、换排、幂等确认、持久化）。"""
import os
import random
import sqlite3
import sys
import tempfile
import unittest
from functools import lru_cache

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import (DEMO_ERRATA, build_slots, create_app, schedule_minimal,
                 schedule_sequential)

_next_id = 0


def mk(t, q, l, r):
    global _next_id
    _next_id += 1
    return {"id": _next_id, "paper_type": t, "question_no": q,
            "option_letter": l, "replacement": r, "read": 0,
            "pos": f"第{q}题{l}项"}


def check_schedule(unread, segs):
    """排稿通用性质：覆盖全部未念条目恰好一次；每条口播一种文字、每卷型至多一处；
    各卷型内部保持(题号,字母)序。"""
    seen = [e["id"] for s in segs for p in s["parts"] for e in p["slot"]["entries"]]
    assert sorted(seen) == sorted(e["id"] for es in unread.values() for e in es), "覆盖性"
    for s in segs:
        types = [p["type"] for p in s["parts"]]
        assert len(set(types)) == len(types), "每种卷型在一条口播中至多占一处"
        for p in s["parts"]:
            assert all(e["replacement"] == s["replacement"]
                       for e in p["slot"]["entries"]), "一条口播一种替换文字"
    for t, es in unread.items():
        seq = [e["id"] for s in segs for p in s["parts"] if p["type"] == t
               for e in p["slot"]["entries"]]
        assert seq == [e["id"] for e in es], f"{t}卷顺序被破坏"


def dp_min_count(types, slots):
    """独立实现的最优解（允许一条口播只念部分同文卷头的所有非空子集），用于交叉验证。"""
    @lru_cache(maxsize=None)
    def f(state):
        if all(state[i] == len(slots[types[i]]) for i in range(len(types))):
            return 0
        heads = {}
        for i, t in enumerate(types):
            if state[i] < len(slots[types[i]]):
                heads.setdefault(slots[types[i]][state[i]]["replacement"], []).append(i)
        best = 10 ** 9
        for idxs in heads.values():
            for mask in range(1, 1 << len(idxs)):
                ns = list(state)
                for j in range(len(idxs)):
                    if mask >> j & 1:
                        ns[idxs[j]] += 1
                best = min(best, 1 + f(tuple(ns)))
        return best
    return f((0,) * len(types))


def demo_unread():
    unread = {}
    for t, q, l, r in DEMO_ERRATA:
        unread.setdefault(t, []).append(mk(t, q, l, r))
    return unread


class ScheduleTest(unittest.TestCase):
    def test_build_slots_merges_only_consecutive(self):
        es = [mk("A", 1, "A", "X"), mk("A", 2, "B", "X"),
              mk("A", 3, "A", "Y"), mk("A", 4, "C", "X")]
        slots = build_slots(es)
        self.assertEqual([len(s["entries"]) for s in slots], [2, 1, 1])
        self.assertEqual([s["replacement"] for s in slots], ["X", "Y", "X"])

    def test_minimal_on_demo_data(self):
        unread = demo_unread()
        segs = schedule_minimal(unread)
        check_schedule(unread, segs)
        # 演示数据的最优解：5 条口播覆盖 12 条勘误
        self.assertEqual(len(segs), 5)
        self.assertEqual(sum(len(s["entry_ids"]) if "entry_ids" in s else
                             sum(len(p["slot"]["entries"]) for p in s["parts"])
                             for s in segs), 12)
        # 第一条口播：A卷两处(第1题B项、第2题A项)与C卷一处合念同一文字
        first = segs[0]
        self.assertEqual(first["replacement"], "删去题干中「可能」二字")
        self.assertEqual({p["type"] for p in first["parts"]}, {"A", "C"})
        a_part = next(p for p in first["parts"] if p["type"] == "A")
        self.assertEqual([e["question_no"] for e in a_part["slot"]["entries"]], [1, 2])

    def test_minimal_beats_sequential_on_demo(self):
        unread = demo_unread()
        self.assertLess(len(schedule_minimal(unread)),
                        len(schedule_sequential(unread, "A")))

    def test_minimal_matches_dp_on_random(self):
        rng = random.Random(20261208)
        for _ in range(150):
            n_types = rng.randint(1, 4)
            types = sorted(rng.sample("ABCD", n_types))
            pool = rng.sample(["甲", "乙", "丙", "丁"], rng.randint(1, 3))
            unread = {}
            for t in types:
                qs = sorted(rng.sample(range(1, 21), rng.randint(1, 8)))
                unread[t] = [mk(t, q, rng.choice("ABCD"), rng.choice(pool)) for q in qs]
            segs = schedule_minimal(unread)
            check_schedule(unread, segs)
            slots = {t: build_slots(unread[t]) for t in types}
            self.assertEqual(len(segs), dp_min_count(types, slots),
                             f"BFS 条数应与子集 DP 最优解一致: {unread}")

    def test_sequential_order_and_first_type(self):
        unread = demo_unread()
        segs = schedule_sequential(unread, "C")
        check_schedule(unread, segs)
        got_types = [p["type"] for s in segs for p in s["parts"]]
        self.assertEqual(got_types[0], "C")          # 先念指定卷型
        self.assertEqual(sorted(set(got_types)), ["A", "B", "C", "D"])
        # C卷先念完，才轮到下一种卷型
        last_c = max(i for i, t in enumerate(got_types) if t == "C")
        first_other = min(i for i, t in enumerate(got_types) if t != "C")
        self.assertLess(last_c, first_other)
        # 每条口播只涉及一种卷型
        for s in segs:
            self.assertEqual(len(s["parts"]), 1)


class AppTest(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    # -- 工具 --
    def seed(self):
        r = self.client.post("/admin/seed", follow_redirects=True)
        self.assertEqual(r.status_code, 200)

    def query(self, sql, args=()):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        rows = con.execute(sql, args).fetchall()
        con.close()
        return rows

    def read_count(self):
        return self.query("SELECT COUNT(*) AS c FROM errata WHERE read=1")[0]["c"]

    def ids_of(self, t, qs):
        marks = ",".join("?" * len(qs))
        return [r["id"] for r in self.query(
            f"SELECT id FROM errata WHERE paper_type=? AND question_no IN ({marks})",
            [t, *qs])]

    def confirm(self, ids):
        return self.client.post(
            "/confirm", data={"entry_ids": [str(i) for i in ids]},
            follow_redirects=True)

    # -- 集成：交错题序下的最少条数稿 --
    def test_minimal_script_page(self):
        self.seed()
        html = self.client.get("/script").get_data(as_text=True)
        self.assertEqual(html.count("口播 "), 5)          # 5 条口播
        self.assertIn("A卷第1题B项、第2题A项", html)        # 同卷型相邻同文合念，列出两处位置
        self.assertIn("C卷第2题B项", html)                  # 跨卷型合念
        self.assertIn("均更正为：删去题干中「可能」二字", html)
        self.assertIn("0 / 12", html)

    # -- 集成：确认幂等 --
    def test_confirm_idempotent(self):
        self.seed()
        ids = self.ids_of("A", [1, 2]) + self.ids_of("C", [2])
        self.confirm(ids)
        self.assertEqual(self.read_count(), 3)
        html = self.confirm(ids).get_data(as_text=True)   # 重复确认同一条口播
        self.assertEqual(self.read_count(), 3)
        self.assertIn("进度未重复计数", html)
        self.assertIn("3 / 12", self.client.get("/script").get_data(as_text=True))

    # -- 集成：合念几条后换排，从未念处续排；旧稿确认不多记 --
    def test_switch_mode_continues_from_unread(self):
        self.seed()
        # 先按最少条数念完第 1 条口播（A卷1、2题 + C卷2题）
        self.confirm(self.ids_of("A", [1, 2]) + self.ids_of("C", [2]))
        self.assertEqual(self.read_count(), 3)
        # 换逐卷型，先念 B 卷
        self.client.post("/mode", data={"mode": "sequential", "first_type": "B"})
        html = self.client.get("/script").get_data(as_text=True)
        self.assertIn("口播 1：B卷第1题A项", html)          # B卷从未念处开始
        self.assertNotIn("第2题B项，均更正为", html)        # C卷已念的第2题不再出现
        self.assertNotIn("A卷第1题B项", html)               # A卷已念的不再出现
        self.assertIn("A卷第4题D项", html)                  # A卷未念的续排
        # 确认一张“已经换掉”的旧稿口播（换排前最少条数稿的第 2 条：A4、B1、C3 单位）
        stale = self.ids_of("A", [4]) + self.ids_of("B", [1]) + self.ids_of("C", [3])
        self.confirm(stale)
        self.assertEqual(self.read_count(), 6)              # 未念过，正常计入
        self.confirm(stale)                                  # 再确认同一张旧稿
        self.assertEqual(self.read_count(), 6)              # 不多记
        # 全部念完
        rest = [r["id"] for r in self.query("SELECT id FROM errata WHERE read=0")]
        self.confirm(rest)
        self.assertEqual(self.read_count(), 12)
        html = self.client.get("/script").get_data(as_text=True)
        self.assertIn("全部勘误已念完", html)
        self.assertIn("12 / 12", html)

    # -- 集成：刷新/重启后续念 --
    def test_persistence_across_restart(self):
        self.seed()
        self.confirm(self.ids_of("A", [1, 2]) + self.ids_of("C", [2]))
        self.client.post("/mode", data={"mode": "sequential", "first_type": "B"})
        app2 = create_app(self.db_path)                     # 模拟重启进程
        html = app2.test_client().get("/script").get_data(as_text=True)
        self.assertIn("3 / 12", html)                       # 进度还在
        self.assertIn("口播 1：B卷第1题A项", html)           # 排稿方式也在

    # -- 集成：录入校验与上限 --
    def add(self, t, q, l, r):
        return self.client.post("/admin/add", data={
            "paper_type": t, "question_no": q, "option_letter": l,
            "replacement": r}, follow_redirects=True)

    def test_validation_and_limits(self):
        for i in range(1, 9):                               # A卷录满 8 条
            self.add("A", i, "B", f"改{i}")
        self.assertIn("至多 8 条", self.add("A", 9, "B", "改9").get_data(as_text=True))
        for t in "BCD":                                     # 凑满 4 种卷型
            self.add(t, 1, "A", "x")
        html = self.add("E", 1, "A", "x").get_data(as_text=True)
        self.assertIn("至多 4 种", html)
        html = self.add("B", 1, "A", "y").get_data(as_text=True)
        self.assertIn("不能重复录入", html)                   # 同卷型同题同选项
        self.assertIn("选项字母", self.add("B", 2, "AB", "y").get_data(as_text=True))
        self.assertIn("题号", self.add("B", 0, "A", "y").get_data(as_text=True))
        self.assertIn("替换文字", self.add("B", 2, "A", "  ").get_data(as_text=True))
        total = self.query("SELECT COUNT(*) AS c FROM errata")[0]["c"]
        self.assertEqual(total, 8 + 3)                      # 只有合法录入落库

    def test_reset_progress(self):
        self.seed()
        self.confirm(self.ids_of("A", [1, 2]))
        self.assertEqual(self.read_count(), 2)
        self.client.post("/reset", follow_redirects=True)
        self.assertEqual(self.read_count(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
