"""The demo server with an empty database, for the browser tests in invoice-review-web."""

import os
import sys

import uvicorn
from browser_server import empty_database

from invoice_agent.copies import Copies
from invoice_agent.demo_server import create_demo_app

DATABASE = "invoice_agent_demo_browser_test"
# Only for tests on one computer. The real ones exist only in the hosts' settings.
SECRET = "page-secret-for-tests-only-000000"
CRON_SECRET = "cron-secret-for-tests-only-000000"


def main() -> None:
    server = os.environ.get("TEST_DATABASE_URL")
    if not server:
        sys.exit("Set TEST_DATABASE_URL to run the browser tests.")
    copies = Copies(empty_database(server, DATABASE))
    app = create_demo_app(copies, "127.0.0.1", SECRET, CRON_SECRET)
    uvicorn.run(app, host="127.0.0.1", port=8018)


if __name__ == "__main__":
    main()
