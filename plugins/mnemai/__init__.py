"""Mnemai source plugins: the Ichna input plugin class.

Each module in this package is one first-party source plugin. A plugin is data
plus a small, fixed interface; it never redacts, never writes the archive and
never opens a path it did not declare. The host in ``mnemai.py`` owns capability
enforcement, record validation and redaction profile selection.
"""
