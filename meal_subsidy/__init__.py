"""Flask application factory and HTTP routes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from flask import (
    Flask,
    jsonify,
    render_template,
    request,
    send_file,
)

from .database import database_path, dataset_status, init_db, list_households
from .cancellations import ComparisonSuperseded
from .services import BatchRejected, compare, import_csv, import_sample, submit_callbacks


def create_app(config: Dict[str, Any] | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    configured_path = (
        (config or {}).get("DATABASE_PATH")
        or (config or {}).get("DB_PATH")
        or os.environ.get("DATABASE_PATH")
        or os.environ.get("DB_PATH")
        or str(database_path())
    )
    app.config["DATABASE_PATH"] = configured_path
    app.config["JSON_AS_ASCII"] = False
    if config:
        app.config.update(config)
        # Do not let an alternate DB_PATH key diverge from our resolved path.
        app.config["DATABASE_PATH"] = configured_path

    db_path = Path(app.config["DATABASE_PATH"])
    init_db(db_path)

    @app.template_filter("yes_no_blank")
    def yes_no_blank(value: Any) -> str:
        if value is None or value == "":
            return "未填"
        try:
            return "是" if int(value) == 1 else "否"
        except (TypeError, ValueError):
            return str(value)

    @app.context_processor
    def inject_globals() -> Dict[str, Any]:
        return {"app_name": "助餐补贴领取率区间比对"}

    def wants_json() -> bool:
        if request.path.startswith("/api/"):
            return True
        best = request.accept_mimetypes.best if request.accept_mimetypes else None
        return request.is_json or best == "application/json"

    def error_response(exc: BatchRejected) -> Any:
        if wants_json():
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": exc.message,
                        "message": exc.message,
                        "errors": exc.errors,
                        "details": exc.errors,
                        "conflicts": exc.errors,
                    }
                ),
                exc.status_code,
            )
        return (
            render_template(
                "index.html",
                status=dataset_status(db_path),
                import_error=exc.message,
                import_errors=exc.errors,
                form_total=request.values.get("district_total", "8"),
            ),
            exc.status_code,
        )

    @app.get("/healthz")
    def healthz() -> Tuple[Dict[str, str], int]:
        return {"status": "ok"}, 200

    @app.get("/")
    @app.get("/index.html")
    def index() -> str:
        return render_template(
            "index.html",
            status=dataset_status(db_path),
            form_total="8",
        )

    @app.post("/import")
    @app.post("/upload")
    @app.post("/upload_csv")
    @app.post("/datasets")
    @app.post("/api/import")
    @app.post("/api/datasets")
    @app.post("/api/datasets/import")
    def import_route() -> Any:
        content: bytes | str | None = None
        total_raw: Any = None
        source_name = "json"

        def total_from(source: Any) -> Any:
            if not isinstance(source, dict):
                return None
            for key in (
                "district_total",
                "total_eligible",
                "certified_total",
                "verified_total",
                "district_eligible_total",
                "approved_total",
                "全区合资格户数",
                "核定全区合资格户数",
                "全区核定数",
                "核定数",
                "total",
            ):
                if source.get(key) is not None and str(source.get(key)) != "":
                    return source.get(key)
            return None

        if request.is_json:
            data = request.get_json(silent=True) or {}
            content = data.get("csv") or data.get("content") or data.get("data")
            total_raw = total_from(data)
        elif request.files:
            uploaded = None
            for upload_name in ("file", "csv", "import_file", "dataset"):
                candidate = request.files.get(upload_name)
                if candidate is not None and candidate.filename:
                    uploaded = candidate
                    break
            if uploaded is not None:
                content = uploaded.read()
                source_name = uploaded.filename or "upload.csv"
            else:
                content = request.form.get("csv_text") or request.form.get("csv")
            total_raw = total_from(request.form)
        else:
            content = request.form.get("csv_text") or request.form.get("csv")
            total_raw = total_from(request.form)
            source_name = "粘贴CSV"

        if content is None and request.data:
            content = request.get_data(as_text=True)
            source_name = "raw-body"
        if total_raw is None:
            total_raw = total_from(request.args)

        if content is None:
            exc = BatchRejected(
                "没有收到 CSV 文件或内容。",
                ["请选择逐户 CSV，或在 JSON 的 csv 字段中提供 CSV 文本。"],
            )
            return error_response(exc)

        try:
            result = import_csv(db_path, content, total_raw, source_name)
        except BatchRejected as exc:
            return error_response(exc)

        if wants_json():
            return jsonify(result), 200
        return render_template(
            "index.html",
            status=dataset_status(db_path),
            import_result=result,
            form_total=str(result["district_total"]),
        )

    @app.post("/sample/load")
    @app.post("/api/sample/load")
    def sample_load() -> Any:
        try:
            result = import_sample(db_path)
        except BatchRejected as exc:
            return error_response(exc)
        if wants_json() or request.path.startswith("/api/"):
            return jsonify(result), 200
        return render_template(
            "index.html",
            status=dataset_status(db_path),
            import_result=result,
            form_total="8",
            sample_loaded=True,
        )

    @app.get("/sample/csv")
    def sample_csv() -> Any:
        from .services import sample_csv_path

        return send_file(sample_csv_path(), as_attachment=True, download_name="sample_households.csv")

    @app.get("/households")
    def households_page() -> str:
        street = request.args.get("street") or None
        rows = list_households(db_path, street=street)
        status = dataset_status(db_path)
        return render_template(
            "households.html",
            status=status,
            households=rows,
            selected_street=street,
            callback_example=(
                "户号,是否有资格,是否领取\n"
                "H004,是,\n"
                "H005,否,\n"
                "H102,是,是"
            ),
        )

    @app.get("/api/households")
    def api_households() -> Any:
        rows = list_households(db_path, street=request.args.get("street"))
        households = []
        for row in rows:
            item = dict(row)
            item["eligible_implied"] = (
                item["eligible"] == 1
                or (item["eligible"] is None and item["received"] == 1)
            )
            item["received_implied_no"] = (
                item["received"] == 0
                or (item["received"] is None and item["eligible"] == 0)
            )
            households.append(item)
        return jsonify(
            {
                "ok": True,
                "status": dataset_status(db_path),
                "households": households,
            }
        )

    @app.get("/api/state")
    def api_state() -> Any:
        return jsonify({"ok": True, **dataset_status(db_path)})

    def collect_callback_payload() -> Any:
        if request.is_json:
            return request.get_json(silent=True) or {}

        if request.form.get("payload"):
            try:
                return json.loads(request.form["payload"])
            except json.JSONDecodeError:
                return request.form["payload"]

        uploaded = None
        for upload_name in ("callback_file", "file", "csv", "updates"):
            candidate = request.files.get(upload_name)
            if candidate is not None and candidate.filename:
                uploaded = candidate
                break
        if uploaded is not None:
            return uploaded.read().decode("utf-8-sig", errors="replace")

        text = request.form.get("updates_text") or request.form.get("callback_csv")
        if text and text.strip():
            return text

        ids = request.form.getlist("household_id")
        if ids:
            eligible_values = request.form.getlist("eligible")
            received_values = request.form.getlist("received")
            answers = []
            for index, household_id in enumerate(ids):
                answers.append(
                    {
                        "household_id": household_id,
                        "eligible": eligible_values[index] if index < len(eligible_values) else "",
                        "received": received_values[index] if index < len(received_values) else "",
                    }
                )
            return {"answers": answers}

        return {}

    @app.post("/callbacks")
    @app.post("/callback")
    @app.post("/backfill")
    @app.post("/api/callbacks")
    @app.post("/api/callback")
    @app.post("/api/callbacks/batch")
    @app.post("/api/backfill")
    @app.post("/api/visit/batch")
    @app.post("/api/households/callback")
    def callbacks_route() -> Any:
        payload = collect_callback_payload()
        try:
            result = submit_callbacks(db_path, payload)
        except BatchRejected as exc:
            if wants_json():
                return jsonify({
                    "ok": False,
                    "error": exc.message,
                    "message": exc.message,
                    "errors": exc.errors,
                    "details": exc.errors,
                    "conflicts": exc.errors,
                }), exc.status_code
            status = dataset_status(db_path)
            rows = list_households(db_path)
            return (
                render_template(
                    "households.html",
                    status=status,
                    households=rows,
                    selected_street=None,
                    callback_error=exc.message,
                    callback_errors=exc.errors,
                    callback_text=request.form.get("updates_text", ""),
                    callback_example=(
                        "户号,是否有资格,是否领取\n"
                        "H004,是,\nH005,否,\nH102,是,是"
                    ),
                ),
                exc.status_code,
            )

        if wants_json():
            return jsonify(result), 200

        status = dataset_status(db_path)
        rows = list_households(db_path)
        return render_template(
            "households.html",
            status=status,
            households=rows,
            selected_street=None,
            callback_result=result,
            callback_example=(
                "户号,是否有资格,是否领取\n"
                "H004,是,\nH005,否,\nH102,是,是"
            ),
        )

    @app.post("/api/households/<household_id>/callback")
    @app.post("/api/households/<household_id>/backfill")
    def single_household_callback(household_id: str) -> Any:
        data = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        data = data or {}
        payload = {
            "answers": [
                {
                    "household_id": household_id,
                    "eligible": data.get("eligible", data.get("是否有资格")),
                    "received": data.get("received", data.get("是否领取")),
                }
            ]
        }
        try:
            return jsonify(submit_callbacks(db_path, payload)), 200
        except BatchRejected as exc:
            return jsonify({
                "ok": False,
                "error": exc.message,
                "message": exc.message,
                "errors": exc.errors,
                "details": exc.errors,
                "conflicts": exc.errors,
            }), exc.status_code

    def compare_args() -> Tuple[str, str]:
        data: Dict[str, Any] = {}
        if request.is_json:
            data = request.get_json(silent=True) or {}
        source = {**request.args, **request.form, **data}

        def first(*keys: str) -> str:
            for key in keys:
                value = source.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()
            return ""

        return (
            first("street1", "street_1", "first_street", "street_a", "a"),
            first("street2", "street_2", "second_street", "street_b", "b"),
        )

    def compare_tab_identity() -> Tuple[Optional[str], Optional[int]]:
        """Extract the per-browser-tab identity for cancellation support.

        Returns ``(tab_id, seq)``; both are ``None`` for legacy callers that
        do not participate in cancellation, so the JSON API stays backwards
        compatible.  A malformed sequence number is reported as 400.
        """

        data: Dict[str, Any] = {}
        if request.is_json:
            data = request.get_json(silent=True) or {}
        source = {**request.args, **request.form, **data}

        tab_raw = source.get("tab_id") or source.get("tabId") or source.get("tab")
        seq_raw = source.get("seq") or source.get("sequence") or source.get("request_seq")
        tab_id = str(tab_raw).strip() if tab_raw is not None and str(tab_raw).strip() else None

        if seq_raw is None or str(seq_raw).strip() == "":
            return tab_id, None
        try:
            seq = int(str(seq_raw).strip())
        except (TypeError, ValueError):
            raise BatchRejected(
                "比较请求的序号 seq 必须是整数。",
                [f"收到的 seq={seq_raw!r} 无法解析为整数。"],
                status_code=400,
            )
        if seq < 1:
            raise BatchRejected(
                "比较请求的序号 seq 必须从 1 开始递增。",
                [f"收到的 seq={seq} 不是正整数。"],
                status_code=400,
            )
        if tab_id is None:
            # A sequence without a tab cannot be scoped; ignore it rather than
            # sharing one global cancellation domain across all clients.
            return None, None
        return tab_id, seq

    def is_fragment_request() -> bool:
        # The compare page's own fetch() asks for an HTML fragment to swap in.
        return request.headers.get("X-Compare-Fragment", "").strip() == "1"

    def render_compare_fragment(
        result: Any = None,
        comparison_error: Any = None,
        status_code: int = 200,
    ) -> Any:
        return (
            render_template(
                "_compare_result.html",
                result=result,
                comparison_error=comparison_error,
            ),
            status_code,
        )

    @app.route("/compare", methods=["GET", "POST"])
    @app.route("/bounds", methods=["GET", "POST"])
    @app.route("/api/compare", methods=["GET", "POST"])
    @app.route("/api/comparisons", methods=["GET", "POST"])
    @app.route("/api/bounds", methods=["GET", "POST"])
    @app.route("/api/comparison", methods=["GET", "POST"])
    def compare_route() -> Any:
        status = dataset_status(db_path)
        street1, street2 = compare_args()
        fragment = is_fragment_request() and not wants_json()
        result = None
        comparison_error = None
        superseded: Optional[ComparisonSuperseded] = None

        if street1 and street2:
            tab_id = None
            seq = None
            try:
                tab_id, seq = compare_tab_identity()
            except BatchRejected as exc:
                payload = {
                    "error": exc.message,
                    "message": exc.message,
                    "errors": exc.errors,
                    "details": exc.errors,
                }
                if wants_json():
                    return jsonify({"ok": False, **payload}), exc.status_code
                return render_compare_fragment(
                    comparison_error=payload, status_code=exc.status_code
                )

            try:
                result = compare(db_path, street1, street2, tab_id=tab_id, seq=seq)
            except ComparisonSuperseded as exc:
                # The request was either skipped as a late arrival or aborted
                # mid-search; no partial bounds are ever returned.
                superseded = exc
                comparison_error = {
                    "error": exc.message,
                    "message": exc.message,
                    "errors": [exc.message],
                    "details": [exc.message],
                    "superseded": True,
                    "late": exc.late,
                    "tab_id": exc.tab_id,
                    "seq": exc.seq,
                    "latest_seq": exc.latest_seq,
                }
            except BatchRejected as exc:
                comparison_error = {
                    "error": exc.message,
                    "message": exc.message,
                    "errors": exc.errors,
                    "details": exc.errors,
                }
                if wants_json():
                    return jsonify({"ok": False, **comparison_error}), exc.status_code
                if fragment:
                    return render_compare_fragment(
                        comparison_error=comparison_error, status_code=exc.status_code
                    )

        if wants_json() and (street1 and street2):
            if superseded is not None:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "superseded": True,
                            "late": superseded.late,
                            "tab_id": superseded.tab_id,
                            "seq": superseded.seq,
                            "latest_seq": superseded.latest_seq,
                            "error": superseded.message,
                            "message": superseded.message,
                            "errors": [superseded.message],
                        }
                    ),
                    409,
                )
            if comparison_error:
                return jsonify({"ok": False, **comparison_error}), 400
            assert result is not None
            bounds = {
                "min": result.get("min_value"),
                "max": result.get("max_value"),
                "minimum": result.get("minimum"),
                "maximum": result.get("maximum"),
                "min_detail": result.get("min"),
                "max_detail": result.get("max"),
            }
            return jsonify({
                "ok": True,
                **result,
                "bounds": bounds,
                "result": result,
            }), 200

        if wants_json():
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "请提供 street1 和 street2。",
                        "streets": status.get("streets", []),
                    }
                ),
                400,
            )

        if fragment:
            if superseded is not None:
                return render_compare_fragment(
                    comparison_error=comparison_error, status_code=409
                )
            if street1 and street2:
                return render_compare_fragment(
                    result=result, comparison_error=comparison_error
                )
            return render_compare_fragment(
                comparison_error={
                    "error": "请选择两条街道。",
                    "message": "请选择两条街道。",
                    "errors": ["请选择第一条街道和第二条街道后再提交。"],
                },
                status_code=400,
            )

        return render_template(
            "compare.html",
            status=status,
            street1=street1,
            street2=street2,
            result=result,
            comparison_error=comparison_error,
        )

    @app.errorhandler(404)
    def not_found(exc: Exception) -> Any:
        if request.path.startswith("/api/") or wants_json():
            return jsonify({"ok": False, "error": "not found"}), 404
        return render_template("index.html", status=dataset_status(db_path)), 404

    return app
