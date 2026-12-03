# 扫描册页缩略样张核对工具（Flask + Pillow）

排版员拿到多册扫描稿后，用本工具把**两批 ZIP** 同时提交到网页：每批 ZIP 内按册
分成若干**子 ZIP**，子 ZIP 内是 PNG 扫描页。后端读完子包即派发缩图任务，全部
缩图齐备后按**册名 → 页名（自然排序）**排成一张 PNG 样张，供下载核对页序。

- 网页可一次提交两个批次（`批次 A` / `批次 B`，也可只交一批），也支持两个标签页
  各自并发提交；
- **展开与渲染共用两个工位**：一个固定 2 线程的任务池同时承担外层/子 ZIP 解压、
  PNG 解码缩图、样张合成、**坏页补传的缩图与重新合成**；同一批的多页缩图最多两路
  并行，两批同时派出的任务在同一队列里公平调度、全部跑完（并发测试与线上峰值
  `peak_active=2` 验证）；
- 编排采用“每批一个编排线程 + 一个补传编排线程 + 工位池叶子任务”的结构，编排线程
  不占工位，工位任务之间不互相等待，不存在池内死锁；
- **坏页补传**：一页解码失败时该批进入“待补传”（不再是终态失败），排版员可在卡片里
  按 **册名 + 页名** 补传 PNG，坏页全部补齐后**用原批次号、原下载链接**出样张：
  - 原先成功的缩图**直接沿用**，只有补传页重新解码（补传缩图写入与坏页相同的固定
    路径，覆盖旧文件）；
  - 同一页发布样张前可**反复补传**，只认**最后受理**的文件；较早受理、较晚才跑完的
    渲染结果按纪元号（epoch）一律作废，已发布样张不会被陈旧结果覆盖；
  - **不同页可同时处理**（两工位并行）；补传的坏 PNG 会回传失败原因，可继续补传；
  - 所有坏页最后受理的文件都成功出缩图后才自动合成样张；**合成期间再受理补传，正在
    合成的样张立即作废**（删除文件、下载链接暂返 409），等新缩图齐备后重新出图；
  - 网页逐页显示补传进度（等待补传/已受理排队/缩图中/成功/失败）与失败原因；
- 页面每秒轮询各批状态：阶段、册/页计数与进度条、每册展开与缩图进度、坏页补传面板、
  事件日志、工位占用（`active/2`）；完成后可在页内预览样张或下载
  `{批次名}_缩略样张.png`；
- 支持中文册名/页名（自然排序认识 `page_2 < page_10` 与 `第一册 < 第二册 < 第十册`），
  Docker 镜像内置 `fonts-noto-cjk`；本地可用环境变量 `PROOFSHEET_FONT` 指定中文字体；
- 提供 `Dockerfile` 与 `docker-compose.yml`，一条命令启动。

## 目录结构

```
app/
  __init__.py
  pool.py          # StationPool：两个共用工位的任务队列
  imaging.py       # 安全解包(zip-slip 防护)、自然排序、缩图、样张几何与绘制、字体
  jobs.py          # Job 状态 + JobManager 批次编排与坏页补传编排（每批两个后台线程）
  server.py        # Flask 路由 / API / 应用工厂（gunicorn 入口 app.server:app）
  templates/index.html
  static/styles.css
  static/app.js    # 原生 JS：提交、拖拽、轮询、卡片、逐页补传面板、样张灯箱
tests/
  fixtures.py      # 现场绘制扫描页并打包出 batch_a/b/bad/bad2/notazip 夹具
  test_pipeline.py # 排序、工位并行、两批并发、失败隔离（待补传）、像素级页序核对
  test_repair.py   # 补传全流程：沿用、并发、纪元作废、合成换页、错误码
  test_http.py     # Flask test_client：两批同表单、并发 POST、轮询、补传、下载、错误码
Dockerfile
docker-compose.yml
requirements.txt
```

运行期数据（上传 ZIP、解压中间产物、缩图、**逐纪元补传 PNG**、样张）默认在
`./data/<job_id>/`；其中 `repairs/<册>_<页>/epoch_N.png` 保留每次受理的补传文件，
`thumbs/<册>_<页>.jpg` 是当前生效缩图（好页沿用、坏页被补传结果覆盖）。
Compose 把 `./data` 挂载进容器 `/app/data`。

