"""自测：回收中改写、空间不足拒绝、重启续跑、关键页预留争用/阻塞/重启等关键路径。

运行：python -m unittest -v tests.py
（无需外部依赖，Flask 不可用时自动降级为直接测存储层；HTTP 用例自动跳过）

共 22 项：原 13 项（几何、out-of-place、底线拒绝、混合块搬迁、回收中
准入、块外落点、重启续跑、选块、擦除复用、边界、压力端到端、HTTP 层），
新增 9 项预留专项（test_12~test_18 存储层 + 2 个 HTTP 预留用例）。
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
    FREE,
    FREE_FLOOR,
    INVALID,
    LPN_COUNT,
    PAGES_PER_BLOCK,
    TOTAL_PAGES,
    VALID,
    FlashError,
    FlashStorage,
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


class ReservationCase(unittest.TestCase):
    """关键逻辑页预留：整组确认、名额兑现/释放、争用准入、GC 阻塞与重启。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "resv.db")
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

    def _build_blocked_scene(self):
        """构造旗舰争用场景并返回关键计数。

        样例2 回收 B0：跳过 PPN0/1、搬迁 LPN2->PPN18 后，B0 仅剩
        PPN3(LPN3) 有效；再用 4 次外部写把块外空白从 5 耗到 1（仅 PPN23）。
        此时登记预留 [LPN3]：共用空白页口径 need=V1+R1-r_in1=1 恰好放下；
        但下一步搬迁 LPN3 会使写省搬迁的重叠失效，应被阻塞。
        """
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0 + 跳过 PPN0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2 -> PPN18
        for lpn in (5, 6, 7, 8):
            self.st.write_host(lpn, f"tight-{lpn}")  # 落点 PPN19~22
        self.assertEqual(len(self.st._free_pages(exclude_block=0)), 1)
        self.assertEqual(self._page(3)["state"], VALID)
        self.assertEqual(self._page(3)["lpn"], 3)
        self.assertEqual(self._page(23)["state"], FREE)
        return {"free_out": 1, "next_off": 3}

    def test_12_reservation_group_atomic_single_and_validation(self):
        # 空白卷：整组确认，列表去重、保序
        res = self.st.create_reservation([2, 5, 2, "9", "7"])
        self.assertEqual(res["status"], "active")
        self.assertEqual(res["total"], 4)
        self.assertEqual([it["lpn"] for it in res["items"]], [2, 5, 9, 7])
        self.assertTrue(all(it["status"] == "pending" for it in res["items"]))
        self.assertEqual(res["budget"]["need"], 4)
        # 同一时间只留一组
        with self.assertRaises(FlashError) as ctx:
            self.st.create_reservation([1])
        self.assertIn("同一时间只允许一组", str(ctx.exception))
        # 非法 LPN
        with self.assertRaises(FlashError):
            self.st.create_reservation([16])
        with self.assertRaises(FlashError):
            self.st.create_reservation(["abc"])
        # 空组
        with self.assertRaises(FlashError):
            self.st.create_reservation([])

        # 放不下的整组：原子拒绝，不留任何预留
        self.st.reset()
        self._build_blocked_scene()
        with self.assertRaises(FlashError) as ctx:
            self.st.create_reservation([3, 10])  # need = 1 + 2 - 1 = 2 > F=1
        self.assertIn("整组预留留不下", str(ctx.exception))
        self.assertIsNone(self.st._reservation_row())
        self.assertEqual(
            self.st.conn.execute(
                "SELECT COUNT(*) FROM reservation_items"
            ).fetchone()[0],
            0,
        )

    def test_13_slot_consumed_only_on_success_failure_keeps_slot(self):
        self._build_blocked_scene()
        res = self.st.create_reservation([3])
        self.assertEqual(res["pending_count"], 1)
        writes_before = self.st._stat("host_writes")  # 18 样例 + 4 收紧 = 22

        # 写失败（空内容）：原值与名额都保留，计数不增
        with self.assertRaises(FlashError):
            self.st.write_host(3, "   ")
        item = self.st.conn.execute(
            "SELECT status FROM reservation_items WHERE lpn=3"
        ).fetchone()
        self.assertEqual(item["status"], "pending")
        self.assertEqual(self.st.read_page(3)["content"], "v3")
        self.assertEqual(self.st._stat("host_writes"), writes_before)

        # 成功写入才用掉名额
        info = self.st.write_host(3, "critical-3")
        self.assertTrue(info["reservation_fulfilled"])
        self.assertEqual(info["ppn"], 23)  # 恰是阻塞搬迁想要的那张共用页
        snap = self.st._reservation_snapshot()
        self.assertEqual(snap["status"], "completed")
        self.assertEqual(snap["fulfilled"], 1)
        self.assertEqual(snap["pending_count"], 0)
        done = self.st.conn.execute(
            "SELECT status,ppn FROM reservation_items WHERE lpn=3"
        ).fetchone()
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["ppn"], 23)
        self.assertEqual(self.st.read_page(3)["content"], "critical-3")
        self.assertEqual(self.st._stat("host_writes"), writes_before + 1)

    def test_14_gc_blocks_in_place_contention_and_single_release(self):
        self._build_blocked_scene()
        self.st.create_reservation([3])

        # 其他写入争用：保障剩余名额 -> 拒绝且原值保留
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(9, "steal-page")
        self.assertIn("预留保障准入拒绝", str(ctx.exception))
        self.assertEqual(self.st.read_page(9)["content"], "v9")
        self.assertEqual(self.st._stat("host_writes"), 22)

        # 下一步搬迁被挡：停在 #3，不推进、不改页
        r = self.st.gc_step()
        self.assertEqual(r["action"], "reservation_blocked")
        self.assertTrue(r["blocked"])
        self.assertEqual(r["offset"], 3)
        self.assertIn("LPN3", r["reason"])
        self.assertEqual(self._state()["gc"]["next_off"], 3)
        self.assertEqual(self._page(3)["state"], VALID)   # 旧页仍有效
        self.assertEqual(self._page(23)["state"], FREE)   # 空白页未被占用
        preview = self._state()["gc"]
        self.assertTrue(preview["blocked"])
        self.assertTrue(preview["block_reason"])
        # 再点一次仍是同一阻塞态（幂等等待）
        r2 = self.st.gc_step()
        self.assertEqual(r2["action"], "reservation_blocked")
        self.assertEqual(self._state()["gc"]["next_off"], 3)

        # 释放相关名额（单页）后回收即刻继续：搬迁 LPN3 -> PPN23，再擦除
        snap = self.st.release_reservation(3)
        self.assertEqual(snap["status"], "released")
        self.assertEqual(snap["pending_count"], 0)
        self.assertIsNone(self.st._active_reservation())
        r = self.st.gc_step()
        self.assertEqual(r["action"], "relocated")
        self.assertEqual(r["lpn"], 3)
        self.assertEqual(r["new_ppn"], 23)
        r = self.st.gc_step()  # 哨兵擦除
        self.assertEqual(r["action"], "erased")
        self.assertEqual(
            self.st.conn.execute(
                "SELECT erases FROM blocks WHERE block_id=0"
            ).fetchone()[0],
            1,
        )
        for ppn in range(4):
            self.assertEqual(self._page(ppn)["state"], FREE)
        self.assertEqual(self.st.read_page(3)["content"], "v3")  # 搬迁保内容

    def test_15_fulfill_instead_of_relocate_shares_page_and_completes(self):
        self._build_blocked_scene()
        self.st.create_reservation([3])
        self.assertEqual(self.st.gc_step()["action"], "reservation_blocked")

        # 值班员先兑现关键页：与被挡搬迁共用 PPN23，并省去 LPN3 的搬迁
        info = self.st.write_host(3, "critical-first")
        self.assertEqual(info["ppn"], 23)
        r = self.st.gc_step()  # offset3 的 PPN3 现已失效 -> 跳过
        self.assertEqual(r["action"], "skipped_invalid")
        self.assertEqual(r["next_off"], 4)
        r = self.st.gc_step()  # 擦除 B0
        self.assertEqual(r["action"], "erased")

        s = self._state()
        self.assertFalse(s["gc"]["active"])
        # 整条样例2 流程只发生过 1 次搬迁（LPN2）；LPN3 被预留写直接消掉
        self.assertEqual(s["stats"]["relocation_writes"], 1)
        self.assertEqual(s["stats"]["total_erases"], 1)
        self.assertEqual(self.st.read_page(2)["content"], "v2")
        self.assertEqual(self.st.read_page(3)["content"], "critical-first")
        self.assertEqual(self.st.read_page(3)["ppn"], 23)
        # 紧场景中块外 6 张空白已全部用完（1 搬迁 + 4 收紧写 + 1 预留写），
        # 擦除 B0 回收 PPN0~3 后当前空白 = 4
        self.assertEqual(s["stats"]["free_pages"], FREE_FLOOR)
        # 擦除后容量恢复，可登记并确认新组
        res = self.st.create_reservation([0, 1])
        self.assertEqual(res["status"], "active")
        self.assertEqual(res["budget"]["need"], 2)

    def test_16_reservation_survives_process_restart(self):
        self._build_blocked_scene()
        self.st.create_reservation([3])
        blocked = self.st.gc_step()
        self.assertEqual(blocked["action"], "reservation_blocked")
        self.st.close()

        st2 = FlashStorage(self.db)  # 模拟进程/容器重启
        try:
            s2 = st2.state()
            self.assertTrue(s2["reservation"]["active"])
            self.assertEqual(
                [it["lpn"] for it in s2["reservation"]["items"]], [3]
            )
            self.assertEqual(s2["reservation"]["pending_count"], 1)
            b = s2["reservation"]["budget"]
            self.assertEqual((b["pool_free"], b["need"], b["in_block_reserved"]),
                             (1, 1, 1))
            self.assertTrue(s2["gc"]["active"])
            self.assertEqual(s2["gc"]["next_off"], 3)
            self.assertTrue(s2["gc"]["blocked"])  # 阻塞原因重启后仍可复算展示

            # 重启后照样能兑现
            info = st2.write_host(3, "after-restart")
            self.assertTrue(info["reservation_fulfilled"])
            r = st2.gc_step()
            self.assertEqual(r["action"], "skipped_invalid")
            r = st2.gc_step()
            self.assertEqual(r["action"], "erased")
            self.assertEqual(st2.read_page(3)["content"], "after-restart")
            self.assertEqual(st2.read_page(2)["content"], "v2")
        finally:
            st2.close()

    def test_17_release_all_and_reset_or_demo_clears_reservation(self):
        # 多页组整组释放
        res = self.st.create_reservation([0, 1, 2])
        self.assertEqual(res["pending_count"], 3)
        snap = self.st.release_reservation()
        self.assertEqual(snap["status"], "released")
        self.assertEqual(snap["released"], 3)
        self.assertEqual(snap["pending_count"], 0)
        # 释放后允许登记新组（同一时间只留一组）
        res2 = self.st.create_reservation([7])
        self.assertEqual(res2["total"], 1)
        self.assertEqual([it["lpn"] for it in res2["items"]], [7])

        # 复位清空预留
        self.st.reset()
        self.assertIsNone(self.st._reservation_row())
        self.assertIsNone(self._state()["reservation"])

        # 载入样例同样清空预留
        self.st.create_reservation([4, 5])
        self.assertTrue(self._state()["reservation"]["active"])
        self.st.seed_demo_1()
        self.assertIsNone(self._state()["reservation"])
        self.st.create_reservation([6])
        self.st.seed_demo_2()
        self.assertIsNone(self._state()["reservation"])

    def test_18_idle_registration_then_gc_start_blocks_and_release(self):
        # 回收空闲时登记多页组（含 2 个回收候选块内 LPN + 2 个块外 LPN），
        # 把空白压到 4 后启动回收：跳过两个失效页，在第一个有效搬迁处被挡。
        self.st.seed_demo_2()  # F=6，B0：P0/P1 失效，P2=LPN2、P3=LPN3 有效
        self.st.write_host(4, "drain-4")  # 落点 PPN18，F=5
        self.st.write_host(5, "drain-5")  # 落点 PPN19，F=4（触及平时底线）
        self.assertEqual(self._state()["stats"]["free_pages"], 4)

        res = self.st.create_reservation([2, 3, 6, 7])  # 空闲口径 need=R=4
        self.assertEqual(res["budget"]["need"], 4)

        self.st.gc_step()  # 选 B0 + 跳过 PPN0
        self.st.gc_step()  # 跳过 PPN1 -> next_off=2
        r = self.st.gc_step()  # 下一步搬迁 PPN2/LPN2（预留页）-> 应阻塞
        self.assertEqual(r["action"], "reservation_blocked")
        self.assertEqual(r["offset"], 2)
        self.assertEqual(r["lpn"], 2)
        self.assertEqual(self._state()["gc"]["next_off"], 2)
        self.assertEqual(self._page(2)["state"], VALID)   # 未搬迁
        self.assertEqual(self._page(20)["state"], FREE)  # 目标空白未占用

        # 整组释放后回收恢复：LPN2、LPN3 依次搬迁，然后擦除 B0
        snap = self.st.release_reservation()
        self.assertEqual(snap["pending_count"], 0)
        r = self.st.gc_step()
        self.assertEqual(r["action"], "relocated")
        self.assertEqual(r["lpn"], 2)
        self.assertEqual(r["new_ppn"], 20)
        r = self.st.gc_step()
        self.assertEqual(r["action"], "relocated")
        self.assertEqual(r["lpn"], 3)
        self.assertEqual(r["new_ppn"], 21)
        r = self.st.gc_step()
        self.assertEqual(r["action"], "erased")
        s = self._state()
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        self.assertEqual(s["blocks"][0]["erases"], 1)
        self.assertEqual(self.st.read_page(2)["content"], "v2")
        self.assertEqual(self.st.read_page(3)["content"], "v3")
        self.assertEqual(self.st.read_page(6)["content"], "v6")


