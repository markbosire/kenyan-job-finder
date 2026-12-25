#!/usr/bin/env python3
"""Web server + REST API for Wueh! (Flask + waitress).

Usage:
    python api.py [--db ./data/jobs.db] [--host 127.0.0.1] [--port 9090] [--debug]
"""

import argparse
import logging
import os

from app import create_app

lgr = logging.getLogger()
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')


def main():
    parser = argparse.ArgumentParser(description='Wueh! web server')
    parser.add_argument('--db', default='./data/jobs.db')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9090)
    parser.add_argument('--debug', action='store_true',
                        help='Run Flask development server instead of waitress')
    args = parser.parse_args()

    db_path = os.path.abspath(args.db)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    app = create_app(db_path=db_path)

    base_url = f"http://{args.host}:{args.port}"
    lgr.info(f"Wueh! running on {base_url}")
    lgr.info(f"  DB: {db_path}")
    lgr.info(f"  GET  /                 — dashboard (login required)")
    lgr.info(f"  GET  /login            — sign in page")
    lgr.info(f"  GET  /register         — create account page")
    lgr.info(f"  GET  /api/health       — health check")
    lgr.info(f"  POST /api/auth/register")
    lgr.info(f"  POST /api/auth/login")
    lgr.info(f"  POST /api/auth/logout")
    lgr.info(f"  GET  /api/auth/me")
    lgr.info(f"  GET  /api/jobs         — jobs with current user's status")
    lgr.info(f"  GET  /api/status       — current user's status dict")
    lgr.info(f"  POST /api/status       — set/clear status ({{url, status}})")
    lgr.info(f"  DELETE /api/status/<url> — delete status row")

    try:
        if args.debug:
            app.run(host=args.host, port=args.port, debug=True, use_reloader=False)
        else:
            from waitress import serve
            serve(app, host=args.host, port=args.port, threads=8)
    except KeyboardInterrupt:
        lgr.info("Shutting down...")
    finally:
        lgr.info("Server stopped.")


if __name__ == '__main__':
    main()
