"""Enterprise LLM Token Optimisation Platform - Control & Analytics Plane."""

from importlib.metadata import PackageNotFoundError, version

try:
    # Single source of truth: the version in services/control-plane/pyproject.toml.
    __version__ = version("llm-finops-control-plane")
except PackageNotFoundError:  # running from a source tree without `pip install -e`
    __version__ = "0.0.0+unknown"
