#!/usr/bin/env python3
"""Discover new morning-revival volumes and publish them to Cloudflare R2."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass


NOTION_API = "https://www.notion.so/api/v3"
NOTION_MASTER_PAGE = os.getenv("NOTION_MASTER_PAGE", "b1935b21-f287-4bc4-a928-cae9385f717d")
CATALOG_URL = os.getenv(
    "MORNING_CATALOG_URL",
    "https://pub-60f079aabd834aaaab067a13b0b82c48.r2.dev/morning-revival-epubs/catalog.json",
)
PUBLIC_BASE = os.getenv(
    "R2_PUBLIC_BASE",
    "https://pub-60f079aabd834aaaab067a13b0b82c48.r2.dev",
).rstrip("/")
R2_PREFIX = os.getenv("R2_PREFIX", "morning-revival-epubs").strip("/")
GENERATED_SOURCES = {"ios-html-export", "stemofjesse-html", "generated-html"}
USER_AGENT = "LordsLibraryMorningSync/1.0 (+https://github.com/klay-ke/lord-library-release)"
NOTION_HEADERS = {
    "User-Agent": USER_AGENT,
    "Content-Type": "application/json",
    "Notion-Client-Version": "23.13.0.0",
}


@dataclass(frozen=True)
class Block:
    id: str
    type: str
    title: str
    source: str
    content: tuple[str, ...]
    parent_id: str
    collection_id: str = ""
    view_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Candidate:
    code: str
    year: int
    sequence: int
    event_id: str
    event_title: str
    label: str


def log(message: str) -> None:
    print(message, flush=True)


def request_bytes(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 120,
) -> bytes:
    merged = {"User-Agent": USER_AGENT, **(headers or {})}
    request = urllib.request.Request(url, data=data, headers=merged)
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = error
            if attempt == 3:
                raise
            time.sleep(2**attempt)
    raise RuntimeError(str(last_error))


def request_json(url: str) -> dict:
    return json.loads(request_bytes(url).decode("utf-8"))


def notion_post(endpoint: str, payload: dict) -> dict:
    return json.loads(
        request_bytes(
            f"{NOTION_API}/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers=NOTION_HEADERS,
        ).decode("utf-8")
    )


def rich_text(value: object) -> str:
    if not isinstance(value, list):
        return ""
    return "".join(
        item[0] for item in value
        if isinstance(item, list) and item and isinstance(item[0], str)
    ).strip()


def load_notion_page(page_id: str) -> dict[str, Block]:
    data = notion_post("loadPageChunk", {
        "pageId": page_id,
        "limit": 100,
        "cursor": {"stack": []},
        "chunkNumber": 0,
        "verticalColumns": False,
    })
    blocks = parse_blocks(data)
    if page_id not in blocks:
        raise RuntimeError(f"Notion 页面不可读取：{page_id}")
    return blocks


def parse_blocks(data: dict) -> dict[str, Block]:
    blocks: dict[str, Block] = {}
    for key, wrapper in data.get("recordMap", {}).get("block", {}).items():
        value = wrapper.get("value", {})
        value = value.get("value", value)
        properties = value.get("properties", {})
        block_id = value.get("id", key)
        blocks[block_id] = Block(
            id=block_id,
            type=value.get("type", ""),
            title=rich_text(properties.get("title")),
            source=rich_text(properties.get("source")),
            content=tuple(value.get("content", [])),
            parent_id=value.get("parent_id", ""),
            collection_id=value.get("collection_id", ""),
            view_ids=tuple(value.get("view_ids", [])),
        )
    return blocks


def discover_candidates() -> list[Candidate]:
    master = load_notion_page(NOTION_MASTER_PAGE)
    master_root = master[NOTION_MASTER_PAGE]
    year_pages = [
        master[child]
        for child in master_root.content
        if child in master and master[child].type == "page"
        and re.fullmatch(r"20\d{2}年", master[child].title)
    ]
    candidates: list[Candidate] = []
    for year_page in year_pages:
        year = int(year_page.title[:4])
        page = load_notion_page(year_page.id)
        root = page[year_page.id]
        for child in root.content:
            event = page.get(child)
            if not event or event.type != "page":
                continue
            match = re.match(rf"^{year}[-.](\d{{2}})\s*(.+)$", event.title)
            if not match:
                continue
            sequence = int(match.group(1))
            candidates.append(Candidate(
                code=f"{year}.{sequence:02d}",
                year=year,
                sequence=sequence,
                event_id=event.id,
                event_title=event.title,
                label=match.group(2).strip(),
            ))
    return sorted(candidates, key=lambda item: (item.year, item.sequence))


def discover_latest_candidate() -> Candidate:
    master = load_notion_page(NOTION_MASTER_PAGE)
    master_root = master[NOTION_MASTER_PAGE]
    year_pages = [
        master[child]
        for child in master_root.content
        if child in master and master[child].type == "page"
        and re.fullmatch(r"20\d{2}年", master[child].title)
    ]
    if not year_pages:
        raise RuntimeError("Notion 总页没有年份页面")
    latest_year_page = max(year_pages, key=lambda block: int(block.title[:4]))
    year = int(latest_year_page.title[:4])
    page = load_notion_page(latest_year_page.id)
    root = page[latest_year_page.id]
    events: list[Candidate] = []
    # “最底下”严格采用 Notion content 的显示顺序，不自行按卷号重排。
    for child in root.content:
        event = page.get(child)
        if not event or event.type != "page":
            continue
        match = re.match(rf"^{year}[-.](\d{{2}})\s*(.+)$", event.title)
        if not match:
            continue
        sequence = int(match.group(1))
        events.append(Candidate(
            code=f"{year}.{sequence:02d}",
            year=year,
            sequence=sequence,
            event_id=event.id,
            event_title=event.title,
            label=match.group(2).strip(),
        ))
    if not events:
        raise RuntimeError(f"Notion {year} 年页面没有卷书")
    return events[-1]


def page_topic(blocks: dict[str, Block]) -> str:
    for block in blocks.values():
        match = re.match(r"^(?:总题|主题)\s*[:：]\s*(.+)$", block.title)
        if match:
            return re.sub(r"\s+", " ", match.group(1)).strip()
    return ""


def page_contents(root: Block, blocks: dict[str, Block]):
    """Follow content IDs even when loadPageChunk omits collapsed children."""
    seen = {root.id}
    pending = [(key, False) for key in root.content]
    while pending:
        missing = list(dict.fromkeys(key for key, _ in pending if key not in blocks))
        for start in range(0, len(missing), 50):
            batch = missing[start:start + 50]
            data = notion_post("syncRecordValues", {
                "requests": [
                    {"pointer": {"table": "block", "id": key}, "version": -1}
                    for key in batch
                ]
            })
            blocks.update(parse_blocks(data))
            if any(key not in blocks or not blocks[key].type for key in batch):
                raise RuntimeError(f"Notion 子项未完整返回：{root.id}")
        current, pending = pending, []
        for key, in_epub_section in current:
            if key in seen:
                continue
            seen.add(key)
            item = blocks[key]
            yield item, in_epub_section
            if item.type not in {"page", "collection_view", "collection_view_page"}:
                section = in_epub_section or "epub" in item.title.casefold()
                pending.extend((child, section) for child in item.content)


def find_resource_page(event: Candidate, blocks: dict[str, Block]) -> Block | None:
    children = []
    for block, _ in page_contents(blocks[event.event_id], blocks):
        if block.type == "page" and re.search("[资資]源", block.title):
            return block
        if block.type in {"collection_view", "collection_view_page"}:
            children.append(block)
    for block in children:
        if not block.collection_id or not block.view_ids:
            raise RuntimeError(f"Notion 数据库缺少查询信息：{block.id}")
        # Query database rows, not page_sort (which may omit newly added pages).
        for limit in (100, 1000, 10000):
            data = notion_post("queryCollection", {
                "collectionId": block.collection_id,
                "collectionViewId": block.view_ids[0],
                "loader": {
                    "type": "reducer",
                    "reducers": {"collection_group_results": {
                        "type": "results", "limit": limit,
                    }},
                    "searchQuery": "",
                    "userTimeZone": "America/Los_Angeles",
                },
            })
            result = data.get("result", {}).get("reducerResults", {}).get("collection_group_results")
            if not isinstance(result, dict) or "blockIds" not in result:
                raise RuntimeError(f"Notion 数据库查询返回异常：{block.id}")
            rows = parse_blocks(data)
            for row_id in result["blockIds"]:
                row = rows.get(row_id)
                if row is None:
                    row = load_notion_page(row_id)[row_id]
                if row.type == "page" and row.parent_id == block.collection_id and re.search("[资資]源", row.title):
                    return row
            if not result.get("hasMore", False):
                break
        else:
            raise RuntimeError(f"Notion 数据库结果过多，未完成资源页检查：{block.id}")
    return None


def signed_notion_url(block: Block) -> str:
    if block.source.startswith(("https://", "http://")):
        return block.source
    response = notion_post("getSignedFileUrls", {
        "urls": [{
            "url": block.source,
            "permissionRecord": {"table": "block", "id": block.id},
        }]
    })
    urls = response.get("signedUrls", [])
    if not urls:
        raise RuntimeError(f"Notion 没有返回附件地址：{block.title}")
    return urls[0]


def epub_from_notion(event: Candidate, event_blocks: dict[str, Block]) -> tuple[bytes, str] | None:
    resource = find_resource_page(event, event_blocks)
    if resource is None:
        raise RuntimeError(f"{event.code} 未找到资源页，不能判定为没有 EPUB")
    blocks = load_notion_page(resource.id)
    archives = []
    for block, section in page_contents(blocks.get(resource.id, resource), blocks):
        if block.type != "file":
            continue
        name = block.title.casefold()
        if not name.endswith((".epub", ".zip")):
            name = urllib.parse.unquote(urllib.parse.urlsplit(block.source).path).casefold()
        if name.endswith(".epub"):
            log(f"[{event.code}] EPUB：{block.title}")
            return request_bytes(signed_notion_url(block), timeout=240), "notion-epub"
        if name.endswith(".zip") and ("epub" in name or (section and "pdb" not in name)):
            archives.append(block)
    for archive in archives:
        log(f"[{event.code}] 检查压缩包：{archive.title}")
        payload = request_bytes(signed_notion_url(archive), timeout=240)
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            epubs = [
                entry for entry in bundle.infolist()
                if entry.filename.casefold().endswith(".epub")
                and "__MACOSX" not in entry.filename.split("/")
                and not entry.filename.split("/")[-1].startswith("._")
            ]
            if epubs:
                selected = max(epubs, key=lambda entry: entry.file_size)
                return bundle.read(selected), "notion-zip"
    if archives:
        raise RuntimeError(f"{event.code} 候选压缩包内均未找到 EPUB")
    return None


def validate_epub(payload: bytes) -> dict:
    if len(payload) < 1024:
        raise RuntimeError("EPUB 文件过小")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("EPUB CRC 校验失败")
        names = archive.namelist()
        if "META-INF/container.xml" not in names:
            raise RuntimeError("EPUB 缺少 META-INF/container.xml")
        opfs = [name for name in names if name.lower().endswith(".opf")]
        pages = [
            name for name in names
            if name.lower().endswith((".xhtml", ".html", ".htm"))
        ]
        if not opfs or not pages:
            raise RuntimeError("EPUB 缺少 OPF 或正文")
        readable = 0
        for name in pages:
            text = archive.read(name).decode("utf-8", errors="ignore")
            plain = re.sub(r"<[^>]+>", "", text)
            if len(html.unescape(plain).strip()) >= 20:
                readable += 1
        if readable == 0:
            raise RuntimeError("EPUB 没有可读正文")
        return {"pageCount": len(pages), "readablePageCount": readable}


def epub_topic(payload: bytes) -> str:
    """Extract the Chinese volume topic from a native EPUB's catalog/title content."""
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = archive.namelist()
        pages = sorted(
            (
                name for name in names
                if name.lower().endswith((".html", ".htm", ".xhtml"))
            ),
            key=lambda name: (
                0 if name.lower().endswith(("/index.html", "/index.htm")) else 1,
                name,
            ),
        )
        for name in pages:
            source = archive.read(name).decode("utf-8", errors="ignore")
            plain = html.unescape(re.sub(r"<[^>]+>", "\n", source))
            match = re.search(r"总题\s*[：:]\s*([^\r\n]+)", plain)
            if match:
                return re.sub(r"\s+", " ", match.group(1)).strip()
    return ""


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def load_catalog() -> dict:
    catalog = request_json(CATALOG_URL)
    if catalog.get("schemaVersion") != 1 or not isinstance(catalog.get("years"), list):
        raise RuntimeError("线上 catalog.json 格式不受支持")
    return catalog


