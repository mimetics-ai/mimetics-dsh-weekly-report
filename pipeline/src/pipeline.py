# -*- coding: utf-8 -*-
"""周报生成流水线（五步）+ 命令行入口。

用法：
  python -m src.pipeline --input tests/fixtures/notes.md tests/fixtures/chat.txt \
                         tests/fixtures/jira.csv --out dist/report.md

退出码：0 正常 / 2 无素材（R0 闸门） / 1 参数或内部错误
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import classify, dedup, extract, render, sources
from .config_loader import Config
from .model import Item


@dataclass
class Report:
    markdown: str = ""
    items: List[Item] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    unknown: List[Item] = field(default_factory=list)
    merges: List[Dict[str, Any]] = field(default_factory=list)   # 合并审计（R8 可复核）
    notices: List[str] = field(default_factory=list)             # 正向提示（如"已读取表格文本数据"）
    stats: Dict[str, int] = field(default_factory=dict)
    gated: bool = False


def _expand(paths: Sequence[str]) -> List[Path]:
    out: List[Path] = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            out.extend(sorted(q for q in path.iterdir() if q.is_file()))
        else:
            out.append(path)
    return out


_SEC_RE = re.compile(r"^〖(.+?)〗\s*$")


def _git_items(repo: Path, days: int) -> List[Item]:
    """零输入（可行版）：从**指定仓库**的 git log 生成草稿。

    设计边界（刻意为之）：只读一个仓库，不扫描 `~/.dsh/sessions`
    —— 那里是 zstd 压缩（破零依赖），且混有其它产品线的会话（破隔离纪律）。
    每条带短提交号，符合"可溯源"定位。
    """
    import subprocess
    if not (repo / ".git").exists():
        raise SystemExit("--from-git 指定的目录不是 git 仓库：%s" % repo)
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "--since=%d days ago" % days,
         "--no-merges", "--pretty=format:%h\x1f%an\x1f%s"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SystemExit("git log 失败：%s" % (proc.stderr or "").strip()[:200])
    items: List[Item] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) < 3:
            continue
        sha, subject = parts[0], parts[2].strip()
        if not subject or subject.startswith("chore(release)"):
            continue
        items.append(Item(text="%s（%s）" % (subject, sha), source="git",
                          source_file=repo.name, route_hint="completed", order=len(items)))
    return items


def _prev_items(path: Path, cfg) -> List[Item]:
    """P1-1：读上期周报，把〖进行中〗与〖下周计划〗里的真实条目带成本期草稿。

    ⚠️ 不在正文加"来自上期"之类的标记（那会破坏 R2/R4 的正文纪律）；
    来源只写进诊断（notices），由 CLI 打印。
    """
    sections = cfg.get("sections") or []
    want = {}
    for sec in sections:
        acc = sec.get("accept_status") or []
        acc = [acc] if isinstance(acc, str) else list(acc)
        for st in ("in_progress", "planned"):
            if st in acc:
                want[str(sec.get("title", "")).strip("〖〗")] = st
    placeholders = {str(sec.get("empty_item", "")).strip() for sec in sections}
    placeholders |= {"- 待确认", "- （待补充）"}

    out: List[Item] = []
    cur = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        m = _SEC_RE.match(line)
        if m:
            cur = want.get(m.group(1))
            continue
        if not cur or not line.startswith("- "):
            continue
        body = line[2:].strip()
        if not body or ("- " + body) in placeholders or body in ("待确认", "（待补充）"):
            continue
        out.append(Item(text=body, source="prev", source_file=path.name,
                        route_hint=cur, order=len(out)))
    return out


def build(paths: Sequence[Path], cfg: Optional[Config] = None,
          extra_items: Optional[List[Item]] = None) -> Report:
    cfg = cfg or Config()
    rep = Report()
    warn = rep.warnings.append

    # ---- 第 1 步：读素材 ----
    items = sources.collect(list(paths), cfg, warn, notice=rep.notices.append)
    if extra_items:
        # P1-1：上期带过来的草稿排在本期素材之后（先本期、后上期，便于人先看新的）
        base = len(items)
        for i, it in enumerate(extra_items):
            it.order = base + i
        items.extend(extra_items)

    # ---- R0 闸门：无可用素材 ----
    if not items:
        rep.gated = True
        rep.markdown = cfg.inp("no_material_message", "请先上传本周工作素材（聊天记录/工单/文档均可）。")
        return rep

    # ---- 第 2 步（前置）：量化数据抽取，同时回填工单号供合并使用 ----
    for it in items:
        extract.attach_metrics(it, cfg)

    # ---- 第 3 步：合并同类项（R8：宁可漏合，绝不误合；每次合并留依据） ----
    merged = dedup.run(items, cfg, warn, audit=rep.merges)

    # ---- 第 4 步：状态分类 ----
    unknown: List[Item] = []
    for it in merged:
        verdict = classify.finalize(it, cfg)
        it.status = verdict.status
        it.conflict = verdict.conflict
        it.conflict_note = verdict.note
        # 数值冲突护栏（v1.1.2）走的是同一条 R7 链路，只换渲染前缀
        it.conflict_kind = "metric" if "metric_conflict" in (verdict.tags or []) else ""
        if verdict.tags:
            warn("分类标记[%s]%s" % (verdict.tags, it.text[:30]))
        if it.status is None:
            unknown.append(it)

    rep.unknown = unknown
    if unknown:
        policy = cfg.get("classification.unknown_policy", "ask_user")
        if policy == "ask_user":
            warn("以下 %d 条无明确状态，未写入四模块，需用户确认：" % len(unknown))
            for it in unknown:
                warn("  · [%s] %s" % (it.source, it.text))

    known = [it for it in merged if it.status]

    # ---- 第 5 步：渲染 + 自检 ----
    rep.markdown = render.build(known, cfg, rep.warnings)
    violations = render.selfcheck(rep.markdown, known, cfg)
    for v in violations:
        warn("自检未通过：%s" % v)

    # R2 缺数据诊断：**只进 warnings，绝不写进正文**（缺陷 D4 的定论）
    for notice in render.data_gap_notices(known, cfg):
        warn(notice)

    rep.items = known
    rep.stats = {
        "素材条数": len(items),
        "合并后": len(merged),
        "进入四模块": len(known),
        "待确认": len(unknown),
        "合并掉": len(items) - len(merged),
        "合并组数": len(rep.merges),
    }
    return rep


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="mimetics-dsh-weekly-report 周报生成")
    ap.add_argument("--input", "-i", nargs="+", required=True, help="素材文件或目录（可多个）")
    ap.add_argument("--out", "-o", default=None, help="输出 Markdown 路径（可省，仅打印）")
    ap.add_argument("--config-dir", default=None, help="配置目录（默认 ./config）")
    ap.add_argument("--trace", action="store_true", help="打印每条素材的中间判定")
    ap.add_argument("--audit", action="store_true", help="打印合并审计（每条合并的依据与原文）")
    ap.add_argument("--format", choices=["md", "html"], default="md",
                    help="输出格式：md（默认）或 html（单文件、可打印成 PDF/Word）")
    ap.add_argument("--from-git", default=None, help="零输入：从该 git 仓库最近 N 天的提交生成草稿（需配 --yes）")
    ap.add_argument("--days", type=int, default=7, help="配合 --from-git：回看天数（默认 7）")
    ap.add_argument("--yes", action="store_true", help="确认使用 --from-git 生成的草稿（不加则只预览）")
    ap.add_argument("--prev", default=None,
                    help="上期周报路径：把〖进行中〗〖下周计划〗带成本期草稿（P1-1）")
    args = ap.parse_args(argv)

    cfg = Config(Path(args.config_dir) if args.config_dir else None)
    paths = _expand(args.input)

    extra: List[Item] = []
    if args.from_git:
        git_items = _git_items(Path(args.from_git), args.days)
        if not git_items:
            print("[info] 该仓库最近 %d 天没有可用提交（已跳过 merge 与 chore(release)）" % args.days,
                  file=sys.stderr)
        if git_items and not args.yes:
            print("[preview] --from-git 将使用以下 %d 条提交（加 --yes 才会真正生成）：" % len(git_items),
                  file=sys.stderr)
            for it in git_items[:10]:
                print("  · %s" % it.text, file=sys.stderr)
            if len(git_items) > 10:
                print("  … 其余 %d 条" % (len(git_items) - 10), file=sys.stderr)
            return 3
        extra.extend(git_items)
    if args.prev:
        prev_path = Path(args.prev)
        if not prev_path.is_file():
            print("[ERROR] --prev 指定的上期周报不存在：%s" % prev_path, file=sys.stderr)
            return 1
        extra = _prev_items(prev_path, cfg)
        print("[info] 已从上期带入 %d 条草稿（%s）：仅〖进行中〗与〖下周计划〗"
              % (len(extra), prev_path.name), file=sys.stderr)

    try:
        rep = build(paths, cfg, extra_items=extra)
    except Exception as exc:  # 配置/解析异常：直接报错退出，不产出半成品周报
        print("[ERROR] %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1

    if rep.gated:
        # R0：只输出这一行，不加任何分析/追问
        print(rep.markdown)
        print("[hint] 素材里没找到可识别的事项行。建议用如下形态（任选其一）：\n"
              "       ① 每行一条要点：`- 修复登录页崩溃，回归通过`\n"
              "       ② 带模块标题：`## 本周完成` 下每行一条\n"
              "       ③ 表格：CSV/Excel（含 Issue key / Summary / Status 等列）", file=sys.stderr)
        return 2

    if args.format == "html":
        html_text = render.build_html(rep.markdown, cfg)
        if args.out:
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(html_text, encoding="utf-8")
            print("[written] %s (%d bytes, html)" % (out, out.stat().st_size), file=sys.stderr)
        else:
            print(html_text, end="")
    else:
        print(rep.markdown, end="")
        if args.out:
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rep.markdown, encoding="utf-8")
            print("[written] %s (%d bytes)" % (out, out.stat().st_size), file=sys.stderr)

    # P0-3：交付后 1–2 句（只进 stderr，绝不进正文）
    print("", file=sys.stderr)
    for line in render.delivery_summary(rep.items, rep.markdown, cfg):
        print("[summary] %s" % line, file=sys.stderr)

    if args.trace:
        print("\n---- trace ----", file=sys.stderr)
        for it in rep.items:
            print("[%s] status=%s metrics=%s" % (it.source, it.status, it.metrics_values), file=sys.stderr)
        for it in rep.unknown:
            print("[%s] UNKNOWN %s" % (it.source, it.text), file=sys.stderr)

    if args.audit:
        print("\n---- merge audit（R8：宁可漏合，绝不误合）----", file=sys.stderr)
        for rec in rep.merges:
            print("组%d 依据: %s" % (rec["group"], rec["reason"]), file=sys.stderr)
            print("     保留: %s" % rec["picked"], file=sys.stderr)
            for m in rec["members"]:
                print("     成员: %s" % m, file=sys.stderr)
        print("合并组数: %d" % len(rep.merges), file=sys.stderr)

    print("---- stats ----", file=sys.stderr)
    for k, v in rep.stats.items():
        print("%s: %s" % (k, v), file=sys.stderr)
    for n in rep.notices:
        print("[info] %s" % n, file=sys.stderr)
    for w in rep.warnings:
        print("[warn] %s" % w, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
