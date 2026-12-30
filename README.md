# local-llm-ondemand

本地 OpenAI 兼容代理，按需启动 Basalt、Strata、llama.cpp、vLLM 等推理服务。使用 Python 3.10+ 标准库，运行服务和查看面板均无需安装第三方包。列出模型、查看模型详情和刷新面板都不会启动推理进程。

## 启动

在项目根目录执行。以下两种启动方式任选其一。

```bash
# Linux / macOS，启用自动发现
PYTHONPATH=src python -m local_llm_ondemand.cli --host 127.0.0.1 --port 8099

# 仅使用自定义配置，先参考 backends.example.json 创建 backends.json
PYTHONPATH=src python -m local_llm_ondemand.cli --config backends.json --no-auto-discover
```

Windows PowerShell 可这样启动。

```powershell
$env:PYTHONPATH = "src"
python -m local_llm_ondemand.cli --host 127.0.0.1 --port 8099
```

安装包后也可用 `local-llm-ondemand` 命令。将客户端的 Base URL 设置为 `http://127.0.0.1:8099/v1`，模型名填写主 ID 或别名。未启用代理鉴权时，若客户端强制要求 API Key，可填写无敏感信息的占位字符串。此模式下客户端的 Authorization 头会透传给上游。

## 面板与后端生命周期

在浏览器中打开 [模型控制台](http://127.0.0.1:8099/)。页面每 5 秒读取一次状态，每秒更新空闲回收倒计时。页面内嵌在服务中，无需前端构建或联网加载资源。

- **预热** 会等待后端健康检查通过。并发请求同一冷模型时共享一次启动。预热计入启动耗时，不增加推理请求数。
- **立即卸载** 只停止选中的空闲托管进程。启动或请求处理期间禁止卸载。多个模型共用一个后端时，卸载会同时释放这些模型。
- **重载配置** 重新读取启动时指定的文件并按原选项执行自动发现。配置解析或路由校验失败时保留旧路由。仅改别名或上游模型名时可以复用已有进程。移除或替换的后端会在已接收的请求结束后停止。旧进程释放前，冲突请求会收到 503，可稍后重试。
- 默认使用独占显存模式。切换时先停止空闲的旧后端。旧后端忙时，新后端的启动请求返回 503。使用 `--allow-concurrent-backends` 可允许多个托管后端同时运行。
- 空闲超过 `--idle-timeout` 秒后自动回收，默认 300 秒，设为 0 可关闭。倒计时归零后由后台定期检查执行回收。
- 已由用户启动且健康的服务会直接复用，不出现在托管进程列表中，代理不会停止它。使用 `--no-autostart` 可禁止代理启动新进程。

## 配置与模型路由

将 [backends.example.json](./backends.example.json) 复制为 `backends.json` 并修改模型文件、命令和端口。以下配置只连接一个已在运行的服务。需要按需启动时，按示例补充 `command` 数组。

```json
{
  "backends": [
    {
      "model_id": "example-local-model",
      "aliases": ["local"],
      "upstream_model": "model.gguf",
      "base_url": "http://127.0.0.1:8081/v1",
      "startup_timeout_sec": 180
    }
  ]
}
```

`aliases` 是可选的短名称列表，不能与其他模型的主 ID 或别名冲突。请求中的 `model` 会被改写为 `upstream_model`，省略此配置时使用主 ID。只有一个模型时，推理请求可以省略 `model`。列表按主 ID 展示。相同 `backend_key` 的模型共享进程和统计，默认键由提供商和服务地址组成。

默认合并自定义配置与自动发现的结果，同名时优先采用自定义配置。可使用下列环境变量指定发现位置。

| 后端 | 环境变量 |
| --- | --- |
| Basalt | `ONDEMAND_BASALT_CONFIG`、`ONDEMAND_BASALT_EXE`、`ONDEMAND_BASALT_URL` |
| Strata | `ONDEMAND_STRATA_CONFIG`、`ONDEMAND_STRATA_DIR`、`ONDEMAND_STRATA_URL` |

兼容旧的 `NONOKA_BASALT_*` 和 `NONOKA_STRATA_*` 名称。配置文件可以指定可执行命令，请仅使用可信的本地配置。

## 可选鉴权与跨域

默认绑定回环地址，鉴权与跨域均关闭。若需鉴权，由启动环境安全注入专用变量，参数只填写变量名。下面的示例假设环境已提供 `ONDEMAND_PROXY_KEY`。

```bash
PYTHONPATH=src python -m local_llm_ondemand.cli --config backends.json --api-key-env ONDEMAND_PROXY_KEY
```

- 缺失、空值、含空格或不可见字符及非 ASCII 值都会使启动失败。密钥从启动环境读取一次。轮换时请重新注入并重启代理。
- 客户端通过 Authorization 请求头发送 Bearer 凭据。所有数据、推理和管理接口均受保护，包括 `/health`。鉴权失败返回 401。只有静态页面 `GET /` 和 `OPTIONS` 预检免鉴权。
- 面板提示输入密钥时，只填写密钥本身。页面仅在内存中使用它，锁定或刷新后需要重新输入。代理移除专用环境变量，不将该凭据随请求或环境传给托管后端。请勿将密钥放入命令行、文件、URL、日志或版本库。
- 仅在需要其他站点的浏览器客户端访问时加 `--cors`，它允许任意来源跨域访问，包括管理接口。同源面板无需启用。跨域限制不能替代鉴权。建议保持回环绑定，跨主机使用时启用鉴权并通过可信的 HTTPS 入口访问。

## HTTP 接口

| 请求 | 行为 |
| --- | --- |
| `GET /` | 内嵌状态面板 |
| `GET /health`、`GET /admin/status` | 获取模型、运行中进程和后端统计 |
| `GET /v1/models`、`GET /models` | 列出已发现模型 |
| `GET /v1/models/<id>` | 按主 ID 或别名查询，特殊字符应做 URL 编码，未知模型返回 404 |
| `POST /v1/chat/completions`、`/v1/completions`、`/v1/responses`、`/v1/embeddings` | 转发 JSON 请求和普通或 SSE 响应 |
| `POST /admin/preload` | 提交 `{"model":"local"}`，返回主 ID 和后端键。缺少模型返回 400，未知模型返回 404，启动不可用返回 503 |
| `POST /admin/unload` | 提交包含 `backend_key` 的 JSON 对象定向卸载，空请求体或 `{}` 会卸载所有空闲托管后端。返回 `stopped` 列表 |
| `POST /admin/reload` | 从服务端重新读取配置，返回当前模型 ID 列表。无需上传配置 |
| `OPTIONS` | 返回 204，启用 `--cors` 时附带跨域许可头 |

状态中的 `managed_processes` 提供 PID、存活状态和空闲秒数。`backend_stats` 按后端键记录 `in_flight`（含等待启动的任务）、`request_count`（累计路由的推理请求，包含失败和中断）、`last_startup_sec`、`last_error` 和 `log_path`。统计在进程卸载后保留到代理退出。外部服务没有代理记录的启动耗时和日志路径。

## 验证

在项目根目录运行。测试使用本地回环端口和临时 Python 模拟后端，无需 GPU、模型文件或实际密钥。

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
python -m py_compile src/local_llm_ondemand/*.py tests/*.py
```