def catalog_codes(catalog: dict) -> set[str]:
    return {
        book["code"]
        for year in catalog["years"]
        for book in year.get("books", [])
        if isinstance(book.get("code"), str)
    }


def catalog_book(catalog: dict, code: str) -> dict | None:
    return next((
        book
        for year in catalog["years"]
        for book in year.get("books", [])
        if book.get("code") == code
    ), None)


def encoded_public_url(path: str, digest: str) -> str:
    encoded = "/".join(urllib.parse.quote(part) for part in path.split("/"))
    return f"{PUBLIC_BASE}/{encoded}?sha256={digest}"


def r2_client():
    try:
        import boto3
    except ImportError as error:
        raise RuntimeError("请安装 requirements.txt") from error
    required = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError("缺少 R2 配置：" + ", ".join(missing))
    return boto3.client(
        "s3",
        endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )


def add_catalog_book(catalog: dict, item: dict) -> None:
    group = next((group for group in catalog["years"] if group["year"] == item["year"]), None)
    if group is None:
        group = {"year": item["year"], "count": 0, "books": []}
        catalog["years"].append(group)
    group["books"] = [
        book for book in group["books"] if book.get("code") != item["code"]
    ] + [item]
    group["books"].sort(key=lambda book: book["sequence"])
    group["count"] = len(group["books"])


