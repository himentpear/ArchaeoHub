"""Choose a PDF locally, confirm cloud use, then open a read-only evidence viewer."""

import os
import subprocess
import sys
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog

import fitz

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.export_evidence_review import HTML, sheet
from src.io_utils import atomic_write, read_json
from src.settings import load_settings


def run(pdf, pages, cap, key):
    out = ROOT / "outputs" / "evidence" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out.mkdir(parents=True)
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/review_evidence.py"),
            "--cloud",
            "--pdf",
            str(pdf),
            "--out",
            str(out),
            "--pages",
            *map(str, pages),
            "--max-tokens",
            str(cap),
        ],
        check=True,
        env=dict(os.environ, DEEPSEEK_API_KEY=key),
    )
    return export(pdf, pages, out)


def export(pdf, pages, out):
    import json

    links = []
    warnings = []
    for page in pages:
        path = out / f"page_{page}" / "targeted.json"
        result = read_json(path)
        flags = {r["status"] for r in result["receipts"] if r["status"] != "Completed"}
        if not result["source"]["rows"]:
            flags.add("no_text")
        if result["source"].get("issues"):
            flags.add("source_warnings")
        if flags:
            warnings.append(page)
        data = sheet(path, f"PDF 第 {page} 页", pdf)
        encoded = json.dumps([data], ensure_ascii=False).replace("<", r"\u003c")
        target = out / f"page_{page}.html"
        atomic_write(target, HTML.replace("__PAGES__", encoded).encode("utf8"))
        counts = result["counts"]
        label = " · 本页有处理提示，请查看记录" if flags else ""
        links.append(
            f'<li><a href="{target.name}">第 {page} 页</a>　候选 {counts.get("Candidate", 0)}　'
            f"待审 {counts.get('NeedsReview', 0)}{label}</li>"
        )
    home = out / "index.html"
    content = (
        "<!doctype html><meta charset=utf-8><title>原页证据核对</title>"
        "<style>body{max-width:48em;margin:4em auto;color:#193b36;background:#f6f5ef;"
        "font:16px/2 sans-serif}a{color:#005947}</style><h1>原页证据核对</h1>"
        "<p>候选只供核对，未写入正式库。处理不完整的页可能遇到预算限制、调用异常或缺少可读文本。</p>"
        "<ol>" + "".join(links) + "</ol>"
    )
    atomic_write(home, content.encode("utf8"))
    return home, warnings


def main():
    root = tk.Tk()
    root.withdraw()
    name = filedialog.askopenfilename(title="选择要核对的 PDF", filetypes=[("PDF", "*.pdf")])
    if not name:
        return
    pdf = Path(name)
    with fitz.open(pdf) as doc:
        count = len(doc)
    selection = simpledialog.askstring(
        "考古智汇", f"共 {count} 页。请输入 PDF 页码或连续页段", initialvalue=f"1-{count}"
    )
    if not selection:
        return
    try:
        start, _, last = selection.partition("-")
        first, last = int(start), int(last or start)
        if not 1 <= first <= last <= count:
            raise ValueError
    except ValueError:
        messagebox.showerror("页码无效", "请填写有效的单页或连续页段，例如 2-4。")
        return
    cap = simpledialog.askinteger(
        "本次预算",
        "设置本次 token 上限，达到上限的剩余内容将留待核对。",
        initialvalue=100000,
        minvalue=1,
    )
    if not cap or not messagebox.askokcancel(
        "确认云端处理",
        f"将把第 {first} 至 {last} 页的文字、行号及候选发给 DeepSeek，"
        f"可能产生费用。本次上限 {cap:,} tokens。PDF 和原页图像保留在本机。确认继续？",
    ):
        return
    key = load_settings().get("DEEPSEEK_API_KEY") or simpledialog.askstring(
        "DeepSeek", "临时 API 密钥（不保存）", show="*"
    )
    if not key or not key.strip():
        return
    print("正在核对原页，请保留此窗口。", flush=True)
    try:
        home, warnings = run(pdf, range(first, last + 1), cap, key.strip())
    except (OSError, subprocess.CalledProcessError, ValueError):
        messagebox.showerror("处理未完成", "未能生成核对页，请查看终端中的错误信息。")
        return
    if warnings:
        messagebox.showwarning(
            "有未完成的页面", f"{len(warnings)} 页存在预算、文本或调用问题，请查看结果。"
        )
    print(home)
    webbrowser.open(home.resolve().as_uri())


if __name__ == "__main__":
    main()
