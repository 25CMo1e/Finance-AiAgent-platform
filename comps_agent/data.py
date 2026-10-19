"""Pluggable data-source interface for the comps agent.

Production adapters call a market-data API and a fundamentals API and return
``AnalysisInput`` (see ``DataSource`` below).
"""

from __future__ import annotations

from typing import Protocol

from .models import AnalysisInput


class DataSource(Protocol):
    """Pluggable data provider interface."""

    def load(self) -> AnalysisInput:
        ...
