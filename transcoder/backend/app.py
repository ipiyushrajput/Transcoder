"""Flask application factory.

In production gunicorn serves `wsgi:app` on 127.0.0.1:TRANSCODER_PORT behind nginx, which
publishes it under TRANSCODER_BASE_PATH (/transcoder/api/* -> /api/*). `python app.py`
runs the same app with Flask's development server for local work only.
"""
import logging

from flask import Flask, jsonify
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from config import get_settings
from database import init_db
from logging_setup import configure_logging


def create_app(settings=None, init_database: bool = True) -> Flask:
    s = settings or get_settings()
    configure_logging(s)

    app = Flask(__name__)
    from routes.overlay_routes import UPLOAD_LIMIT, UPLOAD_PATH

    class ApiRequest(app.request_class):
        """MAX_REQUEST_MB everywhere but the overlay image upload, which has its own limit."""
        @property
        def max_content_length(self):
            if self.method == "POST" and self.path == UPLOAD_PATH:
                return UPLOAD_LIMIT
            return super().max_content_length

    app.request_class = ApiRequest
    # nginx sits in front: trust exactly one hop of X-Forwarded-For/Proto/Host/Prefix so
    # request.remote_addr and generated URLs reflect the browser, not nginx.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config["TRANSCODER_SETTINGS"] = s
    # Bodies above MAX_REQUEST_MB are refused (413) before they are read: a job request is a
    # few KB, ESAM XML included.
    app.config["MAX_CONTENT_LENGTH"] = max(1, s.max_request_mb) * 1024 * 1024

    # The browser normally reaches the API on the same origin through nginx, so CORS only
    # matters for the Vite dev server and for direct calls. Never "*".
    CORS(app, resources={r"/api/*": {"origins": list(s.cors_origins)}})

    db_ok = init_database and init_db(s)
    if init_database and not db_ok:
        logging.warning("Database unavailable — running without persistence")

    from routes.vod_routes import vod_bp
    from routes.live_routes import live_bp
    from routes.overlay_routes import overlay_bp
    from routes.common_routes import common_bp
    from routes.health_routes import health_bp

    app.register_blueprint(vod_bp)
    app.register_blueprint(live_bp)
    app.register_blueprint(common_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(overlay_bp)

    # The Self Serve login for every /api call (off for TRANSCODER_ENV=local). See auth.py.
    import auth
    auth.install(app)

    if init_database:
        # Clear what a previous process left behind (work dirs, RUNNING rows) before the
        # first request. See lifecycle.py.
        from lifecycle import on_startup
        on_startup(s)
        from routes.health_routes import start_health_refresher
        start_health_refresher(s)

    @app.route("/health", methods=["GET"])
    def liveness():
        # Process liveness only.
        return jsonify({"status": "ok", "service": "transcoder-api", "env": s.env}), 200

    @app.errorhandler(404)
    def not_found(e):
        return jsonify({"error": "Not found"}), 404

    @app.errorhandler(500)
    def server_error(e):
        return jsonify({"error": "Internal server error"}), 500

    logging.info(f"Transcoder API ready: env={s.env} base_path={s.base_path or '/'} "
                 f"origin={s.public_origin}")
    return app


if __name__ == "__main__":
    # Local development only. Deployed environments run gunicorn (see deploy/).
    _s = get_settings()
    create_app(_s).run(host=_s.host, port=_s.port, debug=False, threaded=True)
