# 「流式语音识别」拖动进度条后卡死 —— 根因分析与修复报告

> **日期**：2026-12-02
> **卡片**：`qwen3-asr`（插件仓 `wdnapps-audio-chat`）
> **涉及文件**：
> `wdnapps_audio_chat/cards/qwen3_asr/service.py`、
> `wdnapps_audio_chat/cards/qwen3_asr/static/app.js`
> **回归脚本**（宿主仓 `wdnwebui`）：
> `scripts/verify_asr_seek_restart.py`（新增）、
> `scripts/probe_asr_seek_chain.py`（新增）、
> `scripts/probe_asr_video_decode.py`（新增）、
> `scripts/repro_asr_seek_wedge2.py`（新增）

---

## 1. 现象（用户报告）

「流式语音识别」卡 ⇒ 选「含音轨的视频」⇒ 勾选「实时翻译」⇒ 点「开始识别」
⇒ 过了一会儿，**来回前后拖动进度条** ⇒

| 现象 | 表现 |
|---|---|
| **状态一直亮着** | 页头一直显示「识别中 · 第 N 轮」，永远不结束 |
| **视频也不播放** | 画面不动，但**也不是「暂停」**（没有暂停态） |
| **也不翻译** | 字幕上没有译文，识别也不再往前走 |

---

## 2. 根因

### 2.1 一句话

> **「拖动进度条 → 重开识别」= 「停掉旧的那一轮 + 立刻开新的一轮」；
> 而「取消」标志是**整个管理器共用一个**的布尔量 ⇒ 新的一轮把它重置成
> `False` ⇒ 旧的那一轮被「复活」⇒ 它的 worker 线程永不退出、一直占着
> RPC 锁 ⇒ 新的一轮**一条轮次都产不出来**。**

### 2.2 逐步展开

原来的代码（`service.py`）：

```python
# 管理器上的一个全局布尔量
self._cancel = False

def stop(self, reason="user"):
    ...
    self._cancel = True            # ← ① 停：置位
    self._set_state(self.STATE_STOPPED)

def transcribe_stream(self, ...):
    ...
    self._cancel = False           # ← ② 重开：重置（！）← 根因
    self._set_state(self.STATE_RUNNING)
```

worker 线程里读这个标志：

```python
for chunk in chunk_factory():
    if self._cancel:               # ← ③ 读的是**全局**那个
        cancelled = True
        break
```

于是「拖动」的完整链条是：

1. 前端发 `POST /stop?reason=internal` ⇒ `_cancel = True`；
2. 前端紧接着发 `POST /transcribe` ⇒ **`_cancel = False`（被重置了）**；
3. 旧 worker 线程此刻**不在 RPC 里**（在解码下一块音频 —— 大文件解码很慢，
   这个窗口很宽）⇒ 它下一轮循环读到 `_cancel == False` ⇒ **它不退出**；
4. 旧线程**继续跑**，还占着 `_ASR_RPC_LOCK`（文件路径与实时路径共用的
   进程级互斥）⇒ **新的一轮堵在锁上，一条轮次都产不出来**；
5. 后端状态却是 `running`（新的一轮把它置成了 running）⇒
   **页面状态灯永远亮着**。

### 2.3 三条现象分别对应什么

| 现象 | 机制 |
|---|---|
| **状态一直亮着** | 新请求 `_state = RUNNING`，但它的线程堵在锁上 ⇒ 永远没有新轮次 ⇒ 状态灯不变 |
| **也不翻译** | 行级译文由**前端按字幕行**驱动 ⇒ 没有新轮次 ⇒ 没有新行 ⇒ 没有译文；且旧僵尸线程推的轮次时间戳是**旧位置**的 ⇒ 字幕跟播放头对不上 |
| **视频也不播放、也不处于暂停** | 僵尸线程还在满负荷解 98 分钟音轨 ⇒ 板子 CPU / 取流被占 ⇒ 浏览器端视频**卡在缓冲**（`paused === false`，所以看起来「不是暂停」） |

### 2.4 为什么「小文件测不出来、大文件必现」

窗口宽度 = **解码一块音频的时间**。

* 145 秒的小片段（`asr_zh_seek_test.mp4`）：解码一块 ≈ 十几毫秒 ⇒
  旧线程几乎总是**在 RPC 里** ⇒ `session.stop()` 能打断它 ⇒ 干净退出 ⇒
  **看不出这个 bug**；
