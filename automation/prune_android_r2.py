"""Publish the Gitee manifest first, then push update.json to GitHub main."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import subprocess

APK = re.compile(r"release-((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\.apk")


def older(keys, current):
    version = tuple(map(int, current.split(".")))
    return sorted(k for k in keys if (m := APK.fullmatch(k))
                  and tuple(map(int, m[1].split("."))) < version)


def github(path):
    return json.loads(subprocess.check_output(["gh", "api", "repos/{owner}/{repo}/" + path]))


def main():
    import boto3
    env = os.environ
    manifest = json.loads(Path("update.json").read_text())
    version = manifest["versionName"]
    key = f"release-{version}.apk"
    base = env["R2_PUBLIC_BASE"].rstrip("/")
    if not APK.fullmatch(key) or manifest["apkUrl"] != f"{base}/{key}":
        raise SystemExit("Unexpected APK URL")
    latest = github("releases/latest")
    if latest["tag_name"] != "v" + version:
        raise SystemExit("Release and manifest disagree")
    asset, = [a for a in latest["assets"] if a["name"] == f"LordsLibrary-{version}.apk"]
    if asset["size"] != manifest["apkSizeBytes"] or asset["state"] != "uploaded":
        raise SystemExit("GitHub asset mismatch")
    s3 = boto3.client("s3", endpoint_url=f"https://{env['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                      aws_access_key_id=env["R2_ACCESS_KEY_ID"],
                      aws_secret_access_key=env["R2_SECRET_ACCESS_KEY"], region_name="auto")
    bucket = env["R2_BUCKET"]
    head = s3.head_object(Bucket=bucket, Key=key)
    if head["ContentLength"] != asset["size"]:
        raise SystemExit("R2 size mismatch")
    with tempfile.TemporaryFile() as download:
        subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location",
                        "--retry", "3", "--max-time", "360", manifest["apkUrl"]],
                       stdout=download, check=True)
        download.seek(0)
        digest = hashlib.file_digest(download, "sha256").hexdigest()
    if "sha256:" + digest != asset.get("digest") or digest != head["Metadata"].get("sha256"):
        raise SystemExit("Public download failed checksum verification")
    print(f"Verified {key} SHA-256 {digest}", flush=True)

    def inventory():
        pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="release-")
        return {obj["Key"] for page in pages for obj in page.get("Contents", [])}

    keys = inventory()
    if key not in keys or github("contents/update.json?ref=main")["sha"] != subprocess.check_output(
            ["git", "hash-object", "update.json"], text=True).strip():
        raise SystemExit("Active manifest or inventory changed")
    for old in older(keys, version):
        s3.delete_object(Bucket=bucket, Key=old)
        print("Deleted", old, flush=True)
    remaining = inventory()
    if older(remaining, version) or key not in remaining:
        raise SystemExit("Unexpected R2 inventory after cleanup")
    print("Verified active APK, no older versioned APKs remain")
    print("Other root APK names:", [k for k in remaining if k.endswith(".apk") and "/" not in k and not APK.fullmatch(k)])


if __name__ == "__main__":
    main()
