import io
import os
import threading
import traceback
from datetime import datetime

from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.exceptions import HTTPException

from config import settings
from config.logger import get_logger
from web import audit, queries

log = get_logger("moab.web")


def _warm_cache():
    """Load every period's facts in the background so the first page view is fast."""
    try:
        for p in reversed(queries.periods()):
            queries.period_facts(p)
        queries.warm_shifts()
    except Exception:
        log.error("Cache warm-up failed:\n%s", traceback.format_exc())


def create_app():
    app = Flask(__name__)

    @app.errorhandler(Exception)
    def handle_exception(e):
        if isinstance(e, HTTPException):
            # 404 / 405 etc. are normal: let Flask return the real status instead of a 500.
            if e.code == 404:
                log.warning("404 %s %s", request.method, request.path)
            return e
        log.error("Unhandled error on %s %s:\n%s", request.method, request.path, traceback.format_exc())
        return jsonify({"error": str(e)}), 500

    def api(fn):
        def wrapper():
            try:
                return jsonify(fn())
            except Exception as exc:
                log.error("API error on %s:\n%s", request.path, traceback.format_exc())
                return jsonify({"error": str(exc)}), 500
        wrapper.__name__ = fn.__name__
        return wrapper

    def filters():
        return queries.Filters.from_args(request.args)

    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/api/health")
    def api_health():
        return jsonify(queries.health())

    app.add_url_rule("/api/meta", view_func=api(lambda: queries.meta()), endpoint="meta")
    app.add_url_rule("/api/kpis", view_func=api(lambda: queries.kpis(filters())), endpoint="kpis")
    app.add_url_rule("/api/trend", view_func=api(lambda: queries.trend(filters())), endpoint="trend")
    app.add_url_rule("/api/bonus", view_func=api(lambda: queries.bonus_analysis(filters())),
                     endpoint="bonus")
    app.add_url_rule("/api/outcomes", view_func=api(lambda: queries.bonus_outcomes(filters())),
                     endpoint="outcomes")
    app.add_url_rule("/api/simulator", view_func=api(lambda: queries.simulator_data(filters())),
                     endpoint="simulator")
    app.add_url_rule("/api/gangs", view_func=api(lambda: queries.gang_detail(filters())),
                     endpoint="gangs")
    app.add_url_rule("/api/sections", view_func=api(lambda: queries.section_ranking(filters())),
                     endpoint="sections")
    app.add_url_rule("/api/labour", view_func=api(lambda: queries.labour_analysis(filters())),
                     endpoint="labour")
    app.add_url_rule("/api/crew-labour", view_func=api(lambda: queries.crew_labour(filters())),
                     endpoint="crew_labour")
    app.add_url_rule("/api/gang-compare", view_func=api(lambda: queries.gang_compare(filters())),
                     endpoint="gang_compare")
    app.add_url_rule("/api/crews", view_func=api(lambda: queries.crew_performance(filters())),
                     endpoint="crews")
    app.add_url_rule("/api/sqm", view_func=api(lambda: queries.sqm_distribution(filters())),
                     endpoint="sqm")
    app.add_url_rule("/api/performance", view_func=api(lambda: queries.period_performance(filters())),
                     endpoint="performance")
    app.add_url_rule("/api/safety", view_func=api(lambda: queries.safety_analysis(filters())),
                     endpoint="safety")
    app.add_url_rule("/api/forecast", view_func=api(lambda: queries.forecast(filters())),
                     endpoint="forecast")

    @app.route("/api/audit-pack")
    def api_audit_pack():
        """Excel workbook showing how every value for the current filters was worked out."""
        try:
            f = filters()
            data = audit.build_audit_pack(f)
        except Exception as exc:
            log.error("Audit pack failed:\n%s", traceback.format_exc())
            return jsonify({"error": str(exc)}), 500
        name = f"Moab_Audit_Pack_{f.start}_{f.end}_{datetime.now():%Y%m%d_%H%M}.xlsx"
        return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/api/refresh", methods=["POST"])
    def api_refresh():
        queries.clear_cache()
        threading.Thread(target=_warm_cache, daemon=True).start()
        return jsonify({"ok": True})

    # Waitress (run_server.py, the Windows service) serves from this process: start loading the months now.
    # Only the parent of Flask's debug reloader skips it (its child, WERKZEUG_RUN_MAIN, serves the requests).
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not settings.WEB_DEBUG:
        threading.Thread(target=_warm_cache, daemon=True).start()

    return app


app = create_app()
