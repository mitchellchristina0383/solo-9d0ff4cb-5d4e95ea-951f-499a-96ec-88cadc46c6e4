# 航测底图切片调度演示（Flask + Pillow）

上传一张航测底图，由两台**本地模拟执行器**把它切成 256×256 的 PNG 瓦片，
边缘瓦片按实际尺寸裁切。网页可实时查看行列归属与进度、随时调速、模拟单机掉线，
并可随时下载已交付瓦片。

**整图解码只做一次**：上传校验时的那次 Pillow 整图解码产物会成为任务级
`PixelCache` 内存像素缓存，两台执行器裁片、掉线补片、工作偷取重切都复用它，
不再每切一片就重解码整张底图；每个任务在内存中至多保留这一份整图缓存，
切完或换图后等在途执行器取完像素（lease 归零）即释放。切片页实时显示
当前任务的整图解码次数与缓存租约/回收状态。

## 一、运行方式

### Docker Compose（推荐演示方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

环境变量（`docker-compose.yml` 内可改）：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `WORKER_DELAY` | `0.3` | 每片模拟切割耗时（秒），网页上可随时再调（0–2s） |
| `HEARTBEAT_TIMEOUT` | `3` | 心跳超时判死时间（秒），看门狗每 0.5s 巡检 |
| `TILE_DATA_DIR` | `/data` | 原图与瓦片产物目录（容器卷 `tile-data` 持久化） |

### 本地直接运行（无 Docker 时）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python wsgi.py        # http://localhost:8000
```

### 自测

```bash
python -I tests/run_tests.py        # 23 项单元 + 端到端 + HTTP API + 共享缓存测试
```

## 二、页面操作说明

1. **上传底图**：支持 PNG / JPG / TIFF / BMP / WebP（≤64 MiB）。上传后立即建任务并开切。
2. **执行器面板**：
   - 滑块调整每片处理耗时（毫秒），改动即时生效，正在睡眠的执行器会被唤醒套用新速度；
   - 「模拟掉线」/「恢复在线」按钮切换执行器状态；
   - 实时显示队列长度、在切瓦片、已交付、偷取数、被拒收数、心跳年龄。
3. **瓦片网格**：按行（纵向）×列（横向）排布，颜色表示当前归属，绿块为已交付，
   点击绿块随时下载该 PNG；红框标记发生过迟到拒收的瓦片；黄脉冲框表示正在切割。
   任务信息区新增 **「整图解码次数」**（共享缓存方案下当前任务恒为 1 次）与
   **「整图像素缓存」** 状态（模式/像素体积/在裁 lease 数，完成或换图回收后
   显示「已回收」）。
4. **事件日志**：初始分工、工作偷取、掉线回收、重派、验收、拒收、缓存就绪/
   退休/释放均有带时间戳的记录；换图后旧任务在途瓦片的「换图后补验收」与
   旧缓存回收也会出现在日志中。

## 三、实现设计

### 模块结构

```
app/
├── tiler.py        # 纯函数切片：256 网格 + 边缘实际尺寸 + TileSpec 几何
├── image_cache.py  # 任务级整图解码 PixelCache：一次解码、lease 引用计数、退休即回收
├── coordinator.py  # 线程安全协调器：分工/偷取/掉线重派/代次拒收/心跳看门狗/快照/换图归档
├── worker.py       # 模拟执行器线程：领活（绑定任务目录+缓存 lease）→ 睡眠 → 共享缓存裁切 → 写 PNG → 回交
├── web.py          # Flask 应用与全部 JSON API（上传校验即解码并交付缓存）
└── templates/
    └── index.html  # 单页控制台（原生 JS，500ms 轮询 /api/state，显示解码次数与缓存状态）
