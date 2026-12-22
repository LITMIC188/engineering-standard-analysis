#!/usr/bin/env python3
"""PDF 文本提取与扫描页高清切图工具（V3-02，#32）。

纯 Python CLI，仅依赖标准库 + ``pymupdf``，不引入任何本地 OCR 引擎。

逐页提取原始文本，保留从 1 开始的真实物理页码 ``pdf_page``；
去空白后可提取的有效字符数低于 ``--min-chars`` 阈值的页面判定为
扫描页 ``scan_page``（``is_scan_page`` 为真），默认导出其高清 PNG，
传入 ``--render-all`` 时导出全部页。结果写入 UTF-8 编码的
``<out_dir>/manifest.json``，stdout 输出 UTF-8 JSON 摘要。
"""

import argparse
import json
import sys
from pathlib import Path

import pymupdf


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="pdf_extract.py",
        description="提取 PDF 逐页文本，自动标记扫描页（scan_page）并导出高清页图 PNG。",
    )
    parser.add_argument("pdf_path", help="输入标准 PDF 路径")
    parser.add_argument(
        "--out",
        required=True,
        metavar="OUT_DIR",
        help="输出目录（必需，不存在时自动创建）",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=200,
        help="高清切图分辨率 DPI（默认 200）",
    )
    parser.add_argument(
        "--min-chars",
        type=int,
        default=40,
        help="去空白后有效字符数低于该阈值则判定为 scan_page（默认 40）",
    )
    parser.add_argument(
        "--render-all",
        action="store_true",
        help="导出全部页 PNG（默认仅导出 scan_page）",
    )
    args = parser.parse_args(argv)
    if args.dpi <= 0:
        parser.error("--dpi 必须为正整数")
    if args.min_chars < 0:
        parser.error("--min-chars 不得为负数")
    return args


def fail(message):
    """向 stderr 输出清晰报错并返回非 0 退出码，不得静默成功。"""
    print(f"错误：{message}", file=sys.stderr)
    return 1


def extract(pdf_path, out_dir, dpi, min_chars, render_all):
    """执行提取与切图，成功时返回摘要 dict，失败时抛出 ValueError。"""
    if not pdf_path.is_file():
        raise ValueError(f"PDF 文件不存在：{pdf_path}")

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:  # 非 PDF / 损坏 PDF
        raise ValueError(f"无法打开 PDF（文件损坏或不是 PDF）：{pdf_path}（{exc}）") from exc

    with doc:
        if not doc.is_pdf:
            raise ValueError(f"输入文件不是 PDF：{pdf_path}")
        if doc.needs_pass:
            raise ValueError(f"PDF 已加密，需要密码才能提取：{pdf_path}")
        page_count = doc.page_count
        if page_count == 0:
            raise ValueError(f"PDF 没有任何页面：{pdf_path}")

        out_dir.mkdir(parents=True, exist_ok=True)
        pages_dir = out_dir / "pages"

        pages = []
        scan_pages = []
        rendered_images = []
        for index in range(page_count):
            page = doc.load_page(index)
            pdf_page = index + 1  # 从 1 开始的真实物理页码
            text = page.get_text("text")
            # 有效字符数：去除全部空白后的字符数，与 --min-chars 阈值同口径。
            char_count = len("".join(text.split()))
            is_scan_page = char_count < min_chars
            if is_scan_page:
                scan_pages.append(pdf_page)

            image_path = None
            if is_scan_page or render_all:
                pages_dir.mkdir(parents=True, exist_ok=True)
                filename = f"page-{pdf_page:03d}.png"
                pixmap = page.get_pixmap(dpi=dpi)
                pixmap.save(pages_dir / filename)
                image_path = f"pages/{filename}"
                rendered_images.append(image_path)

            pages.append(
                {
                    "pdf_page": pdf_page,
                    "char_count": char_count,
                    "is_scan_page": is_scan_page,
                    "text": text,
                    "image_path": image_path,
                }
            )

    manifest = {
        "source_pdf": str(pdf_path),
        "page_count": page_count,
        "scan_pages": scan_pages,
        "pages": pages,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return {
        "ok": True,
        "manifest_path": str(manifest_path),
        "page_count": page_count,
        "scan_pages": scan_pages,
        "rendered_images": rendered_images,
    }


def main(argv=None):
    args = parse_args(argv)
    try:
        summary = extract(
            pdf_path=Path(args.pdf_path),
            out_dir=Path(args.out),
            dpi=args.dpi,
            min_chars=args.min_chars,
            render_all=args.render_all,
        )
    except ValueError as exc:
        return fail(str(exc))
    except Exception as exc:  # 渲染 / 写盘等其余异常同样不得静默成功
        return fail(f"PDF 提取失败：{exc}")

    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
