# data/projects —— 评测集第三方源码目录

本目录存放 6 个开源项目的**固定版本源码**，是阶段四评测集（`outputs/dataset/`）的取样来源，
也是 B3（Pynguin）/ B4（人工测试）/ 缺陷注入等实验的被测代码根目录。

## 为什么不入库

第三方源码体积大、许可证各异，不适合放进本仓库。`.gitignore` 只放行本 README，
其余内容需按下方说明重建或传输。

## 目录内容

| 目录 | 用途 |
|---|---|
| `more-itertools-10.5.0/` | 被测项目源码 |
| `python-dateutil-2.9.0.post0/` | 被测项目源码 |
| `sqlparse-0.5.3/` | 被测项目源码 |
| `pyparsing-3.2.1/` | 被测项目源码 |
| `click-8.1.8/` | 被测项目源码 |
| `packaging-24.2/` | 被测项目源码 |
| `_sdists/` | 已下载的 sdist 压缩包缓存 |

## 重建方式（推荐，不联网可不重建）

```bash
cd llm_test_gen
python -m scripts.build_dataset --mode full --target-size 120
```

该脚本通过 `modules/project_registry.py` 从 **PyPI sdist（清华镜像）+ 固定版本** 下载解压，
并以 **sha256** 校验（GPU 环境下若网络受限，可先在有网机器执行后整体拷贝本目录）。
版本、来源与校验值记录在 `outputs/dataset/projects.json`，论文复现说明需据此如实标注
`source=pypi_sdist`。

## 离线已有产物时的替代做法

若本地或服务器上已存在本目录，直接拷贝即可，无需重新下载：

```bash
tar -czf data.tar.gz -C llm_test_gen data
```

解压到目标机器的 `llm_test_gen/` 下即可保持目录结构一致。

## 相关开关

`DATASET_PROJECT_ROOT`（默认 `data/projects`）、`DATASET_OFFLINE`（默认 `false`）
均可通过 `.env` 覆盖，详见项目根 README 的「构建评测集」章节。
