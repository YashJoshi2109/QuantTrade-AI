"""Provider SDKs are large; importing the router must not load them."""
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def test_router_import_does_not_load_provider_sdks():
    code = (
        "import sys\n"
        "import app.api.linked, app.api.admin_linked, app.services.linked.sync, app.services.copilot.linked_tools\n"
        "loaded = [m for m in ('plaid', 'snaptrade_client') if m in sys.modules]\n"
        "print('LOADED=' + ','.join(loaded))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert "LOADED=\n" in out.stdout, out.stdout
