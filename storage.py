"""虚拟闪存卷核心存储层。

几何参数：6 个擦除块 × 每块 4 页 = 24 个物理页，16 个逻辑页。
所有状态持久化在 SQLite 中，进程重启后可继续未完成的回收。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime

# ---- 卷几何参数 -----------------------------------------------------------
BLOCK_COUNT = 6
PAGES_PER_BLOCK = 4
TOTAL_PAGES = BLOCK_COUNT * PAGES_PER_BLOCK          # 24
LPN_COUNT = 16                                       # 开放的逻辑页数
FREE_FLOOR = 4                                       # 平时至少保留的空白页数
MAX_CONTENT = 4096
LOG_LIMIT = 200

# 物理页状态
FREE = "FREE"
VALID = "VALID"
INVALID = "INVALID"


class FlashError(Exception):
    """业务层面的可预期错误（如空间不足拒绝写入）。"""


class FlashStorage:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.environ.get(
            "FLASH_DB",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flash.db"),
        )
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        # app 层另有一把 threading.Lock 串行化写操作；连接本身允许跨线程使用
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    # ---- 建表 / 复位 -----------------------------------------------------
    def _init_schema(self) -> None:
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS blocks (
                block_id INTEGER PRIMARY KEY,
                erases   INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pages (
                ppn           INTEGER PRIMARY KEY,
                block_id      INTEGER NOT NULL,
                page_in_block INTEGER NOT NULL,
                state         TEXT NOT NULL,
                lpn           INTEGER,
                content       TEXT
            );
            CREATE TABLE IF NOT EXISTS mappings (
                lpn INTEGER PRIMARY KEY,
                ppn INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gc_status (
                id        INTEGER PRIMARY KEY CHECK (id = 1),
                active    INTEGER NOT NULL,
                block_id  INTEGER,
                next_off  INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS stats (
                key   TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS logs (
                id  INTEGER PRIMARY KEY AUTOINCREMENT,
                ts  TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reservation (
                id         INTEGER PRIMARY KEY CHECK (id = 1),
                status     TEXT NOT NULL,          -- active | completed | released
                total      INTEGER NOT NULL DEFAULT 0,
                fulfilled  INTEGER NOT NULL DEFAULT 0,
                released   INTEGER NOT NULL DEFAULT 0,
                created_ts TEXT NOT NULL,
                closed_ts  TEXT
            );
            CREATE TABLE IF NOT EXISTS reservation_items (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                lpn       INTEGER NOT NULL,
                status    TEXT NOT NULL,           -- pending | done | released
                created_ts TEXT NOT NULL,
                done_ts   TEXT,
                ppn       INTEGER
            );
            """
        )
        # 全新数据库：写入 6 个块、24 个空白页和初始统计
        if c.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0:
            for b in range(BLOCK_COUNT):
                c.execute("INSERT INTO blocks(block_id) VALUES (?)", (b,))
                for k in range(PAGES_PER_BLOCK):
                    ppn = b * PAGES_PER_BLOCK + k
                    c.execute(
                        "INSERT INTO pages(ppn, block_id, page_in_block, state)"
                        " VALUES (?,?,?,?)",
                        (ppn, b, k, FREE),
                    )
            c.execute("INSERT INTO gc_status(id, active, next_off) VALUES (1,0,0)")
            c.execute(
                "INSERT INTO stats(key,value) VALUES ('host_writes',0)"
            )
            c.execute(
                "INSERT INTO stats(key,value) VALUES ('relocation_writes',0)"
            )
            self._log("INIT", "虚拟闪存卷初始化：6 块 × 4 页，16 个逻辑页")
        c.commit()

    def reset(self) -> None:
        """清空全部数据并重新初始化（用于演练/测试）。"""
        c = self.conn
        for table in (
            "logs",
            "reservation_items",
            "reservation",
            "mappings",
            "pages",
            "blocks",
            "gc_status",
            "stats",
        ):
            c.execute(f"DELETE FROM {table}")
        c.commit()
        self._init_schema()

    # ---- 小工具 ----------------------------------------------------------
    def _log(self, kind: str, message: str) -> None:
        self.conn.execute(
            "INSERT INTO logs(ts, kind, message) VALUES (?,?,?)",
            (datetime.now().strftime("%H:%M:%S"), kind, message),
        )
        self.conn.execute(
            "DELETE FROM logs WHERE id NOT IN "
            "(SELECT id FROM logs ORDER BY id DESC LIMIT ?)",
            (LOG_LIMIT,),
        )

    def _stat(self, key: str) -> int:
        row = self.conn.execute(
            "SELECT value FROM stats WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else 0

    def _bump_stat(self, key: str, delta: int = 1) -> None:
        self.conn.execute(
            "INSERT INTO stats(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, delta),
        )

    def _gc(self) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM gc_status WHERE id=1"
        ).fetchone()

    def _free_pages(self, exclude_block: int | None = None) -> list[sqlite3.Row]:
        """返回空白物理页（可排除回收块），按 ppn 升序，即最先分配低号页。"""
        if exclude_block is None:
            rows = self.conn.execute(
                "SELECT * FROM pages WHERE state=? ORDER BY ppn", (FREE,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM pages WHERE state=? AND block_id<>? ORDER BY ppn",
                (FREE, exclude_block),
            ).fetchall()
        return rows

    def _valid_count_in_block(self, block_id: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM pages WHERE block_id=? AND state=?",
            (block_id, VALID),
        ).fetchone()[0]

    # ---- 关键逻辑页预留（名额保障） ---------------------------------------
    #
    # 预留组登记一组待写 LPN；整组容量检查通过才落账，同一时间只允许一组
    # active 预留。每个 LPN 对应一个「名额」：只有该页在登记后的首次主机
    # 写成功才把名额置为 done；写被拒绝时名额与原值都不动。未用名额可按
    # 页或整组释放。
    #
    # 容量口径（共用空白页模型，需求允许的两种口径之一）：
    #   GC 活动块 B 内还有 V 个 VALID 页待搬迁；预留组有 R 个待兑现名额，
    #   其中 r_in 个 LPN 当前的有效旧页就在 B 内——它们的预留写一旦先于
    #   搬迁发生，会直接把 B 内那页置失效，从而省掉一次搬迁（这次主机写
    #   消耗的 1 张块外空白页同时兑现了名额与搬迁需求，即「共用一张空白
    #   页」）。因此保证全部名额可直接兑现、GC 可走完所需的块外空白页
    #   下界为 need = V + R - r_in。
    # 每次分配（主机写 / GC 搬迁）前都模拟事件后的 (F,V,R,r_in) 并要求
    # F' >= need'；不满足时：主机写拒绝（保留原值与名额），GC 搬迁则停
    # 在原处返回 reservation_blocked，等相关名额兑现或释放。

    RESERVE_MODEL = "shared-blank-page"

    def _now(self) -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _reservation_row(self) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM reservation WHERE id=1"
        ).fetchone()

    def _active_reservation(self) -> sqlite3.Row | None:
        row = self._reservation_row()
        return row if row is not None and row["status"] == "active" else None

    def _pending_reservation_lpns(self) -> list[int]:
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT lpn FROM reservation_items WHERE status='pending' ORDER BY lpn"
            ).fetchall()
        ]

    def _count_lpns_mapped_in_block(self, lpns, block_id: int | None) -> int:
        """给定 LPN 集合中，当前映射有效页位于 block_id 内的数量。

        只依赖 mappings/pages，因此对「尚未落账的候选预留组」同样可用。
        """
        if block_id is None or not lpns:
            return 0
        marks = ",".join("?" * len(lpns))
        return self.conn.execute(
            "SELECT COUNT(*) FROM mappings m "
            "JOIN pages p ON p.ppn = m.ppn "
            "WHERE p.block_id=? AND p.state=? AND m.lpn IN (" + marks + ")",
            (block_id, VALID, *lpns),
        ).fetchone()[0]

    def _reserve_budget(self, block_id: int | None, candidate_lpns: list[int]) -> dict:
        """计算当前容量保障口径的各项计数与需求下界。

        candidate_lpns 可以是已落账的待兑现名额 LPN，也可以是登记前的
        候选组（此时名额尚未写入 reservation_items）。
        """
        if block_id is None:
            free_rows = self._free_pages(exclude_block=None)
            f_out = len(free_rows)
            v_left = 0
            r_in = 0
        else:
            f_out = len(self._free_pages(exclude_block=block_id))
            v_left = self._valid_count_in_block(block_id)
            r_in = self._count_lpns_mapped_in_block(candidate_lpns, block_id)
        r_pending = len(candidate_lpns)
        need = v_left + r_pending - r_in
        return {
            "pool_free": f_out,          # 可分配空白页（GC 中为块外）
            "valid_in_block": v_left,    # V
            "pending": r_pending,        # R
            "in_block_reserved": r_in,   # r_in
            "need": need,                # 保障下界
            "model": self.RESERVE_MODEL,
            "reclaim_block": block_id,
        }

    def _reservation_snapshot(self) -> dict | None:
        row = self._reservation_row()
        if row is None:
            return None
        items = [
            dict(r)
            for r in self.conn.execute(
                "SELECT lpn, status, created_ts, done_ts, ppn "
                "FROM reservation_items ORDER BY id"
            ).fetchall()
        ]
        gc = self._gc()
        block_id = gc["block_id"] if gc["active"] else None
        pending_lpns = [it["lpn"] for it in items if it["status"] == "pending"]
        budget = self._reserve_budget(block_id, pending_lpns)
        return {
            "active": row["status"] == "active",
            "status": row["status"],
            "total": row["total"],
            "fulfilled": row["fulfilled"],
            "released": row["released"],
            "pending_count": len(pending_lpns),
            "created_ts": row["created_ts"],
            "closed_ts": row["closed_ts"],
            "items": items,
            "budget": budget,
        }

    @staticmethod
    def parse_lpn_list(raw) -> list[int]:
        """把表单/JSON 传入的 LPN 列表解析为去重后的 int 列表（保序）。"""
        if raw is None:
            return []
        if isinstance(raw, int):
            raw = [raw]
        if isinstance(raw, str):
            tokens = raw.replace("，", ",").replace("、", ",").replace(";", ",").replace("；", ",")
            tokens = tokens.split(",")
        elif isinstance(raw, (list, tuple)):
            tokens = []
            for part in raw:
                if isinstance(part, int):
                    tokens.append(str(part))
                else:
                    tokens.extend(str(part).replace("，", ",").split(","))
        else:
            raise FlashError("预留页列表格式不正确")
        lpns: list[int] = []
        seen: set[int] = set()
        for tok in tokens:
            tok = tok.strip()
            if not tok:
                continue
            try:
                lpn = int(tok)
            except ValueError:
                raise FlashError(f"逻辑页号必须是整数：{tok!r}")
            if not (0 <= lpn < LPN_COUNT):
                raise FlashError(f"逻辑页号必须在 0~{LPN_COUNT - 1} 之间：LPN{lpn}")
            if lpn not in seen:
                seen.add(lpn)
                lpns.append(lpn)
        return lpns

    def create_reservation(self, lpns) -> dict:
        """登记一组待写页：整组容量检查通过才确认；已有 active 组则拒绝。"""
        lpns = self.parse_lpn_list(lpns)
        if not lpns:
            raise FlashError("请至少登记一个待写逻辑页（LPN 0~15）")
        if self._active_reservation() is not None:
            cur = self._reservation_snapshot()
            pending = [it["lpn"] for it in cur["items"] if it["status"] == "pending"]
            self._log(
                "RESERVE-REJECT",
                f"预留登记被拒绝：同一时间只允许一组预留，当前组仍有待写页 {pending}",
            )
            self.conn.commit()
            raise FlashError(
                f"同一时间只允许一组预留：当前组尚未结束（待写 LPN{pending}）。"
                "请先兑现或释放该组未用名额，再登记新的一组。"
            )

        c = self.conn
        gc = self._gc()
        block_id = gc["block_id"] if gc["active"] else None
        budget = self._reserve_budget(block_id, lpns)
        if budget["pool_free"] < budget["need"]:
            reason = self._reserve_fit_message(lpns, budget, creating=True)
            self._log("RESERVE-REJECT", "整组预留放不下，未确认任何名额：" + reason)
            c.commit()
            raise FlashError(reason)

        ts = self._now()
        # 上一组已结束：清掉其明细，单例行复用为当前组
        c.execute("DELETE FROM reservation_items")
        c.execute(
            "INSERT INTO reservation(id, status, total, fulfilled, released, "
            "created_ts, closed_ts) VALUES (1,'active',?,?,?,?,NULL) "
            "ON CONFLICT(id) DO UPDATE SET status='active', total=excluded.total, "
            "fulfilled=0, released=0, created_ts=excluded.created_ts, closed_ts=NULL",
            (len(lpns), 0, 0, ts),
        )
        for lpn in lpns:
            c.execute(
                "INSERT INTO reservation_items(lpn, status, created_ts) VALUES (?, 'pending', ?)",
                (lpn, ts),
            )
        where = f"回收中 B{block_id}" if block_id is not None else "回收空闲"
        self._log(
            "RESERVE-CREATE",
            f"已确认整组预留 {len(lpns)} 页 LPN{lpns}（{where}）："
            f"块外空白 {budget['pool_free']} ≥ 保障需求 {budget['need']}"
            f"（V={budget['valid_in_block']} + R={budget['pending']} "
            f"− r_in={budget['in_block_reserved']}，共用空白页口径）；"
            "名额将在各页首次写入成功时逐个兑现",
        )
        c.commit()
        return self._reservation_snapshot()

    def release_reservation(self, lpn: int | None = None) -> dict:
        """释放未用名额：lpn=None 释放整组全部待写名额；否则只释放该页。"""
        row = self._active_reservation()
        if row is None:
            raise FlashError("当前没有进行中的预留组，无可释放的名额")
        c = self.conn
        ts = self._now()
        if lpn is None:
            pending = [
                r[0]
                for r in c.execute(
                    "SELECT lpn FROM reservation_items WHERE status='pending' ORDER BY lpn"
                ).fetchall()
            ]
            if not pending:
                # 理论上 active 组必有 pending（最后一个兑现时会自动结组）
                c.execute(
                    "UPDATE reservation SET status='completed', closed_ts=? WHERE id=1", (ts,)
                )
                c.commit()
                return self._reservation_snapshot()
            marks = ",".join("?" * len(pending))
            c.execute(
                f"UPDATE reservation_items SET status='released' "
                f"WHERE status='pending' AND lpn IN ({marks})",
                pending,
            )
            c.execute(
                "UPDATE reservation SET status='released', "
                "released=released+?, closed_ts=? WHERE id=1",
                (len(pending), ts),
            )
            self._log(
                "RESERVE-RELEASE",
                f"释放整组未用名额 {len(pending)} 个：LPN{pending}；"
                "保障容量即刻放宽，回收可继续推进",
            )
        else:
            self._check_lpn(lpn)
            item = c.execute(
                "SELECT * FROM reservation_items WHERE lpn=? AND status='pending'",
                (lpn,),
            ).fetchone()
            if item is None:
                raise FlashError(f"LPN{lpn} 不在当前预留组的待写列表中，无需释放")
            c.execute(
                "UPDATE reservation_items SET status='released' WHERE id=? AND lpn=?",
                (item["id"], lpn),
            )
            c.execute(
                "UPDATE reservation SET released=released+1 WHERE id=1"
            )
            left = c.execute(
                "SELECT COUNT(*) FROM reservation_items WHERE status='pending'"
            ).fetchone()[0]
            if left == 0:
                c.execute(
                    "UPDATE reservation SET status='released', closed_ts=? WHERE id=1", (ts,)
                )
            self._log(
                "RESERVE-RELEASE",
                f"释放预留名额 LPN{lpn}（剩余待写 {left} 页）；"
                "若回收正等待该页兑现，现在可继续",
            )
        c.commit()
        return self._reservation_snapshot()

    def _reserve_fit_message(self, lpns: list[int], budget: dict, creating: bool) -> str:
        b = budget
        head = "整组预留留不下" if creating else "本次分配会破坏预留保障"
        return (
            f"{head}：当前块外空白页 {b['pool_free']}，按共用空白页口径需要 "
            f"{b['need']} 张（回收块剩余有效 V={b['valid_in_block']} + "
            f"待兑现名额 R={b['pending']} − 可由预留写省去的搬迁 "
            f"r_in={b['in_block_reserved']}），还差 {b['need'] - b['pool_free']} 张。"
            + (f"本组 LPN{lpns} 无法整体确认，未登记任何名额。" if creating
               else "请先兑现或释放相关预留名额，或等回收擦除腾页后再试。")
        )

    def _write_reserve_gate(self, lpn: int, old_row: sqlite3.Row | None) -> tuple[bool, str]:
        """主机写准入（预留组存在时）：模拟写后不变量。返回 (ok, reason)。"""
        res = self._active_reservation()
        if res is None:
            return True, ""
        gc = self._gc()
        block_id = gc["block_id"] if gc["active"] else None
        pending = self._pending_reservation_lpns()
        budget = self._reserve_budget(block_id, pending)
        f_now = budget["pool_free"]
        v_now = budget["valid_in_block"]
        r_in_now = budget["in_block_reserved"]

        old_in_b = bool(
            block_id is not None and old_row is not None and old_row["block_id"] == block_id
        )
        is_reserved = lpn in pending

        # 事件后计数：本次写必消耗 1 张池内空白页
        f1 = f_now - 1
        v1 = v_now - (1 if old_in_b else 0)
        r1 = len(pending) - (1 if is_reserved else 0)
        r_in1 = r_in_now - (1 if (is_reserved and old_in_b) else 0)
        need1 = v1 + r1 - r_in1
        if f1 >= need1:
            return True, ""

        what = "预留页" if is_reserved else "普通主机写"
        msg = (
            f"{what} LPN{lpn} 被预留保障准入拒绝：若写入将消耗最后一张块外空白页，"
            f"写后保障需求 {need1}（V'={v1}+R'={r1}−r_in'={r_in1}）> 可用 {f1}。"
            "为保证其余预留名额能直接兑现，本次写入不执行，原值与名额均保留。"
        )
        return False, msg

    def _relocate_reserve_gate(self, block_id: int, page: sqlite3.Row) -> tuple[bool, dict]:
        """GC 搬迁准入（预留组存在时）：模拟搬迁后不变量。

        不满足时返回 (False, detail)，由 gc_step 停在原处（不推进 next_off、
        不做任何页改动），并给出可操作的原因。
        """
        res = self._active_reservation()
        if res is None:
            return True, {}
        pending = self._pending_reservation_lpns()
        budget = self._reserve_budget(block_id, pending)
        f_now = budget["pool_free"]
        v_now = budget["valid_in_block"]
        r_in_now = budget["in_block_reserved"]
        x = page["lpn"]
        x_reserved = x in pending

        # 搬迁消耗 1 张块外空白页；本页变 INVALID，V 减 1；名额不兑现
        # （搬迁不是预留页的主机写）。若被搬的正是待兑现预留页，它的映射
        # 离开回收块，原先的「写省搬迁」重叠消失，r_in 减 1。
        f1 = f_now - 1
        v1 = v_now - 1
        r1 = len(pending)
        r_in1 = r_in_now - (1 if x_reserved else 0)
        need1 = v1 + r1 - r_in1
        detail = {
            "pool_free_now": f_now,
            "need_now": budget["need"],
            "f_after": f1,
            "need_after": need1,
            "v_after": v1,
            "r_after": r1,
            "r_in_after": r_in1,
            "next_lpn": x,
            "next_ppn": page["ppn"],
            "next_offset": page["page_in_block"],
            "lpn_is_reserved": x_reserved,
        }
        if f1 >= need1:
            return True, detail

        if x_reserved:
            hint = (
                f"下一步搬迁 LPN{x}（PPN{page['ppn']}，正是本组待写页）会先用掉"
                f"一张块外空白页，使该预留写原本可省去的搬迁重叠失效；"
                f"搬完后保障需求 {need1} > 剩余空白 {f1}。"
            )
            action = f"请先在网页对 LPN{x} 执行写入（该写与搬迁共用同一张空白页并直接兑现名额），" \
                     f"或释放 LPN{x} 的名额（也可释放整组），回收即从 #{{off}} 继续。".format(
                         off=page["page_in_block"]
                     )
        else:
            hint = (
                f"下一步搬迁 LPN{x}（PPN{page['ppn']}）会占掉预留保障所需的空白页："
                f"搬完后保障需求 {need1}（V'={v1}+R'={r1}−r_in'={r_in1}）"
                f"> 剩余块外空白 {f1}。"
            )
            action = "请先兑现或释放相关预留名额（释放后保障需求立即下降），回收即从原处继续。"
        reason = (
            f"回收停在 B{block_id} 位置 #{page['page_in_block']}（PPN{page['ppn']}）未推进："
            + hint + action
        )
        detail["reason"] = reason
        return False, detail

    def _gc_preview(self) -> dict:
        """供状态快照/网页展示的「下一步回收动作」预判（不落任何改动）。"""
        gc = self._gc()
        if not gc["active"]:
            return {"active": False}
        block_id = gc["block_id"]
        off = gc["next_off"]
        preview: dict = {
            "active": True,
            "block_id": block_id,
            "next_off": off,
            "stage": "erase" if off >= PAGES_PER_BLOCK else "page",
            "blocked": False,
            "block_reason": None,
        }
        if off >= PAGES_PER_BLOCK:
            preview["valid_left"] = self._valid_count_in_block(block_id)
            return preview
        page = self.conn.execute(
            "SELECT * FROM pages WHERE block_id=? AND page_in_block=?",
            (block_id, off),
        ).fetchone()
        preview["ppn"] = page["ppn"]
        preview["page_state"] = page["state"]
        preview["lpn"] = page["lpn"]
        if page["state"] == VALID:
            ok, detail = self._relocate_reserve_gate(block_id, page)
            if not ok:
                preview["blocked"] = True
                preview["block_reason"] = detail["reason"]
                preview["gate"] = detail
        return preview

    # ---- 读 --------------------------------------------------------------
    def read_page(self, lpn: int) -> dict:
        self._check_lpn(lpn)
        row = self.conn.execute(
            "SELECT p.ppn, p.content, p.state FROM mappings m "
            "JOIN pages p ON p.ppn = m.ppn WHERE m.lpn=?",
            (lpn,),
        ).fetchone()
        if row is None:
            raise FlashError(f"逻辑页 {lpn} 尚未写入，无内容可读")
        if row["state"] != VALID:
            # 理论上不会发生：映射始终指向 VALID 页
            raise FlashError(f"逻辑页 {lpn} 的映射不一致（物理页状态 {row['state']}）")
        return {"lpn": lpn, "ppn": row["ppn"], "content": row["content"]}

    # ---- 主机写 ----------------------------------------------------------
    def write_host(self, lpn: int, content: str) -> dict:
        """主机写：成功返回落点信息；空间不足则拒绝且保留原值。"""
        self._check_lpn(lpn)
        if not isinstance(content, str):
            raise FlashError("内容必须是文本")
        content = content.strip()
        if not content:
            raise FlashError("写入内容不能为空")
        if len(content) > MAX_CONTENT:
            raise FlashError(f"内容过长，上限 {MAX_CONTENT} 字符")

        c = self.conn
        gc = self._gc()
        gc_active = bool(gc["active"])
        reclaim_block = gc["block_id"] if gc_active else None

        # 块外空白页（回收中的搬迁和新写都不允许落在回收块内）
        free_outside = self._free_pages(exclude_block=reclaim_block)
        f_out = len(free_outside)

        old = c.execute(
            "SELECT m.ppn, p.block_id, p.state FROM mappings m "
            "JOIN pages p ON p.ppn=m.ppn WHERE m.lpn=?",
            (lpn,),
        ).fetchone()
        old_in_reclaim = bool(
            gc_active and old is not None and old["block_id"] == reclaim_block
        )

        # ---- 预留组存在时：统一走名额保障准入 ----------------------------
        res_active = self._active_reservation() is not None
        reserved_lpn = res_active and lpn in self._pending_reservation_lpns()

        if res_active:
            ok, gate_msg = self._write_reserve_gate(lpn, old)
            if not ok:
                self._log("WRITE-REJECT", gate_msg)
                c.commit()
                raise FlashError(gate_msg)
            if not gc_active and not reserved_lpn and f_out < FREE_FLOOR + 1:
                # 预留期间，普通（非预留）主机写平时仍受 4 空白页底线约束
                self._log(
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：当前空白页 {f_out}，"
                    f"需保留 {FREE_FLOOR} 个空白页，原值保留",
                )
                c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：当前空白页仅 {f_out} 个，"
                    f"平时至少保留 {FREE_FLOOR} 个空白页。原内容保持不变。"
                )
        elif gc_active:
            # ---- 准入判断：保证回收块剩余有效页一定能迁完 --------------------
            v_left = self._valid_count_in_block(reclaim_block)
            # 若本 LPN 的旧有效页就在回收块，本次写会让待迁有效页少 1
            need = v_left if old_in_reclaim else v_left + 1
            if f_out < need:
                self._log(
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：块外空白页 {f_out} < 需求 {need}"
                    f"（回收块 B{reclaim_block} 剩余有效页 {v_left}），原值保留",
                )
                c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：回收块 B{reclaim_block} 还有 {v_left} 个"
                    f"有效页待搬迁，块外空白页仅 {f_out} 个，需求 {need} 个。"
                    "原内容保持不变。"
                )
        else:
            # 平时：写完后至少保留 4 个空白页
            if f_out < FREE_FLOOR + 1:
                self._log(
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：当前空白页 {f_out}，"
                    f"需保留 {FREE_FLOOR} 个空白页，原值保留",
                )
                c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：当前空白页仅 {f_out} 个，"
                    f"平时至少保留 {FREE_FLOOR} 个空白页。原内容保持不变。"
                )

        # ---- 落实写入：分配块外最低号空白页 ------------------------------
        dest = free_outside[0]
        old_ppn = old["ppn"] if old is not None else None
        c.execute(
            "UPDATE pages SET state=?, lpn=?, content=? WHERE ppn=?",
            (VALID, lpn, content, dest["ppn"]),
        )
        c.execute(
            "INSERT INTO mappings(lpn,ppn) VALUES(?,?) "
            "ON CONFLICT(lpn) DO UPDATE SET ppn=excluded.ppn",
            (lpn, dest["ppn"]),
        )
        if old_ppn is not None:
            c.execute(
                "UPDATE pages SET state=?, lpn=NULL, content=NULL WHERE ppn=?",
                (INVALID, old_ppn),
            )
        self._bump_stat("host_writes")
        self._log(
            "HOST-WRITE",
            f"主机写 LPN{lpn} -> PPN{dest['ppn']}(B{dest['block_id']})"
            + (f"，旧页 PPN{old_ppn} 失效" if old_ppn is not None else "（首次写）"),
        )

        # ---- 预留名额兑现：仅在本次写入成功后消耗该 LPN 的名额 ------------
        reservation_fulfilled = False
        if res_active and reserved_lpn:
            ts = self._now()
            cur = c.execute(
                "UPDATE reservation_items SET status='done', done_ts=?, ppn=? "
                "WHERE lpn=? AND status='pending'",
                (ts, dest["ppn"], lpn),
            )
            if cur.rowcount == 1:
                reservation_fulfilled = True
                c.execute(
                    "UPDATE reservation SET fulfilled=fulfilled+1 WHERE id=1"
                )
                left = c.execute(
                    "SELECT COUNT(*) FROM reservation_items WHERE status='pending'"
                ).fetchone()[0]
                if left == 0:
                    c.execute(
                        "UPDATE reservation SET status='completed', closed_ts=? "
                        "WHERE id=1",
                        (ts,),
                    )
                self._log(
                    "RESERVE-FULFILL",
                    f"预留页 LPN{lpn} 首次写入成功 -> PPN{dest['ppn']}，"
                    f"名额兑现（本组剩余待写 {left} 页）",
                )

        c.commit()
        return {
            "accepted": True,
            "lpn": lpn,
            "ppn": dest["ppn"],
            "block_id": dest["block_id"],
            "old_ppn": old_ppn,
            "free_after": len(self._free_pages(reclaim_block)),
            "reservation_fulfilled": reservation_fulfilled,
        }

    # ---- 回收 ------------------------------------------------------------
    def _pick_reclaim_block(self) -> sqlite3.Row | None:
        """挑选含失效页的块：失效页最多优先，同数取块号最小。"""
        return self.conn.execute(
            "SELECT block_id, COUNT(*) AS invalid_n FROM pages "
            "WHERE state=? GROUP BY block_id "
            "HAVING invalid_n > 0 ORDER BY invalid_n DESC, block_id ASC LIMIT 1",
            (INVALID,),
        ).fetchone()

    def gc_step(self) -> dict:
        """推进一步回收；空闲时自动挑选含失效页的块并处理第 1 页。"""
        c = self.conn
        gc = self._gc()

        # 空闲：先选块
        if not gc["active"]:
            cand = self._pick_reclaim_block()
            if cand is None:
                self._log("GC", "回收请求：没有含失效页的块，无需回收")
                c.commit()
                return {"action": "idle_no_candidate", "message": "没有含失效页的块，无需回收"}
            block_id = cand["block_id"]
            valid_n = self._valid_count_in_block(block_id)
            f_out = len(self._free_pages(exclude_block=block_id))
            res_on = self._active_reservation() is not None
            if f_out < valid_n and not res_on:
                # 无预留时按既有准入不变量不会发生；有预留时交由逐页
                # 搬迁的预留保障闸门决定：能搬则搬，否则停在原处说明原因
                raise FlashError(
                    f"无法回收 B{block_id}：块外空白页 {f_out} < 待迁有效页 {valid_n}"
                )
            c.execute(
                "UPDATE gc_status SET active=1, block_id=?, next_off=0 WHERE id=1",
                (block_id,),
            )
            start_msg = (
                f"选定回收块 B{block_id}（含 {cand['invalid_n']} 个失效页、"
                f"{valid_n} 个有效页），块外空白页 {f_out} 个"
            )
            if res_on:
                pending = self._pending_reservation_lpns()
                budget = self._reserve_budget(block_id, pending)
                start_msg += (
                    f"；存在进行中的预留组 LPN{pending}，保障口径 need="
                    f"{budget['need']}（V={budget['valid_in_block']}+R={budget['pending']}"
                    f"−r_in={budget['in_block_reserved']}），冲突搬迁将暂停等待兑现/释放"
                )
            self._log("GC-START", start_msg)
            gc = self._gc()

        block_id = gc["block_id"]
        offset = gc["next_off"]

        # 哨兵步骤：4 页已处理完，本步专门做“无有效页才能擦除”的检查
        if offset >= PAGES_PER_BLOCK:
            return self._erase_reclaim_block(block_id)

        page = c.execute(
            "SELECT * FROM pages WHERE block_id=? AND page_in_block=?",
            (block_id, offset),
        ).fetchone()
        result = {"block_id": block_id, "offset": offset, "ppn": page["ppn"]}

        if page["state"] == VALID:
            # 预留保障：若本次搬迁会占掉余下名额所需的空白页，回收停在原处
            gate_ok, gate_detail = self._relocate_reserve_gate(block_id, page)
            if not gate_ok:
                result.update(
                    action="reservation_blocked",
                    blocked=True,
                    lpn=page["lpn"],
                    reason=gate_detail["reason"],
                    gate=gate_detail,
                    message=gate_detail["reason"],
                )
                self._log("RESERVE-BLOCK", gate_detail["reason"])
                c.commit()
                return result
            # 搬迁：目标必须是回收块之外的空白页
            free_outside = self._free_pages(exclude_block=block_id)
            if not free_outside:
                raise FlashError("回收块外已无空白页，无法搬迁（不应发生，写入准入应已拦截）")
            dest = free_outside[0]
            c.execute(
                "UPDATE pages SET state=?, lpn=?, content=? WHERE ppn=?",
                (VALID, page["lpn"], page["content"], dest["ppn"]),
            )
            c.execute(
                "UPDATE mappings SET ppn=? WHERE lpn=?",
                (dest["ppn"], page["lpn"]),
            )
            c.execute(
                "UPDATE pages SET state=?, lpn=NULL, content=NULL WHERE ppn=?",
                (INVALID, page["ppn"]),
            )
            self._bump_stat("relocation_writes")
            result.update(
                action="relocated",
                lpn=page["lpn"],
                new_ppn=dest["ppn"],
                message=(
                    f"搬迁 LPN{page['lpn']}：PPN{page['ppn']}(B{block_id}) "
                    f"-> PPN{dest['ppn']}(B{dest['block_id']})"
                ),
            )
            self._log("GC-MOVE", result["message"])
        elif page["state"] == INVALID:
            result.update(action="skipped_invalid",
                          message=f"PPN{page['ppn']} 是失效页，直接跳过")
            self._log("GC-SKIP", result["message"])
        else:  # FREE：候选块尾部可能有从未写入的空白页
            result.update(action="skipped_free",
                          message=f"PPN{page['ppn']} 本就是空白页，跳过")
            self._log("GC-SKIP", result["message"])

        next_off = offset + 1
        if next_off >= PAGES_PER_BLOCK:
            # 4 页已逐页处理完：记录哨兵位置，下一步再做擦除检查
            c.execute(
                "UPDATE gc_status SET next_off=? WHERE id=1", (next_off,)
            )
            result.update(finished_pages=True, next_off=next_off,
                          message=result["message"] + "；4 页已全部处理完，下一步执行擦除检查")
        else:
            c.execute(
                "UPDATE gc_status SET next_off=? WHERE id=1", (next_off,)
            )
            result.update(finished=False, next_off=next_off)
        c.commit()
        return result

    def _erase_reclaim_block(self, block_id: int) -> dict:
        """哨兵步骤：确认块内没有有效页后才能整块擦除。"""
        c = self.conn
        valid_left = self._valid_count_in_block(block_id)
        if valid_left != 0:
            raise FlashError(f"B{block_id} 仍有 {valid_left} 个有效页，禁止擦除")
        c.execute(
            "UPDATE pages SET state=?, lpn=NULL, content=NULL WHERE block_id=?",
            (FREE, block_id),
        )
        c.execute(
            "UPDATE blocks SET erases=erases+1 WHERE block_id=?", (block_id,)
        )
        c.execute(
            "UPDATE gc_status SET active=0, block_id=NULL, next_off=0 WHERE id=1"
        )
        erases = c.execute(
            "SELECT erases FROM blocks WHERE block_id=?", (block_id,)
        ).fetchone()[0]
        result = {
            "block_id": block_id,
            "action": "erased",
            "finished": True,
            "erases": erases,
            "message": f"B{block_id} 已无有效页，整块擦除完成（该块累计擦除 {erases} 次）",
        }
        self._log("GC-ERASE", result["message"])
        c.commit()
        return result

    # ---- 快照 ------------------------------------------------------------
    def state(self) -> dict:
        c = self.conn
        gc = self._gc()
        blocks = []
        for b in range(BLOCK_COUNT):
            pages = [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM pages WHERE block_id=? ORDER BY page_in_block",
                    (b,),
                ).fetchall()
            ]
            erases = c.execute(
                "SELECT erases FROM blocks WHERE block_id=?", (b,)
            ).fetchone()[0]
            blocks.append({"block_id": b, "erases": erases, "pages": pages})

        lpns = []
        for lpn in range(LPN_COUNT):
            row = c.execute(
                "SELECT m.ppn, p.content FROM mappings m "
                "JOIN pages p ON p.ppn=m.ppn WHERE m.lpn=?",
                (lpn,),
            ).fetchone()
            lpns.append(
                {
                    "lpn": lpn,
                    "ppn": row["ppn"] if row else None,
                    "content": row["content"] if row else None,
                }
            )

        free_pages = self._free_pages()
        gc_view = {
            "active": bool(gc["active"]),
            "block_id": gc["block_id"],
            "next_off": gc["next_off"],
        }
        gc_view.update(self._gc_preview())
        return {
            "geometry": {
                "block_count": BLOCK_COUNT,
                "pages_per_block": PAGES_PER_BLOCK,
                "total_pages": TOTAL_PAGES,
                "lpn_count": LPN_COUNT,
                "free_floor": FREE_FLOOR,
            },
            "blocks": blocks,
            "lpns": lpns,
            "mappings": [dict(r) for r in c.execute("SELECT * FROM mappings ORDER BY lpn")],
            "gc": gc_view,
            "reservation": self._reservation_snapshot(),
            "stats": {
                "host_writes": self._stat("host_writes"),
                "relocation_writes": self._stat("relocation_writes"),
                "total_erases": c.execute(
                    "SELECT COALESCE(SUM(erases),0) FROM blocks"
                ).fetchone()[0],
                "free_pages": len(free_pages),
                "free_pages_outside_reclaim": len(
                    self._free_pages(
                        gc["block_id"] if gc["active"] else None
                    )
                ),
            },
            "logs": [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM logs ORDER BY id DESC LIMIT 60"
                ).fetchall()
            ],
        }

    # ---- 演练样例 --------------------------------------------------------
    def seed_demo_1(self) -> None:
        """样例 1：制造两个全失效块，回收时无需搬迁、直接擦除。"""
        self.reset()
        for lpn in range(12):  # 写满 B0/B1/B2
            self.write_host(lpn, f"d{lpn}")
        for lpn in range(4):   # B0 四页全部失效，新副本落入 B3
            self.write_host(lpn, f"u{lpn}")
        for lpn in range(4, 8):  # B1 四页全部失效，新副本落入 B4
            self.write_host(lpn, f"u{lpn}")
        self._log("DEMO", "已载入演练样例 1：B0、B1 为全失效块（回收只需擦除）")
        self.conn.commit()

    def seed_demo_2(self) -> None:
        """样例 2：回收块内有效/失效页混合，需要逐页搬迁后才能擦除。"""
        self.reset()
        for lpn in range(LPN_COUNT):  # 16 个逻辑页各写一次，占满 B0~B3
            self.write_host(lpn, f"v{lpn}")
        self.write_host(0, "v0-new")  # B0 内 PPN0/1 失效，PPN2/3 仍有效
        self.write_host(1, "v1-new")
        self._log(
            "DEMO",
            "已载入演练样例 2：B0 含 2 失效页 + 2 有效页（回收需搬迁 LPN2、LPN3）",
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _check_lpn(lpn: int) -> None:
        if not isinstance(lpn, int) or not (0 <= lpn < LPN_COUNT):
            raise FlashError(f"逻辑页号必须在 0~{LPN_COUNT - 1} 之间")
