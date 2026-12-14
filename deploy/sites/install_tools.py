"""Fetch pinned native binaries in a build directory, never resolve packages from chat."""
import base64
import hashlib
from pathlib import Path
import shutil
import tarfile
import tempfile
import urllib.request

ARTIFACTS = {
    "codex": ("@openai/codex/-/codex-0.177.4-linux-x64.tgz",
              "DRvCCqRt4krDATyxcEYVHHniCshGkSlDOAyZXp0APe1y9F3ZFlDnNKZSnGVtQVUPhjR/h5t4GeT8jCp/kUnfFw=="),
    "esbuild": ("@esbuild/linux-x64/-/linux-x64-0.28.2.tgz",
                "4xTZr1FUmSoQW4XIWmit3tzQrUTZM+N3P0XV8xROKYF50XfI7xeO90+1bZvNwxIufQ9hDQVRJH5YhgPVF8A/HQ=="),
}


def install(name, package, checksum):
    with tempfile.TemporaryFile() as body:
        with urllib.request.urlopen("https://registry.npmjs.org/" + package, timeout=90) as response:
            shutil.copyfileobj(response, body)
        body.seek(0)
        if hashlib.file_digest(body, "sha512").digest() != base64.b64decode(checksum):
            raise ValueError("Package digest mismatch")
        body.seek(0)
        with tarfile.open(fileobj=body, mode="r:gz") as archive:
            binary, = [member for member in archive if member.isfile() and member.name.endswith("/" + name)]
            target = Path(name)
            with target.open("xb") as output:
                shutil.copyfileobj(archive.extractfile(binary), output)
            target.chmod(0o755)
            print(name, binary.size, flush=True)


if __name__ == "__main__":
    for name, pair in ARTIFACTS.items():
        install(name, *pair)
