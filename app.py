import json
import math
import os
import re
import secrets
from datetime import date, datetime
from functools import wraps
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from database import connect, init_db, log_action
from prediction import estimate, estimate_for_machine

app = Flask(__name__)
production_mode = os.environ.get("ABC_ENV", "").lower() == "production"
configured_secret = os.environ.get("ABC_SECRET_KEY")
if production_mode and not configured_secret:
    raise RuntimeError("本番環境ではABC_SECRET_KEYを必ず設定してください。")
app.secret_key = configured_secret or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=production_mode)
init_db()
ROLES = {"customer": "発注者", "staff": "社内担当者", "admin": "管理者"}
STATUSES = ["申請中", "確認中", "差し戻し", "正式受注", "製造準備中", "製造中", "製造完了", "納品済み", "完了", "取消"]


def time_text(now):
    return now.isoformat(timespec="milliseconds")


def update_estimated_progress(db, order_id, now=None):
    """進捗を開始時刻と保存済み予測工数から推定する。"""
    now = now or datetime.now()
    row = db.execute("SELECT id,status,progress,production_started_at,predictions,machine_id FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row or row["status"] != "製造中" or not row["production_started_at"]:
        return int(row["progress"]) if row else 0
    try:
        predictions = json.loads(row["predictions"] or "[]")
        estimate_row = estimate_for_machine(predictions, row["machine_id"]) if row["machine_id"] else None
        estimate_hours = float(estimate_row["net"]) + float(estimate_row["aux"]) if estimate_row else 0
        started = datetime.fromisoformat(row["production_started_at"])
        elapsed_hours = max(0.0, (now - started).total_seconds() / 3600)
        progress = 100 if estimate_hours <= 0 else min(100, int(elapsed_hours * 100 / estimate_hours))
    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
        progress = int(row["progress"])
    progress = max(int(row["progress"]), progress)
    # 100%は予測工数に対する経過時間の目安にすぎない。
    # 実績入力・製造完了・出荷確認は担当者の明示操作まで行わない。
    db.execute("UPDATE orders SET progress=? WHERE id=?", (progress, order_id))
    return progress


def calibration_records(db):
    """実際に現場入力された実績だけを補正用データとして取得する。"""
    rows = db.execute("""SELECT o.process, pr.machine_id, pr.actual_net, pr.actual_aux,
        pr.raw_predicted_net, pr.raw_predicted_aux
        FROM production_records pr JOIN orders o ON o.id=pr.order_id
        WHERE pr.actual_source='field' AND pr.raw_predicted_net>0 AND pr.raw_predicted_aux>0
        AND pr.actual_net>0 AND pr.actual_aux>=0""").fetchall()
    return [dict(row) for row in rows]


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with connect() as db:
        row = db.execute("SELECT id,name,email,role,active FROM users WHERE id=?", (uid,)).fetchone()
        return dict(row) if row and row["active"] else None


def has_users():
    with connect() as db:
        return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def require_login(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def roles(*allowed):
    def decorator(fn):
        @wraps(fn)
        @require_login
        def wrapper(*args, **kwargs):
            if current_user()["role"] not in allowed:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


@app.before_request
def csrf_guard():
    if request.method == "POST":
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not sent or not expected or not secrets.compare_digest(sent, expected):
            abort(400, "フォームの有効期限が切れました。再読み込みしてやり直してください。")


@app.context_processor
def template_context():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(24)
    user = current_user()
    unread = 0
    if user:
        with connect() as db:
            unread = db.execute("SELECT COUNT(*) FROM notifications WHERE recipient_id=? AND reviewed=0", (user["id"],)).fetchone()[0]
    return {"user": user, "csrf_token": session["csrf_token"], "role_names": ROLES, "unread_notifications": unread}


@app.route("/login", methods=["GET", "POST"])
def login():
    if not has_users():
        return redirect(url_for("setup"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with connect() as db:
            row = db.execute("SELECT * FROM users WHERE lower(email)=? AND active=1", (email,)).fetchone()
        if row and check_password_hash(row["password_hash"], password):
            session.clear()
            session["user_id"] = row["id"]
            session["csrf_token"] = secrets.token_urlsafe(24)
            log_action(row["id"], "ログイン", "ユーザー")
            return redirect(url_for("dashboard"))
        flash("メールアドレスまたはパスワードが正しくありません。", "error")
    return render_template("login.html")


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if has_users():
        return redirect(url_for("login"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if not name or "@" not in email or len(password) < 12 or password != confirm:
            flash("氏名、メールアドレス、12文字以上の一致するパスワードを入力してください。", "error")
        else:
            with connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                    return redirect(url_for("login"))
                now = datetime.now().isoformat(timespec="seconds")
                cur = db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                                 (name, email, generate_password_hash(password), "admin", now))
                user_id = cur.lastrowid
                db.execute("INSERT INTO audit_logs(user_id,action,target,created_at) VALUES(?,?,?,?)",
                           (user_id, "初期管理者作成", email, now))
            session.clear()
            session["user_id"] = user_id
            session["csrf_token"] = secrets.token_urlsafe(24)
            flash("管理者アカウントを作成しました。ユーザー管理から担当者・発注者を追加できます。", "success")
            return redirect(url_for("dashboard"))
    return render_template("setup.html")


@app.post("/logout")
@require_login
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@require_login
def dashboard():
    user = current_user()
    with connect() as db:
        if user["role"] == "customer":
            orders = db.execute("SELECT o.*,m.name machine_name FROM orders o LEFT JOIN machines m ON m.id=o.machine_id WHERE customer_id=? ORDER BY created_at DESC", (user["id"],)).fetchall()
            counts = {"申請中": sum(o["status"] in ("申請中", "確認中", "差し戻し") for o in orders), "正式受注": sum(o["status"] in ("正式受注", "製造準備中") for o in orders), "製造中": sum(o["status"] == "製造中" for o in orders), "製造完了": sum(o["status"] == "製造完了" for o in orders), "完了": sum(o["status"] in ("納品済み", "完了") for o in orders)}
        else:
            orders = db.execute("SELECT o.*,u.name customer_name,m.name machine_name FROM orders o JOIN users u ON u.id=o.customer_id LEFT JOIN machines m ON m.id=o.machine_id ORDER BY created_at DESC").fetchall()
            counts = {"申請中": sum(o["status"] in ("申請中", "確認中") for o in orders), "正式受注": sum(o["status"] in ("正式受注", "製造準備中") for o in orders), "製造中": sum(o["status"] == "製造中" for o in orders), "製造完了": sum(o["status"] == "製造完了" for o in orders), "完了": sum(o["status"] in ("納品済み", "完了") for o in orders)}
    return render_template("page.html", page="dashboard", orders=orders[:8], counts=counts)


@app.get("/predictions")
@roles("staff", "admin")
def predictions_page():
    """注文を選ぶだけで機械別の参考工数を表示する専用画面。"""
    selected_id = request.args.get("order_id", type=int)
    with connect() as db:
        orders = db.execute(
            "SELECT o.*,u.name customer_name FROM orders o "
            "JOIN users u ON u.id=o.customer_id "
            "WHERE o.status != '取消' "
            "ORDER BY o.created_at DESC"
        ).fetchall()
        machines = db.execute("SELECT * FROM machines WHERE active=1 ORDER BY name").fetchall()
        records = calibration_records(db)

    selected_order = next((o for o in orders if o["id"] == selected_id), None)
    if selected_order is None and orders:
        selected_order = orders[0]
    predictions = estimate(selected_order, machines, records) if selected_order else []
    return render_template(
        "page.html", page="predictions", orders=orders,
        selected_order=selected_order, predictions=predictions,
    )


@app.get("/orders")
@require_login
def order_list():
    user = current_user()
    status = request.args.get("status", "")
    with connect() as db:
        query = "SELECT o.*,u.name customer_name,m.name machine_name FROM orders o JOIN users u ON u.id=o.customer_id LEFT JOIN machines m ON m.id=o.machine_id"
        params = []
        conditions = []
        if user["role"] == "customer":
            conditions.append("o.customer_id=?"); params.append(user["id"])
        if status in STATUSES:
            conditions.append("o.status=?"); params.append(status)
        if conditions: query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY o.created_at DESC"
        orders = db.execute(query, params).fetchall()
    return render_template("page.html", page="orders", orders=orders, statuses=STATUSES, selected_status=status)


@app.post("/orders/progress-tick")
@require_login
def orders_progress_tick():
    user = current_user()
    now = datetime.now()
    with connect() as db:
        if user["role"] == "customer":
            ids = [r[0] for r in db.execute("SELECT id FROM orders WHERE customer_id=? AND status='製造中'", (user["id"],)).fetchall()]
        else:
            ids = [r[0] for r in db.execute("SELECT id FROM orders WHERE status='製造中'").fetchall()]
        for oid in ids:
            update_estimated_progress(db, oid, now)
        if user["role"] == "customer":
            rows = db.execute("SELECT id,status,progress FROM orders WHERE customer_id=? ORDER BY id DESC", (user["id"],)).fetchall()
        else:
            rows = db.execute("SELECT id,status,progress FROM orders ORDER BY id DESC").fetchall()
    return jsonify(orders=[dict(row) for row in rows])


@app.route("/orders/new", methods=["GET", "POST"])
@roles("customer")
def new_order():
    if request.method == "POST":
        user = current_user()
        product = request.form.get("product", "").strip()
        dims = request.form.get("dimensions", "").strip()
        process = request.form.get("process", "").strip()
        requested = request.form.get("requested_date", "")
        try: quantity = int(request.form.get("quantity", ""))
        except ValueError: quantity = 0
        try: date.fromisoformat(requested)
        except ValueError: requested = ""
        dimensions = re.findall(r"\d+(?:\.\d+)?", dims)
        dimension_format = re.fullmatch(r"\s*\d+(?:\.\d+)?(?:\s*[xX×＊*,]\s*\d+(?:\.\d+)?){0,2}\s*(?:mm|㎜)?\s*", dims, flags=re.IGNORECASE)
        valid_dimensions = bool(dimension_format) and len(dimensions) in (1, 2, 3) and all(float(value) > 0 for value in dimensions)
        valid_process = process in ("印刷", "加工", "製函", "グルアー")
        if not product or not valid_dimensions or not valid_process or not requested or requested < date.today().isoformat() or not (1 <= quantity <= 10000000):
            flash("必須項目を確認してください。寸法は正の数値、希望納期は本日以降、数量は1〜10,000,000の整数で入力してください。", "error")
        else:
            with connect() as db:
                cur = db.execute("INSERT INTO orders(customer_id,product,dimensions,quantity,process,requested_date,notes,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                 (user["id"], product, dims, quantity, process, requested, request.form.get("notes", "").strip(), "申請中", datetime.now().isoformat(timespec="seconds")))
                oid = cur.lastrowid
            log_action(user["id"], "注文申請", oid)
            flash(f"注文 #{oid} を申請しました。社内確認・工数見積・製造計画の後に製造を開始します。", "success")
            return redirect(url_for("order_detail", order_id=oid))
    return render_template("page.html", page="new_order")


def get_order(order_id):
    with connect() as db:
        row = db.execute("SELECT o.*,u.name customer_name,u.email customer_email,m.name machine_name FROM orders o JOIN users u ON u.id=o.customer_id LEFT JOIN machines m ON m.id=o.machine_id WHERE o.id=?", (order_id,)).fetchone()
    if not row: abort(404)
    user = current_user()
    if user["role"] == "customer" and row["customer_id"] != user["id"]: abort(403)
    return row


@app.route("/orders/<int:order_id>/edit", methods=["GET", "POST"])
@require_login
def edit_order(order_id):
    user = current_user()
    if user["role"] != "customer": abort(403)
    order = get_order(order_id)
    if order["status"] != "差し戻し":
        flash("差し戻し状態の注文のみ修正・再申請できます。", "error")
        return redirect(url_for("order_detail", order_id=order_id))
    if request.method == "POST":
        product = request.form.get("product", "").strip()
        dims = request.form.get("dimensions", "").strip()
        process = request.form.get("process", "").strip()
        requested = request.form.get("requested_date", "")
        try: quantity = int(request.form.get("quantity", ""))
        except ValueError: quantity = 0
        values = re.findall(r"\d+(?:\.\d+)?", dims)
        valid_dims = bool(re.fullmatch(r"\s*\d+(?:\.\d+)?(?:\s*[xX×＊*,]\s*\d+(?:\.\d+)?){0,2}\s*(?:mm|㎜)?\s*", dims, flags=re.IGNORECASE)) and len(values) in (1, 2, 3)
        try: parsed_date = date.fromisoformat(requested)
        except ValueError: parsed_date = None
        if not product or not valid_dims or process not in ("印刷", "加工", "製函", "グルアー") or not parsed_date or parsed_date < date.today() or not (1 <= quantity <= 10000000):
            flash("入力内容を確認してください。寸法・数量・希望納期を正しい形式で入力してください。", "error")
        else:
            now = datetime.now().isoformat(timespec="seconds")
            notes = request.form.get("notes", "").strip()
            with connect() as db:
                db.execute("UPDATE orders SET product=?,dimensions=?,quantity=?,process=?,requested_date=?,notes=?,status='申請中',return_reason='',predictions='[]',predicted_at='',machine_id=NULL,planned_date='',progress=0 WHERE id=? AND customer_id=? AND status='差し戻し'",
                           (product, dims, quantity, process, requested, notes, order_id, user["id"]))
                db.execute("INSERT INTO order_history(order_id,user_id,action,details,created_at) VALUES(?,?,?,?,?)", (order_id, user["id"], "修正して再申請", product, now))
                db.execute("INSERT INTO audit_logs(user_id,action,target,created_at) VALUES(?,?,?,?)", (user["id"], "修正して再申請", str(order_id), now))
            flash("修正内容を再申請しました。社内担当者の確認をお待ちください。", "success")
            return redirect(url_for("order_detail", order_id=order_id))
    return render_template("page.html", page="new_order", edit_order=True, order=order)


@app.get("/orders/<int:order_id>")
@require_login
def order_detail(order_id):
    order = get_order(order_id)
    with connect() as db:
        machines = db.execute("SELECT * FROM machines WHERE active=1 ORDER BY name").fetchall()
        notifications = db.execute("SELECT * FROM notifications WHERE order_id=? ORDER BY created_at DESC", (order_id,)).fetchall()
        history = db.execute("SELECT h.*,u.name user_name FROM order_history h LEFT JOIN users u ON u.id=h.user_id WHERE h.order_id=? ORDER BY h.created_at DESC", (order_id,)).fetchall()
    try:
        predictions = json.loads(order["predictions"] or "[]")
    except (TypeError, json.JSONDecodeError):
        predictions = []
    selected_estimate = estimate_for_machine(predictions, order["machine_id"]) if order["machine_id"] else None
    estimate_hours = (selected_estimate["net"] + selected_estimate["aux"]) if selected_estimate else None
    return render_template("page.html", page="detail", order=order, machines=machines, predictions=predictions,
                           selected_estimate=selected_estimate, estimate_hours=estimate_hours,
                           notifications=notifications, history=history)


@app.post("/orders/<int:order_id>/progress-tick")
@require_login
def order_progress_tick(order_id):
    get_order(order_id)
    with connect() as db:
        progress = update_estimated_progress(db, order_id)
        order_state = db.execute("SELECT id,status,progress,current_process FROM orders WHERE id=?", (order_id,)).fetchone()
    return jsonify(order=dict(order_state) if order_state else None)


@app.post("/orders/<int:order_id>/action")
@roles("staff", "admin")
def order_action(order_id):
    order = get_order(order_id)
    action = request.form.get("action", "")
    user = current_user()
    now_dt = datetime.now()
    now = time_text(now_dt)
    msg = ""
    with connect() as db:
        if action == "approve" and order["status"] in ("申請中", "確認中", "差し戻し"):
            db.execute("UPDATE orders SET status='正式受注',approved_at=?,approved_by=?,return_reason='' WHERE id=?", (now, user["id"], order_id)); msg = "正式受注として承認しました。"
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)", (order_id, order["customer_id"], f"注文 #{order_id} は正式受注となりました。希望納期: {order['requested_date']}", "info", now))
        elif action == "return" and order["status"] in ("申請中", "確認中", "差し戻し"):
            reason = request.form.get("reason", "").strip()
            if not reason: flash("差し戻し理由を入力してください。", "error"); return redirect(url_for("order_detail", order_id=order_id))
            db.execute("UPDATE orders SET status='差し戻し',return_reason=? WHERE id=?", (reason, order_id)); msg = "注文を差し戻しました。"
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)", (order_id, order["customer_id"], f"注文 #{order_id} の修正をお願いします: {reason}", "warning", now))
        elif action == "predict" and order["status"] in ("正式受注", "製造準備中"):
            machines = db.execute("SELECT * FROM machines WHERE active=1 ORDER BY name").fetchall()
            estimates = estimate(order, machines, calibration_records(db))
            db.execute("UPDATE orders SET predictions=?,predicted_at=? WHERE id=?", (json.dumps(estimates, ensure_ascii=False), now, order_id)); msg = "機械別の参考工数を算出しました。現場実績が十分に蓄積した場合だけ、中央値による保守的な補正を行います。"
        elif action == "plan" and order["status"] in ("正式受注", "製造準備中"):
            try: machine_id = int(request.form.get("machine_id", ""))
            except ValueError: machine_id = 0
            planned = request.form.get("planned_date", "")
            machine = db.execute("SELECT * FROM machines WHERE id=? AND active=1", (machine_id,)).fetchone()
            if not machine or machine["status"] != "稼働可能": flash("稼働可能な機械を選択してください。", "error"); return redirect(url_for("order_detail", order_id=order_id))
            if not planned: planned = order["requested_date"]
            try: planned_date = date.fromisoformat(planned)
            except ValueError: planned_date = None
            supported = order["process"] in [value.strip() for value in machine["processes"].split(",")]
            if planned_date is None or planned_date < date.today(): flash("製造予定日は本日以降の日付を選択してください。", "error"); return redirect(url_for("order_detail", order_id=order_id))
            if not supported: flash("選択した機械はこの工程に対応していません。", "error"); return redirect(url_for("order_detail", order_id=order_id))
            db.execute("UPDATE orders SET machine_id=?,planned_date=?,status='製造準備中',progress=0 WHERE id=?", (machine_id, planned, order_id)); msg = "製造計画を登録しました。"
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)", (order_id, order["customer_id"], f"注文 #{order_id} の製造予定日を {planned} として登録しました。", "info", now))
        elif action == "start" and order["status"] == "製造準備中" and order["machine_id"]:
            machine = db.execute("SELECT * FROM machines WHERE id=?", (order["machine_id"],)).fetchone()
            supported = machine and order["process"] in [value.strip() for value in machine["processes"].split(",")]
            if not machine or not machine["active"] or machine["status"] != "稼働可能" or not supported:
                flash("計画機械が現在使用できないか、この工程に対応していません。機械・計画を再確認してください。", "error")
                return redirect(url_for("order_detail", order_id=order_id))
            try:
                predictions = json.loads(order["predictions"] or "[]")
            except (TypeError, json.JSONDecodeError):
                predictions = []
            selected_estimate = estimate_for_machine(predictions, order["machine_id"])
            if not selected_estimate:
                flash("選択機械の有効な予測工数がありません。工数を再計算してください。", "error")
                return redirect(url_for("order_detail", order_id=order_id))
            estimate_hours = float(selected_estimate["net"]) + float(selected_estimate["aux"])
            if estimate_hours <= 0:
                flash("予測工数が0以下のため開始できません。", "error")
                return redirect(url_for("order_detail", order_id=order_id))
            db.execute("UPDATE orders SET status='製造中',progress=0,current_process=process,production_started_at=?,production_completed_at='' WHERE id=?",
                       (now, order_id))
            msg = f"製造を開始しました。機械からの実績取得は行わず、予測工数 {estimate_hours:.2f} 時間と経過時間から進捗を推定します。"
        elif action in ("pause", "resume", "progress"):
            flash("このバージョンでは進捗を手動操作せず、予測工数と経過時間から自動推定します。", "error")
            return redirect(url_for("order_detail", order_id=order_id))
        elif action == "record_actual" and order["status"] == "製造中":
            try:
                actual_net = float(request.form.get("actual_net", ""))
                actual_aux = float(request.form.get("actual_aux", ""))
            except (TypeError, ValueError):
                actual_net, actual_aux = math.nan, math.nan
            try:
                saved_predictions = json.loads(order["predictions"] or "[]")
            except (TypeError, json.JSONDecodeError):
                saved_predictions = []
            baseline = estimate_for_machine(saved_predictions, order["machine_id"]) if order["machine_id"] else None
            raw_net = baseline.get("raw_net", baseline.get("net")) if baseline else None
            raw_aux = baseline.get("raw_aux", baseline.get("aux")) if baseline else None
            if (not math.isfinite(actual_net) or not math.isfinite(actual_aux) or actual_net <= 0
                    or actual_aux < 0 or actual_net + actual_aux > 100000 or not baseline
                    or not raw_net or not raw_aux):
                flash("正味実績（0より大きい）・付帯実績（0以上）を入力し、有効な予測工数を確認してください。", "error")
                return redirect(url_for("order_detail", order_id=order_id))
            db.execute("""UPDATE orders SET progress=100,status='製造完了',production_completed_at=?,
                production_completed_by=?,actual_net=?,actual_aux=?,actual_recorded_at=?,actual_source='field'
                WHERE id=? AND status='製造中'""",
                (now, user["id"], actual_net, actual_aux, now, order_id))
            db.execute("""INSERT INTO production_records(order_id,machine_id,actual_net,actual_aux,
                recorded_by,recorded_at,raw_predicted_net,raw_predicted_aux,actual_source)
                VALUES(?,?,?,?,?,?,?,?, 'field')""",
                (order_id, order["machine_id"], actual_net, actual_aux, user["id"], now,
                 float(raw_net), float(raw_aux)))
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)",
                       (order_id, order["customer_id"], f"注文 #{order_id} の製造完了と現場入力の実績工数を記録しました。出荷確認は別途行います。", "info", now))
            msg = f"現場入力の実績を記録しました（正味 {actual_net:.2f}h／付帯 {actual_aux:.2f}h）。製造完了とし、出荷確認は分離しました。"
        elif action == "deliver" and order["status"] == "製造完了" and order["actual_source"] == "field":
            db.execute("UPDATE orders SET status='納品済み',delivered_at=? WHERE id=? AND status='製造完了'", (now, order_id))
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)",
                       (order_id, order["customer_id"], f"注文 #{order_id} の出荷・納品を社内担当者が確認しました。", "info", now))
            msg = "出荷・納品を確認し、納品済みとして記録しました。"
        elif action == "complete" and order["status"] == "納品済み":
            db.execute("UPDATE orders SET status='完了',completed_at=?,completed_by=? WHERE id=?", (now, user["name"], order_id)); msg = "納品完了を確認し、注文を完了しました。"
        elif action == "cancel" and order["status"] not in ("納品済み", "完了", "取消"):
            db.execute("UPDATE orders SET status='取消' WHERE id=?", (order_id,)); msg = "注文を取消として記録しました。"
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)", (order_id, order["customer_id"], f"注文 #{order_id} は社内担当者により取消となりました。", "warning", now))
        elif action == "notify":
            text = request.form.get("message", "").strip()
            if not text: flash("通知内容を入力してください。", "error"); return redirect(url_for("order_detail", order_id=order_id))
            db.execute("INSERT INTO notifications(order_id,recipient_id,message,kind,created_at) VALUES(?,?,?,?,?)", (order_id, order["customer_id"], text, "warning" if request.form.get("kind") == "warning" else "info", now)); msg = "アプリ内通知を登録しました（メールは送信されません）。"
        else:
            flash("この操作は現在の注文状態では実行できません。", "error")
            return redirect(url_for("order_detail", order_id=order_id))
    log_action(user["id"], action, order_id)
    with connect() as db:
        db.execute("INSERT INTO order_history(order_id,user_id,action,details,created_at) VALUES(?,?,?,?,?)", (order_id, user["id"], action, msg, now))
    flash(msg, "success")
    return redirect(url_for("order_detail", order_id=order_id))


