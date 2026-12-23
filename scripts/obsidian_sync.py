#!/usr/bin/env python3
"""Obsidian 4 样审核目录同步、防覆盖与签核回读工具（V3-04，#34）。

纯 Python 标准库 CLI，零第三方依赖，包含两个子命令：

- ``sync``：把一份标准的 bundle JSON 同步为独立 Obsidian 审核库中的
  极简 4 样文件夹（``00-审核总览.md``、``01-双语全文.md``、
  ``02-审核包/``，以及仅在提供非空实验方案对标时生成的
  ``03-实验方案对标.md``，另有可选 ``assets/`` 页图附件与
  ``.sync-manifest.json`` 防覆盖哈希清单）。
- ``readback``：回读审核总览中人工填写的签核结论与备注。

质量护栏（见 ``GLOSSARY.md`` 与 ADR-0001）：

- 所有生成的 Markdown frontmatter 强制 ``status: draft``；即使 bundle
  传入 ``status: approved`` 也忽略，且本工具不提供任何把笔记自动
  改为 ``approved`` 的参数或逻辑——签核只能由人工在 Obsidian 中填写。
- 参数硬校验告警与扫描页清单置顶在审核总览正文顶部。
- 写盘前原子前置检查：任一目标 Markdown 已被人工修改（当前 SHA-256
  与 ``.sync-manifest.json`` 记录不一致，或已存在但不在哈希清单中），
  立即中止同步、绝不覆盖任何文件。
"""

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

OVERVIEW_NAME = "00-审核总览.md"
BILINGUAL_NAME = "01-双语全文.md"
REVIEW_PACKAGE_DIR = "02-审核包"
TEST_PLAN_NAME = "03-实验方案对标.md"
ASSETS_DIR = "assets"
SYNC_MANIFEST_NAME = ".sync-manifest.json"

_ALLOWED_DECISIONS = ("approved", "revise", "hold", "pending")
_DECISION_ALIASES = {
    "approved": "approved",
    "approve": "approved",
    "通过": "approved",
    "已通过": "approved",
    "revise": "revise",
    "需修改": "revise",
    "待修改": "revise",
    "hold": "hold",
    "暂缓": "hold",
    "挂起": "hold",
    "pending": "pending",
    "draft": "pending",
    "待签核": "pending",
    "未签核": "pending",
    "": "pending",
}
_KNOWN_STATUSES = ("draft", "approved", "revise", "hold", "pending")

# 文件名中不允许出现的字符（路径分隔符与 Windows 保留字符）。
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


class SyncError(ValueError):
    """可预期的输入/状态错误：向 stderr 中文报错并返回非 0 退出码。"""


class ConflictError(SyncError):
    """防覆盖冲突：携带冲突文件相对路径列表。"""

    def __init__(self, conflicts):
        self.conflicts = list(conflicts)
        super().__init__(
            "以下文件已被人工修改，为防止覆盖已中止同步（未写入任何文件）："
            + "、".join(self.conflicts)
        )


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _yaml_quote(value):
    """把标量写成 YAML 双引号字符串（JSON 字符串是合法 YAML）。"""
    return json.dumps(str(value), ensure_ascii=False)


def _strip_frontmatter(markdown):
    """去掉正文自带 frontmatter，避免与强制写入的 draft frontmatter 冲突。"""
    return _FRONTMATTER_RE.sub("", markdown, count=1)


