"""Flask 入口：虚拟闪存卷 Web 控制台（冷热分置版）。

所有写操作通过进程级 threading.Lock 串行化；SQLite 中的状态保证
进程重启（或容器重建，只要 data/ 卷保留）后可继续未完成的回收，
热逻辑页名单同样持久化保留。
"""
from __future__ import annotations

import os

from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from storage import FlashError, FlashStorage, parse_hot_text

DB_PATH = os.environ.get(
    "FLASH_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flash.db"),
)


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("FLASH_SECRET", "flash-sim-dev-key")
    storage = FlashStorage(db_path or DB_PATH)
    app.extensions["storage"] = storage
    import threading

    write_lock = threading.Lock()

    def _lpn_from_form() -> int:
        try:
            return int(request.form["lpn"])
        except (KeyError, TypeError, ValueError):
            raise FlashError("逻辑页号必须是整数")

    def _wants_json() -> bool:
        return request.path.startswith("/api/") or (
            request.headers.get("Accept") == "application/json"
        )

    def _handle_error(exc: FlashError, template_ctx: dict | None = None):
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), 409
        from flask import flash

        flash(str(exc), "error")
        if template_ctx is None:
            return redirect(url_for("index"))
        return render_template("index.html", **template_ctx)

    def _apply_hotlist_payload() -> list[int]:
        """从表单或 JSON 请求中解析并保存热名单，返回排序后的名单。"""
        if request.is_json:
            payload = request.get_json(silent=True) or {}
            if "hot_lpns" not in payload:
                raise FlashError("JSON 请求需要字段 hot_lpns（整数列表或逗号分隔字符串）")
            raw = payload["hot_lpns"]
            if isinstance(raw, str):
                lpns = parse_hot_text(raw)
            elif isinstance(raw, (list, tuple)):
                lpns = []
                for item in raw:
                    if isinstance(item, bool):
                        raise FlashError("热页号必须是 0~15 的整数")
                    try:
                        lpns.append(int(item))
                    except (TypeError, ValueError):
                        raise FlashError(f"热页号必须是整数，收到：{item!r}")
            else:
                raise FlashError("hot_lpns 必须是整数列表或逗号分隔的字符串")
        else:
            lpns = parse_hot_text(request.form.get("hot_lpns", ""))
        return storage.set_hot_lpns(lpns)

    @app.route("/")
    def index():
        return render_template("index.html", s=storage.state())

    @app.route("/api/state")
    def api_state():
        return jsonify({"ok": True, "state": storage.state()})

    @app.route("/api/hotlist", methods=["GET"])
    def api_hotlist_get():
        return jsonify({"ok": True, "hot_lpns": storage.get_hot_lpns()})

    @app.route("/hotlist", methods=["POST"])
    @app.route("/api/hotlist", methods=["POST"])
    def hotlist():
        with write_lock:
            try:
                lpns = _apply_hotlist_payload()
            except FlashError as exc:
                return _handle_error(exc)
        if lpns:
            msg = (
                f"热名单已更新：热页 {lpns}（共 {len(lpns)} 个），"
                f"其余 {16 - len(lpns)} 个逻辑页为冷页。"
                "已有页保持原位，之后的写入与回收搬迁按新名单联合分置。"
            )
        else:
            msg = "热名单已清空：全部 16 个逻辑页按冷页处理（旧卷默认全冷）。已有页不动。"
        if _wants_json():
            return jsonify({"ok": True, "hot_lpns": lpns, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    @app.route("/write", methods=["POST"])
    def write_page():
        with write_lock:
            try:
                lpn = _lpn_from_form()
                content = request.form.get("content", "")
                info = storage.write_host(lpn, content)
            except FlashError as exc:
                return _handle_error(exc)
        cls_cn = "热" if info.get("cls") == "HOT" else "冷"
        msg = (
            f"写入成功：{cls_cn}页 LPN{lpn} → PPN{info['ppn']}"
            f"（块 B{info['block_id']}）"
            + (f"，旧页 PPN{info['old_ppn']} 已失效" if info["old_ppn"] is not None else "")
        )
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "info": info, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    @app.route("/read", methods=["POST"])
    def read_page():
        try:
            lpn = _lpn_from_form()
            result = storage.read_page(lpn)
        except FlashError as exc:
            return _handle_error(exc)
        msg = f"读回 LPN{lpn}（物理页 PPN{result['ppn']}）最近成功写入的内容：{result['content']}"
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "result": result, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    @app.route("/gc", methods=["POST"])
    def gc_step():
        with write_lock:
            try:
                info = storage.gc_step()
            except FlashError as exc:
                return _handle_error(exc)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "info": info})
        from flask import flash

        flash(info["message"], "ok" if info.get("action") != "idle_no_candidate" else "warn")
        return redirect(url_for("index"))

    @app.route("/reset", methods=["POST"])
    def reset():
        with write_lock:
            storage.reset()
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True})
        from flask import flash

        flash("已复位为空白卷（热名单也已清空，恢复默认全冷）", "ok")
        return redirect(url_for("index"))

    @app.route("/demo/<int:demo_id>", methods=["POST"])
    def demo(demo_id: int):
        with write_lock:
            if demo_id == 1:
                storage.seed_demo_1()
                msg = "已载入演练样例 1：B0、B1 为全失效块，可连续点击回收观察整块擦除"
            elif demo_id == 2:
                storage.seed_demo_2()
                msg = "已载入演练样例 2：B0 混合 2 失效页 + 2 有效页，逐页回收可观察搬迁"
            elif demo_id == 3:
                storage.seed_demo_3()
                msg = (
                    "已载入演练样例 3（冷热分置）：热名单 LPN2,LPN3；回收 B0 时"
                    "冷页 LPN1 迁往冷块 B4、热页 LPN2/LPN3 迁往热块 B5"
                )
            else:
                return _handle_error(FlashError("未知演练样例"))
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
