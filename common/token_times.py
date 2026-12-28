"""
FILE: common/token_times.py
PURPOSE: Issue and expiry time of a JWT, read without verifying it.

The CGM devices (the simulator and the SLA monitor) use it only to decide when to renew their
token: the services always verify the signature.
"""

import base64
import json
from typing import Tuple


def token_times(token: str) -> Tuple[float, float]:
    """(iat, exp) of a JWT, or (0, 0) if the token cannot be read."""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return float(claims["iat"]), float(claims["exp"])
    except (IndexError, KeyError, ValueError, TypeError):
        return 0.0, 0.0
