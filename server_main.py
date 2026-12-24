"""LeadPulse-Server entry point: headless CLI only.

This is what the server binary is built from. It never imports PySide6,
tkinter, or gui.py, so the server bundle carries no GUI libraries.
"""
import sys

from main import main

if __name__ == "__main__":
    sys.exit(main(force_cli=True))
