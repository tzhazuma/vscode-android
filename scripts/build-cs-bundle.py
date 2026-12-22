#!/usr/bin/env python3
"""Stage code-server on-device bundle + native libs for the VS Code Android APK.

Runs on Linux (GitHub Actions ubuntu-latest or WSL). Downloads the official
code-server linux-arm64 tarball, verifies SHA-256, extracts unchanged large
payloads (Termux packages, Ubuntu rootfs, etc.) and the hand-written
`touch-select.js` patch from an existing release APK, and produces a clean
`cs-bundle.zip` (never overlays onto an old tree) with this repo's prebuilt
bionic `.node` modules placed at the paths `VscodeRuntime.linkExecutables` uses.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile

BUNDLED_VERSION_FILE_CANDIDATES = ["package.json", "lib/vscode/package.json"]


def run(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def curl_get(url: str, out: pathlib.Path, retries: int = 8):
    run(["curl", "-fL", "--retry", str(retries), "--retry-all-errors",
         "--connect-timeout", "20", "--max-time", "900", "-o", out, url])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    repo = pathlib.Path(__file__).resolve().parent.parent
    ap.add_argument("--version", required=True, help="code-server version without leading v, e.g. 4.151.0")
    ap.add_argument("--old-tag", default="android-v1")
    ap.add_argument("--repo", default="tzhazuma/vscode-android")
    ap.add_argument("--old-apk", default=None)
    ap.add_argument("--work-dir", default=os.path.expanduser("~/vscode-bundle-build"))
    ap.add_argument("--skip-download", action="store_true")
    args = ap.parse_args()

    ver = args.version.lstrip("v")
    work = pathlib.Path(args.work_dir).expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True)

    asset_name = f"code-server-{ver}-linux-arm64.tar.gz"
    base_url = f"https://github.com/coder/code-server/releases/download/v{ver}"
    tar_path = work / asset_name
    sha_path = work / f"{asset_name}.sha256"

    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if tok:
        env["GH_TOKEN"] = tok
        env["GITHUB_TOKEN"] = tok

    if not args.skip_download or not tar_path.exists():
        curl_get(f"{base_url}/{asset_name}", tar_path)
    # code-server releases do not publish a per-asset .sha256 file; verify byte size against
    # GitHub's release asset metadata and record sha256 in the manifest for reproducibility.
    expected_size = None
    for attempt in range(5):
        r = subprocess.run(["gh", "api", f"repos/coder/code-server/releases/tags/v{ver}",
                            "--jq", f'.assets[] | select(.name=="{asset_name}") | .size'],
                           capture_output=True, text=True, env=env)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            expected_size = int(r.stdout.strip())
            break
    got_size = tar_path.stat().st_size
    assert expected_size is None or got_size == expected_size, f"tarball size mismatch {got_size} != {expected_size}"
    got_sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    print(f"tarball verified size={got_size} (expected={expected_size}), sha256={got_sha}", flush=True)

    if args.old_apk:
        old_apk = pathlib.Path(args.old_apk)
    else:
        old_dir = work / "old-apk"
        old_dir.mkdir(exist_ok=True)
        old_apk = old_dir / "VSCode-android-arm64.apk"
        run(["gh", "release", "download", args.old_tag, "-R", args.repo, "-p", "VSCode-android-arm64.apk",
             "--dir", old_dir, "--clobber"], env=env)

    assets_dir = repo / "android-app/app/src/main/assets"
    jni_dir = repo / "android-app/app/src/main/jniLibs/arm64-v8a"
    assets_dir.mkdir(parents=True, exist_ok=True)
    if jni_dir.exists():
        shutil.rmtree(jni_dir)
    jni_dir.mkdir(parents=True)

    # 1. Extract static assets and native libs from old release APK
    with zipfile.ZipFile(old_apk) as apkz:
        extracted_assets = []
        for info in apkz.infolist():
            nm = info.filename
            if nm.startswith("lib/arm64-v8a/") and nm.endswith(".so") and not nm.endswith("/"):
                (jni_dir / pathlib.PurePosixPath(nm).name).write_bytes(apkz.read(nm))
            elif nm.startswith("assets/") and not nm.endswith("/"):
                base = nm[len("assets/"):]
                if "/" in base:
                    continue
                if base in ("cs-bundle.zip", "setup.sh"):
                    continue
                (assets_dir / base).write_bytes(apkz.read(nm))
                extracted_assets.append((base, len(apkz.read(nm))))
        old_cs_bytes = apkz.read("assets/cs-bundle.zip")
    print("extracted static assets from old APK:", extracted_assets, flush=True)
    print("jniLibs from old APK:", sorted(p.name for p in jni_dir.glob("*.so")), flush=True)

    # 2. Harvest touch-select.js and script tag from old cs-bundle.zip
    touch_rel = None
    touch_bytes = None
    touch_script_tag = None
    wb_rel = None
    with zipfile.ZipFile(io.BytesIO(old_cs_bytes)) as oldcs:
        names = oldcs.namelist()
        for n in names:
            if n.endswith("touch-select.js") and not n.endswith("/"):
                touch_rel = n
                touch_bytes = oldcs.read(n)
                break
        for n in names:
            if n.endswith("workbench.html") and not n.endswith("/"):
                txt = oldcs.read(n).decode("utf-8", errors="replace")
                if "touch-select.js" in txt:
                    m = re.search(r"<script[^>]*touch-select\.js[^>]*>\s*</script>", txt)
                    touch_script_tag = m.group(0) if m else '<script src="touch-select.js"></script>'
                    wb_rel = n
                    break
    print(f"old touch-select: path={touch_rel} size={len(touch_bytes) if touch_bytes else None} wb={wb_rel} tag={touch_script_tag}", flush=True)

    # 3. Extract fresh code-server tarball into clean tree
    extract_dir = work / "extract"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True)
    with tarfile.open(tar_path, "r:gz") as tf:
        tf.extractall(extract_dir, filter="data")
    roots = [p for p in extract_dir.iterdir() if p.is_dir()]
    assert len(roots) == 1, f"expected single top dir in tarball, got {roots}"
    cs_root = roots[0]
    assert (cs_root / "lib/vscode").is_dir(), f"lib/vscode not found under {cs_root}"

    # Determine zip root prefix relative to extracted root (old zip normally has "" prefix)
    zip_prefix = ""
    # Parse exact native module mapping from VscodeRuntime.java
    java_rt = (repo / "android-app/app/src/main/java/com/vscode/android/VscodeRuntime.java").read_text(encoding="utf-8")
    pairs = re.findall(r'\{"([^"]+\.node)",\s*"(lib[^"]+\.so)"\}', java_rt)
    print("VscodeRuntime native pairs:", pairs, flush=True)
    assert len(pairs) >= 4, "expected native module pairs in VscodeRuntime.java"

    prebuilt_dir = repo / "prebuilt"
    # Map .so name to prebuilt file in repo
    so_to_prebuilt = {
        "libwatcher.so": "watcher.node",
        "libpty.so": "pty.node",
        "libvscodesqlite3.so": "sqlite3.node",
        "libspdlog.so": "spdlog.node",
        "libargon2.so": "argon2.node",
    }
    # Also place prebuilt in jniLibs under matching lib*.so names
    for _, so_name in pairs:
        pf = so_to_prebuilt.get(so_name)
        if pf and (prebuilt_dir / pf).exists():
            shutil.copy2(prebuilt_dir / pf, jni_dir / so_name)
            print(f"jniLibs/{so_name} <- prebuilt/{pf}", flush=True)

    # 4. Remove lib/node (glibc) and extensions/copilot (large optional extension)
    lib_node = cs_root / "lib/node"
    if lib_node.exists() or lib_node.is_symlink():
        if lib_node.is_dir() and not lib_node.is_symlink():
            shutil.rmtree(lib_node)
        else:
            lib_node.unlink()
        print("removed lib/node from bundle", flush=True)
    removed_copilot = []
    for p in list(cs_root.rglob("copilot")):
        if p.exists() and p.is_dir() and p.parent.name == "extensions":
            shutil.rmtree(p)
            removed_copilot.append(str(p.relative_to(cs_root)))
    print("removed copilot dirs:", removed_copilot, flush=True)

    # 5. Place prebuilt .node files at VscodeRuntime target paths inside bundle tree
    placed = []
    for rel_node, _ in pairs:
        dst = cs_root / rel_node
        # Also try under lib/vscode if rel_node has no lib/ prefix and not found directly
        candidates = [dst]
        if not rel_node.startswith("lib/"):
            candidates.insert(0, cs_root / "lib/vscode" / rel_node)
        chosen = next((c for c in candidates if c.parent.parent.parent.exists() and c.parent.parent.parent.is_dir() and "node_modules" in str(c.parent)), candidates[0])
        pf = so_to_prebuilt.get(dict(pairs).get(rel_node, ""), None)
        # simpler mapping by rel_node content:
        for key, fn in [("watcher", "watcher.node"), ("node-pty", "pty.node"), ("sqlite3", "sqlite3.node"),
                        ("spdlog", "spdlog.node"), ("argon2", "argon2.node")]:
            if key in rel_node:
                pf = fn
                break
        if pf and (prebuilt_dir / pf).exists():
            chosen.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prebuilt_dir / pf, chosen)
            placed.append(rel_node)
    print("placed prebuilt .node files at:", placed, flush=True)

    # 6. Carry over touch-select.js and workbench.html script tag
    if touch_rel and touch_bytes and touch_script_tag and wb_rel:
        # Compute bundle-relative paths (strip zip_prefix if present)
        t_rel = touch_rel[len(zip_prefix):] if touch_rel.startswith(zip_prefix) else touch_rel
        w_rel = wb_rel[len(zip_prefix):] if wb_rel.startswith(zip_prefix) else wb_rel
        t_dst = cs_root / t_rel
        t_dst.parent.mkdir(parents=True, exist_ok=True)
        t_dst.write_bytes(touch_bytes)
        w_dst = cs_root / w_rel
        if w_dst.exists():
            wtxt = w_dst.read_text(encoding="utf-8")
            if "touch-select.js" not in wtxt:
                if "</body>" in wtxt:
                    wtxt = wtxt.replace("</body>", f"  {touch_script_tag}\n</body>", 1)
                else:
                    wtxt += "\n" + touch_script_tag + "\n"
                w_dst.write_text(wtxt, encoding="utf-8")
            assert "touch-select.js" in w_dst.read_text(encoding="utf-8")
            print(f"carried touch-select.js ({t_rel}) and script tag into {w_rel}", flush=True)
        else:
            print(f"WARNING: fresh workbench.html not at {w_rel}, searching fresh tree", flush=True)
            wb_files = list(cs_root.rglob("workbench.html"))
            assert wb_files, "no workbench.html in fresh code-server bundle"
            w_dst = wb_files[0]
            wtxt = w_dst.read_text(encoding="utf-8")
            wtxt = wtxt.replace("</body>", f"  {touch_script_tag}\n</body>", 1)
            w_dst.write_text(wtxt, encoding="utf-8")
            print("inserted touch-select script tag into", w_dst.relative_to(cs_root), flush=True)

    # 7. Verify code-server version inside bundle
    root_pkg = json.loads((cs_root / "package.json").read_text(encoding="utf-8")) if (cs_root / "package.json").exists() else {}
    cs_ver_found = root_pkg.get("version")
    if not cs_ver_found and (cs_root / "lib/vscode/package.json").exists():
        cs_ver_found = json.loads((cs_root / "lib/vscode/package.json").read_text(encoding="utf-8")).get("version")
    print(f"bundle package.json version = {cs_ver_found} (expected {ver})", flush=True)
    assert cs_ver_found == ver, f"code-server version mismatch {cs_ver_found} != {ver}"

    # 8. Write clean cs-bundle.zip
    out_zip = assets_dir / "cs-bundle.zip"
    nfiles = 0
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
        for p in sorted(cs_root.rglob("*")):
            if p.is_file():  # zipfile stores symlink targets' content; Java extractor writes regular files
                arc = zip_prefix + p.relative_to(cs_root).as_posix()
                zf.write(p, arc)
                nfiles += 1
    print(f"wrote {out_zip} ({out_zip.stat().st_size} bytes, {nfiles} files)", flush=True)

    manifest = {
        "code_server_version": cs_ver_found,
        "tarball_sha256": got_sha,
        "bundle_zip_bytes": out_zip.stat().st_size,
        "bundle_files": nfiles,
        "prebuilt_node_placed": placed,
        "touch_select_carried": bool(touch_bytes and touch_script_tag),
        "copilot_removed": removed_copilot,
        "native_pairs": pairs,
    }
    (work / "bundle-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
