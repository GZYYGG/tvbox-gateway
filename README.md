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

### 端到端预验收（装机前必跑）

```bash
# 模拟客户端加载链路：jar 存活性 (J1/J2) + CMS 分类→详情→播放逐级探测 (S1-S3)
python verify_dist.py

# 产出：dist/verify_report.json（明细） + dist/tvbox-verified.json（仅保留通过项）
# 把 tvbox-verified.json 也一起推上去，客户端可选订阅这个更严格的版本
```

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

## 四、验活标准（L1-L3 + J1 jar 预检）

| 层级 | 检查 | 判定 |
|---|---|---|
| **L1 连通** | HTTP 200 + 响应体非空 | 否则 `dead`，直接剔除 |
| **L2 结构** | JSON 可解析且 `sites`/`list` 数量达阈值；M3U 含 `#EXTM3U` | 否则 `degraded`/`dead` |
| **L3 实播** | CMS 源取 1 条详情，确认能解析出播放地址；直播列表抽 2 条确认是有效 HLS | 通过才标 `ok` |
| **J1 jar** | 聚合后对唯一 jar 读前 8KB 验 ZIP 魔数 `PK\x03\x04` | 死 jar 站点剔除（jar 404 = 客户端必然加载失败） |

> Spider 类源（`type 3`，约 80%）无法用 HTTP 直接验活，但**强依赖 jar**：
> 上游多仓产物里的 `./deps/` 相对 jar 在单文件订阅下必然 404（真实客户端同样失败），
> 所以 J1 预检是 Spider 生态的唯一有效判断依据，默认开启（`--no-jar-probe` 可跳过）。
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

## 八、实测记录

### v1（2026-12-07 上午，9 源，300 站点）

跑通完整流程，暴露并修复 4 个问题：JSONC 注释配置、多仓相对 jar 归一化、仓库内相对直播引用、raw 直连波动。

### v1.1（2026-12-07，加 jar 预检 + 端到端预验收）

v1 产物抽样预验收时发现**唯一 jar 100% 死亡**，深挖出两个结构性问题并修复：

1. **`./deps/` 相对 jar 是上游数据缺陷**：hebijunge 全系列产物（healthy/all/usable）的 jar 大量指向 `./deps/...`，但其仓库根本不存在 `exports/deps/` 目录——这是多仓体系的相对引用被原样导出，单文件订阅下必然 404（真实客户端同样失败）→ 新增 **J1 jar 存活预检**（聚合后对唯一 jar 验 ZIP 魔数，死 jar 站点剔除）；
2. **合并配额垄断**：高权重源（4038 站点）在 300 全局配额下把其它源全部挤出产物 → `merge_sites` 新增**每源配额**（`max_sites_per_source`），保证多源均衡入池。

修复后全量构建 + 端到端预验收：

| 指标 | 结果 |
|---|---|
| 源可用率 | 10 / 10 |
| jar 预检 | 唯一 10：存活 4 / 死亡 6，剔除死 jar 站点 147 |
| 产物站点 | **97**（Spider 16 全挂活 jar + CMS 81） |
| 直播 | **1270** 条 |
| CMS S1-S3 预验收 | 45/81 通过（全链路 12 / 列表可用 23 / XML 10），36 死剔除 |
| 最终预验收版 | **tvbox-verified.json 61 站点**（每个都验过分类/详情/jar） |
| 实测存活 jar | liu673cn/box（Panda/HCCX/Token/app.jar）、gao（jar/pg.jar）、FongMi/CatVodSpider（custom_spider.jar） |
| 确认死亡 | s1.tuoguanyun.cn CDN、中文域名 jar（超时不可达）、hebijunge 全部 `./deps` 相对 jar |

> 站点数从 300 降到 97 是**诚实质量**的代价：剔掉的都是 jar 404 / 接口死的站点，
> 留下的每个都经过了客户端视角的真实加载链路验证。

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