@app.get("/machines")
@roles("staff", "admin")
def machines_page():
    with connect() as db: machines = db.execute("SELECT * FROM machines ORDER BY id").fetchall()
    return render_template("page.html", page="machines", machines=machines)


@app.post("/machines")
@roles("admin")
def add_machine():
    name = request.form.get("name", "").strip()
    processes = ",".join(dict.fromkeys(value.strip() for value in request.form.get("processes", "").split(",") if value.strip()))
    try: capacity, setup = float(request.form.get("capacity", "")), float(request.form.get("setup_minutes", ""))
    except ValueError: capacity, setup = 0, -1
    allowed_processes = {"印刷", "加工", "製函", "グルアー"}
    status = request.form.get("status", "稼働可能")
    if not name or not processes or not set(processes.split(",")).issubset(allowed_processes) or not (capacity > 0 and capacity < 100000) or not (0 <= setup < 100000) or status not in ("稼働可能", "点検中", "故障"):
        flash("名称・処理能力（0より大きい）・段取り時間を確認してください。", "error")
    else:
        try:
            with connect() as db: db.execute("INSERT INTO machines(name,processes,capacity,setup_minutes,status) VALUES(?,?,?,?,?)", (name, processes, capacity, setup, status))
            log_action(current_user()["id"], "機械追加", name)
            flash("機械を追加しました。", "success")
        except Exception: flash("同じ機械名が既に登録されているか、入力内容に誤りがあります。", "error")
    return redirect(url_for("machines_page"))


