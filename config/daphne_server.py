"""
Daphne launcher with a token-redacting access log (W1-B-R1).

Daphne writes an NCSA-style access log to stdout (container logs) with the
full request path. Password-reset, recovery-address and enrollment links put
a one-time token in that path on their first request. This launcher runs
Daphne's own command-line interface unchanged, except that its access-log
writer masks those tokens (config.log_redaction) - method, path shape,
status, size, client and time are all still logged.

    python -m config.daphne_server -b 0.0.0.0 -p 8000 config.asgi:application

accepts exactly the arguments of the `daphne` command (docker/entrypoint.sh).
"""
import sys

from daphne import cli
from daphne.access import AccessLogGenerator

from config.log_redaction import redact


class RedactingAccessLogGenerator(AccessLogGenerator):
    def write_entry(self, host, date, request, status=None, length=None, ident=None, user=None):
        super().write_entry(host, date, redact(request), status=status, length=length, ident=ident, user=user)


def main():
    cli.AccessLogGenerator = RedactingAccessLogGenerator
    return cli.CommandLineInterface.entrypoint()


if __name__ == "__main__":
    sys.exit(main())
