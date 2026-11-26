# 助餐补贴领取率差值区间比对

Flask + SQLite 网页应用：导入逐户调查 CSV 和同批样本核定的全区合资格户数，补录回访答案，并计算两条街道“领取户数 / 合资格户数”差值在所有相容补全中的精确最小值与最大值。

## 启动

### Docker Compose

```bash
docker compose up --build
```

启动后打开：

- <http://127.0.0.1:8000/>
- 同时映射了 Flask 常用端口：<http://127.0.0.1:5000/>（均转到容器 `8000`）

SQLite 数据库保存在 Compose 命名卷 `subsidy-data` 的 `/data/subsidy.db`。若本机 `5000` 端口被占用，可删除 `compose.yaml` 中的 `"5000:8000"` 映射。

### 本地直接运行

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python wsgi.py        # 等价入口：python app.py
# 或：gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 8 wsgi:app
```

也可指定数据库位置：

```bash
DATABASE_PATH=/path/to/subsidy.db python wsgi.py
```

## 网页操作

1. 首页选择逐户 CSV，填写“全区核定合资格户数”，点击“导入并整批校验”。
2. 没有数据时可点击“一键载入库内样例”。样例为 3 条街道、16 户，核定数 8。
3. 进入“逐户数据/回访”，文本框已放好演示批次，可直接“整批提交回访”；再次提交会显示新补 0 项、相同答案未增计。
4. 进入“街道比较”，选择第一条街道（被减数）和第二条街道（减数）。页面允许**连续换选并连续提交**：每个浏览器标签页持有稳定的 `tab_id` 和单调递增的提交序号 `seq`，结果区只渲染本标签页**最后一次**提交的结果，旧响应即使晚到也会被前端丢弃；无 JavaScript 时表单仍以普通 GET 整页刷新方式工作。
5. 若所选街道存在合资格分母为 0 的补全，页面会显示警告；边界只使用两个分母均为正的补全。若不存在这样的补全，页面明确提示“不报差值”。

CSV 表头支持：

```csv
户号,街道,是否有资格,是否领取
H001,人民路街道,是,是
H002,人民路街道,是,否
H003,人民路街道,是,
H004,人民路街道,,否
```

也支持 `household_id,street,eligible,received`、`yes/no`、`true/false`、`1/0`、中文“是/否”和 UTF-8/GB18030 编码。后两项留空表示未知。领取为“是”的家庭在任何补全中都必有资格；资格为“否”却领取为“是”会被视为冲突。

## 主要 HTTP/JSON 接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查 |
| `POST /import` / `POST /api/import` | multipart 上传 `file` 与 `district_total`，或 JSON 提供 `csv`、`district_total` |
| `POST /api/sample/load` | 载入库内样例 |
| `GET /sample/csv` | 下载样例 CSV |
| `GET /households` / `GET /api/households` | 逐户页面/JSON |
| `POST /callbacks` / `POST /api/callbacks/batch` | 成批回访；支持 JSON、CSV 文本、表单数组 |
| `POST /api/households/<户号>/callback` | 单户补空的便捷接口 |
| `GET|POST /compare`、`/api/compare`、`/api/bounds` | 比较街道，参数 `street1`、`street2`；可选 `tab_id` + 正整数 `seq` 参与同标签页取消语义 |
| `GET /api/state` | 当前版本、核定数、户数和相容性状态 |

回访 JSON 示例：

```bash
curl -X POST http://127.0.0.1:8000/api/callbacks \
  -H 'Content-Type: application/json' \
  -d '{
    "answers": [
      {"household_id":"H004","eligible":"是"},
      {"household_id":"H005","eligible":"否"},
      {"household_id":"H102","eligible":"是","received":"是"}
    ]
  }'
