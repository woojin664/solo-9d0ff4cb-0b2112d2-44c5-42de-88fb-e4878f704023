"""虚拟闪存卷核心存储层（冷热分置版）。

几何参数：6 个擦除块 × 每块 4 页 = 24 个物理页，16 个逻辑页。
所有状态（页状态、映射、回收进度、热逻辑页名单、统计与日志）都持久化在
SQLite 中，进程重启后可继续未完成的回收，热名单也保留。

冷热分置策略（与需求逐条对应）：
- 网页可填写「热逻辑页号」名单，名单内 LPN 为热页（反复改写），其余为冷页；
  旧卷/全新卷默认名单为空 = 全冷。改名单只影响之后的分配，已有页留在原处。
- 每个块的冷热按「覆盖后仍有效的旧页」（即当前 VALID 且在映射中的页）判定：
  全热=HOT、全冷=COLD、两类都有=MIXED、无有效页=EMPTY。
- 分配落点时用联合规划器一次性考虑「本次要写/搬的页」+「回收块内余下待迁页」，
  在块容量约束下求全局代价最小的落点方案：优先同类块、其次无有效页的空块，
  尽量避免制造混合块；确实无法分置时才允许混放。本次页取最优联合方案中为它
  预留的块，从而给余下页留出分置布局。
- 空间准入（4 空白页底线 / 回收中保证迁完）保持不变，规划器只在准入通过后
  选择落点；空间不足照样拒绝写入并保留原值。
"""
from __future__ import annotations

import os
import re
import sqlite3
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

# 逻辑页温度类
HOT = "HOT"
COLD = "COLD"
CLASS_LABEL = {HOT: "热", COLD: "冷"}

# 块温度类型
KIND_HOT = "HOT"          # 块内有效页全为热页
KIND_COLD = "COLD"        # 块内有效页全为冷页
KIND_MIXED = "MIXED"      # 热冷有效页都有
KIND_EMPTY = "EMPTY"      # 块内没有有效页（可能全 FREE，或含 INVALID 洞）

# 联合规划代价（标量；分隔布局的总代价上界为请求页数 ≤ 5，
# 任何混放/冲突代价都刻意设得更高，保证「能分置就分置」）
COST_EMPTY_PAGE = 1       # 放入无有效页的块（开新的同类区域），每页
COST_ADD_MIXED = 20       # 放入已经是 MIXED 的块，每页
COST_CLASH = 20           # 热页放进全冷块 / 冷页放进全热块，每页
COST_NEW_MIX = 200        # 一次分配使某个同质/空块变成热冷混合（每块）


class FlashError(Exception):
    """业务层面的可预期错误（如空间不足拒绝写入）。"""


