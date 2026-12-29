"""Push info-hub daily/weekly Markdown reports to a WeCom (企业微信) group bot webhook.

Pure Python standard library implementation.
Sends clean, phone-friendly Markdown messages (strictly <= 3950 UTF-8 bytes per
message, under WeCom's 4096-byte limit) with technical/ops noise stripped out
so busy readers can scan everything directly in WeCom chat (typically 1-2 messages).

Supports both:
- New slimmed format (`## 今日 3 句话`, `## AI 与科技`, `## 国际与财经`, `## 今日加餐：1 词 + 1 招 Prompt`)
- Legacy format (`## 今日要点`, `## 详细条目`, `- 摘要:`)

Optional flags:
- --dry-run     Preview all chunks and byte counts without sending.
- --attach-txt  Also upload a .txt copy (mobile WeCom can preview .txt natively).
- --attach-md   Also upload the original .md file.

Configuration:
- Reads WECOM_WEBHOOK_URL from process environment first.
- Falls back to <project_root>/.env if present (accepts KEY=URL or bare URL).
- Never prints or logs the webhook URL or key.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ALLOWED_HOST = "qyapi.weixin.qq.com"
ALLOWED_SEND_PATH = "/cgi-bin/webhook/send"
UPLOAD_URL_BASE = f"https://{ALLOWED_HOST}/cgi-bin/webhook/upload_media"
MAX_MARKDOWN_BYTES = 3950
HARD_LIMIT_BYTES = 4096
SEND_INTERVAL_SECONDS = 0.6
PLACEHOLDER_MARKERS = ("请替换", "YOUR_KEY", "REPLACE_ME", "<key>", "xxx")
NOISE_H2_PREFIXES = ("待补抓", "给用户的建议")
NOISE_H3_PREFIXES = ("本次补充来源状态", "待补抓", "给用户的建议")


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(f"https://{ALLOWED_HOST}/"):
            values["WECOM_WEBHOOK_URL"] = line
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1].strip()
        if key:
            values[key] = val
    return values


def get_webhook_url(project_root: Path) -> str:
    env_url = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url
    file_vars = load_env_file(project_root / ".env")
    return file_vars.get("WECOM_WEBHOOK_URL", "").strip()


def validate_webhook_url(url: str) -> tuple[str, str]:
    """Validate URL host/path/key and return (send_url, key)."""
    if not url:
        raise ValueError(
            "未检测到 WECOM_WEBHOOK_URL。请复制 .env.example 为 .env 并填入企业微信群机器人 Webhook 地址，"
            "或设置系统环境变量 WECOM_WEBHOOK_URL。"
        )
    if any(marker.lower() in url.lower() for marker in PLACEHOLDER_MARKERS):
        raise ValueError(
            "WECOM_WEBHOOK_URL 仍包含占位符文本，请在本地 .env 或环境变量中替换为真实的企业微信群机器人 Webhook 地址。"
        )
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != ALLOWED_HOST:
        raise ValueError(f"Webhook 地址校验失败：仅允许 https://{ALLOWED_HOST}。")
    if parsed.path != ALLOWED_SEND_PATH:
        raise ValueError(f"Webhook 地址校验失败：路径必须为 {ALLOWED_SEND_PATH}。")
    query = urllib.parse.parse_qs(parsed.query)
    keys = query.get("key", [])
    key = keys[0].strip() if keys else ""
    if not key:
        raise ValueError("Webhook 地址校验失败：缺少非空的 key 参数。")
    send_url = urllib.parse.urlunparse(
        ("https", ALLOWED_HOST, ALLOWED_SEND_PATH, "", urllib.parse.urlencode({"key": key}), "")
    )
    return send_url, key


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract simple YAML frontmatter key/value pairs and body."""
    meta: dict[str, str] = {}
    if text.startswith("---\n") or text.startswith("---\r\n"):
        lines = text.splitlines()
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            for line in lines[1:end_idx]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            body = "\n".join(lines[end_idx + 1 :])
            return meta, body
    return meta, text


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def is_noise_heading(heading: str, prefixes: tuple[str, ...]) -> bool:
    return any(heading.startswith(p) for p in prefixes)


def is_item_start_line(line: str) -> bool:
    stripped = line.strip()
    return any(
        stripped.startswith(p)
        for p in ("- **发生了什么**", "- 发生了什么:", "- 发生了什么：", "- 摘要:", "- 摘要：")
    )


