import logging
import sys
from sys import argv
from types import TracebackType

from core.app.application import YASBApplication
from core.app.controller import start_cli_server, stop_cli_server
from core.app.log import init_logger
from core.app.single_instance import single_instance_lock
from core.events.service import EventService
from core.services.power_menu.power_commands import run_pending_exit_command
from env import load_env, set_defaults


def run_app(args: list[str]) -> int:
    # Acquire the single instance lock before doing any heavy initialization
    with single_instance_lock():
        try:
            app = YASBApplication(args)
            start_cli_server()
            return app.run()
        finally:
            stop_cli_server()
            EventService().shutdown()


if __name__ == "__main__":
    init_logger()
    load_env()
    set_defaults()

    # PyQt drops the callback that raised and YASB keeps running, exiting here would skip the shutdown
    def exception_hook(_exctype: type, value: BaseException, _traceback: TracebackType | None):
        logging.error("Unhandled exception", exc_info=value)

    sys.excepthook = exception_hook

    exit_code = 1
    try:
        exit_code = run_app(argv)
    except Exception:
        logging.exception("Exception during application startup")
    run_pending_exit_command()
    sys.exit(exit_code)
