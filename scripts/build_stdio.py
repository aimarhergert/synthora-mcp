"""Empaqueta únicamente los tres archivos de ejecución en un .pyz reproducible."""
import hashlib
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    if len(sys.argv) != 2 or not sys.argv[1].endswith(".pyz"):
        raise SystemExit("Uso: python3 -I scripts/build_stdio.py NUEVO_ARCHIVO.pyz")
    target = Path(sys.argv[1]).resolve()
    subprocess.run([sys.executable, "-I", str(ROOT / "synthora_stdio.py"), "--check"],
                   check=True, stdout=subprocess.DEVNULL)
    with zipfile.ZipFile(target, "x") as archive:
        for name in ("synthora_stdio.py", "x402_bridge.py", "synthora_catalog.json"):
            archive.writestr(zipfile.ZipInfo(name), (ROOT / name).read_bytes())
        archive.writestr(zipfile.ZipInfo("__main__.py"), b"from synthora_stdio import main\nmain()\n")
    subprocess.run([sys.executable, "-I", str(target), "--check"], check=True)
    print(hashlib.sha256(target.read_bytes()).hexdigest(), target.name)


if __name__ == "__main__":
    main()