@app.post("/machines/<int:machine_id>/toggle")
@roles("admin")
def toggle_machine(machine_id):
    with connect() as db: db.execute("UPDATE machines SET active=1-active WHERE id=?", (machine_id,))
    log_action(current_user()["id"], "機械使用状態変更", machine_id)
    flash("機械の使用状態を変更しました。", "success")
    return redirect(url_for("machines_page"))


@app.post("/machines/<int:machine_id>/update")
@roles("admin")
def update_machine(machine_id):
    processes = ",".join(dict.fromkeys(value.strip() for value in request.form.get("processes", "").split(",") if value.strip()))
    status = request.form.get("status", "")
    try: capacity, setup = float(request.form.get("capacity", "")), float(request.form.get("setup_minutes", ""))
    except ValueError: capacity, setup = 0, -1
    allowed = {"印刷", "加工", "製函", "グルアー"}
    if not processes or not set(processes.split(",")).issubset(allowed) or not (0 < capacity < 100000) or not (0 <= setup < 100000) or status not in ("稼働可能", "点検中", "故障"):
        flash("工程・能力・段取り時間・稼働状態を確認してください。", "error")
    else:
        with connect() as db:
            db.execute("UPDATE machines SET processes=?,capacity=?,setup_minutes=?,status=? WHERE id=?", (processes, capacity, setup, status, machine_id))
        log_action(current_user()["id"], "機械マスター更新", machine_id)
        flash("機械マスターを更新しました。", "success")
    return redirect(url_for("machines_page"))


