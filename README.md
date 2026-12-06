# TVBox 源聚合网关

L0 阶段的「源采集层」实现：把 GitHub 上的公开源仓库**自动拉取 → 解析 → 三级验活 → 合并去重 → 输出成 TVBox/FongMi 可直接订阅的单一配置**。

配合 FongMi/TV 客户端，即可实现：自动扒源 ✅ 影视墙 ✅ 4K 硬解 ✅ 且**客户端零改动**。

---

## 一、它解决什么问题

TVBox 系客户端只认一个「配置地址」。如果直接订阅第三方聚合源：

- 源质量、更新节奏不由你控制；
- 某条线路（尤其是 `raw.githubusercontent.com`）挂了你无法切换；
- 死链、空壳源无法自动剔除。

本网关把这些问题挡在服务端：客户端只订阅你自己的一个地址，线路、源池、验活阈值全部由你掌握。

```mermaid
flowchart LR
    subgraph GH["GitHub 公开源仓库"]
        A1["hebijunge/healthy.json"]
        A2["niubihu1/tvbox"]
        A3["iptv-org / vbskycn / Guovin"]
    end
    subgraph GW["本网关（CI 定时运行）"]
        B1["多线路拉取<br/>raw→gh-proxy→jsdelivr"]
        B2["解析<br/>tvbox / m3u / txt"]
        B3["三级验活<br/>L1连通 L2结构 L3实播"]
        B4["合并去重<br/>权重优先, key唯一"]
        B5["产出<br/>tvbox.json / live.json / status.json"]
    end
    subgraph CL["FongMi/TV 客户端"]
        C1["只订阅一个自家地址"]
    end
    A1 & A2 & A3 --> B1 --> B2 --> B3 --> B4 --> B5 --> C1
```

---

## 二、目录结构

```
tvbox-gateway/
├── sync.py                 # 主程序：拉取/解析/验活/合并/输出（单文件，零第三方依赖除 pyyaml）
├── discover.py             # GitHub 源自动发现（候选池，需人工确认后入池）
├── config/
│   └── sources.yaml        # 人工维护的权威源池
├── dist/                   # 产物（CI 自动提交）
│   ├── tvbox.json          # TVBox/FongMi 主配置（sites+parses+lives）
│   ├── live.json           # 仅直播配置
│   ├── live.m3u            # 标准 M3U，供非 TVBox 播放器
│   └── status.json         # 源健康度 / 统计 / 时间戳
└── .github/workflows/
    ├── update.yml          # 每日 03:00（北京）自动构建并提交 dist/
    └── discover.yml        # 每周一自动发现新源，产出候选 artifact
```

---

## 三、快速开始

### 本地运行

```bash
pip install pyyaml

# 全量构建（含站点验活，耗时取决于站点数）
python sync.py

# 快速构建（跳过站点验活，只做拉取+结构解析）
python sync.py --no-site-probe

# 控制规模（调试用）
python sync.py --max-sites 120 --max-sites-per-source 15
```

产物在 `dist/`，`dist/status.json` 里有每个源的健康状态与延时。

### GitHub Actions（推荐）

1. Fork 本目录为一个仓库；
2. 仓库 Settings → Actions → General → Workflow permissions 选 **Read and write**；
3. 手动跑一次 `Update TVBox Gateway`，之后每日 03:00 自动构建并提交 `dist/`。

客户端订阅地址即：

```
https://raw.githubusercontent.com/<你的用户名>/<仓库>/main/dist/tvbox.json
```

> ⚠️ raw 直连在国内可能波动，建议再套一层自己的加速域名或 Pages/OSS，客户端只认这个域名。

---

## 四、三级验活标准

| 层级 | 检查 | 判定 |
|---|---|---|
| **L1 连通** | HTTP 200 + 响应体非空 | 否则 `dead`，直接剔除 |
| **L2 结构** | JSON 可解析且 `sites`/`list` 数量达阈值；M3U 含 `#EXTM3U` | 否则 `degraded`/`dead` |
| **L3 实播** | CMS 源取 1 条详情，确认能解析出播放地址；直播列表抽 2 条确认是有效 HLS | 通过才标 `ok` |

> Spider 类源（`type 3`，约 80%）无法用 HTTP 直接验活，标 `unknown` 保留但不优先。
> 直播抽样失败只降级为 `degraded` 不剔除——很多源是地域/时段问题，过早删除会误伤。

---

## 五、多线路镜像

