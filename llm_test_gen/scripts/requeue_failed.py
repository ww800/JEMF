"""
断点清理：把「失败」从 .done 里摘掉，让下一轮续跑重试（不重跑已成功的）。

为什么需要：.done 只记录"跑过了"，不区分 completed / failed / running。
当一批任务因为基础设施故障（代理被回收、网络断）集体失败时，
这些 key 会挡住续跑 —— 必须撤回，否则续跑等于白跑。

用法：
    # 预览（不动文件）
    python -m scripts.requeue_failed --date 2026-11-18 --dry-run
    # 执行（保留 completed/skipped，撤回 failed/running，旧文件备份为 .done.bak_<ts>）
    python -m scripts.requeue_failed --date 2026-11-18
    # 只清理指定配置
    python -m scripts.requeue_failed --date 2026-11-18 --configs B3,B4
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime
from pathlib import Path

from config.config import get_settings
from utils.logger import get_logger

logger = get_logger(__name__)

KEEP_STATUSES = {"completed", "skipped"}


def _state_status(run_dir: Path) -> dict[str, str]:
    """返回 {'sample_id::config': status}（取 states/*.json 的权威状态）。"""
    mapping: dict[str, str] = {}
    for path in sorted((run_dir / "states").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        sample_id = data.get("sample_id")
        config_name = data.get("config_name")
        if not sample_id or not config_name:
            continue
        mapping[f"{sample_id}::{config_name}"] = str(data.get("status") or "unknown")
    return mapping


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="撤回失败任务的断点标记（保留已完成）")
    parser.add_argument("--date", required=True, help="run 目录日期前缀，如 2026-11-18")
    parser.add_argument("--configs", default=None, help="只处理这些配置，逗号分隔")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不改文件")
    args = parser.parse_args(argv)

    runs_dir = get_settings().path.runs_dir
    wanted = (
        {c.strip() for c in args.configs.split(",") if c.strip()} if args.configs else None
    )
    runs = sorted(
        p for p in runs_dir.iterdir() if p.is_dir() and p.name.startswith(args.date)
    )
    if not runs:
        print(f"没有找到 {args.date} 开头的 run 目录: {runs_dir}")
        return 1

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    total_drop = total_keep = 0
    for run_dir in runs:
        done_file = run_dir / ".done"
        if not done_file.exists():
            continue
        # run 目录名形如 2026-11-18_B5_42_minimax-m3.1-flash
        parts = run_dir.name.split("_")
        config = parts[1] if len(parts) > 1 else ""
        if wanted and config not in wanted:
            continue

        keys = [ln.strip() for ln in done_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        status_map = _state_status(run_dir)
        keep, drop = [], []
        for key in keys:
            status = status_map.get(key)
            # 没有 state 的（理论上不会有）按失败处理，宁可重跑也不漏
            if status in KEEP_STATUSES:
                keep.append(key)
            else:
                drop.append((key, status or "no_state"))

        if not drop:
            continue
        total_keep += len(keep)
        total_drop += len(drop)
        print(f"\n{run_dir.name}: 保留 {len(keep)}，撤回 {len(drop)}")
        for key, status in drop[:5]:
            print(f"  - [{status}] {key}")
        if len(drop) > 5:
            print(f"  ... 另有 {len(drop) - 5} 条")

        if args.dry_run:
            continue
        backup = run_dir / f".done.bak_{stamp}"
        shutil.copy2(done_file, backup)
        done_file.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        print(f"  已写入（备份 {backup.name}）")

    print(f"\n合计：保留 {total_keep} 条，撤回 {total_drop} 条" + ("（dry-run 未落盘）" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
