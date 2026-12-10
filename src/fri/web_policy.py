"""Pure validation for public web queries and URLs; no model or login dependencies."""

from .state.web_policy import public_query as public_query
from .state.web_policy import public_url as public_url
