"""Encrypt a private Performance archive to the requesting operator's public key."""

import base64
import io
import json
import os
from pathlib import Path
import zipfile

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


public_key = serialization.load_pem_public_key(os.environ["ARTIFACT_PUBLIC_KEY"].encode("ascii"))
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
    for path in sorted(Path("data/stores/sportberry/performance").rglob("*")):
        if path.is_file():
            archive.write(path, path.relative_to("data"))
key = AESGCM.generate_key(bit_length=256)
nonce = os.urandom(12)
encrypted = AESGCM(key).encrypt(nonce, buffer.getvalue(), b"oz-008")
wrapped = public_key.encrypt(
    key, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
)
payload = {name: base64.b64encode(value).decode("ascii") for name, value in {
    "key": wrapped, "nonce": nonce, "ciphertext": encrypted[:-16], "tag": encrypted[-16:],
}.items()}
Path("encrypted-performance.json").write_text(json.dumps(payload), encoding="ascii")