@unittest.skipUnless(HAVE_FLASK, "环境未安装 Flask，跳过 HTTP 层测试")
class ReservationHttpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "resv-http.db")
        from app import create_app

        self.app = create_app(self.db)
        self.client = self.app.test_client()
        self.st = self.app.extensions["storage"]
        # 构造阻塞场景（直接用存储层）
        self.st.seed_demo_2()
        self.st.gc_step(); self.st.gc_step(); self.st.gc_step()
        for lpn in (5, 6, 7, 8):
            self.st.write_host(lpn, f"t{lpn}")

    def tearDown(self):
        self.app.extensions["storage"].close()
        self.tmp.cleanup()

    def test_http_reservation_json_lifecycle_and_block(self):
        # JSON 登记一组（回收期间）
        r = self.client.post(
            "/reserve", data={"lpns": "3"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["reservation"]["total"], 1)
        # 重复登记 -> 409
        r = self.client.post(
            "/reserve", data={"lpns": "9"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.get_json()["ok"])
        # 争用写入 -> 409
        r = self.client.post(
            "/write", data={"lpn": "9", "content": "steal"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 409)
        # GC 阻塞 -> HTTP 200 且 action=reservation_blocked
        r = self.client.post("/gc", headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        info = r.get_json()["info"]
        self.assertEqual(info["action"], "reservation_blocked")
        self.assertEqual(info["offset"], 3)
        # 首页包含预留面板与暂停标记
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("关键页预留", html)
        self.assertIn("⏸ 预留暂停", html)
        self.assertIn("LPN3", html)
        # 网页表单方式兑现预留页
        r = self.client.post(
            "/write", data={"lpn": "3", "content": "web-critical"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["info"]["reservation_fulfilled"])
        # 回收走到擦除
        for _ in range(4):
            r = self.client.post("/gc", headers={"Accept": "application/json"})
            if r.get_json()["info"].get("action") == "erased":
                break
        else:
            self.fail("阻塞解除后回收未完成擦除")
        s = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["reservation"]["status"], "completed")
        self.assertEqual(self.st.read_page(3)["content"], "web-critical")

    def test_http_reservation_form_register_and_release(self):
        # 表单流程从空白卷开始（setUp 构造的是争用紧场景）
        self.st.reset()
        # 浏览器表单登记 -> 302 重定向；首页应出现预留项与释放按钮
        r = self.client.post("/reserve", data={"lpns": "0,1,2"})
        self.assertEqual(r.status_code, 302)
        html = self.client.get("/").get_data(as_text=True)
        for lpn in (0, 1, 2):
            self.assertIn(f"LPN{lpn}", html)
        self.assertIn("释放全部未用名额", html)
        self.assertIn("关键页预留", html)
        # 表单释放单个名额 -> 302，组仍 active（剩 2）
        r = self.client.post("/reserve/release", data={"lpn": "1"})
        self.assertEqual(r.status_code, 302)
        s = self.client.get("/api/state").get_json()["state"]
        self.assertTrue(s["reservation"]["active"])
        self.assertEqual(s["reservation"]["pending_count"], 2)
        # 表单整组释放 -> 组结束，登记表单重新出现
        r = self.client.post("/reserve/release")
        self.assertEqual(r.status_code, 302)
        s = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(s["reservation"]["active"])
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('action="/reserve"', html)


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
        self.assertIn("虚拟闪存卷", r.get_data(as_text=True))
        self.assertIn("关键页预留", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