@app.get("/analytics")
@roles("admin", "staff")
def analytics():
    with connect() as db:
        rows = db.execute("SELECT o.*,m.name machine_name FROM orders o LEFT JOIN machines m ON m.id=o.machine_id ORDER BY o.id DESC").fetchall()
    data = []
    for order in rows:
        if order["actual_source"] != "field" or order["actual_net"] is None or not order["predictions"]: continue
        estimates = json.loads(order["predictions"] or "[]")
        chosen = next((p for p in estimates if p["machine_id"] == order["machine_id"]), None)
        if chosen:
            predicted = float(chosen["total"])
            actual = float(order["actual_net"] or 0) + float(order["actual_aux"] or 0)
            data.append({"id": order["id"], "product": order["product"], "machine": order["machine_name"] or chosen["machine"], "predicted": predicted, "actual": actual, "error": round(actual-predicted, 2)})
    return render_template("page.html", page="analytics", data=data, total=len(rows))


@app.get("/notifications")
@require_login
def notifications_page():
    user = current_user()
    with connect() as db:
        if user["role"] == "customer":
            rows = db.execute("SELECT n.*,o.product FROM notifications n JOIN orders o ON o.id=n.order_id WHERE n.recipient_id=? ORDER BY n.created_at DESC", (user["id"],)).fetchall()
        else:
            rows = db.execute("SELECT n.*,o.product FROM notifications n JOIN orders o ON o.id=n.order_id ORDER BY n.created_at DESC").fetchall()
    return render_template("page.html", page="notifications", notifications=rows)


