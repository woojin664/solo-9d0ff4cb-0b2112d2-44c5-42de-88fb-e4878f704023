"""自测：回收中改写、空间不足拒绝、重启续跑等关键路径。

运行：python -m unittest -v tests.py
（无需外部依赖，Flask 不可用时自动降级为直接测存储层）
"""
import os
import tempfile
import unittest

try:
    from flask import Flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:  # 极简环境下仍可验证存储层逻辑
    HAVE_FLASK = False

from storage import (
    BLOCK_COUNT,
    COLD,
    FREE,
    FREE_FLOOR,
    HOT,
    INVALID,
    LPN_COUNT,
    PAGES_PER_BLOCK,
    TOTAL_PAGES,
    VALID,
    FlashError,
    FlashStorage,
    parse_hot_text,
)


class StorageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
        self.st = FlashStorage(self.db)

    def tearDown(self):
        self.st.close()
        self.tmp.cleanup()

    def _page(self, ppn):
        return self.st.conn.execute(
            "SELECT * FROM pages WHERE ppn=?", (ppn,)
        ).fetchone()

    def _state(self):
        return self.st.state()

    def _finish_gc(self):
        """把当前回收流程走完（最多一个块的页数 + 选块一步）。"""
        steps = []
        for _ in range(PAGES_PER_BLOCK + 1):
            r = self.st.gc_step()
            steps.append(r)
            if r.get("action") == "erased" or r.get("action") == "idle_no_candidate":
                break
        return steps

    # 1. 初始几何 ----------------------------------------------------------
    def test_01_initial_geometry(self):
        s = self._state()
        self.assertEqual(len(s["blocks"]), BLOCK_COUNT)
        self.assertEqual(s["stats"]["free_pages"], TOTAL_PAGES)
        self.assertEqual(s["stats"]["host_writes"], 0)
        self.assertEqual(s["stats"]["relocation_writes"], 0)
        self.assertEqual(s["stats"]["total_erases"], 0)
        self.assertFalse(s["gc"]["active"])
        for ppn in range(TOTAL_PAGES):
            self.assertEqual(self._page(ppn)["state"], FREE)

    # 2. 写入 out-of-place 更新、读回最近成功内容 ---------------------------
    def test_02_write_invalidate_and_read(self):
        self.st.write_host(0, "hello")
        self.assertEqual(self._page(0)["state"], VALID)
        info = self.st.write_host(0, "world")
        self.assertEqual(info["old_ppn"], 0)
        self.assertEqual(self._page(0)["state"], INVALID)  # 旧页失效
        self.assertEqual(self._page(info["ppn"])["state"], VALID)
        r = self.st.read_page(0)
        self.assertEqual(r["content"], "world")           # 读回最近成功写入
        self.assertEqual(r["ppn"], info["ppn"])
        self.assertEqual(self._state()["stats"]["host_writes"], 2)

    # 3. 平时 4 空白页底线：触及底线拒绝、原值保留 --------------------------
    def test_03_free_floor_rejection_preserves_value(self):
        # 20 次写：16 次首写 + 4 次改写，写完剩 24-20 = 4 个空白页
        for lpn in range(LPN_COUNT):
            self.st.write_host(lpn, f"v{lpn}")
        for lpn in range(4):
            self.st.write_host(lpn, f"u{lpn}")
        self.assertEqual(self._state()["stats"]["free_pages"], FREE_FLOOR)
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(5, "should-fail")
        self.assertIn("至少保留", str(ctx.exception))
        # 原值保留，统计不增
        self.assertEqual(self.st.read_page(5)["content"], "v5")
        self.assertEqual(self._state()["stats"]["host_writes"], 20)
        self.assertEqual(self._state()["stats"]["free_pages"], FREE_FLOOR)

    # 4. 样例2：混合块回收，搬迁 2 页后才允许擦除 ---------------------------
    def test_04_gc_relocation_then_erase(self):
        self.st.seed_demo_2()
        s = self._state()
        # B0: PPN0/1 INVALID, PPN2/3 VALID(LPN2,LPN3)
        self.assertEqual(self._page(0)["state"], INVALID)
        self.assertEqual(self._page(1)["state"], INVALID)
        self.assertEqual(self._page(2)["state"], VALID)
        self.assertEqual(self._page(3)["state"], VALID)
        self.assertEqual(s["stats"]["free_pages"], 6)

        r1 = self.st.gc_step()  # 选块 + 处理 offset0（失效页跳过）
        self.assertTrue(self._state()["gc"]["active"])
        self.assertEqual(r1["block_id"], 0)
        self.assertEqual(r1["action"], "skipped_invalid")

        r2 = self.st.gc_step()  # offset1 失效页跳过
        self.assertEqual(r2["action"], "skipped_invalid")

        r3 = self.st.gc_step()  # offset2 有效页 LPN2 搬迁
        self.assertEqual(r3["action"], "relocated")
        self.assertEqual(r3["lpn"], 2)
        self.assertNotEqual(self.st.read_page(2)["ppn"], 2)
        self.assertEqual(self.st.read_page(2)["content"], "v2")
        self.assertEqual(self._page(2)["state"], INVALID)

        r4 = self.st.gc_step()  # offset3 有效页 LPN3 搬迁
        self.assertEqual(r4["action"], "relocated")
        r5 = self.st.gc_step()  # 4 页处理完毕，块内无有效页，擦除
        self.assertEqual(r5["action"], "erased")
        self.assertEqual(r5["erases"], 1)
        for ppn in range(4):
            self.assertEqual(self._page(ppn)["state"], FREE)
        s = self._state()
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        self.assertEqual(s["blocks"][0]["erases"], 1)
        # 搬迁后逻辑读仍然正确
        for lpn in range(LPN_COUNT):
            self.assertEqual(self.st.read_page(lpn)["content"],
                             "v0-new" if lpn == 0 else
                             "v1-new" if lpn == 1 else f"v{lpn}")

    # 5. 回收中改写：保证迁完的写受理，不能保证的拒绝并保留原值 -------------
    def test_05_write_during_gc_admission(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0，跳过 PPN0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2 (PPN2 -> 块外)
        # 此刻 B0 只剩 LPN3(PPN3) 一个有效页；块外空白页从 8 降到 6
        s = self._state()
        self.assertEqual(s["gc"]["block_id"], 0)

        # 把块外空白页消耗到只剩 1 个（块外共 6 个空白页，写 5 次）
        targets = [l for l in range(LPN_COUNT)
                   if l not in (3,)]  # LPN3 的有效页在回收块内，先避开
        used = 0
        for lpn in targets:
            if len(self.st._free_pages(exclude_block=0)) <= 1:
                break
            self.st.write_host(lpn, f"tight-{lpn}")
            used += 1
        self.assertEqual(len(self.st._free_pages(exclude_block=0)), 1)

        before = self.st.read_page(5)
        # 外部 LPN 的写：需求 = 剩余有效1 + 新写1 = 2 > 空白1 => 拒绝
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(5, "must-be-rejected")
        self.assertIn("空间不足", str(ctx.exception))
        self.assertEqual(self.st.read_page(5), before)  # 原值保留

        # 回收块内 LPN3 的写：旧页即剩余的那 1 个有效页，需求 = 1，受理
        info = self.st.write_host(3, "lpn3-rewrite")
        self.assertEqual(info["accepted"], True)
        self.assertEqual(self.st.read_page(3)["content"], "lpn3-rewrite")
        self.assertEqual(self._page(3)["state"], INVALID)
        # B0 已无有效页：处理完 offset3（失效跳过），再一步擦除
        r = self.st.gc_step()
        self.assertEqual(r["action"], "skipped_invalid")
        r = self.st.gc_step()
        self.assertEqual(r["action"], "erased")

    # 6. 回收中所有落点都在回收块之外 --------------------------------------
    def test_06_writes_never_land_in_reclaim_block(self):
        self.st.seed_demo_2()
        self.st.gc_step()
        reclaim = self._state()["gc"]["block_id"]
        info = self.st.write_host(8, "outside-only")
        self.assertNotEqual(info["block_id"], reclaim)
        # 搬迁落点同样在块外
        r = self.st.gc_step()  # skip PPN1
        r = self.st.gc_step()  # relocate LPN2
        self.assertEqual(r["action"], "relocated")
        self.assertNotEqual(r["new_ppn"] // PAGES_PER_BLOCK, reclaim)

    # 7. 重启续跑：重新打开同一个 DB，回收状态保留并可继续 ------------------
    def test_07_resume_after_restart(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2
        gc_before = self._state()["gc"]
        rel_before = self._state()["stats"]["relocation_writes"]
        host_before = self._state()["stats"]["host_writes"]
        self.st.close()

        st2 = FlashStorage(self.db)  # 模拟进程重启
        try:
            s2 = st2.state()
            self.assertTrue(s2["gc"]["active"])
            self.assertEqual(s2["gc"]["block_id"], gc_before["block_id"])
            self.assertEqual(s2["gc"]["next_off"], gc_before["next_off"])
            self.assertEqual(s2["stats"]["relocation_writes"], rel_before)
            self.assertEqual(s2["stats"]["host_writes"], host_before)
            r = st2.gc_step()  # offset3：搬迁 LPN3
            self.assertEqual(r["action"], "relocated")
            self.assertEqual(r["lpn"], 3)
            r = st2.gc_step()  # 哨兵步骤：无有效页，擦除
            self.assertEqual(r["action"], "erased")
            self.assertEqual(st2.read_page(2)["content"], "v2")
            self.assertEqual(st2.read_page(3)["content"], "v3")
        finally:
            st2.close()

    # 8. 选块策略：失效页最多优先，同数取最小块号；无候选时空转 ------------
    def test_08_block_selection_policy(self):
        self.st.seed_demo_1()  # B0/B1 各 4 个失效页
        r = self.st.gc_step()
        self.assertEqual(r["block_id"], 0)
        self._finish_gc()
        r = self.st.gc_step()
        self.assertEqual(r["block_id"], 1)
        self._finish_gc()
        r = self.st.gc_step()
        self.assertEqual(r["action"], "idle_no_candidate")

    # 9. 擦除次数按块累计，擦除后空白页可重新分配 ---------------------------
    def test_09_erase_counts_and_page_reuse(self):
        self.st.seed_demo_1()
        self._finish_gc()  # 擦 B0
        self._finish_gc()  # 擦 B1
        s = self._state()
        self.assertEqual(s["blocks"][0]["erases"], 1)
        self.assertEqual(s["blocks"][1]["erases"], 1)
        self.assertEqual(s["stats"]["total_erases"], 2)
        # 低号空白页优先复用：再次写入应落回 PPN0
        info = self.st.write_host(0, "reuse-test")
        self.assertEqual(info["ppn"], 0)
        self.assertEqual(self.st.read_page(0)["content"], "reuse-test")

    # 10. 无失效页时不能回收；未写入逻辑页读取报错 --------------------------
    def test_10_edge_cases(self):
        self.st.write_host(0, "x")
        r = self.st.gc_step()
        self.assertEqual(r["action"], "idle_no_candidate")
        with self.assertRaises(FlashError):
            self.st.read_page(15)
        with self.assertRaises(FlashError):
            self.st.write_host(99, "bad-lpn")
        with self.assertRaises(FlashError):
            self.st.write_host(0, "   ")

    # 11. 空间压力下端到端：拒绝 -> 回收腾出空间 -> 重新可写 ----------------
    def test_11_pressure_then_gc_frees_space(self):
        for lpn in range(LPN_COUNT):
            self.st.write_host(lpn, f"v{lpn}")
        for lpn in range(4):
            self.st.write_host(lpn, f"u{lpn}")  # 4 空白页，B0 全失效
        with self.assertRaises(FlashError):
            self.st.write_host(10, "blocked")
        self._finish_gc()  # B0 全失效，无搬迁直接擦除，回到 8 空白页
        self.assertEqual(self._state()["stats"]["free_pages"], 8)
        info = self.st.write_host(10, "now-ok")
        self.assertTrue(info["accepted"])
        self.assertEqual(self.st.read_page(10)["content"], "now-ok")

    # 12. 热名单：默认全冷、解析校验、改名单不动旧页、重启保留、复位清空 ----
    def test_12_hotlist_default_parse_persist(self):
        # 全新卷默认全冷
        self.assertEqual(self.st.get_hot_lpns(), [])
        s = self._state()
        self.assertEqual(s["hot_lpns"], [])
        self.assertTrue(all(l["cls"] == COLD for l in s["lpns"]))
        # 文本解析：中英文逗号/空格/顿号/分号、去重、排序
        self.assertEqual(parse_hot_text("3, 1，2、1;0"), [0, 1, 2, 3])
        self.assertEqual(parse_hot_text(""), [])
        with self.assertRaises(FlashError):
            parse_hot_text("0,16")
        with self.assertRaises(FlashError):
            parse_hot_text("a,b")
        # 写入 4 页后公布热名单：已有页留在原处，映射不变
        for lpn in range(4):
            self.st.write_host(lpn, f"p{lpn}")
        before = {lpn: self.st.read_page(lpn)["ppn"] for lpn in range(4)}
        hot = self.st.set_hot_lpns([2, 0, 2])
        self.assertEqual(hot, [0, 2])  # 去重排序
        for lpn in range(4):
            self.assertEqual(self.st.read_page(lpn)["ppn"], before[lpn])  # 不搬迁
        s = self._state()
        self.assertEqual(s["hot_lpns"], [0, 2])
        # B0 首写顺序为 PPN0~3 = LPN0~3：新名单下 LPN0/LPN2 热、LPN1/LPN3 冷 -> 混合块
        self.assertEqual(s["blocks"][0]["kind"], "MIXED")
        self.assertEqual(s["blocks"][0]["hot_valid"], 2)
        self.assertEqual(s["blocks"][0]["cold_valid"], 2)
        # 重启后名单保留
        self.st.close()
        st2 = FlashStorage(self.db)
        try:
            self.assertEqual(st2.get_hot_lpns(), [0, 2])
            self.assertEqual(st2.state()["hot_lpns"], [0, 2])
        finally:
            st2.close()
        # reset 清空名单恢复全冷
        self.st = FlashStorage(self.db)  # 重新绑定，tearDown 会 close
        self.st.reset()
        self.assertEqual(self.st.get_hot_lpns(), [])

    # 13. 样例3 全流程：混合块联合分置，冷页去冷块、热页去热块，计数正确 ----
    def test_13_joint_hot_cold_separation(self):
        self.st.seed_demo_3()
        s = self._state()
        self.assertEqual(s["hot_lpns"], [2, 3])
        b0 = s["blocks"][0]
        self.assertEqual(b0["kind"], "MIXED")          # P1 冷 + P2/P3 热
        self.assertEqual((b0["hot_valid"], b0["cold_valid"]), (2, 1))
        self.assertEqual(self._page(0)["state"], INVALID)  # LPN0 旧页失效
        self.assertEqual(self._page(1)["lpn"], 1)
        self.assertEqual(self._page(2)["lpn"], 2)
        self.assertEqual(self._page(3)["lpn"], 3)

        r1 = self.st.gc_step()  # 选 B0 + 跳过 PPN0 失效
        self.assertEqual(r1["action"], "skipped_invalid")
        r2 = self.st.gc_step()  # PPN1 冷页 LPN1 搬迁（联合规划含两个待迁热页）
        self.assertEqual(r2["action"], "relocated")
        self.assertEqual(r2["cls"], COLD)
        self.assertEqual(r2["new_ppn"], 17)           # B4 冷块最低空页
        self.assertEqual(r2["new_block_id"], 4)
        self.assertEqual(r2["dest_kind"], "COLD")
        # 联合方案确实为余下两个热页预留了 B5（空有效块）
        self.assertEqual(r2["plan"]["assign"], [4, 5, 5])

        r3 = self.st.gc_step()  # PPN2 热页 LPN2 -> B5
        self.assertEqual(r3["action"], "relocated")
        self.assertEqual(r3["cls"], HOT)
        self.assertEqual(r3["new_ppn"], 20)
        self.assertEqual(r3["new_block_id"], 5)
        r4 = self.st.gc_step()  # PPN3 热页 LPN3 -> B5（已成热块）
        self.assertEqual(r4["action"], "relocated")
        self.assertEqual(r4["new_ppn"], 21)
        r5 = self.st.gc_step()  # 哨兵擦除 B0
        self.assertEqual(r5["action"], "erased")

        s = self._state()
        self.assertFalse(s["gc"]["active"])
        # 分布：B4 为冷块（LPN0 新页 P16 + 迁入的 LPN1 P17），B5 为热块
        self.assertEqual(s["blocks"][4]["kind"], "COLD")
        self.assertEqual(s["blocks"][4]["cold_valid"], 2)
        self.assertEqual(s["blocks"][5]["kind"], "HOT")
        self.assertEqual(s["blocks"][5]["hot_valid"], 2)
        self.assertEqual(s["blocks"][0]["kind"], "EMPTY")  # 已擦除
        # 源块 B0 的分温度搬迁计数：1 冷 2 热
        self.assertEqual(s["blocks"][0]["reloc_cold"], 1)
        self.assertEqual(s["blocks"][0]["reloc_hot"], 2)
        # 全局计数守恒：搬迁总数 = 热 + 冷
        self.assertEqual(s["stats"]["relocation_writes"], 3)
        self.assertEqual(s["stats"]["relocation_hot"], 2)
        self.assertEqual(s["stats"]["relocation_cold"], 1)
        self.assertEqual(
            sum(b["reloc_hot"] + b["reloc_cold"] for b in s["blocks"]),
            s["stats"]["relocation_writes"],
        )
        # 全部逻辑页内容可读且正确
        for lpn, expect in {
            0: "cold-v0-updated",
            1: "cold-v1",
            2: "cold-v2",
            3: "cold-v3",
            15: "cold-v15",
        }.items():
            self.assertEqual(self.st.read_page(lpn)["content"], expect)
        self.assertEqual(self.st.read_page(1)["ppn"], 17)
        self.assertEqual(self.st.read_page(2)["ppn"], 20)
        self.assertEqual(self.st.read_page(3)["ppn"], 21)

    # 14. 热页 churn 再回收：只搬热页，冷块零搬迁 ---------------------------
    def test_14_hot_churn_gc_does_not_move_cold(self):
        self.st.seed_demo_3()
        self._finish_gc()  # 走完 B0：冷 LPN1->B4，热 LPN2/3->B5，B0 擦除
        # 两轮改写热页 LPN2/LPN3：新副本利用 B5 内空白洞 P22/P23
        self.st.write_host(2, "hot-r1")
        self.st.write_host(3, "hot-r1")
        s = self._state()
        self.assertEqual(self.st.read_page(2)["ppn"], 22)
        self.assertEqual(self.st.read_page(3)["ppn"], 23)
        # B5 现在 2 失效(P20/21) + 2 有效热(P22/23)；冷块 B1~B4 无失效
        self.assertEqual(s["blocks"][5]["kind"], "HOT")
        cold_reloc_before = sum(
            b["reloc_cold"] for b in self._state()["blocks"]
        )
        self.assertEqual(cold_reloc_before, 1)  # 只有最初 B0 迁出的 LPN1

        self._finish_gc()  # 回收 B5：跳过 2 失效，搬迁 2 热页到 B0，擦除 B5
        s = self._state()
        self.assertFalse(s["gc"]["active"])
        # 第二次回收没有任何冷页被搬动
        self.assertEqual(
            sum(b["reloc_cold"] for b in s["blocks"]), cold_reloc_before
        )
        self.assertEqual(s["stats"]["relocation_hot"], 4)   # B0 两个 + B5 两个
        self.assertEqual(s["stats"]["relocation_cold"], 1)
        self.assertEqual(s["blocks"][5]["erases"], 1)
        self.assertEqual(s["blocks"][0]["erases"], 1)  # B0 第一次擦除
        # 热页内容与映射正确（落在擦除后的 B0：P0/P1）
        self.assertEqual(self.st.read_page(2)["content"], "hot-r1")
        self.assertEqual(self.st.read_page(3)["content"], "hot-r1")
        self.assertEqual(self.st.read_page(2)["ppn"], 0)
        self.assertEqual(self.st.read_page(3)["ppn"], 1)
        # 冷页 LPN4~LPN15 仍在最初顺序写入的物理页 PPN==LPN，位置从未变化
        for lpn in range(4, 16):
            self.assertEqual(self.st.read_page(lpn)["ppn"], lpn)

    # 15. 规划器直接验证：本次页与余下待迁页联合预留 -------------------------
    def test_15_planner_reserves_layout_for_pending(self):
        # 手工构造块外布局（exclude_block=0，回收块 B0 不参与）：
        # B1 全冷 3 有效 + 1 空(P7)；B2 全热 3 有效 + 1 空(P11)；
        # B3 无有效页且仅 2 空(P12/P13，P14/15 失效)；B4/B5 全空。
        c = self.st.conn
        hot = {0, 8, 9, 10}  # LPN0=本次热页；B2 三个热居民
        c.execute("DELETE FROM hot_list")
        c.executemany("INSERT INTO hot_list(lpn) VALUES (?)", [(n,) for n in hot])
        setup = [
            # ppn, block, inblock, state, lpn
            (4, 1, 0, VALID, 5), (5, 1, 1, VALID, 6), (6, 1, 2, VALID, 7),
            (7, 1, 3, FREE, None),
            (8, 2, 0, VALID, 8), (9, 2, 1, VALID, 9), (10, 2, 2, VALID, 10),
            (11, 2, 3, FREE, None),
            (12, 3, 0, FREE, None), (13, 3, 1, FREE, None),
            (14, 3, 2, INVALID, None), (15, 3, 3, INVALID, None),
        ]
        for ppn, b, k, state, lpn in setup:
            c.execute(
                "UPDATE pages SET state=?, lpn=? WHERE ppn=?",
                (state, lpn, ppn),
            )
        c.commit()
        # 本次=热页 LPN0；余下待迁=两个冷页
        dest, plan = self.st._plan_allocation(
            current_cls=HOT,
            pending_classes=[COLD, COLD],
            exclude_block=0,
            hot=hot,
        )
        self.assertIsNotNone(dest)
        # 最优联合方案：本次热 -> B2 同类空槽 P11；两个冷 -> B1 同类槽 P7 + B3 空块
        self.assertEqual(plan["assign"], [2, 1, 3])
        self.assertEqual(dest["ppn"], 11)
        self.assertEqual(dest["block_id"], 2)
        # 单页请求退化为按温度亲和 + 低块号
        dest1, plan1 = self.st._plan_allocation(HOT, [], 0, hot)
        self.assertEqual(plan1["assign"], [2])
        self.assertEqual(dest1["ppn"], 11)


@unittest.skipUnless(HAVE_FLASK, "环境未安装 Flask，跳过 HTTP 层测试")
class HttpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "http.db")
        from app import create_app

        self.app = create_app(self.db)
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.extensions["storage"].close()
        self.tmp.cleanup()

    def test_http_write_read_gc_and_reject(self):
        r = self.client.post("/write", data={"lpn": "0", "content": "web-hello"})
        self.assertEqual(r.status_code, 302)
        r = self.client.post("/read", data={"lpn": "0"})
        self.assertEqual(r.status_code, 302)
        # JSON API 路径
        r = self.client.post(
            "/write",
            data={"lpn": "0", "content": "web-world"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"]["stats"]["host_writes"], 2)
        # 演练样例 + 回收 API
        r = self.client.post("/demo/2", headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        for _ in range(7):
            r = self.client.post("/gc", headers={"Accept": "application/json"})
            self.assertEqual(r.status_code, 200)
            if r.get_json()["info"].get("action") == "erased":
                break
        else:
            self.fail("回收未在预期步数内擦除")
        s = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        # 拒绝写入返回 409
        for lpn in range(LPN_COUNT):
            self.client.post("/write", data={"lpn": str(lpn), "content": "x"})
        for lpn in range(4):
            self.client.post("/write", data={"lpn": str(lpn), "content": "y"})
        r = self.client.post(
            "/write",
            data={"lpn": "5", "content": "no-room"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.get_json()["ok"])

    def test_http_index_renders(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("虚拟闪存卷", html)
        self.assertIn("热逻辑页名单", html)
        self.assertIn("样例3", html)

    def test_http_hotlist_api_form_and_validation(self):
        r = self.client.get("/api/hotlist")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["hot_lpns"], [])
        # JSON 列表设置（去重排序）
        r = self.client.post(
            "/api/hotlist",
            json={"hot_lpns": [3, 1, 1, 0]},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["hot_lpns"], [0, 1, 3])
        # 网页表单文本设置（走 /hotlist，成功后 302 回首页）
        r = self.client.post("/hotlist", data={"hot_lpns": "2,0"})
        self.assertEqual(r.status_code, 302)
        s = self.client.get("/api/state").get_json()["state"]
        self.assertEqual(s["hot_lpns"], [0, 2])
        self.assertEqual([l["cls"] for l in s["lpns"] if l["lpn"] in (0, 2)],
                         [HOT, HOT])
        # 非法页号 -> JSON 409 且名单未被破坏
        r = self.client.post(
            "/hotlist",
            data={"hot_lpns": "99"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.get_json()["ok"])
        self.assertEqual(self.client.get("/api/hotlist").get_json()["hot_lpns"], [0, 2])
        # 首页回填当前名单
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('value="0,2"', html)
        # 样例 3 可经 HTTP 载入并完成一次冷热分置回收
        r = self.client.post("/demo/3", headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        for _ in range(7):
            r = self.client.post("/gc", headers={"Accept": "application/json"})
            self.assertEqual(r.status_code, 200)
            if r.get_json()["info"].get("action") == "erased":
                break
        else:
            self.fail("样例3 回收未在预期步数内擦除")
        s = self.client.get("/api/state").get_json()["state"]
        self.assertEqual(s["stats"]["relocation_hot"], 2)
        self.assertEqual(s["stats"]["relocation_cold"], 1)
        self.assertEqual(s["blocks"][5]["kind"], "HOT")
        self.assertEqual(s["blocks"][4]["kind"], "COLD")


if __name__ == "__main__":
    unittest.main(verbosity=2)