```

比较示例：

```bash
curl 'http://127.0.0.1:8000/api/compare?street1=人民路街道&street2=建设路街道'
```

返回中的 `min`、`max` 含精确分数、小数和百分比；顶层也有 `min_value`、`max_value`、`minimum`、`maximum` 等便捷字段。`revision` 是本次快照使用的生效数据版本。

## 区间算法：不逐户枚举组合

同一街道中答案形态相同的户先聚合成 7 个计数：

- `a`：已知领取；必为合资格。
- `b`：已知合资格、未领取。
- `d`：已知合资格、领取项空。
- `f`：资格项空、已知未领取。
- `g`：两项皆空。
- `x`：已知不合资格。

因此：

- 最少合资格数 `p = a+b+d`
- 最多合资格数 `u = p+f+g`
- 固定分母 `e` 时，最少领取数为 `a`
- 固定分母 `e` 时，最多领取数为  
  `a+d+min(e-p,g)`

全区核定数 `T` 通过“其他街道还能吸收多少合资格户”耦合两个所选分母，而不是把两条街道分别取最好情况。对第一条街道的每个可行整数分母，第二条街道的最大领取率在其峰值点或可行区间端点取得，可用 `Fraction` 精确比较。复杂度为聚合 `O(户数)` 加 `O(第一条街道可行分母数)`，没有 `2^漏答数` 的逐户组合枚举。随机小数据集已用 `itertools.product` 穷举全部补全交叉验证。

## 事务、并发与快照

- 导入和成批回访都先完整解析、合并、校验，再写入；任何冲突都会回滚整批，旧数据保持可查。
- 回访使用 SQLite `BEGIN IMMEDIATE` 写事务，并在取得写锁后重新读取所有已生效答案，再把“本批答案 + 已生效答案 + 全区核定数”合并核对。
- 相同答案重复提交是幂等 no-op：`newly_filled` 为 `0`，`unchanged_answers` 计数增加，数据不会重复。
- 比较开始时在一个只读事务中读取 `revision`、核定数和各街道聚合数，随后立即提交/关闭事务，在数据库连接外计算。因此一次比较不会混用两个版本，计算期间也不阻挡合法回访写入。SQLite 启用 WAL 和 `busy_timeout`。
- Compose 使用单 Gunicorn worker、多线程，配合 SQLite 写事务串行化并发回填。

## 连续换选与请求取消

比较页面向“换一条街道再算一次”的连续操作，取消语义按**浏览器标签页**隔离：

- 每个标签页在 `sessionStorage` 中保存一个稳定 `tab_id`，每次提交把本标签页的 `seq` 加一；请求以 `tab_id` + `seq` 标识。
- 服务端进程内的 `ComparisonRegistry` 记住每个 `tab_id` 见过的**最大序号**（不随请求完成而清除，空闲标签页按 TTL 清理）：
  - 新序号到达时，若同标签页有正在求界的旧请求，旧请求的取消事件被置位；分母搜索在每个可行分母的检查点协作式抛出 `BoundsCancelled`，**不返回任何部分上下界**，HTTP 回答 `409`（JSON 体 `superseded: true, late: false`）。
  - 先提交却后到的旧请求（序号不大于已见最大序号）在求界开始前就被拒绝，直接跳过计算，回答 `409`（`late: true`）；它不会触发、也无法取消已经在跑或已完成的新比较。
  - 不同 `tab_id` 的请求序号空间互相独立，**互不取消**，可以并行各自算完。
- 前端只渲染本标签页最大 `seq` 的响应；乱序到达的旧响应在浏览器侧也会被丢弃。地址栏通过 `history.replaceState` 同步为可分享的比较链接。
- 不带 `tab_id`/`seq` 的调用（含原有 JSON 客户端、curl 示例）行为与字段完全不变；只带 `seq` 不带 `tab_id` 时序号被忽略，避免退化成全局取消域。
- 每次比较仍先读取本次请求自己的生效快照，回访照常入库并提升 `revision`；被取消的只是 CPU 求界，数据库读写与回访事务不受影响。
- 取消注册表是进程内对象，因此部署必须保持 **单 Gunicorn worker + 多线程**（见 `Dockerfile` 注释）；多 worker 横向扩容不在当前单机部署范围内。
- 网页自身的 `fetch` 带 `X-Compare-Fragment: 1` 头，服务端只返回结果区 HTML 片段（`_compare_result.html`）；同一模板也用于无 JS 的整页渲染，两条路径共用一份展示逻辑。

## 自测结果

交付前在隔离前缀 `/tmp/msb-root` 安装 `Flask 3.1.3`、`gunicorn 27.0.1`（系统 Python 3.11，经 `PYTHONPATH` 引入），并执行：

```bash
PYTHON=python3 PYTHONPATH=/tmp/msb-root/lib/python3.11/site-packages scripts/self_check.sh
```

结果：

```text
Ran 23 tests ...

