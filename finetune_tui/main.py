"""Entry point for FineTune TUI."""

from finetune_tui.app import FineTuneApp


def run() -> None:
    app = FineTuneApp()
    app.run()


if __name__ == "__main__":
    run()