wsgi.py             # 入口（容器 CMD）
tests/              # 23 项自测（test_all.py 16 项 + test_image_cache.py 7 项）
```

### 调度规则（对应需求逐条落地）

1. **初始按连续瓦片行分工**：`ceil(行数/2)` 个连续整行分给 A，其余给 B；
   单行图片（行数 < 执行器数）退化为按连续列切分。
2. **空闲接手（work stealing）**：执行器自己队列清空后，从在线的另一台队列
   **尾部接手约一半尚未开工**的瓦片（第一张立即开工，其余入本队）。
   正在切割的瓦片不在队列中（`in_flight`），始终留在原执行器手里，不会被偷。
3. **掉线处理**：
   - 网页手动掉线，或看门狗发现心跳超时，都会把该执行器**所有未交付瓦片
     （含在切的那张）标记为 PENDING 并重派**给在线执行器；
   - 每次派发都会提升该瓦片的 **generation（任务代次）** 并更换 owner；
   - 掉线执行器本地仍会把手中那张切完并尝试回交，协调器按
     `owner + generation` 校验，发现不符即**拒收迟到结果**（瓦片文件同步删除，
     页面与日志可见拒收计数）。
4. **恢复在线**：清空离线期间的残留队列后重新参与领活；若当时有 PENDING 瓦片会立即补派。
5. **交付与下载**：验收通过后瓦片状态置 `DELIVERED`、记录交付者与产物路径，
   任何时刻可通过 `/api/tiles/<id>/download` 下载；未交付返回 409，未知瓦片返回 404。
6. **并发模型**：单进程多线程，一把 `RLock` 保护协调器全部状态；
   Flask 内置线程服务器 + 两个 worker 守护线程 + 一个 reaper 守护线程。
   裁切/写盘期间不持有协调器锁；`PixelCache` 自身的锁只保护 lease 计数。
7. **一次整图解码、全任务共享（本次改造核心）**：
   - 上传接口先把文件落盘到 `jobs/<job_id>/source.<ext>`，随后调用
     `PixelCache.decode()`：`Image.open` + `load()` 完成**唯一一次**整图
     解码与可解析性校验，再 `copy()` 出独立像素核心，得到任务级
     `PixelCache`（记录 `decode_count=1`、模式、宽高、未压缩像素字节数），
     随 `load_job(cache=...)` 交给协调器；直接调用 `load_job` 的自测在
     锁外补做同一次解码。
   - 执行器领活时得到 `TaskAssignment(tile_id, generation, spec, job_id,
     job_dir, lease)`：`lease` 在派发时对当前缓存引用 +1。worker 睡眠模拟
     切割耗时后调用 `lease.crop(spec)`；Pillow 的 `crop` 即时把目标区域
     像素复制成**独立瓦片图像**，`crop` 返回后立即 `lease.release()`。
     因此瓦片像素与尺寸和原图对应裁切区域逐字节一致，而随后的 PNG
     压缩写盘不依赖整图缓存、也不持任何全局锁——A 写 PNG 时 B 可同时
     裁片并交付。
   - 掉线补片、工作偷取后的重切都走同一缓存，`decode_count` 不增加；
     自测用 `mock` 统计原图路径的 `Image.open` 调用，全流程恰好 1 次。
   - **回收时机**：任务全部交付时 `_maybe_finish_locked()` 调用
     `cache.retire()`；换图时旧任务瓦片表移入 `archived_jobs`、旧缓存
     `retire()` 并把当前缓存替换为新任务缓存。`retire` 后若 lease 归零
     则立即 `close()` 释放整图像素；若仍有已领任务、正在睡眠/裁切的
     执行器持有 lease，则等其 `crop` 取完像素、`release` 归零后才关闭，
     并在事件日志写入「整图缓存已释放 …（在途裁切租约归零）」。
   - **换图不丢旧瓦片**：输出路径在派发时绑定 `TaskAssignment.job_dir`，
     旧执行器把已取出像素的旧瓦片写到**原任务目录**；`deliver(..., job_id=...)`
     路由到归档任务做同样的 owner+generation 校验，代次匹配则「换图后
     补验收」并保留文件，不污染新任务统计；代次不符（如换图前已掉线
     重派）仍按迟到结果拒收并删除该份产物。空闲执行器下一轮
     `next_task` 直接领取新缓存上的新任务。
   - 每个任务在协调器中只有一个 `_image_cache` 引用；归档任务不持有缓存
     （仅保留 Tile 代次记录），所以任一时刻每个任务至多一份整图像素缓存，
     换图瞬间至多出现「旧缓存 drain + 新缓存」两份且旧份秒级回收。

### HTTP API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| `GET` | `/` | 演示页面 |
| `POST` | `/api/jobs` | multipart 上传图片，建任务并自动分工开切 |
| `GET` | `/api/state` | 全量快照：任务统计（含 `job.decode_count` 与 `job.pixel_cache` 缓存状态）、执行器、逐瓦片行列归属/状态、日志 |
| `POST` | `/api/workers/<id>/speed` | 调速 `{"delay_seconds": 0~2}` |
| `POST` | `/api/workers/<id>/offline` | 模拟掉线（立即重派） |
| `POST` | `/api/workers/<id>/online` | 恢复在线 |
| `GET` | `/api/tiles/<tile_id>/download` | 下载已交付 PNG |
| `GET` | `/healthz` | 健康检查 |

## 四、实测结果

环境 Python 3.11.2 + Flask 3.0.3 + Pillow 10.4.0（与 `requirements.txt` 锁定版本一致，
本地以 uv 建 venv 运行容器同一入口 `python -m wsgi` 验证；`docker-compose.yml` 已通过
YAML 解析与配置核对，本沙箱无 Docker 守护进程，未能实际执行 `docker compose up`，
容器内运行路径与本地一致）。

### 自动化自测：23/23 通过（`python -I tests/run_tests.py`，约 40s）

原有 16 项全部保持通过：

- 切片逻辑：网格行列数、完整瓦片 256×256、边缘瓦片实际尺寸（如 88×256、30×40）、
  裁切框不越界、输出为合法 PNG；
- 初始分工：多行图按连续整行（行 0–2 → A，行 3–4 → B），单行图按连续列；
- 端到端：12 张瓦片全部交付且逐张 PNG 尺寸与网格一致、两台均有产出；
- 工作偷取：A 调至 1.5s/片、B 0.01s/片时，B 产生 5 次偷取、交付 11/12 张；
- 掉线重派 + 迟到拒收：A 在切时手动掉线，其在切瓦片被换主并提升代次，
  A 的迟到交付被拒收（`rejected=1`），B 独立交付全部 16 张；
- 心跳超时：冻结 A 心跳并丢弃其领活请求后，看门狗在超时窗口内判死并重派；
- 掉线恢复：A 恢复在线后重新参与，任务最终完成；
- HTTP API：上传 201、状态轮询、下载 PNG 内容校验、未交付 409、未知瓦片 404、
  非法速度 400、坏文件 400、页面渲染 200。

新增 `tests/test_image_cache.py` 7 项，覆盖本次改造：

1. `test_delivered_tiles_pixel_equal_source_crop`：确定性 RGB 图案（542×296，
   含右/下边缘）全部 6 片交付后，逐片 PNG 解码字节与 `Image.open(原图).crop(box)`
   参考裁切 **逐字节相等**，尺寸一致；
2. `test_decode_once_and_stats`：缓存 `decode_count=1`、模式/尺寸/像素字节数正确；
3. `test_lease_keeps_cache_alive_until_release`：`retire()` 后仍有 lease 时缓存
   不关闭，lease 内仍可裁切，`release()` 后才 `close()`，关闭后 `acquire()` 报错；
4. `test_concurrent_crop_and_save_are_correct`：8 线程屏障并发对 1024×1024 的
   16 个网格反复 `crop + save PNG`，无异常且每张结果像素与参考裁切一致；
5. `test_upload_decode_is_the_single_shared_decode`：真实 Flask test client 上传
   RGB PNG 跑完整任务，`mock` 统计原图路径的 `PIL.Image.open` 调用**恰好 1 次**，
   `/api/state` 的 `job.decode_count` 全程为 1，完成后缓存 `released=true`，
   页面 HTML 含「整图解码次数」与 `decode_count`；
6. `test_redispatch_reuses_same_cache_and_single_decode`：16 片慢速任务中 A 在切时
   掉线，B 补完全部、A 拒收 1 次，全程 `coord._image_cache` 是同一对象、
   `decode_count=1`，完成后缓存回收；
7. `test_switch_recycles_old_cache_and_old_tiles_write_old_dir`：旧任务
   1024×1024（0.5s/片）A 在途时换传 542×296 新图（0.02s/片）：旧缓存立即
   `retired` 并在 8s 内 lease  drain 后 `released`；换图时在切的旧瓦片
   `r0000_c0000.png` 写入**旧任务目录**且像素与旧图裁切一致，归档瓦片代次
   匹配被「换图后补验收」；新任务 `decode_count=1`、6 片全部写入新目录且
   像素来自新图（纯色 (220,80,40)），新目录无旧网格瓦片混入；事件日志含
   旧/新两个任务的缓存释放记录。该用例连续重复运行 3 次均稳定通过。

### 真实 HTTP 三场景实测（独立驱动打运行中的 `python -m wsgi`，31/31 检查通过）

驱动脚本与证据：`/tmp/tile-scripts/verify_live.py`、
`/tmp/tile-evidence/report.json`（本机临时目录；服务以 `TILE_DATA_DIR=/tmp/tile-data`
启动，与 Compose 的 `/data` 卷同构）。

- **并行切片**：1200×900 RGB PNG（5 列×4 行=20 片，0.25s/片），
  2.58s 全部交付；A/B 各 10 张，采样到双方交付时间窗重叠 **2.36s**
  （A 10 / B 10）；轮询期间 `decode_count` 观测集合恒为 `{1}`；
  完成后缓存 `RGB 1200x900 ≈ 3.1 MiB released=true leases=0`；
  下载 `r0000_c0000`(256×256)、`r0003_c0004`(176×132)、
  `r0003_c0000`(256×132) 像素与原图裁切一致。
- **掉线补片**：1024×1024（16 片，0.8s/片），A 在切 `r0000_c0000` 时
  手动掉线；A 迟到结果被拒收 `rejected=1`，B 独立补完全部 **16 片**
  （`delivered=16`），总用时 12.93s；`decode_count` 全程 1（补片复用缓存），
  缓存完成后回收；日志含掉线回收/迟到拒收/该任务缓存释放；已交付瓦片
  下载返回 200 且为合法 PNG。
- **换图缓存回收**：旧任务 1024×1024（0.6s/片）在 A 切 `r0000_c0000` 时
  换传 542×296 橙色新图并把速度调到 0.02s；新任务 0.66s 完成 6 片，
  `decode_count` 恒为 1，轮询到新缓存 `active_leases` 峰值 **2**
  （两台同时从共享缓存裁切）；事件日志按序出现：
  `换图：旧任务 59cec077ef63 … 转入归档，旧整图缓存标记退休…` →
  `换图后补验收：执行器 A/B 写完旧任务 … r0000_c0000 / r0002_c0000 … 保留于原任务目录`
  → `整图缓存已释放：任务 59cec077ef63 的 RGB 1024x1024 像素缓存回收（在途裁切租约归零，decode_count=1）`
  → 新任务缓存就绪/释放。文件系统核对：旧目录 `jobs/59cec077ef63/tiles/`
  保留 2 张在途旧瓦片且像素与旧图裁切一致；新目录 `jobs/b0ca48ce206d/tiles/`
  恰有 6 张 PNG，左上角像素均为 (220,80,40)，无 `r0002/r0003` 旧行混入。
- 页面 `GET /` 200 且包含「整图解码次数」展示位；内联脚本经 `node --check`
  语法校验通过。

## 五、已知限制与余项

1. **执行器为进程内模拟线程**，并非独立容器/机器；掉线是状态标志 + 心跳超时模拟，
   线程本身仍存活（这样才能真实产生"迟到结果被拒收"）。多机部署需把 worker 抽出为
   独立进程并用 HTTP/队列通信，协调器接口已按该边界设计。
2. 单活动任务模型：上传新图会切换当前任务并重置执行器统计；新任务在切片页展示，
   旧任务瓦片表转入内存 `archived_jobs` 仅用于在途交付验收（进程重启后不保留
   调度状态），旧瓦片 PNG 仍按任务 id 持久化在数据卷 `jobs/<job_id>/tiles/`，
   但历史任务暂无列表/下载页（下载路由按当前任务 tile_id 解析，跨任务的
   `r####_c####` 同名 id 不做历史路由）。
