"""Command-line entry point for ``python -m gtmo``."""

from .engine import main, pause_before_exit

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n  Interrupted by user.")
    finally:
        pause_before_exit()
