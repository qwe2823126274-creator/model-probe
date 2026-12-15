# model-probe

**看清你的程序在调哪些大模型；供应商把哪个模型下架了，第一时间知道。**

[English](README.md)

模型会按计划退役，网关和路由服务有时连通知都没有就把模型撤了。通常要等线上开始报 `404 model_not_found`
才发现。model-probe 在你的程序里加一行就能用：记下代码调用的每个模型，去各家供应商自己的 `/models`
清单核对，你依赖的模型从清单里消失时提醒你，并告诉你要改哪些调用位置。

- **零依赖**：只用标准库。只有你的程序本来就用 `httpx` / `requests` 时才会挂上去。
- **数据不出本机**：不用注册、没有服务端、不回传任何东西，都记在本地一个 SQLite 文件里。
- **出错就放行**：model-probe 自己出问题时，你的请求照常发出，不受影响。

## 上手

```bash
pip install llm-model-probe
```

PyPI 上的包名是 `llm-model-probe`；代码里 `import model_probe`，命令是 `model-probe`。

```python
import model_probe
model_probe.watch()          # 启动时调一次，就这样

# ……原来的 OpenAI / Anthropic / Gemini 代码一行不改……
```

之后在终端里：

```bash
model-probe report
```

输出示例见[英文 README](README.md#quick-start)。还在调已下架的模型时，`report` 的退出码是 **1**，可以放进 CI
或定时任务。

不需要 API key 也能看效果：运行 [`examples/demo.py`](examples/demo.py)，它在本机起一个假的供应商，中途把模型下架，
你能看到警告日志、回调和报告。

## 怎么通知你

你用的模型被下架时，model-probe 一定会在 `model_probe` 这个 logger 上打一条 `WARNING`。想转发到别处（Slack、
值班系统、你自己的告警）就传一个回调：

```python
def on_delisted(event):
    # {"host": "api.openai.com", "model": "gpt-4o-old", "call_sites": ["support.triage:classify"],
    #  "detected_at": 1797306141.9, "trigger": "signal" | "scheduled"}
    alert(f"{event['host']} 下架了 {event['model']}，用在 {event['call_sites']}")

model_probe.watch(on_delisted=on_delisted)
```

回调在后台线程里执行，它抛出的异常只记日志，不会影响你的程序。

## 怎么判断下架

宁可晚报，不能误报。只有确定了才会说「下架」：

1. **记录调用**：所有发往 OpenAI 兼容接口（`/chat/completions`、`/responses`、`/completions`、`/embeddings`）、
   Anthropic（`/v1/messages`）、Gemini（`:generateContent`）的请求，都会记下地址、模型、调用位置（`模块:函数`）和状态码。
2. **基准**：某个供应商第一次出现时，在后台用你程序同样的地址和 key 拉一次它的模型清单。
3. **复查**：之后每天拉一次（`check_interval`）；某次调用返回「模型不存在」类错误时马上再拉一次。限流、额度、
   服务故障都不会触发。
4. **判定**：清单完整、这个模型以前在清单里、现在不在了、你的程序 7 天内调过它，四条都满足才算下架。从来没在清单里
   出现过的模型（别名、写错、路由服务特有的名字）显示为 `not in catalog (alias?)`，不报警。清单分页、被截断、发生
   跳转都算不完整，不做判断。
5. **恢复**：模型重新出现在清单里，且两次看到相隔至少 30 分钟，就关掉这条下架记录。

多个进程（比如 gunicorn、celery 的 worker）可以共用一个库文件，通过它协调：每个供应商在每个周期里只拉一次清单，
同一次下架只报一次。

## 隐私

- API key 不写盘，也不发到任何别的地方，只会照你程序原来的方式发回同一家供应商的 `/models` 接口，全程只在进程内存里。
- 库里存的是：地址、模型名、调用位置、次数、错误信息前 200 字，以及 key 的**指纹**（SHA-256 前 8 字节），
  用来区分不同 key 的调用。不想存指纹就用 `watch(key_fingerprint=False)`。关掉指纹后，库里分不清不同的 key；同一个进程用多个 key 调同一个地址时，不对这个地址做下架判断，因为不同 key 看到的模型清单可能不一样。
- 提示词、回复、请求体一律不存。
- model-probe 额外产生的网络请求只有上面说的 `/models`。

## 参数和命令

参数和命令行用法见[英文 README 的 Options 一节](README.md#options)。设置 `MODEL_PROBE_DISABLED=1` 时 `watch()` 什么都不做，
写测试的时候常用。

## 限制

- 只拦得到通过 `httpx`（以及它的分支 `httpx2`）和 `requests` 发出的 HTTP 调用。OpenAI、Anthropic 的官方 Python SDK
  都基于 httpx，所以都能覆盖；`aiohttp`、gRPC 等其他客户端发出的调用看不到。
- 需要供应商在常规位置（`/v1/models` 或 Gemini 对应的接口）公开模型清单。Azure OpenAI 部署、Bedrock、Vertex AI
  暂不支持。
- 模型已经从清单里撤掉、但调用还能用时，也会显示为下架。这通常正是你想提前知道的，只是还没到出故障的时候。

## 许可证

Apache-2.0