def parse_hot_text(text: str | None) -> list[int]:
    """解析网页热名单文本：支持逗号（中英文）、空白、分号、顿号分隔。

    返回去重并升序排列的 LPN 列表；空文本返回空列表（= 全冷）。
    遇到无法识别或越界的页号抛 FlashError。
    """
    if text is None:
        return []
    tokens = re.split(r"[\s,，;；、]+", str(text).strip())
    lpns: list[int] = []
    for tok in tokens:
        if tok == "":
            continue
        try:
            n = int(tok)
        except (TypeError, ValueError):
            raise FlashError(
                f"热页号「{tok}」无法识别：请填写 0~{LPN_COUNT - 1} 的整数，"
                "用逗号或空格分隔，例如 0,1,2,3"
            )
        if not 0 <= n < LPN_COUNT:
            raise FlashError(f"热页号 {n} 超出范围（只允许 0~{LPN_COUNT - 1}）")
        if n not in lpns:
            lpns.append(n)
    return sorted(lpns)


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

    # ---- 建表 / 迁移 / 复位 ----------------------------------------------
    def _init_schema(self) -> None:
        c = self.conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS blocks (
                block_id   INTEGER PRIMARY KEY,
                erases     INTEGER NOT NULL DEFAULT 0,
                reloc_hot  INTEGER NOT NULL DEFAULT 0,
                reloc_cold INTEGER NOT NULL DEFAULT 0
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
            CREATE TABLE IF NOT EXISTS hot_list (
                lpn INTEGER PRIMARY KEY
            );
            """
        )
        # 旧版数据库平滑迁移：补齐分块搬迁计数列
        block_cols = {r["name"] for r in c.execute("PRAGMA table_info(blocks)")}
        for col in ("reloc_hot", "reloc_cold"):
            if col not in block_cols:
                c.execute(
                    f"ALTER TABLE blocks ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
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
            for key in (
                "host_writes",
                "relocation_writes",
                "relocation_hot",
                "relocation_cold",
            ):
                c.execute("INSERT INTO stats(key,value) VALUES (?,0)", (key,))
            self._log(
                "INIT",
                "虚拟闪存卷初始化：6 块 × 4 页，16 个逻辑页；热名单为空（旧卷默认全冷）",
            )
        c.commit()

    def reset(self) -> None:
        """清空全部数据并重新初始化（用于演练/测试）。"""
        c = self.conn
        for table in (
            "logs",
            "mappings",
            "pages",
            "blocks",
            "gc_status",
            "stats",
            "hot_list",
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

    # ---- 热名单与温度判定 ------------------------------------------------
    def get_hot_lpns(self) -> list[int]:
        """当前热逻辑页名单（升序）；空列表表示全冷。"""
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT lpn FROM hot_list ORDER BY lpn"
            ).fetchall()
        ]

    def _hot_set(self) -> set[int]:
        return set(self.get_hot_lpns())

    def set_hot_lpns(self, lpns: list[int] | tuple[int, ...] | set[int]) -> list[int]:
        """整体替换热名单。只改名单，不搬动任何已有页；重启后保留。"""
        normalized: list[int] = []
        for n in lpns:
            try:
                n = int(n)
            except (TypeError, ValueError):
                raise FlashError(f"热页号必须是整数，收到：{n!r}")
            if not 0 <= n < LPN_COUNT:
                raise FlashError(f"热页号 {n} 超出范围（只允许 0~{LPN_COUNT - 1}）")
            if n not in normalized:
                normalized.append(n)
        normalized.sort()
        old = self.get_hot_lpns()
        c = self.conn
        c.execute("DELETE FROM hot_list")
        c.executemany("INSERT INTO hot_list(lpn) VALUES (?)", [(n,) for n in normalized])
        if old == normalized:
            self._log("HOT-LIST", f"热名单保持不变：{self._hot_text(normalized)}")
        else:
            added = [n for n in normalized if n not in old]
            removed = [n for n in old if n not in normalized]
            detail = []
            if added:
                detail.append(f"新增 {self._hot_text(added)}")
            if removed:
                detail.append(f"取消 {self._hot_text(removed)}")
            self._log(
                "HOT-LIST",
                f"热名单更新为 {self._hot_text(normalized)}"
                f"（{'；'.join(detail) if detail else '无变化'}）。"
                "已有页留在原处，之后的写入/搬迁按新名单分置",
            )
        c.commit()
        return normalized

    @staticmethod
    def _hot_text(lpns: list[int]) -> str:
        return "[" + ",".join(str(n) for n in lpns) + "]" if lpns else "空（全部按冷页）"

    def _class_of(self, lpn: int | None, hot: set[int]) -> str:
        return HOT if lpn is not None and lpn in hot else COLD

    @staticmethod
    def _block_kind(hot_valid: int, cold_valid: int) -> str:
        if hot_valid > 0 and cold_valid > 0:
            return KIND_MIXED
        if hot_valid > 0:
            return KIND_HOT
        if cold_valid > 0:
            return KIND_COLD
        return KIND_EMPTY

    def _block_temperature(
        self, block_id: int, hot: set[int], invalidate_ppn: int | None = None
    ) -> tuple[int, int, str]:
        """按「覆盖后仍有效的旧页」统计块内热/冷有效页数与类型。

        invalidate_ppn 是本次主机写即将失效的旧页：它在落实写入前仍标 VALID，
        但覆盖后不再有效，因此评估候选块冷热时把它扣除。
        """
        hot_n = cold_n = 0
        for r in self.conn.execute(
            "SELECT lpn FROM pages WHERE block_id=? AND state=?",
            (block_id, VALID),
        ).fetchall():
            if r["lpn"] in hot:
                hot_n += 1
            else:
                cold_n += 1
        if invalidate_ppn is not None:
            old = self.conn.execute(
                "SELECT block_id, lpn, state FROM pages WHERE ppn=?",
                (invalidate_ppn,),
            ).fetchone()
            if (
                old is not None
                and old["block_id"] == block_id
                and old["state"] == VALID
            ):
                if old["lpn"] in hot:
                    hot_n -= 1
                else:
                    cold_n -= 1
        return hot_n, cold_n, self._block_kind(hot_n, cold_n)

    # ---- 联合冷热分置规划器 ----------------------------------------------
    def _plan_allocation(
        self,
        current_cls: str,
        pending_classes: list[str],
        exclude_block: int | None,
        hot: set[int],
        invalidate_ppn: int | None = None,
    ) -> tuple[sqlite3.Row | None, dict | None]:
        """为「本次页 + 余下待迁页」联合选择物理落点。

        返回 (本次页应使用的空白页 Row, 规划详情)；无可用容量时返回 (None, None)。
        规划枚举所有把请求页分配到候选块（受每块 FREE 页数约束）的方案，
        取代价最小、签名字典序最小（确定性、低块号优先）的方案。
        """
        free_rows = self._free_pages(exclude_block=exclude_block)
        if not free_rows:
            return None, None

        free_ppns: dict[int, list[int]] = {}
        for r in free_rows:
            free_ppns.setdefault(r["block_id"], []).append(r["ppn"])
        for ppns in free_ppns.values():
            ppns.sort()

        blocks = sorted(free_ppns)
        caps = {b: len(free_ppns[b]) for b in blocks}
        if sum(caps.values()) < 1 + len(pending_classes):
            return None, None

        comp: dict[int, tuple[int, int, str]] = {
            b: self._block_temperature(b, hot, invalidate_ppn) for b in blocks
        }
        reqs = [current_cls] + list(pending_classes)
        n = len(reqs)

        best_key: tuple[int, tuple[int, ...]] | None = None
        best_assign: list[int] | None = None
        assign = [0] * n
        used = {b: 0 for b in blocks}

        def evaluate() -> tuple[int, tuple[int, ...]]:
            added_h = {b: 0 for b in blocks}
            added_c = {b: 0 for b in blocks}
            for i, cls in enumerate(reqs):
                b = assign[i]
                if cls == HOT:
                    added_h[b] += 1
                else:
                    added_c[b] += 1
            cost = 0
            for b in blocks:
                h0, c0, kind0 = comp[b]
                ah, ac = added_h[b], added_c[b]
                h1, c1 = h0 + ah, c0 + ac
                # 逐页放置代价：依据块在分配前的有效旧页构成
                for _ in range(ah):
                    if kind0 == KIND_COLD:
                        cost += COST_CLASH          # 热页进入全冷块
                    elif kind0 == KIND_MIXED:
                        cost += COST_ADD_MIXED
                    elif kind0 == KIND_EMPTY:
                        cost += COST_EMPTY_PAGE
                    # KIND_HOT 中放热页 = 同类，代价 0
                for _ in range(ac):
                    if kind0 == KIND_HOT:
                        cost += COST_CLASH          # 冷页进入全热块
                    elif kind0 == KIND_MIXED:
                        cost += COST_ADD_MIXED
                    elif kind0 == KIND_EMPTY:
                        cost += COST_EMPTY_PAGE
                    # KIND_COLD 中放冷页 = 同类，代价 0
                # 该块因本次分配新变成热冷混合（原本同质或无有效页）
                became_mixed = (h1 > 0 and c1 > 0) and not (h0 > 0 and c0 > 0)
                if became_mixed:
                    cost += COST_NEW_MIX
            return cost, tuple(assign)

        def dfs(i: int) -> None:
            nonlocal best_key, best_assign
            if i == n:
                key = evaluate()
                if best_key is None or key < best_key:
                    best_key = key
                    best_assign = list(assign)
                return
            for b in blocks:
                if used[b] < caps[b]:
                    assign[i] = b
                    used[b] += 1
                    dfs(i + 1)
                    used[b] -= 1

        dfs(0)
        if best_assign is None or best_key is None:
            return None, None

        current_block = best_assign[0]
        dest_ppn = free_ppns[current_block][0]  # 块内最低号空白页
        dest = self.conn.execute(
            "SELECT * FROM pages WHERE ppn=?", (dest_ppn,)
        ).fetchone()
        plan = {
            "requests": reqs,
            "assign": best_assign,
            "cost": best_key[0],
            "current_block": current_block,
            "current_kind": comp[current_block][2],
            "comp": {str(b): {"hot": comp[b][0], "cold": comp[b][1], "kind": comp[b][2]}
                     for b in blocks},
        }
        return dest, plan

    @staticmethod
    def _plan_text(plan: dict | None) -> str:
        """把联合规划结果压成一行中文，供日志/结果展示。"""
        if not plan:
            return ""
        parts = []
        for cls, b in zip(plan["requests"], plan["assign"]):
            parts.append(f"{CLASS_LABEL[cls]}→B{b}")
        return "联合分置规划[" + "，".join(parts) + f"]（代价 {plan['cost']}）"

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
        hot = self._hot_set()
        current_cls = self._class_of(lpn, hot)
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
        old_ppn = old["ppn"] if old is not None else None
        old_in_reclaim = bool(
            gc_active and old is not None and old["block_id"] == reclaim_block
        )

        # ---- 准入判断：保证回收块剩余有效页一定能迁完 --------------------
        if gc_active:
            v_left = self._valid_count_in_block(reclaim_block)
            # 若本 LPN 的旧有效页就在回收块，本次写会让待迁有效页少 1
            need = v_left if old_in_reclaim else v_left + 1
            if f_out < need:
                self._log(
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn}（{CLASS_LABEL[current_cls]}页）被拒绝："
                    f"块外空白页 {f_out} < 需求 {need}"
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
                    f"主机写 LPN{lpn}（{CLASS_LABEL[current_cls]}页）被拒绝："
                    f"当前空白页 {f_out}，需保留 {FREE_FLOOR} 个空白页，原值保留",
                )
                c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：当前空白页仅 {f_out} 个，"
                    f"平时至少保留 {FREE_FLOOR} 个空白页。原内容保持不变。"
                )

        # ---- 联合规划落点：本次新页 + 回收块内余下待迁页 ----------------
        pending_classes: list[str] = []
        if gc_active:
            pending_rows = c.execute(
                "SELECT ppn, lpn FROM pages WHERE block_id=? AND state=? "
                "ORDER BY page_in_block",
                (reclaim_block, VALID),
            ).fetchall()
            for r in pending_rows:
                # 本次改写的正是回收块内某 LPN 的旧页：该旧页将随写入失效，
                # 不再是待迁页
                if old_in_reclaim and r["ppn"] == old_ppn:
                    continue
                pending_classes.append(self._class_of(r["lpn"], hot))

        dest, plan = self._plan_allocation(
            current_cls=current_cls,
            pending_classes=pending_classes,
            exclude_block=reclaim_block,
            hot=hot,
            invalidate_ppn=old_ppn,
        )
        if dest is None:
            # 防御性检查：按上述准入不变量不会发生
            raise FlashError("找不到满足分置规划的空白页（不应发生，写入准入应已拦截）")

        # ---- 落实写入 ----------------------------------------------------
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
        kind_label = CLASS_LABEL[current_cls]
        msg = (
            f"主机写 {kind_label}页 LPN{lpn} -> PPN{dest['ppn']}"
            f"(B{dest['block_id']}·{self._kind_cn(plan['current_kind']) if plan else '?'})"
            + (f"，旧页 PPN{old_ppn} 失效" if old_ppn is not None else "（首次写）")
        )
        if plan and len(plan["assign"]) > 1:
            msg += "；" + self._plan_text(plan)
        self._log("HOST-WRITE", msg)
        c.commit()
        return {
            "accepted": True,
            "lpn": lpn,
            "cls": current_cls,
            "ppn": dest["ppn"],
            "block_id": dest["block_id"],
            "dest_kind": plan["current_kind"] if plan else None,
            "old_ppn": old_ppn,
            "free_after": len(self._free_pages(reclaim_block)),
            "plan": plan,
        }

    @staticmethod
    def _kind_cn(kind: str | None) -> str:
        return {
            KIND_HOT: "热块",
            KIND_COLD: "冷块",
            KIND_MIXED: "混合块",
            KIND_EMPTY: "空有效块",
        }.get(kind or "", kind or "?")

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
        hot = self._hot_set()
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
            if f_out < valid_n:
                # 防御性检查：按既有准入不变量不会发生
                raise FlashError(
                    f"无法回收 B{block_id}：块外空白页 {f_out} < 待迁有效页 {valid_n}"
                )
            c.execute(
                "UPDATE gc_status SET active=1, block_id=?, next_off=0 WHERE id=1",
                (block_id,),
            )
            temps = self._block_temperature(block_id, hot)
            self._log(
                "GC-START",
                f"选定回收块 B{block_id}（含 {cand['invalid_n']} 个失效页、"
                f"{valid_n} 个有效页：热 {temps[0]}/冷 {temps[1]}，"
                f"块类型 {self._kind_cn(temps[2])}），块外空白页 {f_out} 个",
            )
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
            cls = self._class_of(page["lpn"], hot)
            # 余下待迁页：回收块内除当前页外的全部 VALID 页（按页内偏移）
            pending_rows = c.execute(
                "SELECT ppn, lpn FROM pages WHERE block_id=? AND state=? "
                "AND ppn<>? ORDER BY page_in_block",
                (block_id, VALID, page["ppn"]),
            ).fetchall()
            pending_classes = [self._class_of(r["lpn"], hot) for r in pending_rows]

            # 联合规划：本次搬迁页 + 余下待迁页一起选块，给余下页预留分置布局
            dest, plan = self._plan_allocation(
                current_cls=cls,
                pending_classes=pending_classes,
                exclude_block=block_id,
                hot=hot,
            )
            if dest is None:
                raise FlashError("回收块外已无空白页，无法搬迁（不应发生，写入准入应已拦截）")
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
            self._bump_stat(
                "relocation_hot" if cls == HOT else "relocation_cold"
            )
            # 源块的分温度搬迁计数（用于网页查看各块搬迁计数）
            if cls == HOT:
                c.execute(
                    "UPDATE blocks SET reloc_hot=reloc_hot+1 WHERE block_id=?",
                    (block_id,),
                )
            else:
                c.execute(
                    "UPDATE blocks SET reloc_cold=reloc_cold+1 WHERE block_id=?",
                    (block_id,),
                )
            dest_kind_cn = self._kind_cn(plan["current_kind"] if plan else None)
            message = (
                f"搬迁{CLASS_LABEL[cls]}页 LPN{page['lpn']}："
                f"PPN{page['ppn']}(B{block_id}) "
                f"-> PPN{dest['ppn']}(B{dest['block_id']}·{dest_kind_cn})"
            )
            if plan and len(plan["assign"]) > 1:
                message += "；" + self._plan_text(plan)
            result.update(
                action="relocated",
                lpn=page["lpn"],
                cls=cls,
                new_ppn=dest["ppn"],
                new_block_id=dest["block_id"],
                dest_kind=plan["current_kind"] if plan else None,
                plan=plan,
                message=message,
            )
            self._log("GC-MOVE", message)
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
        row = c.execute(
            "SELECT erases, reloc_hot, reloc_cold FROM blocks WHERE block_id=?",
            (block_id,),
        ).fetchone()
        result = {
            "block_id": block_id,
            "action": "erased",
            "finished": True,
            "erases": row["erases"],
            "reloc_hot_total": row["reloc_hot"],
            "reloc_cold_total": row["reloc_cold"],
            "message": (
                f"B{block_id} 已无有效页，整块擦除完成（累计擦除 {row['erases']} 次；"
                f"该块历史迁出热页 {row['reloc_hot']}、冷页 {row['reloc_cold']}）"
            ),
        }
        self._log("GC-ERASE", result["message"])
        c.commit()
        return result

    # ---- 快照 ------------------------------------------------------------
    def state(self) -> dict:
        c = self.conn
        hot = self._hot_set()
        hot_lpns = sorted(hot)
        gc = self._gc()
        blocks = []
        total_valid_hot = total_valid_cold = 0
        for b in range(BLOCK_COUNT):
            pages = []
            b_hot = b_cold = 0
            for r in c.execute(
                "SELECT * FROM pages WHERE block_id=? ORDER BY page_in_block",
                (b,),
            ).fetchall():
                p = dict(r)
                if r["state"] == VALID and r["lpn"] is not None:
                    p["cls"] = self._class_of(r["lpn"], hot)
                    if p["cls"] == HOT:
                        b_hot += 1
                    else:
                        b_cold += 1
                else:
                    p["cls"] = None
                pages.append(p)
            brow = c.execute(
                "SELECT erases, reloc_hot, reloc_cold FROM blocks WHERE block_id=?",
                (b,),
            ).fetchone()
            total_valid_hot += b_hot
            total_valid_cold += b_cold
            blocks.append(
                {
                    "block_id": b,
                    "erases": brow["erases"],
                    "reloc_hot": brow["reloc_hot"],
                    "reloc_cold": brow["reloc_cold"],
                    "hot_valid": b_hot,
                    "cold_valid": b_cold,
                    "kind": self._block_kind(b_hot, b_cold),
                    "pages": pages,
                }
            )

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
                    "cls": HOT if lpn in hot else COLD,
                    "ppn": row["ppn"] if row else None,
                    "content": row["content"] if row else None,
                }
            )

        free_pages = self._free_pages()
        return {
            "geometry": {
                "block_count": BLOCK_COUNT,
                "pages_per_block": PAGES_PER_BLOCK,
                "total_pages": TOTAL_PAGES,
                "lpn_count": LPN_COUNT,
                "free_floor": FREE_FLOOR,
            },
            "hot_lpns": hot_lpns,
            "hot_set": hot_lpns,
            "blocks": blocks,
            "lpns": lpns,
            "mappings": [dict(r) for r in c.execute("SELECT * FROM mappings ORDER BY lpn")],
            "gc": {
                "active": bool(gc["active"]),
                "block_id": gc["block_id"],
                "next_off": gc["next_off"],
            },
            "stats": {
                "host_writes": self._stat("host_writes"),
                "relocation_writes": self._stat("relocation_writes"),
                "relocation_hot": self._stat("relocation_hot"),
                "relocation_cold": self._stat("relocation_cold"),
                "total_erases": c.execute(
                    "SELECT COALESCE(SUM(erases),0) FROM blocks"
                ).fetchone()[0],
                "free_pages": len(free_pages),
                "free_pages_outside_reclaim": len(
                    self._free_pages(
                        gc["block_id"] if gc["active"] else None
                    )
                ),
                "valid_hot_pages": total_valid_hot,
                "valid_cold_pages": total_valid_cold,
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

    def seed_demo_3(self) -> None:
        """样例 3：冷热分置。

        先在「默认全冷」的旧卷上把 16 个 LPN 顺序写满 B0~B3（已有页留在原处），
        再公布热名单 [2,3]——于是 B0 内 PPN2/PPN3 按新名单成为热页，与仍在
        B0 的冷页 LPN1 构成混合块；改写冷页 LPN0 制造 PPN0 失效。
        回收 B0 时联合规划把冷页 LPN1 迁往冷块 B4、热页 LPN2/LPN3 迁往新热块 B5，
        实现两类分置；之后反复改写热页只在热块间搬迁，冷页不再被搬动。
        """
        self.reset()
        for lpn in range(LPN_COUNT):  # 全冷顺序写：PPN0~15 依次落入 B0~B3
            self.write_host(lpn, f"cold-v{lpn}")
        self.set_hot_lpns([2, 3])  # 改名单：只影响之后分配，PPN2/3 留在 B0
        self.write_host(0, "cold-v0-updated")  # PPN0 失效，新冷页落入 B4/PPN16
        self._log(
            "DEMO",
            "已载入演练样例 3（冷热分置）：热名单 LPN2,LPN3；B0 含 1 失效页 PPN0、"
            "冷页 LPN1@PPN1、热页 LPN2@PPN2/LPN3@PPN3。连续推进回收可观察联合分置，"
            "随后可反复改写 LPN2/LPN3 观察热块 churn 不搬冷页",
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _check_lpn(lpn: int) -> None:
        if not isinstance(lpn, int) or not (0 <= lpn < LPN_COUNT):
            raise FlashError(f"逻辑页号必须在 0~{LPN_COUNT - 1} 之间")