def _frontmatter(standard_id, title, language=None, source_pdf=None):
    lines = [
        "---",
        f"standard_id: {_yaml_quote(standard_id)}",
        f"title: {_yaml_quote(title)}",
        # 强制 draft：签核结论只能由人工填写，脚本绝不自动改为 approved。
        "status: draft",
    ]
    if language:
        lines.append(f"language: {_yaml_quote(language)}")
    if source_pdf:
        lines.append(f"source_pdf: {_yaml_quote(source_pdf)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _document(frontmatter, heading, body):
    body = _strip_frontmatter(body or "").strip("\n")
    parts = [frontmatter.rstrip("\n"), ""]
    if body.strip().startswith("#"):
        parts.append(body.strip())
    else:
        parts.append(f"# {heading}")
        parts.append("")
        parts.append(body.strip() if body.strip() else "（暂无内容）")
    return "\n".join(parts).rstrip("\n") + "\n"


def _load_json_file(path, label):
    path = Path(path)
    if not path.is_file():
        raise SyncError(f"{label}文件不存在：{path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SyncError(f"无法读取{label}文件：{path}（{exc}）") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SyncError(f"{label}文件不是合法 JSON：{path}（{exc}）") from exc


def _optional_text(bundle, field):
    value = bundle.get(field)
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        raise SyncError(f"bundle 字段 {field} 必须是字符串")
    text = str(value).strip()
    return text or None


def _markdown_text(bundle, fields, label):
    for field in fields:
        value = bundle.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            raise SyncError(f"{label}（字段 {field}）必须是字符串")
        return value
    return ""


# ---------------------------------------------------------------------------
# 名称校验（防目录穿越）
# ---------------------------------------------------------------------------

def validate_standard_id(value):
    """校验 standard_id 可安全用作 vault 下的单层目录名。"""
    if value is None or not isinstance(value, str) or not value.strip():
        raise SyncError("standard_id 为必填字段，且必须是非空字符串")
    standard_id = value.strip()
    if (
        standard_id in (".", "..")
        or ".." in standard_id
        or "/" in standard_id
        or "\\" in standard_id
        or _UNSAFE_NAME_RE.search(standard_id)
        or standard_id.startswith(".")
        or standard_id.endswith((".", " "))
    ):
        raise SyncError(
            f"非法 standard_id：{value!r}（不得包含 ..、路径分隔符或其他不安全字符）"
        )
    return standard_id


def _validate_package_filename(raw, title, index):
    if raw is not None and str(raw).strip():
        name = str(raw).strip()
        if name.lower().endswith(".md"):
            name = name[:-3].strip()
        if (
            not name
            or name in (".", "..")
            or ".." in name
            or "/" in name
            or "\\" in name
            or _UNSAFE_NAME_RE.search(name)
            or name.startswith(".")
        ):
            raise SyncError(
                f"第 {index + 1} 个审核包文件名非法：{raw!r}"
                "（不得包含 .. 或路径分隔符）"
            )
        return name
    if title:
        name = _UNSAFE_NAME_RE.sub("-", str(title)).strip(" .-")
        if name:
            return name
    return f"审核包-{index + 1:02d}"


# ---------------------------------------------------------------------------
# 告警与扫描页归一化 / 合并
# ---------------------------------------------------------------------------

def _normalize_warnings(value):
    """把 bundle.warnings 或 check_numbers 报告归一化为告警 dict 列表。"""
    if value is None:
        return []
    if isinstance(value, dict):
        if "warnings" in value:
            return _normalize_warnings(value.get("warnings"))
        return [value]
    if isinstance(value, str):
        return [{"message": value}] if value.strip() else []
    if isinstance(value, list):
        warnings = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    warnings.append({"message": item})
            elif isinstance(item, dict):
                warnings.append(item)
            else:
                raise SyncError("warnings 列表中的每一项必须是字符串或 JSON 对象")
        return warnings
    raise SyncError("warnings 必须是数组、字符串或 check_numbers 报告对象")


def _merge_warnings(*groups):
    merged = []
    seen = set()
    for group in groups:
        for warning in group:
            key = json.dumps(warning, ensure_ascii=False, sort_keys=True, default=str)
            if key in seen:
                continue
            seen.add(key)
            merged.append(warning)
    return merged


def _format_warning(warning):
    message = (
        warning.get("message")
        or warning.get("text")
        or warning.get("detail")
        or warning.get("description")
    )
    if not message:
        message = json.dumps(warning, ensure_ascii=False, sort_keys=True)
    locator = []
    if warning.get("id") not in (None, ""):
        locator.append(str(warning["id"]))
    if warning.get("section"):
        locator.append(str(warning["section"]))
    if warning.get("pdf_page") is not None:
        locator.append(f"PDF 第 {warning['pdf_page']} 页")
    if warning.get("category"):
        locator.append(str(warning["category"]))
    prefix = f"[{ ' · '.join(locator) }] " if locator else ""
    line = f"- **告警** {prefix}{str(message).strip()}"
    source_tokens = warning.get("source_tokens")
    target_tokens = warning.get("target_tokens")
    if source_tokens or target_tokens:
        line += (
            f"（原文：{', '.join(map(str, source_tokens or [])) or '无'}；"
            f"译文：{', '.join(map(str, target_tokens or [])) or '无'}）"
        )
    return line.replace("\n", "\n  ")


def _collect_scan_pages(value, collected):
    """递归收集扫描页，collected 为 {页码或标签: {pdf_page, image_path}}。"""
    if value is None:
        return
    if isinstance(value, bool):
        raise SyncError("scan_pages 中的页码必须是整数、字符串或 JSON 对象")
    if isinstance(value, int):
        collected.setdefault(value, {"pdf_page": value, "image_path": None})
        return
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return
        if text.isdigit():
            page = int(text)
            collected.setdefault(page, {"pdf_page": page, "image_path": None})
        else:
            collected.setdefault(text, {"pdf_page": None, "image_path": text})
        return
    if isinstance(value, list):
        for item in value:
            _collect_scan_pages(item, collected)
        return
    if isinstance(value, dict):
        if "scan_pages" in value or "pages" in value:
            # pdf_extract manifest 格式：先收 scan_pages，再用 pages 补页图路径。
            _collect_scan_pages(value.get("scan_pages"), collected)
            for page_info in value.get("pages") or []:
                if isinstance(page_info, dict) and page_info.get("is_scan_page"):
                    _collect_scan_pages(page_info, collected)
            return
        if value.get("is_scan_page") is False:
            return
        page = value.get("pdf_page", value.get("page", value.get("page_number")))
        image_path = (
            value.get("image_path") or value.get("image") or value.get("path")
        )
        if page is None and not image_path:
            raise SyncError("scan_pages 对象必须包含 pdf_page 或 image_path")
        if isinstance(page, str) and page.strip().isdigit():
            page = int(page.strip())
        key = page if page is not None else str(image_path)
        entry = collected.setdefault(
            key, {"pdf_page": page, "image_path": image_path}
        )
        if image_path and not entry.get("image_path"):
            entry["image_path"] = image_path
        return
    raise SyncError("scan_pages 必须是数组，或 pdf_extract manifest 对象")


def _sorted_scan_pages(collected):
    numeric = sorted(
        (e for e in collected.values() if isinstance(e.get("pdf_page"), int)),
        key=lambda e: e["pdf_page"],
    )
    others = [e for e in collected.values() if not isinstance(e.get("pdf_page"), int)]
    return numeric + others


def _format_scan_page(entry, attachment_names):
    image_path = entry.get("image_path")
    if entry.get("pdf_page") is not None:
        line = f"- PDF 第 {entry['pdf_page']} 页（扫描页）"
    else:
        line = "- 扫描页"
    if image_path:
        basename = Path(str(image_path)).name
        if basename in attachment_names:
            line += f"：![[{ASSETS_DIR}/{basename}]]"
        else:
            line += f"（页图：`{image_path}`）"
    return line


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------

def _resolve_attachments(bundle, bundle_path):
    raw = bundle.get("attachments")
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        raise SyncError("attachments 必须是待复制文件路径的数组")
    attachments = []
    seen_names = {}
    for item in raw:
        if isinstance(item, dict):
            candidate = (
                item.get("path") or item.get("source")
                or item.get("file") or item.get("src")
            )
            if not candidate:
                raise SyncError("attachments 对象必须包含 path 字段")
        else:
            candidate = item
        if not isinstance(candidate, str) or not candidate.strip():
            raise SyncError("attachments 中的每一项必须是非空文件路径字符串")
        path = Path(candidate.strip())
        if not path.is_absolute():
            beside_bundle = bundle_path.parent / path
            if beside_bundle.is_file():
                path = beside_bundle
        if not path.is_file():
            raise SyncError(f"附件文件不存在：{candidate}")
        if path.name in seen_names:
            if seen_names[path.name] != path.resolve():
                raise SyncError(f"附件文件名冲突，无法同时复制到 assets/：{path.name}")
            continue
        seen_names[path.name] = path.resolve()
        attachments.append(path)
    return attachments


def _format_page_ranges(pages):
    """把递增整数页码压缩为紧凑区间文本（如 1–40 或 1–5、8、10–12）。"""
    if not pages:
        return ""
    ranges = []
    start = prev = pages[0]
    for page in pages[1:]:
        if page == prev + 1:
            prev = page
        else:
            ranges.append(f"{start}–{prev}" if start != prev else str(start))
            start = prev = page
    ranges.append(f"{start}–{prev}" if start != prev else str(start))
    return "、".join(ranges)


def _render_overview(
    standard_id, title, language, source_pdf, warnings, scan_pages,
    package_links, has_test_plan_audit, attachment_names,
):
    lines = [
        _frontmatter(standard_id, title, language, source_pdf).rstrip("\n"),
        "",
        f"# {title} · 审核总览",
        "",
        "## 参数硬校验告警（置顶）",
        "",
    ]
    if warnings:
        lines.extend(_format_warning(warning) for warning in warnings)
    else:
        lines.append("- 无参数硬校验告警。")
    lines.extend(["", "## 扫描页清单", ""])
    if scan_pages:
        if len(scan_pages) > 10:
            numeric_pages = [
                e["pdf_page"] for e in scan_pages if isinstance(e.get("pdf_page"), int)
            ]
            summary = f"- 共 {len(scan_pages)} 页扫描页"
            if numeric_pages:
                summary += f"（PDF 第 {_format_page_ranges(numeric_pages)} 页）"
            attached = [
                e for e in scan_pages
                if e.get("image_path") and Path(str(e["image_path"])).name in attachment_names
            ]
            if attached:
                summary += f"，其中已附 {len(attached)} 张核心原图："
            lines.append(summary)
            lines.extend(
                _format_scan_page(entry, attachment_names) for entry in attached
            )
        else:
            lines.extend(
                _format_scan_page(entry, attachment_names) for entry in scan_pages
            )
    else:
        lines.append("- 无扫描页。")
    lines.extend(["", "## 审核文件", ""])
    lines.append(f"- 双语全文：[[{BILINGUAL_NAME[:-3]}|{BILINGUAL_NAME}]]")
    if package_links:
        for filename, package_title in package_links:
            target = f"{REVIEW_PACKAGE_DIR}/{filename[:-3]}"
            lines.append(f"- 审核包：[[{target}|{package_title}]]")
    else:
        lines.append("- 审核包：暂无")
    if has_test_plan_audit:
        lines.append(
            f"- 实验方案对标：[[{TEST_PLAN_NAME[:-3]}|{TEST_PLAN_NAME}]]"
        )
    for name in sorted(attachment_names):
        lines.append(f"- 页图附件：![[{ASSETS_DIR}/{name}]]")
    info = [f"- 标准编号：{standard_id}"]
    if language:
        info.append(f"- 语言：{language}")
    if source_pdf:
        info.append(f"- 来源 PDF：{source_pdf}")
    lines.extend(["", "## 基本信息", ""])
    lines.extend(info)
    lines.extend(
        [
            "",
            "## 人工签核",
            "",
            "请人工填写签核结论（approved / revise / hold，未签核保持 pending）"
            "与备注；脚本不会自动修改签核状态。",
            "",
            "signoff_decision: pending",
            "signoff_notes:",
        ]
    )
    return "\n".join(lines).rstrip("\n") + "\n"


def _build_documents(bundle, warnings, scan_pages, attachment_names):
    standard_id = validate_standard_id(bundle.get("standard_id"))
    title = _optional_text(bundle, "title") or standard_id
    language = _optional_text(bundle, "language")
    source_pdf = _optional_text(bundle, "source_pdf")
    # bundle 中的 status 一律忽略：所有笔记强制 draft，见 _frontmatter。

    test_plan = _markdown_text(
        bundle,
        ("test_plan_audit_markdown", "test_plan_audit", "audit_markdown"),
        "实验方案对标",
    )
    has_test_plan_audit = bool(test_plan.strip())

    raw_packages = bundle.get("review_packages")
    if raw_packages is None:
        raw_packages = []
    elif isinstance(raw_packages, dict):
        raw_packages = [raw_packages]
    elif not isinstance(raw_packages, list):
        raise SyncError("review_packages 必须是数组")

    package_docs = {}
    package_links = []
    for index, package in enumerate(raw_packages):
        if isinstance(package, str):
            package = {"content": package}
        if not isinstance(package, dict):
            raise SyncError(f"第 {index + 1} 个审核包必须是 JSON 对象")
        package_title = (
            _optional_text(package, "title")
            or _optional_text(package, "name")
            or f"审核包 {index + 1}"
        )
        raw_name = package.get("filename") or package.get("slug")
        filename = _validate_package_filename(raw_name, package_title, index) + ".md"
        relative = f"{REVIEW_PACKAGE_DIR}/{filename}"
        if relative in package_docs:
            raise SyncError(f"审核包文件名重复：{filename}")
        content = _markdown_text(
            package, ("content", "markdown", "body", "text"), "审核包正文"
        )
        package_docs[relative] = _document(
            _frontmatter(standard_id, package_title, language, source_pdf),
            package_title,
            content,
        )
        package_links.append((filename, package_title))

    documents = {
        OVERVIEW_NAME: _render_overview(
            standard_id, title, language, source_pdf, warnings, scan_pages,
            package_links, has_test_plan_audit, attachment_names,
        ),
        BILINGUAL_NAME: _document(
            _frontmatter(standard_id, title, language, source_pdf),
            f"{title} · 双语全文",
            _markdown_text(
                bundle,
                ("bilingual_markdown", "bilingual", "full_text_markdown"),
                "双语全文",
            ),
        ),
    }
    documents.update(package_docs)
    if has_test_plan_audit:
        documents[TEST_PLAN_NAME] = _document(
            _frontmatter(standard_id, f"{title} · 实验方案对标", language, source_pdf),
            f"{title} · 实验方案对标",
            test_plan,
        )
    return standard_id, documents, has_test_plan_audit


def _read_recorded_hashes(standard_dir):
    """读取 .sync-manifest.json；返回 (记录 dict, 是否损坏)。"""
    manifest_path = standard_dir / SYNC_MANIFEST_NAME
    if not manifest_path.is_file():
        return {}, False
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}, True
    files = data.get("files") if isinstance(data, dict) else None
    recorded = {}
    if isinstance(files, dict):
        items = files.items()
    elif isinstance(files, list):
        items = (
            (entry.get("path"), entry.get("sha256") or entry.get("hash"))
            for entry in files
            if isinstance(entry, dict)
        )
    else:
        return {}, True
    for relative, digest in items:
        if not isinstance(relative, str) or not isinstance(digest, str):
            return {}, True
        normalized = relative.replace("\\", "/")
        if normalized.startswith("/") or ".." in Path(normalized).parts:
            return {}, True
        recorded[normalized] = digest
    return recorded, False


def _check_conflicts(standard_dir, documents):
    """原子前置检查：返回 (冲突相对路径列表, 待删除的旧同步文件列表)。"""
    recorded, manifest_broken = _read_recorded_hashes(standard_dir)
    stale = sorted(
        relative
        for relative in recorded
        if relative not in documents and relative.lower().endswith(".md")
    )
    conflicts = []
    for relative in sorted(set(documents) | set(stale)):
        target = standard_dir / relative
        if not target.exists():
            continue
        if not target.is_file() or manifest_broken or relative not in recorded:
            conflicts.append(relative)
            continue
        try:
            current = _sha256_bytes(target.read_bytes())
        except OSError:
            conflicts.append(relative)
            continue
        if current != recorded[relative]:
            conflicts.append(relative)
    return conflicts, stale


def run_sync(args):
    bundle_path = Path(args.bundle)
    bundle = _load_json_file(bundle_path, "bundle ")
    if not isinstance(bundle, dict):
        raise SyncError("bundle JSON 必须是对象")

    warnings = _normalize_warnings(bundle.get("warnings"))
    if args.warnings:
        warnings = _merge_warnings(
            warnings,
            _normalize_warnings(_load_json_file(args.warnings, "告警报告 ")),
        )
    else:
        warnings = _merge_warnings(warnings)

    collected_scan_pages = {}
    _collect_scan_pages(bundle.get("scan_pages"), collected_scan_pages)
    if args.manifest:
        _collect_scan_pages(
            _load_json_file(args.manifest, "manifest "), collected_scan_pages
        )
    scan_pages = _sorted_scan_pages(collected_scan_pages)

    attachments = _resolve_attachments(bundle, bundle_path)
    attachment_names = {path.name for path in attachments}

    standard_id, documents, has_test_plan_audit = _build_documents(
        bundle, warnings, scan_pages, attachment_names
    )
    vault_dir = Path(args.vault)
    if vault_dir.exists() and not vault_dir.is_dir():
        raise SyncError(f"vault 路径不是目录：{vault_dir}")
    standard_dir = vault_dir / standard_id
    if standard_dir.exists() and not standard_dir.is_dir():
        raise SyncError(f"标准目录路径已被文件占用：{standard_dir}")

    # 防覆盖红线：全部校验与冲突检查通过前，不写入任何文件。
    conflicts, stale = _check_conflicts(standard_dir, documents)
    if conflicts:
        raise ConflictError(conflicts)

    try:
        (standard_dir / REVIEW_PACKAGE_DIR).mkdir(parents=True, exist_ok=True)
        written_files = []
        for relative, content in documents.items():
            target = standard_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
            written_files.append(relative)
        removed_files = []
        for relative in stale:
            target = standard_dir / relative
            if target.is_file():
                target.unlink()
                removed_files.append(relative)
        if attachments:
            assets_dir = standard_dir / ASSETS_DIR
            assets_dir.mkdir(parents=True, exist_ok=True)
            for source in attachments:
                shutil.copyfile(source, assets_dir / source.name)
                written_files.append(f"{ASSETS_DIR}/{source.name}")
        manifest = {
            "version": 1,
            "standard_id": standard_id,
            "files": {
                relative: _sha256_bytes(content.encode("utf-8"))
                for relative, content in documents.items()
            },
        }
        (standard_dir / SYNC_MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        written_files.append(SYNC_MANIFEST_NAME)
    except OSError as exc:
        raise SyncError(f"同步写入失败：{exc}") from exc

    return {
        "ok": True,
        "standard_id": standard_id,
        "standard_dir": str(standard_dir.resolve()),
        "written_files": written_files,
        "removed_files": removed_files,
        "has_test_plan_audit": has_test_plan_audit,
        "warning_count": len(warnings),
        "scan_page_count": len(scan_pages),
        "conflicts": [],
    }


# ---------------------------------------------------------------------------
# readback
# ---------------------------------------------------------------------------

def _parse_frontmatter(text):
    match = _FRONTMATTER_RE.match(text)
    fields = {}
    if not match:
        return fields
    for line in match.group(0).splitlines():
        pair = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$", line)
        if pair:
            fields[pair.group(1).lower()] = pair.group(2).strip().strip("\"'")
    return fields


def _signoff_section(text):
    """返回人工签核小节文本（找不到时返回全文）。"""
    heading = re.search(
        r"^#{1,6}\s+.*(?:人工签核|签核|signoff).*$",
        text,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return text[heading.start():] if heading else text


def _find_field(text, keys):
    """在文本中找 ``key: value`` 行，返回最后一条（最新）匹配的 (value, 后续行列表) 或 None。"""
    lines = text.splitlines()
    pattern = re.compile(
        r"^\s*(?:[-*]\s*)?(?:"
        + "|".join(re.escape(key) for key in keys)
        + r")\s*[:：]\s*(.*?)\s*$",
        flags=re.IGNORECASE,
    )
    matched = None
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match:
            matched = (match.group(1), lines[index + 1:])
    return matched


def _normalize_decision(raw, label):
    if raw is None:
        return None
    token = str(raw).strip().strip("\"'`")
    token = re.split(r"[\s（(，。;；,、/]+", token, maxsplit=1)[0].strip().lower()
    if token in _DECISION_ALIASES:
        return _DECISION_ALIASES[token]
    raise SyncError(
        f"非法{label}：{raw!r}（只允许 approved / revise / hold / pending，"
        "未签核请填 pending 或 draft）"
    )


def _parse_notes(section, whole_text, frontmatter):
    found = _find_field(section, ("signoff_notes", "notes", "备注", "签核备注"))
    if found is None and section is not whole_text:
        found = _find_field(
            whole_text, ("signoff_notes", "签核备注", "备注", "notes")
        )
    if found is None:
        return (frontmatter.get("signoff_notes") or frontmatter.get("notes") or "").strip()
    inline, following = found
    inline = inline.strip()
    if inline in ("|", ">", "|-", ">-", "|+", ">+"):
        inline = ""
    else:
        inline = inline.strip("\"'")
    note_lines = [inline] if inline else []
    for line in following:
        if re.match(r"^\s*#{1,6}\s", line) or line.strip() == "---":
            break
        if re.match(r"^\s*[A-Za-z_][\w-]*\s*[:：]", line):
            break
        note_lines.append(line.strip())
    while note_lines and not note_lines[-1]:
        note_lines.pop()
    while note_lines and not note_lines[0]:
        note_lines.pop(0)
    return "\n".join(note_lines).strip()


def run_readback(args):
    if args.overview:
        overview_path = Path(args.overview)
        requested_standard = (
            validate_standard_id(args.standard) if args.standard else None
        )
    elif args.vault and args.standard:
        requested_standard = validate_standard_id(args.standard)
        overview_path = Path(args.vault) / requested_standard / OVERVIEW_NAME
    else:
        raise SyncError(
            "readback 需要 --overview <path>，或同时提供 --vault 与 --standard"
        )
    if not overview_path.is_file():
        raise SyncError(f"审核总览文件不存在：{overview_path}")
    try:
        text = overview_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SyncError(f"无法以 UTF-8 读取审核总览：{overview_path}（{exc}）") from exc

    frontmatter = _parse_frontmatter(text)
    section = _signoff_section(text)

    raw_status = frontmatter.get("status")
    status = None
    if raw_status is not None and raw_status.strip() != "":
        normalized = raw_status.strip().strip("\"'").lower()
        if normalized not in _KNOWN_STATUSES:
            raise SyncError(
                f"非法签核状态 status：{raw_status!r}"
                "（只允许 draft / approved / revise / hold / pending）"
            )
        status = normalized

    found = _find_field(
        section, ("signoff_decision", "签核结论", "signoff", "decision")
    )
    if found is None and section is not text:
        found = _find_field(text, ("signoff_decision", "签核结论"))
    raw_decision = found[0] if found else (
        frontmatter.get("signoff_decision") or frontmatter.get("decision")
    )
    decision = _normalize_decision(raw_decision, "签核结论")
    if decision in (None, "pending") and status in ("approved", "revise", "hold"):
        # 人工只改了 frontmatter status 时同样认作签核结论。
        decision = status
    if decision is None:
        decision = "pending"
    if status is None:
        status = "draft" if decision == "pending" else decision

    standard_id = (
        requested_standard
        or frontmatter.get("standard_id")
        or overview_path.resolve().parent.name
    )
    return {
        "ok": True,
        "standard_id": standard_id,
        "overview_path": str(overview_path.resolve()),
        "status": status,
        "decision": decision,
        "notes": _parse_notes(section, text, frontmatter),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="obsidian_sync.py",
        description=(
            "Obsidian 4 样审核目录同步、防覆盖与人工签核回读工具。"
            "所有笔记强制 status: draft，签核只能由人工填写。"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser(
        "sync",
        help="把 bundle JSON 同步为 <vault>/<standard_id>/ 4 样审核文件夹",
        description=(
            "同步 4 样审核文件夹：00-审核总览（告警与扫描页置顶）、"
            "01-双语全文、02-审核包/，以及仅在提供非空 "
            "test_plan_audit_markdown 时生成的 03-实验方案对标。"
            "目标文件已被人工修改时中止同步且不覆盖任何文件。"
        ),
    )
    sync_parser.add_argument("--vault", required=True, help="独立 Obsidian 审核库目录")
    sync_parser.add_argument("--bundle", required=True, help="bundle JSON 文件路径（UTF-8）")
    sync_parser.add_argument(
        "--warnings",
        metavar="REPORT_JSON",
        help="可选：check_numbers.py 告警报告 JSON，与 bundle.warnings 合并",
    )
    sync_parser.add_argument(
        "--manifest",
        metavar="MANIFEST_JSON",
        help="可选：pdf_extract.py manifest JSON，与 bundle.scan_pages 合并",
    )

    readback_parser = subparsers.add_parser(
        "readback",
        help="回读 00-审核总览.md 中人工填写的签核结论与备注",
        description=(
            "解析人工签核结论（approved / revise / hold / pending，"
            "未填或 draft 规范化为 pending）及备注，stdout 输出 UTF-8 JSON。"
        ),
    )
    readback_parser.add_argument("--vault", help="独立 Obsidian 审核库目录（与 --standard 同用）")
    readback_parser.add_argument("--standard", help="标准编号 standard_id（与 --vault 同用）")
    readback_parser.add_argument(
        "--overview",
        metavar="PATH",
        help="可选：直接指定 00-审核总览.md 路径（优先于 --vault/--standard）",
    )
    return parser.parse_args(argv)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    args = parse_args(argv)
    try:
        result = run_sync(args) if args.command == "sync" else run_readback(args)
    except ConflictError as exc:
        print(
            json.dumps(
                {"ok": False, "conflicts": exc.conflicts, "error": str(exc)},
                ensure_ascii=False,
                indent=2,
            )
        )
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except SyncError as exc:
        print(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2)
        )
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
