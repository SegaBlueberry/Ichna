"""Cull policy plugins: the Ichna pruning-decision class.

A policy receives metadata-only records and returns one keep/drop decision per
record. It never opens the archive, never deletes and never sees record text.
The core validates and executes the decision.
"""