def finalize_catalog(catalog: dict) -> bytes:
    catalog["years"].sort(key=lambda group: group["year"])
    canonical = json.dumps(
        catalog["years"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    catalog["generatedAt"] = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    catalog["contentHash"] = hashlib.sha256(canonical).hexdigest()
    catalog["yearCount"] = len(catalog["years"])
    catalog["bookCount"] = sum(group["count"] for group in catalog["years"])
    catalog["yearRange"] = {
        "from": min(group["year"] for group in catalog["years"]),
        "to": max(group["year"] for group in catalog["years"]),
    }
    return (json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def verify_public_object(path: str, expected: bytes) -> None:
    url = f"{PUBLIC_BASE}/" + "/".join(urllib.parse.quote(part) for part in path.split("/"))
    expected_hash = sha256_bytes(expected)
    for attempt in range(6):
        try:
            actual = request_bytes(url, timeout=180)
            if sha256_bytes(actual) == expected_hash:
                return
        except Exception:
            pass
        time.sleep(2 + attempt * 2)
    raise RuntimeError(f"R2 公网校验失败：{url}")


def canonical_event_title(title: str) -> str:
    for season in ("春季", "秋季"):
        for alias in (f"{season}长老及负责弟兄训练", f"{season}长老训练"):
            title = title.replace(alias, f"{season}长老负责弟兄训练")
    return title


def publish_catalog(client, bucket: str, catalog: dict) -> None:
    catalog_bytes = finalize_catalog(catalog)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    client.put_object(
        Bucket=bucket, Key=f"{R2_PREFIX}/catalog-history/catalog-{stamp}.json",
        Body=catalog_bytes, ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=31536000, immutable",
    )
    client.put_object(
        Bucket=bucket, Key=f"{R2_PREFIX}/catalog.json", Body=catalog_bytes,
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=60, must-revalidate",
    )
    verify_public_object(f"{R2_PREFIX}/catalog.json", catalog_bytes)


def sync(*, dry_run: bool) -> int:
    catalog = load_catalog()
    event = discover_latest_candidate()
    existing = catalog_book(catalog, event.code)
    needs_new = existing is None
    needs_native_upgrade = (
        existing is not None and existing.get("source", "") in GENERATED_SOURCES
    )
    if needs_new:
        log(f"Notion 最新卷：{event.code} {event.label}；catalog 尚未收录")
    elif needs_native_upgrade:
        log(
            f"Notion 最新卷：{event.code} {event.label}；"
            f"catalog 当前为生成版 ({existing.get('source')})，检查原生 EPUB"
        )
    else:
        old_title = existing.get("title", "")
        normalized_title = canonical_event_title(old_title)
        if normalized_title != old_title:
            log(f"[{event.code}] 规范特会名称：{normalized_title}")
            if not dry_run:
                existing["title"] = normalized_title
                publish_catalog(r2_client(), os.environ["R2_BUCKET"], catalog)
            return 1
        log(
            f"Notion 最新卷：{event.code} {event.label}；"
            f"catalog 已是原生版 ({existing.get('source', 'unknown')})"
        )
        if not dry_run:
            client = r2_client()
            client.list_objects_v2(
                Bucket=os.environ["R2_BUCKET"],
                Prefix=f"{R2_PREFIX}/",
                MaxKeys=1,
            )
            log("R2 凭据和 bucket 读取权限验证成功")
        return 0
    if dry_run:
        action = "新增" if needs_new else "检查并升级原生版"
        log(f"[待处理:{action}] {event.code} {event.label}")
        return 0

    log(f"[{event.code}] 检查 Notion")
    event_blocks = load_notion_page(event.event_id)
    topic = page_topic(event_blocks)
    title = canonical_event_title(f"{event.year}年{event.label}") + (f" {topic}" if topic else "")
    result = epub_from_notion(event, event_blocks)
    source_url = f"https://www.notion.so/{event.event_id.replace('-', '')}"
    if result is None:
        log(f"[{event.code}] Notion 尚无原生 EPUB，保留现有书库，等待下次检查")
        return 0
    payload, origin = result
    client = r2_client()
    bucket = os.environ["R2_BUCKET"]

    stats = validate_epub(payload)
    topic = epub_topic(payload) or topic
    title = canonical_event_title(f"{event.year}年{event.label}") + (f" {topic}" if topic else "")
    digest = sha256_bytes(payload)
    file_name = (
        existing.get("fileName")
        if existing and existing.get("fileName")
        else f"{event.code}.{event.label}.epub"
    )
    object_path = (
        existing.get("path")
        if existing and existing.get("path")
        else f"{R2_PREFIX}/{event.year}/{file_name}"
    )
    log(f"[{event.code}] 上传 {len(payload):,} bytes ({origin})")
    client.put_object(
        Bucket=bucket,
        Key=object_path,
        Body=payload,
        ContentType="application/epub+zip",
        CacheControl="public, max-age=31536000, immutable",
        Metadata={"sha256": digest, "source": origin},
    )
    verify_public_object(object_path, payload)
    add_catalog_book(catalog, {
        **(existing or {}),
        "id": event.code,
        "code": event.code,
        "year": event.year,
        "sequence": event.sequence,
        "title": title,
        "fileName": file_name,
        "path": object_path,
        "downloadURL": encoded_public_url(object_path, digest),
        "mediaType": "application/epub+zip",
        "sizeBytes": len(payload),
        "sha256": digest,
        "source": origin,
        "sourceURL": source_url,
        **stats,
    })

    catalog_bytes = finalize_catalog(catalog)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    history_path = f"{R2_PREFIX}/catalog-history/catalog-{stamp}.json"
    client.put_object(
        Bucket=bucket, Key=history_path, Body=catalog_bytes,
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=31536000, immutable",
    )
    client.put_object(
        Bucket=bucket, Key=f"{R2_PREFIX}/catalog.json", Body=catalog_bytes,
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=60, must-revalidate",
    )
    verify_public_object(f"{R2_PREFIX}/catalog.json", catalog_bytes)
    action = "新增" if needs_new else "原生版升级"
    log(f"发布完成：{action} {event.code}，catalog hash={catalog['contentHash']}")
    return 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只发现新增卷，不上传")
    args = parser.parse_args()
    sync(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