## 输入格式

```
批次A.zip （网页“批次 A”）
├── 第一册.zip
│   ├── 001.png
│   ├── 002.png
│   └── ...
├── 第二册.zip
│   └── ...
批次B.zip （网页“批次 B”，结构相同）
```

- 外层 ZIP 中递归发现 `*.zip` 作为册级子包，册名取子 ZIP 文件名（重名自动加序号）；
- 子 ZIP 内递归收集 `.png`（大小写不敏感），页名取相对路径；按自然键排序；
- 兼容写法：外层 ZIP 内没有子 ZIP、直接含 PNG 时，整批按一册处理；
- 所有解压都做 zip-slip 路径校验，拒绝绝对路径与 `..` 越界成员。

## 本地运行

需要 Python 3.11+ 与 Pillow/Flask（见 `requirements.txt`）。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 可选：指定中文字体（无 Noto CJK 时）
export PROOFSHEET_FONT=/path/to/NotoSansCJK-Regular.ttc
python -m app.server        # 默认 0.0.0.0:8000，threaded
# 打开 http://localhost:8000
```

生产方式也可用 gunicorn（与 Docker 一致）：

```bash
gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 \
  --timeout 600 app.server:app
```

> 任务状态保存在单进程内存中（后台线程），因此 gunicorn 必须是 **1 个 worker**
> （已在 Dockerfile/Compose 中固定）；多 worker 会导致轮询看不到其它进程的任务。
> 上传大小默认上限 2GB，可用 `MAX_UPLOAD_BYTES` 调整。

## Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 数据与样张落在宿主机 ./data/
docker compose logs -f
docker compose down
```

