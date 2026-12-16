# Changelog

## v0.3.0 — 2026-12-16

### 新特性与性能优化

- **进程内多 Browser 池与错峰轮换**：新增 `RENDER_BROWSER_COUNT`（默认 `2`，实际取 `min(RENDER_BROWSER_COUNT, RENDER_CONCURRENCY)`），单 Pod 内默认 `2×1` 双独立 Chromium 并行渲染，共享全局并发队列与单个 Playwright Node Driver，支持单浏览器独立锁、故障隔离与错峰轮换；相同 800×3000 复杂中文长图在并发 2 下吞吐从 `5.37 RPS` 提升至 **`7.74 RPS`（+44.1%）**，p95 延迟从 `386 ms` 降至 **`271 ms`（-30.0%）**。
- **Opt-in CDP Fast PNG 编码**：新增服务端开关 `RENDER_FAST_PNG`（默认 `false`）与请求级 `options.encoding="fast"`，对整页无裁剪 PNG 通过 Chromium CDP `optimizeForSpeed=true` 加速无损编码（经逐像素 RGBA 解码校验完全一致），在 `2×1` 池下进一步将吞吐推至 **`11.80 RPS`（+119.7%）**、p95 降至 **`184 ms`（-52.4%）**；若加速编码超过单图字节上限自动在共享截图超时内回退标准 PNG。
- **二进制模式默认跳过无效持久化**：新增 `PERSIST_BINARY_IMAGES`（默认 `false`），直接返回图片二进制（`json: false`）时跳过不会返回 ID 的 Redis 与 S3 写入，消除无用对象存储占用与 Redis 缓存驱逐；`json: true` 强持久化语义保持不变。
- **渲染管线与内存优化**：合并 `_capture()` 内的资源等待与尺寸测量为单次 IPC 往返，并修复 `RENDER_JAVASCRIPT_ENABLED=false` 模式下慢图片/慢字体卡死到总超时的问题；复用 `SandboxedEnvironment` 并加入按真实 Python 驻留字节计费的有界模板编译缓存（2 MiB 重复模板渲染从 `130 ms` 降至 **`1.9 ms`**），大模板通过独立线程池 + `complete_before_cancel` 离环执行；中间件请求体读取采用单块零拷贝与帧引用释放，`utf8_byte_length()` 对纯 ASCII 实现零分配 $O(1)$ 校验。
- **Prometheus 可观测性**：适配上游 PR #18，默认关闭（`METRICS_ENABLED=true` 开启，支持 `METRICS_TOKEN` Bearer 鉴权与单并发抓取准入），提供 HTTP、准入拒绝、渲染队列/耗时/像素、浏览器池状态（`t2i_browser_pool_size` / `ready` / `draining`）、Redis/S3 及 Linux cgroup v2 + Chromium 子进程 RSS 监控，详见 [docs/monitoring.md](docs/monitoring.md)。
- **工程脚手架重构**：源码整理为标准 `src/t2i_service/{api,render,storage,observability,core}` 分层包结构，根目录归档至 `deploy/k8s/`、`docs/` 与 `scripts/`，同步更新 Dockerfile（`PYTHONPATH=/app/src` + `uvicorn t2i_service.api:app`）、Compose、CI 与测试。

### 升级说明

- **行为变更**：`PERSIST_BINARY_IMAGES` 默认值为 `false`。若依赖二进制请求顺带归档到 S3 桶，升级时请显式设置 `PERSIST_BINARY_IMAGES=true`。`json: true` 模式仍保证 S3 写入成功后才返回 ID，`/readyz` 仍要求至少一个存储依赖在线。
- **默认浏览器池**：在默认 `RENDER_CONCURRENCY=2` 下，`RENDER_BROWSER_COUNT=2` 会按需拉起第 2 个 Chromium 实例（2 CPU / 3 GiB Pod 实测总峰值 RSS 约 `1.1 GiB`）。若单 Pod 内存上限低于 `2 GiB`，可将 `RENDER_BROWSER_COUNT` 设为 `1`。
- **Fast PNG 权衡**：开启 `RENDER_FAST_PNG=true` 或传 `options.encoding="fast"` 时，无损 PNG 体积约增加 35%，在内网 / 高带宽（> 20 Mbps）下收益显著；含显式 `clip`、非整页截图或 `iframe` 的页面自动回退标准 Playwright 截图以保持几何与动画一致性。
- **入口路径**：容器默认命令已更新为 `uvicorn t2i_service.api:app`（依赖 `PYTHONPATH=/app/src`）。若自定义覆盖了启动命令，请同步更新模块路径或直接使用 `python main.py`。

