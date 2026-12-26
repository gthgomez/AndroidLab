from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path

from .common import ACTIVITY, PACKAGE, LabError, digest, run


def signer_digests(verified):
    """Parse only APK signer certificates from successful apksigner verify output."""
    numbered = r"Signer (?:#\d+|\(minSdkVersion=\d+(?: \(dev release=true\))?, maxSdkVersion=\d+\))"
    # Build Tools 37 labels signers by their verified APK signature scheme.
    label = rf"(?:{numbered}|V(?:1|2|3\.0|3\.1) Signer:)"
    digests = []
    for line in verified.splitlines():
        if re.match(r"(?:Signer |V\S+ Signer\b)", line) and " certificate SHA-256 digest:" in line:
            match = re.fullmatch(label + r" certificate SHA-256 digest:\s*([0-9a-f]{64})", line)
            if not match:
                raise LabError("bad_signature", "Unrecognized APK signer identity")
            digests.append(match[1])
    if not digests:
        raise LabError("bad_signature", "APK signature identity could not be verified")
    return sorted(digests)


def read_apk(path, config, *, stage=None):
    path = Path(path)
    if not path.is_file() or path.suffix.lower() != ".apk":
        raise LabError("no_apk", "The selected artifact is not an APK file")
    if stage is not None:
        shutil.copyfile(path, stage)
        path = stage
    info = run([config.build_tool("aapt"), "dump", "badging", path], timeout=30)
    package = re.search(r"^package: name='([^']+)'", info, re.M)
    if not package or not PACKAGE.fullmatch(package[1]):
        raise LabError("bad_package", "APK has an invalid application identity")
    activity = re.search(r"^launchable-activity: name='([^']+)'", info, re.M)
    activity = activity[1] if activity and ACTIVITY.fullmatch(activity[1]) else None
    minimum = re.search(r"^sdkVersion:'(\d+)'", info, re.M)
    java_home = config.settings.get("java_home")
    build_tools = config.build_tool("aapt").parent
    if (build_tools / "lib/apksigner.jar").is_file():
        exe = "java.exe" if (build_tools / "aapt.exe").exists() else "java"
        java = Path(java_home) / "bin" / exe if java_home else exe
        signer = [java, "-Xmx256m", "-jar", build_tools / "lib/apksigner.jar"]
    else:
        signer = [config.build_tool("apksigner", ".bat")]
    verified = run([*signer, "verify", "--print-certs", path], timeout=30)
    certs = signer_digests(verified)
    manifest = run([config.build_tool("aapt"), "dump", "xmltree", path, "AndroidManifest.xml"], timeout=30)
    if re.search(r"android:sharedUserId\b", manifest):
        raise LabError("shared_uid", "Shared-user packages cannot be isolated")
    # aapt badging can omit instrumentation declared in the binary manifest.
    instruments = []
    for record in re.split(r"(?m)^\s*E: instrumentation\b[^\n]*\n", manifest)[1:]:
        chunk = re.split(r"(?m)^\s*E:", record, maxsplit=1)[0]
        target = re.search(r'android:targetPackage.*?="([^"]+)"', chunk)
        runner = re.search(r'android:name.*?="([^"]+)"', chunk)
        if not target or not runner or not PACKAGE.fullmatch(target[1]) or not ACTIVITY.fullmatch(runner[1]):
            raise LabError("invalid_instrumentation", "Instrumentation identity is ambiguous")
        instruments.append({"target": target[1], "runner": runner[1]})
    with zipfile.ZipFile(path) as archive:
        abis = sorted({name.split("/")[1] for name in archive.namelist()
                       if name.startswith("lib/") and name.endswith(".so") and len(name.split("/")) == 3})
    return {"package": package[1], "activity": activity, "sha256": digest(path), "signers": certs,
            "min_sdk": int(minimum[1]) if minimum else 1, "abis": abis,
            "permissions": sorted(set(re.findall(r"^uses-permission(?:-sdk-\d+)?: name='([^']+)'", info, re.M))),
            "instrumentation": instruments}


def authorize(artifact, route, policy, requires):
    if route not in ("personal", "exclusive"):
        return
    package = artifact["package"]
    if route == "personal" and not package.endswith((".qa", ".connectionqa", ".lab")):
        raise LabError("qa_identity_required", "Personal-device APK must have a separate QA application identity")
    if route == "personal" and artifact["instrumentation"]:
        raise LabError("personal_instrumentation", "Instrumentation is disabled on personal-device sessions")
    entries = policy.get("artifacts", [])
    for approval in entries:
        if all(approval.get(k) == artifact[k] for k in ("package", "sha256", "signers", "permissions", "instrumentation")):
            if set(requires) <= set(approval.get("allows", [])):
                return
    raise LabError("artifact_denied", "Owner approval of this exact APK and its requested operations is required")