OK
```

覆盖：

- 样例的精确边界：人民路街道 − 建设路街道为 `-7/15` 到 `4/5`（`-46.67%` 到 `80.00%`）。
- 400 组随机数据与穷举所有逐户补全结果一致，包括分母为零判断。
- 网页首页、样例载入、比较页、零分母警告、无正分母时不报差值。
- 回访 CSV/JSON、同答重报不增计。
- 冲突回访和不相容导入整批回滚，原数据版本和户数不变。
- 批次中一条冲突时，同批另一条合法修改也不部分入库。
- 15 轮双线程并发冲突回填：每轮恰好一个批次提交、另一个因全区核定数冲突退回，库内恰好 1 户新增合资格。
- 取消注册表：新序号置位旧请求事件；后到旧请求在新请求**完成之后**仍被拒绝（最大序号保留）；不同标签页互不取消。
- 求界取消：事件预置时循环立即抛 `BoundsCancelled`；15 万分母迭代的长搜索在 150ms 定时器处中断，不产生部分结果；未置位事件时结果与原算法逐值一致。
- HTTP 交错：60 万户（每街 30 万全空）数据集上，旧请求在途求界时同标签页新请求到达——新请求 `200` 且带完整上下界，旧请求 `409 superseded/late=false` 且响应体无任何 `min/max` 字段；另一标签页请求并行 `200` 完成。
- 旧 JSON 接口（不带 `tab_id`/`seq`）响应字段与状态码保持不变；`seq` 非整数/非正数返回 `400`。
- 每次比较读取各自快照：两次比较之间提交合法回访，第二次比较的 `revision` 随入库递增。
- 浏览器端：抽取比较页内联 JS 通过 `node --check`；最小 DOM/fetch 模拟验证三次连续提交序号为 1/2/3 且只渲染第 3 次结果、乱序旧响应被丢弃、空街道不发请求。
- Gunicorn（`--workers 1 --threads 8`，即 Compose 同一启动命令）实测：样例载入、片段接口、409 取代、多标签页隔离、POST 表单/JSON 体传参、回访入库均通过。

## 未完成项与限制

- 当前沙箱没有 `docker` / `docker compose` 可执行文件（也无 docker socket），因此未能实际执行镜像构建和 `docker compose up`；已用 PyYAML 解析校验两个 Compose 文件（内容一致、端口/健康检查/命名卷完好），并用 Compose 中同一条 Gunicorn 命令直接启动服务完成了全部 HTTP 端到端验证。
- 沙箱内没有真实浏览器/无头浏览器，网页交互是用 `node --check` 与最小 DOM/fetch 模拟验证的；真实浏览器中的点击换选效果未做人工目视确认。
- 取消注册表为进程内结构，强依赖单 worker 多线程部署；若日后改为多 worker，需要改为共享存储（如 Redis）实现跨进程的序号/取消协调，当前未实现。
- 未做登录鉴权、操作审计页面和大表分页；当前面向可信民政内网数据员的单机/单卷部署。
- 比较请求是同步返回的精确快速计算，没有单独做“进度条/历史比较任务”页面；一致性通过版本化只读快照保证。