* 98 分钟的大片（用户用的《圆桌派》）：解码一块 ≈ 0.5~1 s ⇒
  旧线程经常**卡在解码里** ⇒ 停不掉 ⇒ **必现**。

### 2.5 同一类的另外两个缺陷（一起修）

| # | 缺陷 | 后果 |
|---|---|---|
| **A** | `_stop_reason` 也是**全局**的，新请求会把它清空 | 旧线程收尾时回给前端的 `reason` 变成 `"user"` ⇒ 前端以为「用户喊停」⇒ **把画面也冻住**（那次停其实只是「重开识别」，画面该继续播） |
| **B** | `_on_delta` 是**管理器上的共享方法**，不知道轮次属于哪一次识别 | 被顶替的那一次的轮次**混进**新一次的时间轴 ⇒ 字幕出现「旧位置的内容 + 旧时间戳」 |

### 2.6 前端的三个缺陷（一起修）

| # | 缺陷 | 后果 |
|---|---|---|
| **C** | `_waitIdle()` 只看**前端这份 WS 快照** | WS 订阅队列满了会**丢最旧的帧** ⇒ 前端一直以为「后端还忙」⇒ **白等满 20 秒** ⇒ 后面那次 `/transcribe` 撞 409 ⇒ 拖动后的重开识别**直接失败** |
| **D** | 只在 `this.snapshot.busy` 为真时才发 `/stop` | 快照说「不忙」但后端还在跑 ⇒ **跳过 stop** ⇒ `/transcribe` 直接撞 409 ⇒ 失败 |
| **E** | `_waitIdle()` 里的 `fetch` **没有超时** | 一次 fetch 卡住 ⇒ 轮询链断 ⇒ Promise **永不 resolve** ⇒ `_seekBusy` 永远是 true ⇒ 后面每一次拖动都只被**记下来**、永不真的重开 ⇒ 页面「拖了没反应」 |

---

## 3. 修复

### 3.1 后端：取消改成「每个请求一份令牌」

新增 `service.py::_CancelToken`：

```python
class _CancelToken:
    """**一次识别**的取消令牌 —— **每个请求一份**。"""
    __slots__ = ("cancelled", "reason")

    def __init__(self):
        self.cancelled = False
        self.reason = ""

    def cancel(self, reason="user"):
        self.cancelled = True
        self.reason = reason or "user"
```

改动点：

| 位置 | 改动 |
|---|---|
| `_AsrManager.__init__` | `self._cancel_token = _CancelToken()`（替掉 `self._cancel`） |
| `stop(reason)` | `token.cancel(reason)` —— 取消**当前**这一次的令牌 |
| `stop(reason)` | **有界地 join** worker 线程（`_STOP_JOIN_TIMEOUT_SEC = 5.0`）⇒ 返回时旧的那一轮**已经死了** ⇒ 新的一轮不会堵在锁上 |
| `reset()` | `self._cancel_token.cancel("user")` |
| `transcribe_stream()` | **新建**一个令牌给新请求 ⇒ 旧请求的令牌仍然是「已取消」⇒ 旧线程一定退出 |
| `transcribe()`（一次性路径） | 同样新建令牌；取消时走 **stopped** 而不是「识别失败」（原来会显示「出错：generation stopped」） |
| `_run_stream` / `_run_stream_inner` / `_stream_main` | 令牌**跟着线程走**，所有取消判断读 `token.cancelled`（不再读全局量） |
| `_stopped()` | `reason` **从令牌取** ⇒ 「谁喊的停」不会再丢（缺陷 A） |
| `_submit()` 的 `on_delta` | 换成**按请求**的闭包 `_on_delta_for_this_request`：令牌已取消、或已被新一轮顶替 ⇒ 轮次**一律丢掉**（缺陷 B） |

### 3.2 前端：三处加固（`static/app.js`）

1. **`_waitIdle()` 改为问后端**（`GET /api/qwen3-asr/`）拿**权威值**，
   问不到才退回前端快照；并且**每一次 fetch 都带 3 秒超时**
   （`AbortController`）⇒ 轮询链不会断（缺陷 C、E）。
2. **`_followSeek()` 无条件先发 `/stop`** —— 后端在「没在跑」时是**立刻
   返回**的 ⇒ 发了没坏处，不发会出事（缺陷 D）。
