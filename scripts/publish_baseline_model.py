"""Sign the baseline model manifest with Ed25519 and publish it to the Model Repository.

Used by deploy_k8s.sh and deploy_k8s.ps1, with a port-forward towards diabetes-model-repo
already open. Token and private key come from environment variables, not from arguments,
so they do not appear in the process list.

Publishing can be repeated: with the same weights the repository answers "resigned",
with different weights it refuses with 409.
"""

import base64
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from common.model_signing import sign_manifest_ed25519  # noqa: E402


def main() -> None:
    token = os.environ["MODEL_REPO_UPLOAD_TOKEN"]
    priv_pem = os.environ["MODEL_SIGNING_PRIVATE_KEY_PEM"]
    url = os.environ.get("MODEL_REPO_PUBLISH_URL", "https://127.0.0.1:18002/models/publish")

    model_dir = ROOT / "model"
    meta = json.loads((model_dir / "model_metadata.json").read_text(encoding="utf-8"))
    meta["manifest_signature"] = sign_manifest_ed25519(meta, priv_pem)
    payload = {
        "metadata_b64": base64.b64encode(json.dumps(meta, indent=2).encode("utf-8")).decode("ascii"),
        "onnx_b64": base64.b64encode((model_dir / "model.onnx").read_bytes()).decode("ascii"),
    }
    # External weights: present only if the ONNX export separated them from the graph.
    data_path = model_dir / "model.onnx.data"
    if data_path.is_file():
        payload["data_b64"] = base64.b64encode(data_path.read_bytes()).decode("ascii")
    # The port-forward ends on 127.0.0.1: the certificate is issued for the Service name.
    r = httpx.put(url, json=payload, headers={"X-Repo-Token": token}, verify=False, timeout=15.0)
    r.raise_for_status()
    print("[✓] Baseline model 1.0.0 signed with Ed25519 and published to the Model Repository:", r.json())


if __name__ == "__main__":
    main()
