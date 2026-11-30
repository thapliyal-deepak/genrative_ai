# PyInstaller runtime hook — runs before any user code.
# Patches botocore so it finds its data directory inside the frozen bundle
# rather than trying to use pkg_resources / importlib.resources (which don't
# work reliably in a PyInstaller onedir build).
import os
import sys

if getattr(sys, "frozen", False):
    _meipass = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    _botocore_data = os.path.join(_meipass, "botocore", "data")
    _botocore_cert = os.path.join(_meipass, "botocore", "cacert.pem")

    # Tell botocore where its service JSON files are.
    # BOTOCORE_DATA_PATH isn't an official env var; we patch the loader below.
    os.environ.setdefault("AWS_DATA_PATH", _botocore_data)

    # Tell botocore (and requests/urllib3) where the CA bundle is.
    # This avoids a pkg_resources lookup that fails in frozen mode.
    if os.path.isfile(_botocore_cert):
        os.environ.setdefault("AWS_CA_BUNDLE", _botocore_cert)
        os.environ.setdefault("REQUESTS_CA_BUNDLE", _botocore_cert)
        os.environ.setdefault("SSL_CERT_FILE", _botocore_cert)