3. **`/transcribe` 撞 409 时重试一次**（等 1.2 s → 再问一次空闲 → 重发）
   ⇒ 「上一条识别还在进行中」不再等于「重开失败」。

---

## 4. 验证

### 4.1 确定性回归（不占 NPU，秒级）

`scripts/verify_asr_seek_restart.py` —— 用假的 session / 假的解码器驱动
`_AsrManager` 的**真实状态机**：

* 判据不是「轮次数 > 0」（**僵尸线程也在产轮次**，会把「僵尸在跑」误判成
  「新一轮在跑」），而是**「RPC 是哪一次识别发起的」** —— SDK 的
  `asr_stream_id` 里带着请求号。

| | 修复前 | 修复后 |
|---|---|---|
| 各请求号的 RPC 次数 | **`{1: 415}`**（新请求一次都没跑起来） | **`{1: 6, 2: 100}`** |
| 还活着的 ASR 线程 | **2 个**（僵尸 + 堵锁的新线程） | **1 个** |
| 停 + 重开耗时 | 0.01 s（但重开是死的） | **0.05 s**（重开真的活了） |
| 断言 | 通过 2 / **失败 3** | **通过 5 / 失败 0** |

### 4.2 真机浏览器回归

* `scripts/verify_asr_seek_subtitle.py` —— **15 / 15 通过**
  （拖动后旧字幕清掉、新识别追上播放头、语种不翻转、切会话不留缺口、
  已确认文本在增长、无 JS 错误、无意外 HTTP 失败）。
* `scripts/probe_asr_seek_chain.py` —— 在**98 分钟的《圆桌派》**上把
  「拖动 → 重开识别」整条链点上灯：

  ```
  maybeFollowSeek → followSeek:start(35.97) → fetch:stop → resp:stop(200)
                  → fetch:transcribe → resp:transcribe(200) → followSeek:end
  ```

  4 轮来回拖动 ⇒ 请求号 `8 → 9 → 10`，每次都完整跑通。
* `py-spy dump`（服务端）⇒ **只剩 1 个 `qwen3-asr-stream` 线程**（无僵尸）。

---

## 5. 顺带查到的一个独立问题（**未改代码**，供决策）

`scripts/probe_asr_video_decode.py` 扫了 `assets/uploads` 下所有视频：

* `圆桌派_EP01_前10分钟_含音频.mp4` ⇒ 浏览器**解不了码**：
  `video.error.code = 3`（`MEDIA_ERR_DECODE`，
  `PIPELINE_ERROR_DECODE: Failed to send video packet for decoding`）。
  ⇒ 这种文件在页面上**进度条拖不动**（`seeked` 永远不来）⇒
  「拖动 → 重开识别」整条路失效 ⇒ 识别从头跑到尾 ⇒
  **状态一直亮着、视频不播、没有译文** —— **症状与用户报告一模一样**。
* 其余 10 个视频（含用户用的 98 分钟《圆桌派》）**都能正常解码与定位**。

⇒ **这不是本次要修的 bug**（用户那个文件能放），但它说明：
**「视频放不了」与「卡死」在用户眼里是同一种现象**，而卡片目前**只在
同传那条路上**报了媒体错误（`_interpAutoPlay` 里的
「媒体加载失败（code X）—— 换个浏览器能放的格式」），**普通视频路径完全
不提示**。建议后续给 `#asr-video` 也补一条同样的提示。

---

## 6. 改动清单

| 文件 | 改动 |
|---|---|
| `wdnapps-audio-chat/.../qwen3_asr/service.py` | 新增 `_CancelToken`；取消/原因改成**每请求一份**；`stop()` 有界 join；delta 按请求路由 |
| `wdnapps-audio-chat/.../qwen3_asr/static/app.js` | `_waitIdle` 问后端 + fetch 超时；`_followSeek` 无条件 stop + 409 重试 |
| `wdnwebui/scripts/verify_asr_seek_restart.py` | **新增** —— 确定性回归（不占 NPU） |
| `wdnwebui/scripts/probe_asr_seek_chain.py` | **新增** —— 把「拖动 → 重开识别」整条链点上灯 |
| `wdnwebui/scripts/probe_asr_video_decode.py` | **新增** —— 扫素材的浏览器可解码性 / 可定位性 |
| `wdnwebui/scripts/repro_asr_seek_wedge2.py` | **新增** —— 端到端复现探针（前后端状态分叉检测） |
