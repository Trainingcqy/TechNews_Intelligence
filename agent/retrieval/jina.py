"""The HTTP session for the Jina embedding and rerank endpoints.

A request on a new connection pays a TLS handshake and fails whenever the route to the endpoint drops the connection
attempt. The session keeps connections alive, and it sends a request again when no answer came or the gateway
answered with an error. Both endpoints only compute from their input, so sending a POST twice changes nothing.
"""

from __future__ import annotations

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# allowed_methods=None: by default a POST is not retried after the connection broke.
_RETRY = Retry(total=2, backoff_factor=0.3, status_forcelist=(502, 503, 504), allowed_methods=None,
               respect_retry_after_header=False,
               raise_on_status=False)

session = requests.Session()
for _scheme in ("https://", "http://"):
    session.mount(_scheme, HTTPAdapter(max_retries=_RETRY))
