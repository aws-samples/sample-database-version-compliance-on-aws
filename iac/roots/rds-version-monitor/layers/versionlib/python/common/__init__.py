"""
Date: August 29, 2026
Summary: Shared runtime utilities (structured logging, AWS client/backoff and
    cross-account session helpers) packaged in the versionlib layer so all
    Lambdas import a single source. Distinct from versionlib (pure version logic).
Inputs: None.
Outputs: get_logger, client, assume_role_session.
"""

from .logging_config import get_logger
from .aws_helpers import client, assume_role_session

__all__ = ["get_logger", "client", "assume_role_session"]
