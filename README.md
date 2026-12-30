# DataStudio · 数据整合分析系统

[![License: MIT](https://img.shields.io/badge/License-MIT-1c7c55.svg)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.9%2B-1c7c55)
![Flask](https://img.shields.io/badge/Flask-3.x-1c7c55)
![pandas](https://img.shields.io/badge/pandas-2.x-1c7c55)
![ECharts](https://img.shields.io/badge/ECharts-38%20charts-1c7c55)
![Local-first](https://img.shields.io/badge/本地运行-数据不出本机-1c7c55)

一个**本地运行**的 Web 数据整合分析工作台：把散落在硬盘里的 Excel / CSV 读成统一的「内存表」，在画布上像搭积木一样做清洗、关联、透视、汇总，交给 AI 辅助分析，再拖字段出图、按需拆分下发。**全程浏览器操作，不写代码也能把数据做到尾；数据留在本机，断网照样能用。**

> 当前版本：**v765**。本仓库为「对外发布（外发）」口径整理：不含任何本机配置、个人业务脚本与真实业务数据，示例数据均为虚构演示数据。历史版本记录见 [`CHANGELOG.md`](CHANGELOG.md) 与系统内「7 更新」页。

## 界面预览

| 整合画布（2 整合） | 可视化（4 可视化） |
| --- | --- |
| ![整合画布](docs/screenshots/screenshot-join.png) | ![可视化](docs/screenshots/screenshot-chart.png) |
| **拆分（5 拆分）** | **使用说明（8 使用说明）** |
| ![拆分](docs/screenshots/screenshot-split.png) | ![使用说明](docs/screenshots/screenshot-docs.png) |

## 它能做什么

顶栏 8 个入口，就是一条完整的数据流水线：

| 页面 | 作用 |
| --- | --- |
| **1 数据源 Data** | 登记「哪张表从哪个文件的哪个 Sheet 读」，支持批量导入、整目录扫描、剪贴板粘贴、读取方案（跳行 / 取列 / 改名）复用；数据根目录可随时切换 |
| **2 整合 Join** | KN 式画布：拖表成节点、方法挂成芯片、连线串成链；**94 个方法 / 8 大类**，含循环、断点观测、Python 脚本节点；支持多表关联、透视、宽表拼接与模板复用 |
| **3 分析 Analyze** | 选一张表交给 AI：左侧「分析上下文」看表结构，右侧「AI 分析助手」连续追问；推荐问题 + 四张能力卡（汇总排名 / 查异常 / 看趋势 / 写结论），结论可一键导出 Word |
| **4 可视化 Chart** | **38 种图表**（柱状 / 条形 / 堆叠 / 瀑布 / 折线 / 面积 / 阶梯 / 河流 / 饼图 / 玫瑰 / 漏斗 / 树图 / 旭日 / 词云 / 雷达 / 热力 / 桑基 / 关系网络 / 平行坐标 / 箱线 / 散点 / 四象限 / 气泡 / 日历热力 / 镜像双榜 / 帕累托 / 斜率 / 达成 / 甘特 / 赛马动图 / 方块地图 等），Tableau 式六位标记卡、筛选、参考线、图表库与看板拼装 |
| **5 拆分 Split** | 对已加载的表按列分组拆分 / 固定行数拆分，每值一个文件或合为一册多 Sheet；内置「Excel 批量工具」直接处理硬盘上的原始 `.xlsx`（单/多 Sheet 拆分、文件夹/ZIP 合并、公式保留策略、按分类归档、批量打包下载） |
| **6 工具 Tools** | 本地脚本运行器：把常用口径写成 `scripts/lib/*.py`（一个 `run(df, **参数)` 函数），页面填参数点运行即出新表；支持新建、编辑、分类管理 |
| **7 更新 Log** | 内置版本更新记录：按时间线 / 按版本浏览，支持搜索与按天折叠 |
| **8 使用说明 Docs** | 随查随看的内置说明书：1~8 各模块图文 + 94 个方法逐条讲 + 18 个任务场景 + 附录，左侧目录直达 |

### 核心能力

- **加载**：按配置一键读取全部数据源 + 派生表，逐表进度条；读表结果自动落缓存，命中缓存秒开；缓存损坏自动丢弃重读；文件名带年月可自动认「最新一期」。
- **整合**：画布方法库分 8 大类——列与结构（10）/ 清洗与取值（20）/ 筛选与匹配（15）/ 数值与类型（15）/ 日期与时间（8）/ 汇总与变换（22）/ 流程控制（3）/ 高级扩展（1），共 **94 个方法**，每个方法带示例配置，点选即用；每一步的中间表都能存下来继续连线。
- **分析**：AI 配置（接口地址 / 模型 / API Key / 温度）在页面内填写，测试连接通过即可用；只把所选表的前 N 行发给模型，不上传全量数据。
- **可视化**：拖字段配槽位即可出图；38 种图表每种都有示例配置；「标记卡」支持颜色 / 大小 / 形状 / 标签 / 详细信息 / 工具提示六位编码；图表库可存图、导出 / 导入 JSON；看板拼装 2~6 张图一屏导出 PNG。
- **拆分**：按列分组（每值一个文件 / 多 Sheet 合一册）、固定行数拆分；拆分前可预览分布、选择输出列；内置 Excel 批量工具支持缓存复用、进度与停止、运行日志。
- **可离线**：前端依赖（ECharts、CodeMirror、marked 等）全部本地打包，不依赖 CDN；服务只监听 `127.0.0.1`，关掉窗口即停止。

## 快速开始

> **不想折腾环境？** 直接下载 [Release 里的可运行包](https://github.com/TechEden/DataStudio/releases/tag/v765)（`DataStudio-v765.zip`，约 5 MB，解压后双击启动脚本即可）。

### 方式一：双击启动（推荐）

- **macOS**：双击 `启动.command`（首次若提示没有执行权限，先在终端执行一次 `chmod +x 启动.command`）
- **Windows**：双击 `启动.bat`

启动脚本会自动完成四件事：① 检查 Python 版本（低于 3.9 会提示）；② 检查依赖，缺失时自动 `pip` 安装；③ 检查端口（默认 5002，被占自动换端口）；④ 打开浏览器。首次使用点「⚡ 载入示例数据」即可体验，无需准备任何文件。

### 方式二：命令行

```bash
python -m pip install -r requirements.txt   # 安装依赖（Python 3.9+）
python 启动.py                              # 自检 + 启动 + 开浏览器
python 启动.py --port 5005                  # 指定端口
python 启动.py --check                      # 只自检不启动
python app.py                               # 最原始方式（开发用）
```

就绪后访问 <http://127.0.0.1:5002>。数据不在默认位置时，在「1 数据源」左栏底部修改「数据根目录」，或用「🧭 数据源向导」扫描自己的 Excel / CSV 目录。

### 三步上手

1. 启动后打开「1 数据源」→ 点「⚡ 载入示例数据」（或「📁 导入我的文件」选自己的 Excel / CSV）。
2. 切到「4 可视化」→ 左栏选表，把维度拖到 X 轴、数值拖到「数值」→ 点「⚡ 生成图表」。
3. 回到「1 数据源」选自己的表，常用的读法「存成加载方案」，下个月一键重跑。

## 项目结构

```
.
├── app.py                  # Flask 路由（后端 API）
├── pipeline.py             # 业务流水线：加载 / 整合 / 分析 / 画布 / py 节点沙箱
├── methods.py              # 94 个画布方法实现
├── datasrc.py / loader.py  # 数据源工作台 / 读表
├── config.py               # 配置默认值（本机配置在 configs/，不随仓库）
├── utils.py / exprlib.py   # 通用工具 / 表达式解析
├── reporter.py / splitter.py  # 报告生成 / 表拆分
├── doc_md.py / doc_tpl.py  # 文档生成（整页 / 片段）
├── scripts_lib.py          # 脚本库框架（scripts/lib/ 由使用者自行放置脚本）
├── static/                 # 前端：app.js + style.css + 本地依赖库（vendor/）
├── templates/index.html    # 单页工作台模板
├── docsrc/                 # 文档源数据（方法说明 / 模块说明）
├── docs/                   # 生成的 HTML 说明书 + 截图
├── 示例数据/               # 示例 CSV 与 38 张图型样例
├── xls_tool/               # 内置「Excel 批量工具」（独立子应用，挂在 /excel）
├── 启动.py / 启动.command / 启动.bat
├── 体检.py                 # 换机器后自检（Python、依赖、端口、数据根、缓存）
├── 跑回归.py / release.py / 备份代码.py   # 开发与发版工具
├── 文档检查.py / 生成*手册.py             # 文档生成与一致性校验
├── 使用说明书.md / 方法使用说明.md / 可视化使用说明书.md / 口径手册.md
└── requirements.txt
```

运行时目录（`configs/` 下的本机 json、`cache/`、`output/`、`backup/`、`uploads/` 等）已在 `.gitignore` 中排除，首次启动会自动创建。

## 文档

- 系统内「**8 使用说明**」页：最完整的一份，图文 + 方法逐条讲 + 18 个任务场景。
- [`使用说明书.md`](使用说明书.md)：功能总览、任务场景引导、常见问题。
- [`方法使用说明.md`](方法使用说明.md)：94 个画布方法逐个说明（适用版本 v765）。
- [`可视化使用说明书.md`](可视化使用说明书.md)：38 种图表怎么配、怎么用。
- [`口径手册.md`](口径手册.md)：统计区间、部门归并、显示名等业务口径说明。
- `docs/` 下为对应 HTML 版，可直接浏览器打开。

## 数据与隐私

- **本地优先**：服务只监听本机 `127.0.0.1`，数据文件、缓存、配置都在本机，不向任何第三方上传。
- **AI 分析是可选的**：只有你在「3 分析」里配置了模型接口并主动发起分析时，才会把所选表的前 N 行发往你填写的接口地址。
- **仓库不含数据**：本仓库不包含任何真实业务数据、个人配置、API Key 或业务脚本；`示例数据/` 为虚构演示数据。

## 关于内置的 Excel 批量工具

「5 拆分」页签行右端的「Excel 批量工具」是一个独立子应用（`xls_tool/`，挂在 `/excel`），也可以单独启动。它同时有独立开源仓库：[TechEden/ExcelKit](https://github.com/TechEden/ExcelKit)。基础拆分 / 合并功能不限次数；保留公式、字段别名等高级项按每台电脑每月 8 次体验授权，换电脑无需授权文件。

## 开发与测试

- 启动自检：`python 体检.py`
- 文档与代码一致性：`python 文档检查.py`；改动方法 / 图表后可用 `python 生成使用说明.py`、`python 生成使用说明书.py`、`python 生成口径手册.py`、`python 生成可视化手册.py` 重新生成文档。
- 自动化回归：`python 跑回归.py`（完整回归依赖开发环境里的 `_debug/` 脚本与浏览器驱动，未随开源仓库分发；仓库内保留了入口与清单）。

## 第三方组件

[Flask](https://flask.palletsprojects.com/) · [pandas](https://pandas.pydata.org/) · [ECharts](https://echarts.apache.org/) · [CodeMirror](https://codemirror.net/) · [marked](https://marked.js.org/) · [openpyxl](https://openpyxl.readthedocs.io/) · [python-calamine](https://github.com/dimastbk/python-calamine)。各组件版权归其作者所有，遵循各自许可证（详见 `static/vendor/` 内文件头）。

## 许可证

[MIT](LICENSE) © 2026 TechEden