def format_source_line(raw_value: str) -> str:
    """Turn raw URLs in legacy '- 来源:' into compact clickable WeCom Markdown links."""
    urls = [m.group(0).rstrip(".,;；，。、)") for m in re.finditer(r"https?://[^\s<>\"'`；;，,）)]+", raw_value)]
    note_match = re.search(r"[（(]((?:发布时间|抓取时间)[^）)]*)[）)]", raw_value)
    note = f"（{note_match.group(1).strip()}）" if note_match else ""
    if not urls:
        return raw_value.strip()
    if len(urls) == 1:
        link_part = f"[查看原文]({urls[0]})"
    else:
        link_part = " · ".join(f"[来源{i}]({u})" for i, u in enumerate(urls, start=1))
    return f"{link_part}{note}"


def format_item_bullet(line: str) -> str:
    stripped = line.strip()
    # Keep already-formatted slimmed bullets (e.g. - **发生了什么**：... / - **影响**：...) as-is
    if stripped.startswith("- **发生了什么**") or stripped.startswith("- **影响**"):
        return stripped
    for field in ("发生了什么", "影响", "摘要", "为什么重要", "与我的关联", "可信度", "来源"):
        for sep in (":", "："):
            prefix = f"- {field}{sep}"
            if stripped.startswith(prefix):
                val = stripped[len(prefix) :].strip()
                if field == "来源":
                    val = format_source_line(val)
                return f"- **{field}**：{val}"
    return stripped


def parse_daily_blocks(meta: dict[str, str], body: str) -> tuple[str, list[str]]:
    date_str = meta.get("date", "").strip()
    iso_week = meta.get("iso_week", "").strip()
    title_base = f"每日简报 | {date_str}" if date_str else "每日简报"

    blocks: list[str] = []
    lines = body.splitlines()
    i = 0
    item_no = 0
    pending_cat = ""

    def flush_with_pending(content: str) -> None:
        nonlocal pending_cat
        if pending_cat:
            blocks.append(f"{pending_cat}\n{content}")
            pending_cat = ""
        else:
            blocks.append(content)

    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue

        if stripped.startswith("## "):
            heading = stripped[3:].strip()
            if is_noise_heading(heading, NOISE_H2_PREFIXES):
                j = i + 1
                while j < len(lines) and not lines[j].strip().startswith("## "):
                    j += 1
                i = j
                continue
            if heading == "详细条目":
                i += 1
                continue
            if heading in ("AI 与科技", "国际与财经") or heading.startswith("补充"):
                pending_cat = f"## 【{heading}】"
                i += 1
                continue

            # Regular H2 section (e.g., 今日 3 句话 / 今日要点 / 今日加餐：1 词 + 1 招 Prompt)
            sec_lines = [f"## {heading}"]
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("## "):
                cur = lines[j].strip()
                if cur:
                    sec_lines.append(cur)
                j += 1
            flush_with_pending("\n".join(sec_lines))
            i = j
            continue

        if stripped.startswith("### "):
            heading = stripped[4:].strip()
            if is_noise_heading(heading, NOISE_H3_PREFIXES):
                k = i + 1
                while k < len(lines) and not (
                    lines[k].strip().startswith("### ") or lines[k].strip().startswith("## ")
                ):
                    k += 1
                i = k
                continue

            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            is_item = j < len(lines) and is_item_start_line(lines[j])
            if is_item:
                item_no += 1
                item_lines = [f"**{item_no}. {heading}**"]
                k = j
                while k < len(lines):
                    cur = lines[k].strip()
                    if cur.startswith("### ") or cur.startswith("## "):
                        break
                    if cur:
                        item_lines.append(format_item_bullet(cur))
                    k += 1
                flush_with_pending("\n".join(item_lines))
                i = k
                continue
            else:
                sub_lines: list[str] = []
                k = j
                while k < len(lines):
                    cur = lines[k].strip()
                    if cur.startswith("### ") or cur.startswith("## "):
                        break
                    if cur:
                        sub_lines.append(cur)
                    k += 1
                if sub_lines:
                    # Skip legacy filler notes like '- 注:...'
                    non_note = [l for l in sub_lines if not re.match(r"^-\s*注[:：]", l)]
                    if non_note:
                        prefix = f"## 【{heading}】"
                        if pending_cat:
                            blocks.append(f"{pending_cat}\n{prefix}\n" + "\n".join(non_note))
                            pending_cat = ""
                        else:
                            blocks.append(f"{prefix}\n" + "\n".join(non_note))
                else:
                    cat_line = f"## 【{heading}】"
                    pending_cat = f"{pending_cat}\n{cat_line}" if pending_cat else cat_line
                i = k
                continue

        flush_with_pending(stripped)
        i += 1

    if pending_cat:
        blocks.append(pending_cat)

    # Clean, noise-free metadata subtitle (no sources_failed / ops logs!)
    meta_parts: list[str] = []
    if iso_week:
        meta_parts.append(iso_week)
    if item_no > 0:
        meta_parts.append(f"共 {item_no} 条")
    if meta_parts:
        blocks.insert(0, "> " + " · ".join(meta_parts))
    return title_base, blocks