@app.post("/notifications/read")
@require_login
def mark_notifications_read():
    user = current_user()
    with connect() as db:
        db.execute("UPDATE notifications SET reviewed=1 WHERE recipient_id=?", (user["id"],))
    return redirect(url_for("notifications_page"))


@app.get("/audit")
@roles("admin")
def audit_page():
    with connect() as db:
        rows = db.execute("SELECT a.*,u.name user_name,u.email FROM audit_logs a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.created_at DESC LIMIT 300").fetchall()
    return render_template("page.html", page="audit", audit_rows=rows)


@app.route("/users", methods=["GET", "POST"])
@roles("admin")
def users_page():
    if request.method == "POST":
        name, email, password, role = (request.form.get(k, "").strip() for k in ("name", "email", "password", "role"))
        if not name or "@" not in email or len(password) < 12 or role not in ROLES:
            flash("氏名・メールアドレス・12文字以上の初期パスワード・権限を確認してください。", "error")
        else:
            try:
                with connect() as db: db.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)", (name,email.lower(),generate_password_hash(password),role,datetime.now().isoformat(timespec="seconds")))
                log_action(current_user()["id"], "ユーザー追加", email.lower())
                flash("ユーザーを追加しました。", "success")
            except Exception: flash("このメールアドレスは既に登録されています。", "error")
        return redirect(url_for("users_page"))
    with connect() as db: users = db.execute("SELECT id,name,email,role,active,created_at FROM users ORDER BY id").fetchall()
    return render_template("page.html", page="users", users=users)