`raw.githubusercontent.com` 的请求会按序尝试：

1. 直连
2. `https://gh-proxy.com/`
3. `https://ghproxy.net/`
4. `https://gh-proxy.org/`
5. `https://fastly.jsdelivr.net/gh/<owner>/<repo>@<ref>/<path>`

首个成功即返回；`status.json` 记录实际命中的 `final_url`，方便排查哪条线路在生效。

---

## 六、源池维护

- **入池**：编辑 `config/sources.yaml`，给每个源一个 `id`、`kind`（tvbox/m3u/txt）、`url`、`weight`。
  `weight` 越大越优先，同名/同 key 冲突时高权重胜出。
- **发现**：`python discover.py` 会搜索 GitHub 上相关仓库（stars + updated 双排序），从 README 里提取订阅链接，
  写入 `candidates.json`（含来源仓库 star 数作为参考）。**不会自动入池**——确认可信后再挪进 `sources.yaml`，避免被垃圾仓库污染。
  也可用 `--seeds qist/tvbox,gaotianliuyun/gao` 直接从已知仓库抓链接；设置环境变量 `GITHUB_TOKEN` 可避免 API 限速。
- **淘汰**：连续失败的源保留在 `sources.yaml` 但会被标 `dead` 并从产物中剔除；确认长期失效后再手动删除。

---

## 七、与 FongMi/TV 对接

1. 客户端「设置 → 配置地址」填你的 `dist/tvbox.json` 地址；
2. 直播地址可单独填 `dist/live.json` 对应的地址；
3. 首次加载后即得影视墙 + 多源播放 + 4K 硬解（客户端自带 ExoPlayer/MPV 双引擎）。

后续如需品牌化（L1 换皮）或深度定制（L2），在本网关产物基础上 fork `FongMi/TV` 即可，网关不用重写。

---

## 八、首次实测记录（2026-12-07）

用默认配置（9 个源）在本机跑通完整流程：

| 指标 | 结果 |
|---|---|
| 源可用率 | **9 / 9** |
| 聚合站点 | **300**（含 196 组解析器） |
| 直播频道 | **1270** 条 |
| 站点验活分布 | ok 11 / degraded 23 / unknown 150（spider 类，需运行时） / dead 25（已剔除） |
| 耗时 | 约 154 秒（并发 16，单请求超时 12s） |
| 产物体积 | tvbox.json 406KB、live.json 186KB、live.m3u 175KB |

实测暴露并已修复的问题，供后续维护参考：

1. **JSONC 配置**：老刘备 `m.json` 开头带 `//` 注释，直接 `json.loads` 会报错 → 已加 `strip_json_comments`；
2. **多仓相对 jar**：`./deps/x.jar;md5;...` 在单地址订阅下会 404 → 已按源仓库基准转绝对 URL，并自动套用命中的镜像前缀（直连/gh-proxy/jsdelivr 三种形态分别处理）；
3. **相对直播引用**：部分源 `lives` 指向仓库内文件（如 `./list.txt`），不是播放地址 → 合并时跳过并计数，不评为死源；
4. **raw 直连超时**：同一地址两次探测结果不同 → 镜像链与 `final_url` 记录是必需的。

---

## 九、注意事项

1. **版权**：本网关只做技术聚合，不存储、不分发影视内容；源内容合法性取决于上游，请遵守所在地法律法规，仅用于学习研究。
2. **jar 供应链**：TVBox 配置中的 `spider`/`jar` 是可执行代码。网关原样透传来源 jar，接入客户端前建议核对 jar 来源可信度。
3. **Star 数/仓库活跃度**是调研时点快照，源仓库可能随时被删改（TVBox 生态历史上多次出现仓库 404），网关的容错与多线路因此是必需品而非装饰。
4. **运行时长**：全量站点验活受站点数量与网络影响，Actions 上建议 `max_sites_per_source ≤ 40`，超时设 45 分钟足够。

内容由AI生成

---
AIGC:
  Label: "1"
  ContentProducer: 001191340100MA8QP9WJ5400000
  ProduceID: 4c23213c-16fc-4e38-8bf2-a99d09815760:990de424-c184-4caf-8af1-93ba9f1c1a5f
  ReservedCode1: ""
  ContentPropagator: 001191340100MA8QP9WJ5400000
  PropagateID: 4c23213c-16fc-4e38-8bf2-a99d09815760:990de424-c184-4caf-8af1-93ba9f1c1a5f
  ReservedCode2: ""
---