### 验证

152 项单元、API、并发容错与真实 Chromium 回归测试（含多 Browser 池崩溃隔离、错峰轮换、空闲过期轮换、Fast PNG 逐像素 RGBA 与透明通道比对、JS 开/关双模式慢图片与慢字体超时、模板缓存真实内存淘汰与取消准入保护）。

```sh
pip install -r requirements.txt httpx==0.28.1 pytest==9.0.2
python -m playwright install --with-deps --only-shell chromium
RUN_BROWSER_TESTS=1 python -m pytest tests -q
```

镜像：`ghcr.io/rc-chn/astrbot-t2i-service-distributed:0.3.0`。

## v0.2.0 — 2026-10-03

### 修复与优化

- 在解析 JSON 前限制请求数量和请求体大小；渲染默认并发 2、等待队列 4，避免突发请求无限持有 HTML、浏览器和图片内存。
- 每次渲染创建独立 browser context，异常与取消时可靠清理；浏览器按 100 次渲染或 600 秒轮换，并可在崩溃后恢复。
- 不再依赖 `networkidle`；为页面、字体、图片和截图设置有界等待，修复轮询或挂起资源导致的截图失败。
- S3/Redis 不可用时保持进程存活并自动重试；提供 `/healthz` 和 `/readyz`，区分存活与依赖就绪。
- 在有界请求内完成上传；取消时等待后台存储线程结束再释放槽位。二进制响应无需临时文件。
- 图片下载使用独立的 16 并发预算；Redis 与 S3 读取均受单图字节上限约束。
- 支持 `json: true` 和 `as_json: true`。JSON 返回成功前确认 S3 已接受图片，避免返回无法持久保存的 ID。
- Docker 固定基础镜像和依赖版本，使用非 root 用户、tini 和单 Uvicorn worker。Kubernetes 示例补充资源预算、分散调度和健康探针。
- GitHub Actions 对 Python 3.11/3.13 运行包含真实 Chromium 的回归测试，并为版本 tag 发布 amd64/arm64 镜像。

### 升级说明

- 默认 HTTP JSON 上限 **40 MiB**、HTML/模板输出上限 **32 MiB**，支持内嵌字体和图片；最终图片上限 **16 MiB / 16 MP / 单边 16384 像素**。完整参数见 [资源保护与运维](README_zh-CN.md#渲染资源保护与运维)。
- 超出预算返回 **413**，并发或排队超限返回 **429**，渲染超时返回 **504**；JSON 生成无法写入 S3 时返回 **503**。客户端应对 429/503 按 `Retry-After` 退避。
- 存储故障时直接二进制生成仍可返回图片；JSON 成功语义更严格。应用预算仍需配合容器内存上限，不能完全约束任意网页脚本和外部图片解码。
- 容器现在使用 UID/GID **10001**。挂载自定义 `tmpl` 或其他目录时，确保该用户有相应访问权限。
- 建议每个 Pod 从 requests **250m / 1 GiB**、limits **2 CPU / 3 GiB** 起步，结合实际负载调整。升级既有 Kubernetes 部署时单独更新应用配置，保留既有存储资源与凭据。

### 验证

100 项单元、API 和真实 Chromium 回归覆盖长图与 DPR、约 6.7 MiB 内嵌图片请求、并发限流、超时后恢复、浏览器崩溃恢复、存储取消清理和图片读取边界。

```sh
pip install -r requirements.txt httpx==0.28.1 pytest==9.0.2
python -m playwright install --with-deps --only-shell chromium
RUN_BROWSER_TESTS=1 python -m pytest tests -q
```

镜像：`ghcr.io/rc-chn/astrbot-t2i-service-distributed:0.2.0`。
