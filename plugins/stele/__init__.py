"""Stele sink plugins: the Ichna output plugin class.

Each module is one first-party sink. A sink receives a bounded, redacted
selection from the core and writes it to a destination the operator named. It
never opens the archive, deletes a record or chooses a weaker profile.
"""
