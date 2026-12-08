"""DATA_API_DOCS switches the data API's /docs, /redoc and /openapi.json.

Checked in a child process so the shared app object other tests use is untouched.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROBE = "import data_api.main as m; a = m.app; print(a.docs_url, a.redoc_url, a.openapi_url)"


def _urls(value):
    env = {k: v for k, v in os.environ.items() if k != "DATA_API_DOCS"}
    if value is not None:
        env["DATA_API_DOCS"] = value
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    return out.stdout.split()


def test_docs_on_by_default():
    assert _urls(None) == ["/docs", "/redoc", "/openapi.json"]


def test_docs_off():
    assert _urls("0") == ["None", "None", "None"]
