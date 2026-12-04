"""Flask 入口：虚拟闪存卷 Web 控制台。

所有写操作通过进程级 threading.Lock 串行化；SQLite 中的状态保证
进程重启（或容器重建，只要 data/ 卷保留）后可继续未完成的回收。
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

from storage import FlashError, FlashStorage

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

    def _optional_lpn() -> int | None:
        data = request.get_json(silent=True)
        raw = None
        if isinstance(data, dict) and data.get("lpn") is not None:
            raw = data["lpn"]
        elif request.form.get("lpn") not in (None, ""):
            raw = request.form.get("lpn")
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise FlashError("逻辑页号必须是整数")

    def _lpns_from_request():
        data = request.get_json(silent=True)
        if isinstance(data, dict) and "lpns" in data:
            return data["lpns"]
        if request.form.get("lpns") is not None:
            return request.form.get("lpns", "")
        multi = request.form.getlist("lpn")
        return multi if multi else ""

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

    @app.route("/")
    def index():
        with write_lock:
            snapshot = storage.state()
        return render_template("index.html", s=snapshot)

    @app.route("/api/state")
    def api_state():
        with write_lock:
            return jsonify({"ok": True, "state": storage.state()})

    @app.route("/write", methods=["POST"])
    def write_page():
        with write_lock:
            try:
                lpn = _lpn_from_form()
                content = request.form.get("content", "")
                info = storage.write_host(lpn, content)
            except FlashError as exc:
                return _handle_error(exc)
            msg = (
                f"写入成功：LPN{lpn} → PPN{info['ppn']}（块 B{info['block_id']}）"
                + (f"，旧页 PPN{info['old_ppn']} 已失效" if info["old_ppn"] is not None else "")
                + ("，本组预留名额已兑现" if info.get("reservation_fulfilled") else "")
            )
            if request.headers.get("Accept") == "application/json":
                return jsonify({"ok": True, "info": info, "message": msg})
            from flask import flash

            flash(msg, "ok")
            return redirect(url_for("index"))

    @app.route("/read", methods=["POST"])
    def read_page():
        with write_lock:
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
                # 回收步骤在极少见的防御性拒绝前可能已开事务，回滚避免
                # 未提交的 gc_status 更新挂在共享连接上
                storage.conn.rollback()
                return _handle_error(exc)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "info": info})
        from flask import flash

        if info.get("action") == "reservation_blocked":
            flash(info["message"], "warn")
        elif info.get("action") == "idle_no_candidate":
            flash(info["message"], "warn")
        else:
            flash(info["message"], "ok")
        return redirect(url_for("index"))

    @app.route("/reserve", methods=["POST"])
    def reserve_create():
        with write_lock:
            try:
                lpns = _lpns_from_request()
                res = storage.create_reservation(lpns)
            except FlashError as exc:
                return _handle_error(exc)
        msg = (
            f"整组预留已确认：LPN{[it['lpn'] for it in res['items']]} 共 "
            f"{res['total']} 页；名额将在各页首次写入成功时逐个兑现"
        )
        if _wants_json():
            return jsonify({"ok": True, "reservation": res, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    @app.route("/reserve/release", methods=["POST"])
    def reserve_release():
        with write_lock:
            try:
                lpn = _optional_lpn()
                res = storage.release_reservation(lpn)
            except FlashError as exc:
                return _handle_error(exc)
        if lpn is None:
            msg = "已释放整组未用预留名额，回收与其他写入的容量保障已放宽"
        else:
            msg = f"已释放 LPN{lpn} 的预留名额"
        if _wants_json():
            return jsonify({"ok": True, "reservation": res, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    @app.route("/reset", methods=["POST"])
    def reset():
        with write_lock:
            storage.reset()
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True})
        from flask import flash

        flash("已复位为空白卷", "ok")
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
