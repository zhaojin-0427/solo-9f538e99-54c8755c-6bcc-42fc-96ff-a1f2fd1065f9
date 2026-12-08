"""多卷型勘误领读页。

同场考试不同卷型题序不同，监考宣读勘误时需报各卷的印刷位置。本程序：
- 教务录入至多 4 种卷型、每种至多 8 条勘误（题号、选项字母、替换文字）；
- 每种卷型按(题号, 选项字母)顺序念读；
- 两种排稿方式：逐卷型念完（可选先念的卷型）/ 最少口播条数（相同替换文字合念，
  每种卷型在一条口播中至多占一处，稿上列出各自位置）；
- 换排时从各卷型未念处续排；确认幂等，重复确认或确认旧稿条目不多记进度；
- 进度存 SQLite，刷新或重启后续念。
"""

import os
import re
import sqlite3
from collections import deque

from flask import (Flask, abort, current_app, flash, g, redirect,
                   render_template, request, url_for)

MAX_TYPES = 4      # 卷型至多种数
MAX_PER_TYPE = 8   # 每种卷型勘误至多条数
LETTER_RE = re.compile(r"^[A-Z]$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS errata (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_type    TEXT NOT NULL,
    question_no   INTEGER NOT NULL,
    option_letter TEXT NOT NULL,
    replacement   TEXT NOT NULL,
    read          INTEGER NOT NULL DEFAULT 0,
    UNIQUE (paper_type, question_no, option_letter)
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 演示数据：四种卷型题序交错，替换文字跨卷型重复，便于演示合念与换排。
DEMO_ERRATA = [
    ("A", 1, "B", "删去题干中「可能」二字"),
    ("A", 2, "A", "删去题干中「可能」二字"),
    ("A", 4, "D", "单位改为 mol/L"),
    ("A", 6, "C", "答案改选 C"),
    ("B", 1, "A", "单位改为 mol/L"),
    ("B", 3, "C", "删去题干中「可能」二字"),
    ("B", 5, "B", "答案改选 C"),
    ("C", 2, "B", "删去题干中「可能」二字"),
    ("C", 3, "A", "单位改为 mol/L"),
    ("C", 7, "D", "删去题干中「可能」二字"),
    ("D", 1, "D", "答案改选 C"),
    ("D", 4, "A", "删去题干中「可能」二字"),
]


# ---------------------------------------------------------------- 数据库

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DB_PATH"])
        g.db.row_factory = sqlite3.Row
    return g.db


def get_setting(key, default=""):
    row = get_db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    db = get_db()
    db.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


# ---------------------------------------------------------------- 排稿

def build_slots(entries):
    """把一种卷型未念的勘误（已按题号、字母排序）压缩成口播槽：
    相邻且替换文字相同的条目合为一处，念时列出多处印刷位置。"""
    slots = []
    for e in entries:
        if slots and slots[-1]["replacement"] == e["replacement"]:
            slots[-1]["entries"].append(e)
        else:
            slots.append({"replacement": e["replacement"], "entries": [e]})
    return slots


def schedule_sequential(unread, first_type):
    """逐卷型念完：先念 first_type，其余按卷型名顺序；每卷型内部按题号、字母序。"""
    types = sorted(unread)
    order = ([first_type] if first_type in types else []) + [t for t in types if t != first_type]
    segs = []
    for t in order:
        for slot in build_slots(unread[t]):
            segs.append({"replacement": slot["replacement"],
                         "parts": [{"type": t, "slot": slot}]})
    return segs


def schedule_minimal(unread):
    """最少口播条数：替换文字相同的条目合念，每种卷型在一条口播中至多占一处。

    状态 = 各卷型已念槽数的元组；一条口播 = 选一种替换文字，把当前卷头为该文字
    的槽一起念掉。BFS 首次到达终点即条数最少。
    “一起念掉所有同文字卷头”不失最优性：某卷型的该槽迟早要在某条口播中念掉，
    提前到本条不增加条数，也不影响其他卷型的顺序约束。
    """
    types = sorted(unread)
    slots = {t: build_slots(unread[t]) for t in types}
    types = [t for t in types if slots[t]]
    if not types:
        return []
    start = (0,) * len(types)
    parent = {start: None}
    dq = deque([start])
    goal = None
    while dq:
        st = dq.popleft()
        if all(st[i] == len(slots[types[i]]) for i in range(len(types))):
            goal = st
            break
        heads = {}
        for i, t in enumerate(types):
            if st[i] < len(slots[t]):
                heads.setdefault(slots[t][st[i]]["replacement"], []).append(i)
        for text in sorted(heads):
            ns = list(st)
            for i in heads[text]:
                ns[i] += 1
            ns = tuple(ns)
            if ns not in parent:
                parent[ns] = (st, text)
                dq.append(ns)
    # 回溯出口播序列
    chain = []
    st = goal
    while parent[st] is not None:
        pst, text = parent[st]
        chain.append((pst, st, text))
        st = pst
    chain.reverse()
    segs = []
    for pst, nst, text in chain:
        parts = [{"type": types[i], "slot": slots[types[i]][pst[i]]}
                 for i in range(len(types)) if nst[i] != pst[i]]
        segs.append({"replacement": text, "parts": parts})
    return segs


def spoken_line(parts, replacement):
    """生成口播稿句子，如：A卷第1题B项、第2题A项，C卷第2题B项，均更正为：……"""
    head = "，".join(f"{p['type']}卷{p['positions']}" for p in parts)
    total = sum(len(p["entries"]) for p in parts)
    verb = "均更正为" if total > 1 else "更正为"
    return f"{head}，{verb}：{replacement}"


def finalize_segments(segs):
    """补上编号、位置串、口播句与条目 id 列表，供模板渲染与确认提交。"""
    out = []
    for no, s in enumerate(segs, 1):
        parts, ids = [], []
        for p in s["parts"]:
            entries = p["slot"]["entries"]
            ids.extend(e["id"] for e in entries)
            parts.append({
                "type": p["type"],
                "positions": "、".join(e["pos"] for e in entries),
                "entries": entries,
            })
        out.append({
            "no": no,
            "replacement": s["replacement"],
            "parts": parts,
            "entry_ids": ids,
            "spoken": spoken_line(parts, s["replacement"]),
        })
    return out


# ---------------------------------------------------------------- 应用

def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or os.environ.get(
        "ERRATA_DB",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "errata.db"))
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "errata-demo-secret")

    db_dir = os.path.dirname(app.config["DB_PATH"])
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    @app.teardown_appcontext
    def close_db(exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        db.commit()

    def fetch_grouped():
        """全部勘误按卷型分组，组内按(题号, 字母)排序，并补印刷位置串。"""
        rows = get_db().execute(
            "SELECT * FROM errata ORDER BY paper_type, question_no, option_letter"
        ).fetchall()
        by_type = {}
        for r in rows:
            e = dict(r)
            e["pos"] = f"第{e['question_no']}题{e['option_letter']}项"
            by_type.setdefault(e["paper_type"], []).append(e)
        return by_type

    # ------------------------------------------------------------ 领读页

    @app.get("/")
    def index():
        return redirect(url_for("script"))

    @app.get("/script")
    def script():
        by_type = fetch_grouped()
        unread = {t: [e for e in es if not e["read"]] for t, es in by_type.items()}
        unread = {t: es for t, es in unread.items() if es}
        mode = get_setting("mode", "minimal")
        first_type = get_setting("first_type", "")
        if mode == "sequential":
            segs = schedule_sequential(unread, first_type)
        else:
            segs = schedule_minimal(unread)
        progress = {t: {"done": sum(1 for e in es if e["read"]), "total": len(es)}
                    for t, es in by_type.items()}
        return render_template(
            "script.html",
            segments=finalize_segments(segs),
            mode=mode,
            first_type=first_type,
            progress=progress,
            unread_types=sorted(unread),
            total=sum(p["total"] for p in progress.values()),
            total_done=sum(p["done"] for p in progress.values()),
        )

    @app.post("/mode")
    def set_mode():
        mode = request.form.get("mode", "")
        if mode not in ("minimal", "sequential"):
            abort(400)
        set_setting("mode", mode)
        set_setting("first_type", request.form.get("first_type", "").strip())
        flash("已换排，从各卷型未念处续排。")
        return redirect(url_for("script"))

    @app.post("/confirm")
    def confirm():
        # 幂等：仅把未念的条目标为已念；重复确认或确认旧稿条目不多记进度。
        ids = sorted(set(request.form.getlist("entry_ids", type=int)))
        newly = 0
        if ids:
            db = get_db()
            marks = ",".join("?" * len(ids))
            cur = db.execute(
                f"UPDATE errata SET read=1 WHERE read=0 AND id IN ({marks})", ids)
            newly = cur.rowcount
            db.commit()
        if newly:
            flash(f"已确认，新增 {newly} 条进度。")
        else:
            flash("这些条目此前已确认过，进度未重复计数。")
        return redirect(url_for("script"))

    @app.post("/reset")
    def reset_progress():
        db = get_db()
        db.execute("UPDATE errata SET read=0")
        db.commit()
        flash("念读进度已清零。")
        return redirect(url_for("script"))

    # ------------------------------------------------------------ 教务录入

    @app.get("/admin")
    def admin():
        by_type = fetch_grouped()
        return render_template(
            "admin.html",
            by_type=by_type,
            types=sorted(by_type),
            max_types=MAX_TYPES,
            max_per=MAX_PER_TYPE,
        )

    @app.post("/admin/add")
    def admin_add():
        db = get_db()
        paper_type = request.form.get("paper_type", "").strip()
        q_raw = request.form.get("question_no", "").strip()
        letter = request.form.get("option_letter", "").strip().upper()
        replacement = request.form.get("replacement", "").strip()

        err = None
        if not paper_type or len(paper_type) > 8:
            err = "卷型名称必填，且不超过 8 字。"
        elif not q_raw.isdigit() or not 1 <= int(q_raw) <= 500:
            err = "题号须为 1–500 的整数。"
        elif not LETTER_RE.match(letter):
            err = "选项字母须为单个 A–Z 字母。"
        elif not replacement or len(replacement) > 100:
            err = "替换文字必填，且不超过 100 字。"
        if err is None:
            types = [r["paper_type"] for r in
                     db.execute("SELECT DISTINCT paper_type FROM errata")]
            if paper_type not in types and len(types) >= MAX_TYPES:
                err = f"卷型至多 {MAX_TYPES} 种。"
            else:
                cnt = db.execute(
                    "SELECT COUNT(*) AS c FROM errata WHERE paper_type=?",
                    (paper_type,)).fetchone()["c"]
                if cnt >= MAX_PER_TYPE:
                    err = f"每种卷型至多 {MAX_PER_TYPE} 条勘误。"
        if err is None:
            try:
                db.execute(
                    "INSERT INTO errata (paper_type, question_no, option_letter, replacement)"
                    " VALUES (?, ?, ?, ?)",
                    (paper_type, int(q_raw), letter, replacement))
                db.commit()
                flash(f"已录入：{paper_type}卷第{int(q_raw)}题{letter}项。")
            except sqlite3.IntegrityError:
                err = "该卷型此题此选项已有勘误，不能重复录入。"
        if err:
            flash(err, "error")
        return redirect(url_for("admin"))

    @app.post("/admin/delete/<int:eid>")
    def admin_delete(eid):
        db = get_db()
        db.execute("DELETE FROM errata WHERE id=?", (eid,))
        db.commit()
        flash("已删除该条勘误。")
        return redirect(url_for("admin"))

    @app.post("/admin/clear")
    def admin_clear():
        db = get_db()
        db.execute("DELETE FROM errata")
        db.commit()
        flash("已清空全部勘误与进度。")
        return redirect(url_for("admin"))

    @app.post("/admin/seed")
    def admin_seed():
        db = get_db()
        cnt = db.execute("SELECT COUNT(*) AS c FROM errata").fetchone()["c"]
        if cnt:
            flash("已有勘误数据，演示数据未载入。", "error")
        else:
            db.executemany(
                "INSERT INTO errata (paper_type, question_no, option_letter, replacement)"
                " VALUES (?, ?, ?, ?)", DEMO_ERRATA)
            db.commit()
            flash(f"已载入演示数据：4 种卷型共 {len(DEMO_ERRATA)} 条勘误。")
        return redirect(url_for("admin"))

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
