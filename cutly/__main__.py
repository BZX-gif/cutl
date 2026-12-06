"""Entry point: GUI when PySide6 is available, CLI otherwise.

  python -m cutly            -> desktop app (falls back to CLI help
                                with install instructions if PySide6
                                or a display is unavailable)
  python -m cutly --cli ...  -> always the CLI
  python -m cutly <cmd> ...  -> CLI subcommand (doctor/hardware/…)
"""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cli_commands = {"doctor", "hardware", "inspect", "auto-edit", "render",
                    "--version", "-h", "--help"}
    if argv and argv[0] in cli_commands:
        from .cli import main as cli_main
        return cli_main(argv)
    if argv and argv[0] == "--cli":
        from .cli import main as cli_main
        return cli_main(argv[1:])
    if argv:  # unknown args -> let argparse produce the error/help
        from .cli import main as cli_main
        return cli_main(argv)
    # No args: try the desktop UI.
    try:
        import PySide6  # noqa: F401
    except Exception:
        print("CUTLY desktop UI needs PySide6:  pip install PySide6")
        print("The full editing engine is available now via the CLI:")
        print("  python -m cutly --cli --help")
        print("  python -m cutly auto-edit video.mp4 --style gaming_highlights -o out.mp4")
        return 0
    try:
        from .ui.app import run_app
        return run_app()
    except Exception as exc:
        # Headless/no display environments land here — be honest, offer CLI.
        print(f"Could not start the desktop UI ({exc}).")
        print("You can use the identical engine from the CLI:")
        print("  python -m cutly --cli --help")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