def parse_weekly_blocks(meta: dict[str, str], body: str) -> tuple[str, list[str]]:
    iso_week = meta.get("iso_week", "").strip()
    title_base = f"每周趋势 | {iso_week}" if iso_week else "每周趋势"

    blocks: list[str] = []
    coverage = meta.get("data_coverage", "").strip()
    if coverage:
        blocks.append(f"> 覆盖：{coverage}")

    lines = body.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("## "):
            heading = stripped[3:].strip()
            if is_noise_heading(heading, NOISE_H2_PREFIXES):
                j = i + 1
                while j < len(lines) and not lines[j].strip().startswith("## "):
                    j += 1
                i = j
                continue
            sec_lines = [stripped]
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("## "):
                cur = lines[j].strip()
                if cur:
                    sec_lines.append(cur)
                j += 1
            blocks.append("\n".join(sec_lines))
            i = j
            continue
        blocks.append(stripped)
        i += 1

    return title_base, blocks


def split_oversized_block(block: str, budget: int) -> list[str]:
    if utf8_len(block) <= budget:
        return [block]
    parts: list[str] = []
    cur: list[str] = []
    used = 0
    for line in block.splitlines():
        line_cost = utf8_len(line) + (1 if cur else 0)
        if line_cost > budget:
            if cur:
                parts.append("\n".join(cur))
                cur = []
                used = 0
            buf = ""
            for ch in line:
                if utf8_len(buf + ch) > budget:
                    parts.append(buf)
                    buf = ch
                else:
                    buf += ch
            if buf:
                cur = [buf]
                used = utf8_len(buf)
        elif used + line_cost > budget:
            parts.append("\n".join(cur))
            cur = [line]
            used = line_cost
        else:
            cur.append(line)
            used += line_cost
    if cur:
        parts.append("\n".join(cur))
    return parts


def pack_chunks(title_base: str, blocks: list[str], max_bytes: int = MAX_MARKDOWN_BYTES) -> list[str]:
    header_reserve = utf8_len(f"# {title_base} (99/99)\n\n")
    budget = max(500, max_bytes - header_reserve)

    expanded: list[str] = []
    for block in blocks:
        expanded.extend(split_oversized_block(block, budget))

    groups: list[str] = []
    cur: list[str] = []
    used = 0
    for blk in expanded:
        sep_cost = 2 if cur else 0
        blk_len = utf8_len(blk)
        if cur and used + sep_cost + blk_len > budget:
            groups.append("\n\n".join(cur))
            cur = [blk]
            used = blk_len
        else:
            cur.append(blk)
            used += sep_cost + blk_len
    if cur:
        groups.append("\n\n".join(cur))

    total = len(groups)
    chunks: list[str] = []
    for idx, grp in enumerate(groups, start=1):
        header = f"# {title_base}" if total == 1 else f"# {title_base} ({idx}/{total})"
        full = f"{header}\n\n{grp}"
        if utf8_len(full) > HARD_LIMIT_BYTES:
            raise ValueError(f"分片 {idx}/{total} 超出企业微信 4096 字节限制（{utf8_len(full)} bytes）。")
        chunks.append(full)
    return chunks


def build_attachment_name(meta: dict[str, str], file_path: Path, force_ext: str | None = None) -> str:
    if file_path.name == "_weekly.md":
        iso_week = meta.get("iso_week", "").strip()
        stem = f"{iso_week}_weekly" if (iso_week and re.fullmatch(r"[A-Za-z0-9_-]+", iso_week)) else "weekly"
    else:
        stem = file_path.stem
    ext = force_ext if force_ext else file_path.suffix
    return f"{stem}{ext}"