镜像基于 `python:3.11-slim-bookworm`，安装 `fonts-noto-cjk` 与
`fonts-dejavu-core`，用 gunicorn（1 worker + 8 线程）启动，自带
`/api/health` 健康检查。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/` | 上传与进度页面 |
| `POST` | `/api/batches` | `multipart/form-data`，字段 `batch_a`、`batch_b`（均可选，至少一个）；返回各槽位 `{id,name,slot}` |
| `GET` | `/api/jobs` | 全部批次状态（前端轮询） |
| `GET` | `/api/jobs/<id>` | 单批状态：阶段、计数、册列表、失败页、**逐页补传状态 `repairs`**、事件、`sheet_url` |
| `POST` | `/api/jobs/<id>/repairs` | 按册/页补传坏页：字段 `volume`、`page`、`png`（.png）；返回 202 与更新后的补传记录 |
| `GET` | `/api/jobs/<id>/sheet` | 预览样张 PNG；加 `?dl=1` 为附件下载（文件名含中文）。待补传/合成中返回 409，**链接本身始终不变** |
| `GET` | `/api/health` | `{ok, stations, active, queued, peak_active}` |

批次状态：`processing`（`stage` 为 checking / expanding_batch /
expanding_volumes / rendering / composing）→ 成功直接 `done`；出现坏页则
→ `repair`（`stage` 为 repair_waiting / repair_rendering / repair_composing），
补传齐备后 → `done`；只有结构性错误（非法 ZIP、子包损坏、整批无 PNG 等）才是
不可补传的 `failed`。补传页状态：`waiting`（等待补传）/ `queued`（已受理排队）/
`rendering`（出缩图中）/ `done` / `failed`（带错误原因，可再次补传）。

补传接口的错误码：缺字段或非 PNG → `400`；批次不存在或册/页不在失败页清单 →
`404`；批次仍在初次处理、已发布样张或结构性失败 → `409`。

## 自测

```bash
python -m unittest discover -t . -s tests -v
```

`tests/fixtures.py` 会用 Pillow 现场绘制带主色块的扫描页并打包（不依赖任何外部
下载数据）；其中 `batch_a.zip` 的页名故意逆序写入，用于验证排序来自页名而非
ZIP 顺序；`batch_bad.zip` 的 `坏册/broken.png` 与 `batch_bad2.zip` 两册各一个
截断 PNG，用于触发解码失败与补传/并发/合成换页测试。

### 本次实际执行过的验证（开发环境 Python 3.11 / Flask 3.0.3 / Pillow 10.4.0）

1. `python -m compileall app tests` 通过；`node --check app/static/app.js` 通过。
2. 全量 unittest **22 项全部通过**：
   - 自然排序：`page_1 < page_2 < page_10 < page_100`；中文册名
     `第一册 < 第二册 < 第三册 < 第十册 < 第十一册`；带子目录页名排序；
   - 工位池屏障测试：2 个任务在 2 工位上真正并行（单工位会死锁超时），
     且 6 个短任务全部完成、并发峰值 ≤ 2；
   - 流水线集成：两批同时提交均 `done`；**按样张格子中心像素逐格比对预期主色**，
     证明样张上的册/页顺序与自然排序一致（不只看状态）；
   - 坏批进入 `repair`（不再是终态失败）：`坏册/broken.png` 报
     `OSError: image file is truncated`，逐页补传记录初始为 `waiting`、
     `sheet_path` 不存在；并发的好批正常出样张；
   - **补传专项（`test_repair.py`，8 项）**：好 PNG 补传后用原批次号/原链接出样张；
     坏 PNG 回传原因且可重试；双坏页在两工位并行（实测峰值=2）；同页两次补传时
     “早受理晚完成”的陈旧纪元结果作废、已发布样张不被覆盖；**合成期间受理补传
     （同页与另一页两种场景）在途样张作废并重新合成**，未改页的缩图沿用不重渲染；
     好页缩图 mtime 不变（直接沿用）；非 PNG/未知页/发布后补传等错误码；
   - 非法 ZIP、空提交、错误扩展名、404、样张 409 等错误路径；
   - Flask test_client：一个 multipart 请求带两批、轮询、补传受理 202、下载 PNG
     魔数与 `Content-Disposition`、坏/好批次隔离、补传全链路 HTTP 状态。
3. 用 **gunicorn（与 Dockerfile 相同的入口和参数，1 worker + 8 threads）** 实启
   服务，真实 HTTP 端到端（独立驱动脚本，8 项断言）全部通过：
   - 坏批 → 待补传（原下载链接返 409 但保持不变）→ 坏 PNG 补传失败并回传原因 →
     好 PNG 补传成功 → 原 `/api/jobs/<id>/sheet` 链接下载到完整 PNG（90KB），
     `Content-Disposition` 解码后为 `batch_bad_缩略样张.png`；发布后再补传返 409；
   - 双坏页两线程并发补传均成功出样张；`/api/health` 的 `peak_active=2`；
   - 人工查看样张：补传页已替换坏页且按自然排序落位，好页沿用、版面完整
     （沙箱无 CJK 字体时中文呈豆腐块，Docker 镜像内置 Noto CJK，不受影响）。
4. 前端 DOM 冒烟（jsdom 加载真实 `index.html` + `app.js`，fetch 指向运行中的
   gunicorn）：坏批卡片渲染逐页补传行（册/页名、`等待补传` 徽标、初次失败原因、
   可用控件）→ 提交补传返回 202 → 轮询后徽标流转为`补传成功`、卡片变 `done`、
   补传面板收起且控件禁用、样张 `<img>` 挂载到原下载链接。过程中发现并修复了
   两个真实前端缺陷：卡片状态类名缺少 `status-` 前缀导致 CSS 状态色不生效；
   出样张后补传行徽标不再刷新。

## 尚未完成 / 已知限制

- **本沙箱没有 Docker / docker compose 可执行文件**，因此 `docker compose
  up --build` 与镜像构建未在本机实际跑过；Dockerfile/Compose 按 Debian +
  python:3.11-slim 编写，应用入口已用同款 gunicorn 命令在本机验证，但镜像内
  `apt-get install fonts-noto-cjk` 与 pip 构建需在有 Docker 的环境首次执行确认。
- 环境中没有 Chromium/Playwright，未做真实浏览器点击与截图；前端经过
  `node --check`、jsdom DOM 冒烟和 API 端到端验证，但拖拽上传、灯箱等交互
  未在真实浏览器中人工点过。
- 任务状态保存在进程内存：容器重启后历史批次卡片不保留（`./data` 里的文件仍在，
  但没有持久化状态索引）；当前为单进程设计，不支持多 worker/多副本。
- 按需求只处理子 ZIP 内的 **PNG** 页；其它格式（JPEG/TIFF 等）会被忽略，
  不会出现在样张中。
- 未做鉴权与多用户隔离，定位为内网排版工位工具；上传体积上限默认为 2GB。