@app.post("/users/<int:user_id>/toggle")
@roles("admin")
def toggle_user(user_id):
    if user_id == current_user()["id"]:
        flash("自分自身のアカウントは停止できません。", "error")
    else:
        with connect() as db: db.execute("UPDATE users SET active=1-active WHERE id=?", (user_id,))
        log_action(current_user()["id"], "ユーザー有効状態変更", user_id)
        flash("ユーザーの有効状態を変更しました。", "success")
    return redirect(url_for("users_page"))


@app.route("/account", methods=["GET", "POST"])
@require_login
def account_page():
    user = current_user()
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        with connect() as db:
            stored = db.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
            if not stored or not check_password_hash(stored["password_hash"], current):
                flash("現在のパスワードが一致しません。", "error")
            elif len(new_password) < 12:
                flash("新しいパスワードは12文字以上にしてください。", "error")
            elif new_password != confirm:
                flash("新しいパスワードの確認入力が一致しません。", "error")
            else:
                db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), user["id"]))
                db.execute("INSERT INTO audit_logs(user_id,action,target,created_at) VALUES(?,?,?,?)", (user["id"], "パスワード変更", "自分のアカウント", datetime.now().isoformat(timespec="seconds")))
                flash("パスワードを変更しました。", "success")
                return redirect(url_for("account_page"))
    return render_template("page.html", page="account")


@app.get("/health")
def health():
    return {"status": "ok"}, 200


@app.errorhandler(403)
def forbidden(_): return render_template("error.html", code=403, message="この操作を行う権限がありません。"), 403

@app.errorhandler(404)
def not_found(_): return render_template("error.html", code=404, message="ページが見つかりません。"), 404


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5080")), debug=False)
