"""Installs, finds and removes real emulators with the machine's own winget.

Changes the machine it runs on, so only CI runs it: python tests/winget_real.py <library> <emulator>...
"""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bindings" / "python"))
from emulibrary_native import NativeLibrary  # noqa: E402

KEEPS = {"mame", "retroarch"}  # no Uninstall: see their catalogue notes
OLD = {"cemu": ("Cemu.Cemu", "2.5")}  # updated too: `winget upgrade` cannot find this package


def main(library: str, emulators: list[str]) -> None:
    state = tempfile.mkdtemp()
    core = NativeLibrary(library, {"data_dir": str(ROOT / "data"), "state_dir": state})

    def call(name: str, /, **payload):
        return core.call(name, payload)

    def row(emulator: str) -> dict:
        return next(item for item in call("emulators")["emulators"] if item["id"] == emulator)

    def finish(job: dict) -> dict:
        while job["state"] in ("queued", "running", "cancelling"):
            time.sleep(1)
            job = call("job", id=job["id"])
        return job

    for emulator in emulators:
        assert not row(emulator)["installed"], f"{emulator} is already here"
        if emulator in OLD:
            package, version = OLD[emulator]
            subprocess.run(["winget", "install", "--id", package, "--exact", "--version", version, "--silent", "--disable-interactivity",
                            "--accept-package-agreements", "--accept-source-agreements"], check=True)
            job = finish(call("update", emulator=emulator, kind="winget", package_id=package, dry_run=False))
            assert job["state"] == "succeeded" and job["result"]["version"] != version, job
        for _ in range(3):  # an emulator's own server drops a download now and then
            job = finish(call("install", emulator=emulator, method="winget", dry_run=False))
            if job["state"] == "succeeded":
                break
            print(emulator, "failed:", job["error"], flush=True)
            time.sleep(10)
        assert job["state"] == "succeeded", job
        found = row(emulator)
        assert found["installed"], f"{emulator} was installed but is not found"
        install = found["installs"][0]
        print(emulator, job["result"], install, flush=True)
        assert bool(install.get("removable")) == (emulator not in KEEPS), install
        if emulator in KEEPS:
            continue
        gone = call("uninstall", emulator=emulator, kind=install["kind"], dry_run=False)
        assert gone["removed"] and not row(emulator)["installed"], gone
        print(emulator, "removed", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
