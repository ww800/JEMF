"""
实验记录器（步骤8：数据落盘与断点续跑）
=====================================
运行目录结构:
    outputs/runs/{run_id}/
        ├── config_snapshot.json   本次运行的完整配置快照
        ├── records.jsonl         每条 RoundRecord 一行（追加写）
        ├── raw/                  原始 LLM 响应
        └── .done                 完成标记（记录已完成的 sample_id + config_name）

run_id 由「日期_配置名_种子」组合生成，例如 `2026-11-06_B5_42`。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import List

from models.record import RoundRecord, RunRecord
from utils.helpers import safe_filename, timestamp, to_json
from utils.logger import get_logger

logger = get_logger(__name__)

# .done 的「追加」与「撤回重写」必须互斥：run_experiment 是多线程并发写，
# 无锁重写会丢掉其它线程刚追加的行（2026-11-18 新增 unmark_done 时同步加锁）。
_DONE_LOCK = threading.Lock()


class Recorder:
    """实验记录器：负责运行目录创建、轮次追加、完成标记与读取。"""

    def __init__(self, runs_dir: str | Path | None = None):
        """
        参数:
            runs_dir: 运行记录根目录，默认 PathConfig.runs_dir（outputs/runs）
        """
        if runs_dir is not None:
            self.runs_dir = Path(runs_dir)
        else:
            from config.config import get_settings
            self.runs_dir = get_settings().path.runs_dir

    # --------------------------------------------------------
    # 1. 运行标识与目录
    # --------------------------------------------------------
    @staticmethod
    def build_run_id(
        config_name: str,
        seed: int,
        date: str | None = None,
        model_name: str | None = None,
        batch_name: str | None = None,
    ) -> str:
        """
        生成 run_id：日期/批次_配置名_种子[_模型标识]。

        参数:
            config_name: 实验配置名（如 B5 / B6）
            seed: 随机种子
            date: 日期字符串，默认当天（YYYY-MM-DD）
            model_name: 模型名；提供时追加模型标识，避免换基座后
                同一 config+seed 被断点续跑误判为"已完成"而跳过
            batch_name: 固定批次名（可复现性用）。跨天重跑时若用当天日期会
                新建目录、断点失效；传固定批次名（如 "qwenplus_full"）即可
                让整批实验始终落在同一个 run 目录。也可通过环境变量
                JEMF_RUN_BATCH 指定；优先级：batch_name > 环境变量 > date > 当天。

        说明:
            不传 model_name 时保持旧格式（日期_配置_种子），
            仅供不依赖模型的 B3/B4 与离线验证脚本使用。
            默认（不传 batch_name 且无环境变量）行为与旧版完全一致。
        """
        if batch_name is None:
            batch_name = os.environ.get("JEMF_RUN_BATCH") or None
        if batch_name:
            day = safe_filename(batch_name)
        else:
            day = date or datetime.now().strftime("%Y-%m-%d")
        base = f"{day}_{safe_filename(config_name)}_{seed}"
        if model_name:
            return f"{base}_{safe_filename(model_name)}"
        return base

    def get_run_dir(self, run_id: str) -> Path:
        """返回运行目录（不创建）"""
        return self.runs_dir / safe_filename(run_id)

    def ensure_run(
        self,
        run_id: str,
        config_snapshot: dict | None = None,
        overwrite_snapshot: bool = False,
    ) -> Path:
        """
        创建运行目录及 raw/，并按需写入 config_snapshot.json。

        参数:
            run_id: 运行标识
            config_snapshot: 配置快照字典；None 时尝试读取全局配置
            overwrite_snapshot: 是否覆盖已存在的快照（断点续跑默认不覆盖）

        返回:
            运行目录 Path
        """
        run_dir = self.get_run_dir(run_id)
        (run_dir / "raw").mkdir(parents=True, exist_ok=True)

        snapshot_path = run_dir / "config_snapshot.json"
        if overwrite_snapshot or not snapshot_path.exists():
            snapshot = config_snapshot
            if snapshot is None:
                try:
                    from config.config import get_settings
                    snapshot = get_settings().model_dump()
                except Exception as e:
                    logger.warning("读取全局配置快照失败: %s", e)
                    snapshot = {}
            snapshot_path.write_text(
                to_json({"run_id": run_id, "created_at": timestamp("%Y-%m-%dT%H:%M:%S"), "config": snapshot}, indent=2),
                encoding="utf-8",
            )
        return run_dir

    # --------------------------------------------------------
    # 2. 原始响应
    # --------------------------------------------------------
    def save_raw(self, run_id: str, name: str, content: str, extension: str = "txt") -> Path:
        """
        保存原始 LLM 响应到 raw/ 目录。

        参数:
            run_id: 运行标识
            name: 文件名（自动做安全化处理）
            content: 原始响应正文
            extension: 文件扩展名（默认 txt）

        返回:
            写入的文件 Path
        """
        raw_dir = self.get_run_dir(run_id) / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        path = raw_dir / f"{safe_filename(name)}.{extension.lstrip('.')}"
        path.write_text(content, encoding="utf-8")
        return path

    # --------------------------------------------------------
    # 3. 轮次记录（records.jsonl 追加写）
    # --------------------------------------------------------
    def append_round(self, run_id: str, record: RoundRecord) -> Path:
        """
        追加一条轮次记录到 records.jsonl（一行一条，UTF-8）。

        参数:
            run_id: 运行标识
            record: RoundRecord 实例

        返回:
            records.jsonl 路径
        """
        run_dir = self.get_run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / "records.jsonl"

        payload = record.model_dump()
        payload["run_id"] = run_id
        payload["recorded_at"] = timestamp("%Y-%m-%dT%H:%M:%S")
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        logger.info("写入轮次记录 run=%s round=%s channel=%s",
                    run_id, record.round_index, record.channel)
        return path

    def load_records(self, run_id: str) -> List[dict]:
        """
        读取某个运行的全部轮次记录（跳过损坏行）。

        参数:
            run_id: 运行标识

        返回:
            dict 列表（每条含 RoundRecord 字段 + run_id / recorded_at）
        """
        path = self.get_run_dir(run_id) / "records.jsonl"
        if not path.exists():
            return []

        records: List[dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                logger.warning("跳过损坏的记录行: %s", line[:80])
        return records

    def load_round_records(self, run_id: str) -> List[RoundRecord]:
        """读取并转换为 RoundRecord 列表（忽略额外字段）"""
        records: List[RoundRecord] = []
        for item in self.load_records(run_id):
            data = {k: v for k, v in item.items() if k in RoundRecord.model_fields}
            try:
                records.append(RoundRecord(**data))
            except Exception as e:
                logger.warning("记录转换失败: %s", e)
        return records

    def last_round_index(self, run_id: str, channel: str | None = None) -> int:
        """返回已记录的最大轮次序号（断点续跑时从下一轮继续）"""
        rounds = [r.round_index for r in self.load_round_records(run_id)
                  if channel is None or r.channel == channel]
        return max(rounds, default=0)

    # --------------------------------------------------------
    # 4. 完成标记与断点续跑
    # --------------------------------------------------------
    def _done_file(self, run_id: str) -> Path:
        return self.get_run_dir(run_id) / ".done"

    @staticmethod
    def _done_key(sample_id: str, config_name: str) -> str:
        return f"{sample_id}::{config_name}"

    def is_done(self, run_id: str, sample_id: str, config_name: str) -> bool:
        """
        判断某个样本在指定运行中是否已完成（断点续跑判断）。

        参数:
            run_id: 运行标识
            sample_id: 样本标识
            config_name: 实验配置名

        返回:
            True 表示已运行完成，可跳过
        """
        path = self._done_file(run_id)
        if not path.exists():
            return False
        key = self._done_key(sample_id, config_name)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            return key in {ln.strip() for ln in lines if ln.strip()}
        except Exception:
            return False

    def mark_done(self, run_id: str, sample_id: str, config_name: str) -> Path:
        """
        标记某个样本已完成（幂等追加，不重复写同一 key）。

        参数:
            run_id: 运行标识
            sample_id: 样本标识
            config_name: 实验配置名

        返回:
            .done 文件路径
        """
        run_dir = self.get_run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        path = self._done_file(run_id)
        key = self._done_key(sample_id, config_name)

        with _DONE_LOCK:
            if not self.is_done(run_id, sample_id, config_name):
                with path.open("a", encoding="utf-8") as f:
                    f.write(key + "\n")
        logger.info("标记完成 run=%s key=%s", run_id, key)
        return path

    def unmark_done(self, run_id: str, sample_id: str, config_name: str) -> bool:
        """
        撤回某个完成标记（用于「传输层故障」这类不该算完成的失败）。

        背景（2026-11-18）：积分代理进程被宿主回收后，150 个任务在 4 分钟内
        以 ``Connection error`` 全部失败并写入 .done，导致续跑时全部被跳过——
        断点把"基础设施挂了"误记成"任务跑完了"。因此传输层失败必须在落盘后
        撤回标记，让下一轮续跑重新尝试。

        返回是否真的删掉了标记。
        """
        path = self._done_file(run_id)
        if not path.exists():
            return False
        key = self._done_key(sample_id, config_name)
        with _DONE_LOCK:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except Exception:
                return False
            kept = [ln for ln in lines if ln.strip() and ln.strip() != key]
            if len(kept) == len([ln for ln in lines if ln.strip()]):
                return False
            try:
                path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                logger.warning("撤回完成标记失败 %s: %s", key, exc)
                return False
        logger.warning("撤回完成标记（传输层故障，续跑时重试）run=%s key=%s", run_id, key)
        return True

    def load_done_keys(self, run_id: str) -> List[str]:
        """读取某运行下的全部完成标记 key"""
        path = self._done_file(run_id)
        if not path.exists():
            return []
        return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    # --------------------------------------------------------
    # 5. 运行汇总
    # --------------------------------------------------------
    def save_run_record(self, run: RunRecord, filename: str | None = None) -> Path:
        """
        将 RunRecord 写入运行目录（运行结束时的汇总）。

        参数:
            run: RunRecord 实例
            filename: 可选文件名；None 时保持旧行为写入 run.json。
                多样本共享同一 run_id 时可传 `samples/<sample_id>.json`，
                避免样本汇总互相覆盖。
        """
        run_dir = self.get_run_dir(run.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / (filename or "run.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(to_json(run, indent=2), encoding="utf-8")
        return path
