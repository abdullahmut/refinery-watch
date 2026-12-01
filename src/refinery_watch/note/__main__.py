"""python -m refinery_watch.note send [--no-summary] | preview --out DIR"""

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from refinery_watch.config import (
    ConfigError,
    anthropic_api_key,
    app_database_url,
    note_from,
    note_recipients,
    resend_api_key,
    spend_cap_tz,
    spend_cap_usd,
)
from refinery_watch.db.connect import connect
from refinery_watch.llm.client import CappedClient, anthropic_api
from refinery_watch.mail.resend import ResendClient
from refinery_watch.note import job
from refinery_watch.note.summary import SUMMARY_TIMEOUT_S

REPO_ROOT = Path(__file__).resolve().parents[3]
# already_running means another run holds the note lock or its job_run row, and nothing was sent.
# It exits 75, as a busy lock does in infra/ops/job.sh, so a scheduled run never reports success
# for a note that did not go out.
EXIT_CODES = {"sent": 0, "already_sent": 0, "already_running": 75, "send_failed": 1}


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    for name in ("httpx", "httpcore", "httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="python -m refinery_watch.note")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send")
    send.add_argument("--no-summary", action="store_true")
    show = commands.add_parser("preview")
    show.add_argument("--out", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.command == "preview":
        out = args.out.resolve()
        if out == REPO_ROOT or REPO_ROOT in out.parents:
            sys.stderr.write("--out must be outside the repository: a note quotes live data\n")
            return 2
    try:
        url = app_database_url()
        if args.command == "preview":
            with connect(url) as conn:
                path = job.preview(conn, args.out)
            sys.stdout.write(f"preview written: {path}\n")
            return 0
        recipients = note_recipients()
        sender = note_from()
        mail_key = resend_api_key()
        client = None
        if not args.no_summary:
            client = CappedClient(
                anthropic_api(anthropic_api_key(), SUMMARY_TIMEOUT_S),
                cap_usd=spend_cap_usd(),
                cap_tz=spend_cap_tz(),
                timeout_s=SUMMARY_TIMEOUT_S,
            )
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    with connect(url) as conn, ResendClient(mail_key) as mailer:
        result = job.run(conn, client, mailer, sender, recipients)
    sys.stdout.write(f"note: {result}\n")
    return EXIT_CODES[result]


if __name__ == "__main__":
    sys.exit(main())