def post_json(url: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def upload_media_file(key: str, filename: str, content: bytes) -> str:
    boundary = f"----WeComBoundary{uuid.uuid4().hex}"
    disposition = (
        f'Content-Disposition: form-data; name="media"; '
        f'filename="{filename}"; filelength={len(content)}\r\n'
    )
    body = (
        f"--{boundary}\r\n".encode("utf-8")
        + disposition.encode("utf-8")
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + content
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    upload_url = f"{UPLOAD_URL_BASE}?{urllib.parse.urlencode({'key': key, 'type': 'file'})}"
    req = urllib.request.Request(
        upload_url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    res = json.loads(raw)
    if res.get("errcode") != 0 or not res.get("media_id"):
        raise RuntimeError(f"上传附件失败：errcode={res.get('errcode')} errmsg={res.get('errmsg')}")
    return str(res["media_id"])


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Push info-hub markdown report to WeCom group bot.")
    parser.add_argument("report_path", help="Path to the daily or weekly Markdown report file.")
    parser.add_argument("--dry-run", action="store_true", help="Preview paginated chunks without sending.")
    attach_group = parser.add_mutually_exclusive_group()
    attach_group.add_argument("--attach-txt", action="store_true", help="Also upload a .txt copy for preview.")
    attach_group.add_argument("--attach-md", action="store_true", help="Also upload the original .md file.")
    args = parser.parse_args()

    file_path = Path(args.report_path).expanduser()
    if not file_path.is_file():
        print(f"错误：找不到报告文件 {file_path}", file=sys.stderr)
        return 1

    file_bytes = file_path.read_bytes()
    text = file_bytes.decode("utf-8")
    meta, body = parse_frontmatter(text)

    if file_path.name == "_weekly.md":
        title_base, blocks = parse_weekly_blocks(meta, body)
    else:
        title_base, blocks = parse_daily_blocks(meta, body)

    chunks = pack_chunks(title_base, blocks)
    byte_sizes = [utf8_len(c) for c in chunks]

    attach_ext = ".txt" if args.attach_txt else (".md" if args.attach_md else None)
    upload_name = build_attachment_name(meta, file_path, force_ext=attach_ext) if attach_ext else None

    if args.dry_run:
        print(f"=== DRY RUN: {len(chunks)} WeCom Markdown Chunks ===")
        for idx, (chunk, sz) in enumerate(zip(chunks, byte_sizes), start=1):
            print(f"\n--- Chunk {idx}/{len(chunks)} ({sz} / 4096 bytes) ---")
            print(chunk)
        print("\n==============================================")
        print(f"Chunk byte sizes: {byte_sizes}")
        print(f"Attachment: {upload_name} ({len(file_bytes)} bytes)" if upload_name else "Attachment: none (default)")
        return 0

    project_root = Path(__file__).resolve().parent.parent
    webhook_url = get_webhook_url(project_root)
    try:
        send_url, key = validate_webhook_url(webhook_url)
    except ValueError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    try:
        for idx, chunk in enumerate(chunks, start=1):
            md_res = post_json(send_url, {"msgtype": "markdown", "markdown": {"content": chunk}})
            if md_res.get("errcode") != 0:
                raise RuntimeError(
                    f"发送第 {idx}/{len(chunks)} 段失败：errcode={md_res.get('errcode')} errmsg={md_res.get('errmsg')}"
                )
            if idx < len(chunks):
                time.sleep(SEND_INTERVAL_SECONDS)

        attach_note = ""
        if upload_name:
            media_id = upload_media_file(key, upload_name, file_bytes)
            file_res = post_json(send_url, {"msgtype": "file", "file": {"media_id": media_id}})
            if file_res.get("errcode") != 0:
                raise RuntimeError(f"发送文件附件失败：errcode={file_res.get('errcode')} errmsg={file_res.get('errmsg')}")
            attach_note = f" + file {upload_name} ({len(file_bytes)} bytes)"
    except urllib.error.HTTPError as exc:
        print(f"WeCom push failed: HTTP {exc.code}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"WeCom push failed: network error ({exc.reason})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"WeCom push failed: {exc}", file=sys.stderr)
        return 1

    print(f"WeCom push OK: {len(chunks)} markdown chunks ({sum(byte_sizes)} bytes total, sizes={byte_sizes}){attach_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
