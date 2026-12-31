"""Warm-neutral Wayland-friendly palette with zero blue accents."""

from __future__ import annotations

WARM_NEUTRAL_STYLESHEET = """
QWidget {
    background-color: #f3f0eb;
    color: #302e29;
    font-size: 13px;
}
QLabel#heading {
    font-size: 22px;
    font-weight: 600;
    color: #26241f;
}
QLabel#subtitle {
    color: #6b655c;
}
QLabel#status {
    background-color: #e3e8dc;
    border: 1px solid #b8c1ad;
    border-radius: 6px;
    padding: 12px;
    font-weight: 600;
    color: #2b2924;
}
QLabel#status[severity="warning"] {
    background-color: #efe5d0;
    border: 1px solid #c9b58e;
}
QLabel#status[severity="error"] {
    background-color: #eedad6;
    border: 1px solid #c79a91;
}
QPushButton {
    background-color: #ded8ce;
    border: 1px solid #bcb4a7;
    border-radius: 6px;
    padding: 9px 14px;
    color: #302e29;
}
QPushButton:hover {
    background-color: #cec7ba;
}
QPushButton:pressed {
    background-color: #c2bab0;
}
QPushButton:focus {
    border: 2px solid #726c63;
}
QPushButton:disabled {
    color: #99938a;
    background-color: #e8e4dc;
}
QPlainTextEdit {
    background-color: #faf8f4;
    border: 1px solid #c8c0b4;
    border-radius: 6px;
    padding: 8px;
    font-family: monospace;
    font-size: 11px;
    selection-background-color: #d1c7b5;
    selection-color: #302e29;
}
"""
