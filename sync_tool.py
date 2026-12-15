#!/usr/bin/env python3
"""One-way folder sync to Telegram Drive via the REST API.

Usage:
    python sync_tool.py --server http://127.0.0.1:8000 --key <API_KEY> --folder ./mydocs
    python sync_tool.py --server http://127.0.0.1:8000 --key <API_KEY> --folder ./mydocs --watch 30

Compares local files with the server listing by name + SHA-256 and uploads
new/changed files into the matching folder (relative subfolder name).
Uses only the Python standard library.
"""
import argparse
import hashlib
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid


def api_request(server, key, method, path, data=None, headers=None):
    url = server.rstrip("/") + path
    req_headers = {"X-API-Key": key}
    if headers:
        req_headers.update(headers)
    body = None
    if data is not None:
        body, content_type = data
        req_headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.loads(response.read().decode() or "{}")


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def list_remote(server, key):
    result = api_request(server, key, "GET", "/api/files/")
    return {(f.get("folder") or "", f.get("name")): f for f in result.get("files", [])}


def upload_file(server, key, local_path, folder):
    boundary = "----sync" + uuid.uuid4().hex
    file_name = os.path.basename(local_path)
    mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"folder\"\r\n\r\n{folder}\r\n".encode())
    with open(local_path, "rb") as handle:
        data = handle.read()
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{file_name}\"\r\nContent-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    return api_request(server, key, "POST", "/api/files/", data=(body, f"multipart/form-data; boundary={boundary}"))


def sync_once(server, key, folder_root):
    remote = list_remote(server, key)
    uploaded = skipped = 0
    for dirpath, _dirnames, filenames in os.walk(folder_root):
        for file_name in filenames:
            local_path = os.path.join(dirpath, file_name)
            rel_folder = os.path.relpath(dirpath, folder_root)
            remote_folder = "" if rel_folder == "." else rel_folder.replace(os.sep, "/")
            existing = remote.get((remote_folder, file_name))
            if existing and existing.get("sha256") == sha256_of(local_path):
                skipped += 1
                continue
            print(f"Uploading {local_path} -> /{remote_folder}")
            upload_file(server, key, local_path, remote_folder)
            uploaded += 1
    print(f"Done: {uploaded} uploaded, {skipped} unchanged.")
    return uploaded


def main(argv=None):
    parser = argparse.ArgumentParser(description="Sync a folder to Telegram Drive")
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--key", required=True, help="API key from the web dashboard")
    parser.add_argument("--folder", required=True, help="Local folder to sync")
    parser.add_argument("--watch", type=int, default=0, help="Repeat every N seconds (0 = once)")
    args = parser.parse_args(argv)
    if not os.path.isdir(args.folder):
        parser.error(f"Folder not found: {args.folder}")
    while True:
        try:
            sync_once(args.server, args.key, args.folder)
        except urllib.error.HTTPError as exc:
            print(f"Server error {exc.code}: {exc.read().decode(errors='ignore')}", file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001 - CLI should report and continue in watch mode
            print(f"Sync failed: {exc}", file=sys.stderr)
            if not args.watch:
                return 1
        if not args.watch:
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    raise SystemExit(main())
