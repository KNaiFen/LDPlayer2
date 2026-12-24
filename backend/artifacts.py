"""Immutable artifact storage; HTTP bodies never enter the ops protocol."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import ntpath
from pathlib import Path, PureWindowsPath
import re
import stat
from tempfile import NamedTemporaryFile
from uuid import uuid4
import zipfile

from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from ldplayer2_core.android_sdk import AndroidSDK, ArtifactError

from .ops_store import utc_now


LIMITS = {"apk": 300 * 1024**2, "xsp": 64 * 1024**2, "lua": 64 * 1024**2}
APK_API = 25
ZIP_ENTRIES = 20_000
ZIP_EXPANDED = 1024**3
ZIP_DIRECTORY = 16 * 1024**2
CHUNK_BYTES = 256 * 1024
CORE_DOWNLOAD_ROUTE = "/cores/{core_id}/ops/artifacts/{artifact_id}"
CORE_DOWNLOAD_PATH = re.compile(r"/cores/[^/]+/ops/artifacts/[^/]+")


def _checked(path, *, directory=False, missing=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    valid_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not valid_type(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ArtifactError("artifact_storage_unsafe", "物料存储路径必须是普通文件或目录", 503)
    return info


def _apk_abis(path):
    try:
        with path.open("rb") as stream:
            # Limit central directory allocation before ZipFile materializes its entries.
            end = zipfile._EndRecData(stream)
            if (end is None or end[zipfile._ECD_ENTRIES_TOTAL] > ZIP_ENTRIES
                    or end[zipfile._ECD_SIZE] > ZIP_DIRECTORY):
                raise ValueError("ZIP central directory limits")
            with zipfile.ZipFile(stream) as archive:
                entries = archive.infolist()
                names = {item.filename for item in entries}
                if ("AndroidManifest.xml" not in names or len(names) != len(entries) or len(entries) > ZIP_ENTRIES
                        or sum(item.file_size for item in entries) > ZIP_EXPANDED
                        or any(stat.S_ISLNK(item.external_attr >> 16) or item.flag_bits & 1
                               or item.filename.startswith("/") or "\\" in item.filename
                               or ".." in item.filename.split("/") for item in entries)):
                    raise ValueError("APK ZIP contents")
                return sorted({match[1] for item in entries
                               if (match := re.fullmatch(r"lib/([A-Za-z0-9_-]+)/[^/]+\.so", item.filename))}) or ["noarch"]
    except (zipfile.BadZipFile, ValueError, OSError, UnicodeError) as error:
        raise ArtifactError("apk_unreadable", "APK 的 ZIP 中央目录不可读或超出安全限额") from error


class _BlobResponse(StreamingResponse):
    def __init__(self, stream, artifact, release):
        self.stream, self.release = stream, release
        super().__init__(self._chunks(), media_type="application/octet-stream", headers={
            "Content-Length": str(artifact["size_bytes"]), "X-Artifact-Sha256": artifact["sha256"],
            "Cache-Control": "no-store",
        })

    async def _chunks(self):
        while data := await run_in_threadpool(self.stream.read, CHUNK_BYTES):
            yield data

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()
            self.release()


class ArtifactLibrary:
    def __init__(self, store):
        self.store = store
        self.root = store.path.parent / "artifacts"
        self.blobs = self.root / "blobs"
        self.readers = Counter()

    def _storage(self):
        _checked(self.root.parent, directory=True)
        for path in (self.root, self.blobs):
            _checked(path, directory=True, missing=True)
            path.mkdir(exist_ok=True)
            _checked(path, directory=True)

    async def upload(self, request, *, filename, kind, note="", display_name=None):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
            raise ArtifactError("artifact_media_type", "上传请使用 application/octet-stream", 415)
        suffix = "." + kind
        reserved = ntpath.isreserved(filename) if hasattr(ntpath, "isreserved") else PureWindowsPath(filename).is_reserved()
        if (not filename.endswith(suffix) or filename == suffix or filename[0] in ". "
                or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', filename)
                or reserved or len(filename.encode("utf-8")) > 180):
            raise ArtifactError("artifact_filename_invalid", "物料文件名或小写后缀不符合所选类型")
        limit = LIMITS[kind]
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdecimal() and int(declared) > limit:
            raise ArtifactError("artifact_too_large", "物料超出上传限额", 413)
        sdk = AndroidSDK.discover() if kind == "apk" else None
        if sdk:
            sdk.require()
        self._storage()
        hasher, size = sha256(), 0
        with NamedTemporaryFile(dir=self.blobs, suffix=".part", delete=False) as file:
            part = Path(file.name)
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise ArtifactError("artifact_too_large", "物料超出上传限额", 413)
                    file.write(chunk)
                    hasher.update(chunk)
                file.close()
                if not size:
                    raise ArtifactError("apk_unreadable" if sdk else "artifact_empty", "物料内容为空")
                if sdk:
                    abis = await run_in_threadpool(_apk_abis, part)
                    metadata = await sdk.metadata(part)
                    metadata.update(supported_abis=abis, verified_for_api=APK_API,
                                    signing_certificate_digest=await sdk.verify(part, APK_API))
                else:
                    metadata = {"script_ext": suffix}
                digest = hasher.hexdigest()
                artifact = {"id": uuid4().hex, "kind": kind, "filename": filename,
                            "display_name": display_name or filename, "note": note, "sha256": digest,
                            "size_bytes": size, "metadata": metadata, "uploaded_at": utc_now()}
                self._storage()
                blob = self.blobs / digest
                existing = _checked(blob, missing=True)
                if existing is None:
                    part.replace(blob)
                elif existing.st_size != size:
                    raise ArtifactError("artifact_blob_invalid", "同一摘要的物料大小不一致", 503)
                try:
                    self.store.add_artifact(artifact)
                except Exception:
                    self._remove_unused(digest)
                    raise
                return {**artifact, "latest_deployment": None}
            finally:
                file.close()
                part.unlink(missing_ok=True)

    def _remove_unused(self, digest):
        if not self.readers[digest] and not self.store.blob_referenced(digest):
            self._storage()
            blob = self.blobs / digest
            if _checked(blob, missing=True):
                blob.unlink()

    def delete(self, artifact_id):
        outcome, digest = self.store.delete_artifact(artifact_id)
        if outcome == "missing":
            raise ArtifactError("artifact_not_found", "物料不存在", 404)
        if outcome == "in_use":
            raise ArtifactError("artifact_in_use", "物料仍被未结束的运维任务引用", 409)
        self._remove_unused(digest)

    def download(self, core_id, artifact_id):
        since = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="microseconds")
        artifact = self.store.granted_artifact(core_id, artifact_id, since)
        if artifact is None:
            raise ArtifactError("artifact_download_forbidden", "Core 没有有效的物料预拉授权", 403)
        self._storage()
        digest = artifact["sha256"]
        blob = self.blobs / digest
        info = _checked(blob, missing=True)
        if not info or info.st_size != artifact["size_bytes"]:
            raise ArtifactError("artifact_blob_invalid", "物料文件缺失或大小异常", 503)
        stream = blob.open("rb")
        self.readers[digest] += 1

        def release():
            self.readers[digest] -= 1
            if not self.readers[digest]:
                del self.readers[digest]
                self._remove_unused(digest)

        return _BlobResponse(stream, artifact, release)