3. 解码优化为「每任务整图解码一次 + 单份只读像素缓存共享」，消除了逐片重解码；
   但超大图（数百兆以上 TIFF）仍需一次性把整图未压缩像素放入内存
   （约 W×H×通道 字节，日志/快照可见 `buffer_bytes`），未做分块解码/金字塔；
   超大图建议先转瓦片金字塔或引入 GDAL/rasterio，并可把 `PixelCache` 换成分块
   提供器而不改协调器/worker 边界。
4. Flask 内置服务器面向演示，生产部署可把 `wsgi:app` 交给 gunicorn
   （需 `--threads` 且 workers=1，以保证调度器单实例与共享缓存唯一）。
5. 无鉴权与上传配额（除 64 MiB 大小限制与扩展名校验），仅适用于本地演示网络。
6. 本次交付环境无 Docker 二进制/守护进程（沙箱本身是容器），`docker compose up
   --build` 未在该环境实跑；Compose 配置（含新增 healthcheck）与 Dockerfile
   构建上下文（新增 `.dockerignore` 排除 `.venv/` 等）已静态核对，依赖版本与
   容器 CMD 均在等价 venv 运行中实测通过。在有 Docker 的机器上按第一节命令
   启动即可从 http://localhost:8000 页面复现上述三场景。
