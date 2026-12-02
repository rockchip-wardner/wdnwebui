# RK1828 单卡跑两份 Qwen3-TTS：根因分析与适配方案

- 日期：2026-12-01（§9.9 句级固定开销二次拆分与优化：2026-12-02 补充）
- 板子：172.16.9.65（RK3588 + 2×RK1828 / RM1828SA0-F，PCIe）
- 状态：**待审核 —— 未提交任何产品代码改动**；本报告只新增 `docs/` + `scripts/` 下的文件
  （SDK 仓 `wdnai` 的 `tts.py` 有**未提交**的插桩 + 两处优化，见 §11.2）
- 依据：RKNN3 Runtime C API V1.1.0（`/userdata/rknn3/rknn3-toolkit/`）、本机实测（`rknn-smi` / `rknn3_query` / 复现探针）

---

## 0. 一句话结论

**不是「显存总量不够」，也不是「拿不到 862 MB 连续块」。**

RK1828 的 5120 MB DDR 在 runtime 眼里不是一整块，而是 **8 个互相独立的「节点池」（每个 NPU 核一个，每池 614.5~639.5 MiB）**；同时这张卡上**任何模型都必须跑满 8 核**（`run_core_mask` 只能是 `0xff`，实测 `0xf0` 被拒）。

于是第 2 份实例的真实失败点是：

> **0 号核的池子差 5.31 MiB** —— talker 的 `rknn3_model_init` 在 0 号核需要 **113.30 MiB**，而那一刻 0 号核只剩 **107.99 MiB** ⇒ `MODEL_SETUP fail, ack = ACK_FAIL` ⇒ `AssertionError: init talker runtime failed`。
>
> **同一时刻 1~7 号核还空着 208~389 MiB —— 除 0 号核外，全都装得下。**

旧记录（宿主 `AGENTS.md` 与 `dub.py` 注释）里「总量够但拿不到 862 MB 连续块 ⇒ DDR 碎片」这个结论**两处都要订正**（见 §7）。

---

## 1. 结论摘要

| # | 结论 | 证据 |
|---|---|---|
| 1 | 卡上 DDR = **8 个每核节点池**（639.50/619.90/614.50 MiB …，合计 5051.80 MiB），不是一整块 | `rknn3_query(DEVICE_MEM_INFO)`，`node_num=8` |
| 2 | 模型**必须跑满 8 核**，子集掩码被 runtime 拒绝 | `rknn3_model_init: core_mask f0 is not match with npu core number 8` |
| 3 | 第 2 份实例的失败点是 **0 号核**（差 5.31 MiB），不是总量、不是碎片 | 复现探针逐步打印 8 个池的剩余 |
| 4 | 0 号核最胖的原因：`text_projection` 被钉在 core 0（22.03 MiB）+ speech_decoder 的工作区**天生**集中在核 0-2（104.87/87.39/87.39 MiB） | `ALLOCATION_INFO` 实测 |
| 5 | KV cache **不能调小**：卡端按模型固有 `max_ctx_len=2048` 分配，用户传 256/512/1024 都仍是 28.5 MiB/核；talker 只有 **1 个** kvcache group ⇒ `set_kvcache_group` 无效 | 实测 4 档 max_context_len；`KVCACHE_LEN_GROUP_INFO.n_groups=0` |
| 6 | 用户自管权重内存这条路在 RK1828 上**封死**：`rknn3_set_weight_mem` 官方标注「当前版本仅支持 RK3572」 | Runtime C API 手册 §1.4 / §3.7 / §4.4.1 + 头文件注释 |
| 7 | **一个 context 可以挂 2 个 session**（SDK 官方支持，实测成功），第 2 个 session 只吃 **28.5 MiB/核**（= KV cache），比独立第 2 份实例的 ~313 MiB/核 **便宜 10 倍** | 实测双 session 创建成功 + 逐核增量 |
| 8 | 但**同一 context 的两个 session 被卡端串行化**：并发/串行 = **1.04** ⇒ 共享权重换来的是**内存**，不是**算力** | 40 次推理 A/B 实测 |
| 9 | 1 份实例已把 8 核跑到 RTF ≈ 1.13（≈90% 占满）⇒ 第 2 份实例的**吞吐收益约 1.0~1.2×**，不是 2× | 仓库既有实测记录 + 本报告 §10 |
| 10 | **（2026-12-02 补）** 句级固定开销 0.43 s 里**只有 0.13 s 是 prefill**，0.30 s 是 **decoder 排空最后一窗** ⇒ 已落两处优化省 **0.194 s/句（−35%）**，且**音频逐字节相同** | §9.9 真机 A/B 实测 |

**落地建议**：优先做 §9.1（`text_projection` 逐实例换核，约 20 行），它能让第 2 份实例**真的加载起来**；同时把「为什么起不来」的错误文案改成**带数字的真话**（§9.4）。但要清楚：**第 2 份实例不会让导出快一倍**（§10）。

---

## 2. 现象

第 2 份 TTS 实例（`registry` 的 `replica=1`）起不来：

```
E RKNNAPI(5974): MODEL_SETUP fail, ack = ACK_FAIL, expect = ACK_SUCC!
E RKNNAPI(5974): rknn3_model_init,  recv model setup fail ack!
AssertionError: init talker runtime failed
```

失败发生在**第 4 个、也是最后一个模型**（talker）上 —— 前 3 个（text_projection / speech_decoder / code_predictor）都加载成功了，talker 卡在 `rknn3_model_init`。

---

## 3. 硬件事实：5120 MB 其实是 8 个「节点池」

`rknn-smi info -t memory` 只给总数，容易误导：

```
Device ID : 1
  Total DDR Capacity(MB) : 5120.00
  Free DDR Capacity(MB)  : 3177.74
```

用 `rknn3_query(RKNN3_QUERY_DEVICE_MEM_INFO)` 才是真值（`rknn3_dev_mem_info.node_mem_info[]`）：

| node | total (MiB) | free (MiB) | used (MiB) |
|---|---:|---:|---:|
| 0 | 639.50 | 300.26 | 339.24 |
| 1 | 639.50 | 365.87 | 273.63 |
| 2 | 619.90 | 346.29 | 273.60 |
| 3 | 639.50 | 434.10 | 205.40 |
| 4 | 619.90 | 403.39 | 216.51 |
| 5 | 614.50 | 409.67 | 204.83 |
| 6 | 639.50 | 440.78 | 198.72 |
| 7 | 639.50 | 446.62 | 192.88 |
| **合计** | **5051.80** | **3136.58** | **1904.81** |

⇒ **每个 NPU 核有自己的 DDR 池，互不通用**；`RKNN3_MAX_NPU_NODE_NUM=128`，RK1828 用了 8 个。
（仓库里其实早有这条线索：`wdnai/src/wdnai/_cshim/qi/resident_chain.h` 的内存账就写着「8 个节点池容量并不相同（639.5 / 619.9 / 614.5 MiB）⇒ 预算必须逐池算」，但当时是用在「8 段常驻」上，没有用到 TTS 双开这件事上。）

---

## 4. 平台约束：模型必须跑满 8 核

试着用 `run_core_mask = 0xf0`（只用核 4-7）来把第 2 份实例挪开 —— **被 runtime 直接拒绝**：

```
E RKNNAPI: rknn3_model_init,  core_mask f0 is not match with npu core number 8!
```

（宿主库对应串：`SET_CORE_MASK fail, ack = ..., Please confirm that it is called on multi-core NPU platforms!`）

⇒ **「让第 2 份实例只用一半核」这条路不存在**。任何模型都要在**每个**核的池子上占一份。

> 唯一例外：`text_projection` 的模型本身 `core_number=1`（它是个小模型），所以它的掩码可以是 `0x01`~`0x80` 任意单核 —— 实测 `0x08` / `0x10` 均可加载。

---

## 5. 根因定位（复现）

复现脚本：`scripts/probe_rk1828_two_instances.py`（streaming 模式，不传 weight 文件，秒级完成）。

### 5.1 现状（板上有 1 份 TTS 在跑）

```
free/core = 300.26 365.87 346.29 434.10 403.39 409.67 440.78 446.62
```

### 5.2 第 2 份实例按驱动的真实顺序加载（text_projection → speech_decoder → code_predictor → talker）

```
[text_projection] model_init OK (core_mask=0x1)
  free/core = 278.08 365.72 346.15 433.95 403.24 409.52 440.63 446.48
[speech_decoder]  model_init OK (core_mask=0xff)
  free/core = 138.80 251.05 231.47 387.46 345.66 363.59 400.83 412.51
[code_predictor]  model_init OK (core_mask=0xff)
  free/core = 107.99 227.79 208.25 364.25 322.44 340.38 377.61 389.29
[talker]          model_init ret=-3  <<<< FAIL (core_mask=0xff)
```

**talker 需要 0 号核 113.30 MiB（cmd 6.51 + weight 98.26 + internal 8.53），而 0 号核只剩 107.99 MiB ⇒ 差 5.31 MiB ⇒ 失败。**
1~7 号核当时分别空着 227.79 / 208.25 / 364.25 / 322.44 / 340.38 / 377.61 / 389.29 MiB —— **全都装得下 106.73 MiB**。

### 5.3 验证：把 `text_projection` 挪到 core 3（掩码 `0x08`）

```
[text_projection] model_init OK (core_mask=0x8)
[speech_decoder]  model_init OK
[code_predictor]  model_init OK
[talker]          model_init OK (core_mask=0xff)     ← 4 个模型全部加载成功
  free/core = 16.57 120.91 101.36 235.33 215.55 233.50 270.72 282.41
```

⇒ **根因坐实**：0 号核是唯一的瓶颈，而 `text_projection` 钉在 0 号核是最大的一根稻草。

---

## 6. 每核内存账（`rknn3_query(ALLOCATION_INFO)` 实测，MiB）

| 模型（掩码） | 核0 | 核1 | 核2 | 核3 | 核4 | 核5 | 核6 | 核7 | 合计 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `text_projection` (0x01) | 22.03 | – | – | – | – | – | – | – | 22.03 |
| `speech_decoder` (0xff) | 139.13 | 114.52 | 114.53 | 46.34 | 57.43 | 45.78 | 39.65 | 33.82 | 591.20 |
| `code_predictor` (0xff) | 30.82 | 23.27 | 23.23 | 23.23 | 23.23 | 23.23 | 23.23 | 23.23 | 193.47 |
| `talker`（model_init 部分） | 113.30 | 106.73 | 106.73 | 106.73 | 106.73 | 106.73 | 106.74 | 106.73 | 1088.35 |
| `talker` session（KV cache + 会话缓冲） | 29.06 | 28.50 | 28.50 | 28.50 | 28.50 | 28.50 | 28.50 | 28.50 | 228.06 |
| `code_predictor` session | ≈0.7/核 | | | | | | | | ≈5.6 |
| **第 1 份实例合计（板上实测）** | **339.24** | **273.63** | **273.60** | **205.40** | **216.51** | **204.83** | **198.72** | **192.88** | **1904.81** |

要点：

1. **`text_projection` 是用户钉死在核 0 的**（`wdnai/src/wdnai/backends/tts.py:104` `TEXT_PROJECTION_CORE_MASK = 0x01`）—— 22.03 MiB 全砸在核 0。
2. **speech_decoder 的工作区天生不均**：`[104.87, 87.39, 87.39, 19.42, 31.07, 19.42, 13.60, 7.77]`（internal 部分）。这是 `.rknn` 里 **task→核** 分配烘死的，**运行时改不了**（要改得重新转换模型，板上只有 `.rknn/.weight`，不可行）。
3. **KV cache 28.5 MiB/核 是硬开销**，且**不可调小**：
   - 实测把 `max_context_len` 传 2048/1024/512/256，**每核增量恒为 28.5 MiB**（卡端按模型固有 `max_ctx_len=2048` 分配，忽略用户值 —— 仓库 shim 里 `_LLMSession._init()` 也正是因此强制覆盖成 2048）；
   - talker 的 `KVCACHE_LEN_GROUP_INFO` 显示 `n_groups=0`（只有 2048 这一档）⇒ `rknn3_set_kvcache_group` 无从下手。

### 第 2 份实例的逐核需求（`text_projection` 放到 core 3）

| 核 | 需求 (MiB) | 可用 (MiB) | 结果 |
|---|---:|---:|---|
| 0 | 139.13+30.82+113.30+29.06+0.7 = **312.81** | 300.26 | **差 12.55 ❌** |
| 1 | 274.09 | 365.87 | ✅ +91.8 |
| 2 | 273.56 | 346.29 | ✅ +72.7 |
| 3 | 22.03+46.34+23.23+106.73+28.50+0.7 = **227.53** | 434.10 | ✅ +206.6 |
| 4 | 216.96 | 403.39 | ✅ +186.4 |
| 5 | 205.31 | 409.67 | ✅ +204.4 |
| 6 | 201.18 | 440.78 | ✅ +239.6 |
| 7 | 192.85 | 446.62 | ✅ +253.8 |

⇒ **只差核 0 那 12.55 MiB。** 而**第 1 份实例的 `text_projection` 正好占着核 0 的 22.03 MiB** —— 把它挪走，余量立刻变成 **+9.6 MiB**。

### 6.1 核 0 的 639.50 MiB 到底被谁占了？（逐项对账）

**npu1（`0003:31:00.0`）上只有 `qwen3-tts` 一个模型**（`ps` 实测：`hy-mt-1-5` 与 `qwen3-asr` 都在 `--npu 0 --device-id 0001:11:00.0`）⇒ 核 0 的占用**全部来自第 1 份 TTS 实例**：

| 占用者 | MiB | 明细（来源） |
|---|---:|---|
| `text_projection` 模型 | 22.03 | cmd 0.01 + weight 16.02 + internal 6.00（`ALLOCATION_INFO`） |
| `text_projection` 的 IO 缓冲 | 4.00 | 输入 `text_embed` [1,512,2048] fp16 = 2.00 + 输出 `text_projection` [1,512,2048] fp16 = 2.00 |
| `speech_decoder` 模型 | 139.13 | cmd 0.42 + weight 33.84 + **internal 104.87** |
| `speech_decoder` 的 IO 缓冲 | 0.19 | 输入 `codes` INT32 [1,16,50] = 3.5 KB + 输出 `audio_values` fp16 [1,1,95445] = 0.18 MiB |
| `code_predictor` 模型 | 30.82 | cmd 4.52 + weight 18.08 + internal 8.05 + kv 0.17 |
| `talker` 模型 | 113.30 | cmd 6.51 + weight 98.26 + internal 8.53 |
| `talker` 的 session | 29.06 | KV cache 28.49（fp16 × max_ctx_len 2048）+ 会话缓冲 0.57 |
| `code_predictor` 的 session | ≈0.9 | KV 0.17 + 会话缓冲 |
| **合计** | **≈339.4** | **实测 339.24 ✓** |

⇒ **核 0 是 8 个核里最胖的**（339.24 MiB，占其 639.50 MiB 池的 **53%**；核 7 才 192.88）。两个原因叠加：
① **我们自己的选择**：`text_projection` 钉在核 0（26.03 MiB 含 IO 缓冲）；
② **模型自带的不均衡**：speech_decoder 的工作区 104.87 MiB 压在核 0（核 7 只要 7.77）；cmd 缓冲也偏心（talker 6.51 vs 2.38、code_predictor 4.52 vs 0.46）。

### 6.2 107.99 MiB 是怎么来的？（0 号核的时间线）

```
639.50  核 0 的池容量
-339.24  第 1 份实例（4 个模型 + 2 个 session + IO 缓冲）      → 300.26 可用
- 22.18  第 2 份的 text_projection（0x01）                      → 278.08
-139.28  第 2 份的 speech_decoder（0xff）                      → 138.80
- 30.81  第 2 份的 code_predictor（0xff）                      → 107.99  ← 到这里
  113.30  第 2 份的 talker 需要（cmd 6.51+weight 98.26+int 8.53）→ 差 5.31 ❌
```

⇒ **107.99 MiB ＝ 第 2 份实例自己已经吃掉 192.27 MiB 之后的余额**，不是「池本来就只有这么多」。
第 2 份的三个前驱模型之所以先失败不了，是因为 speech_decoder/code_predictor 在 0 号核的需求
（139.28 / 30.81）**刚好塞得进**当时还剩的 278.08 / 138.80；talker 是最后一个、也是每核需求最大的一个 ⇒ 第一个撞墙。

---

## 7. 旧结论订正

| 旧结论（宿主 `AGENTS.md`、`dub.py:1811-1818`） | 实测 | 订正 |
|---|---|---|
| 「两份总量 3884 MB ≤ 5120 ⇒ **总量够**」 | 总量确实够 | 总量**不是**约束；**每核池**才是（每池 614~640 MiB） |
| 「它要 **862 MB** ⇒ 拿不到连续块」 | **报错里根本没有尺寸**：宿主只打印 `MODEL_SETUP fail, ack = ACK_FAIL`，无任何字节数 | 「862 MB」是推断值，不是 runtime 行为。talker 的 `model_init` 总需求是 **1088.35 MiB**、**每核** 113.30 MiB；不存在「862 MB 连续块」这个要求 |
| 「⇒ **DDR 碎片**」 | 核 0 free **107.99** < 需要 **113.30**，差 5.31 MiB | 不是碎片，是**池容量差 5 MiB**；1~7 号核还空 208~389 MiB |
| 「同卡两份 `hy-mt-1-5` 能跑 ⇒ 同卡两份允许」 | 成立 | 但 hy-mt 1-5 的权重**均匀摊在 8 核**（每核 ~283 MiB）；**头重脚轻型**模型（核 0 占 339 MiB）双开就会撞核 0 |

---

## 8. API 层面**已排除**的解法（附依据）

| 想法 | 结论 | 依据 |
|---|---|---|
| 用户自管权重内存 `rknn3_set_weight_mem` | ❌ RK1828 不可用 | Runtime C API 手册 §1.4「部分接口仅在特定平台可用，例如 `rknn3_set_weight_mem` 当前版本仅支持 RK3572」；§3.7、§4.4.1 重复强调；头文件注释同款 |
| `rknn3_set_kvcache_group` 选小 KV 档 | ❌ talker 只有 1 档 | 实测 `KVCACHE_LEN_GROUP_INFO`：`n_groups=0`；`LLM_CONFIG`：`attention[0] lens=[2048]` |
| 传更小的 `max_context_len` 缩 KV cache | ❌ 卡端忽略 | 实测 2048/1024/512/256 → 每核恒 28.5 MiB |
| `rknn3_set_kvcache_mem` 用户自管 KV | ❌ 不适用于 LLM session | 手册 §4.4.3：「若使用 `rknn3_session_run` 接口进行 LLM 推理，则无需设置 KV cache 外部内存，KV cache 内存由 session 内部管理」 |
| `rknn3_create_mem_from_fd` 跨进程共享权重 | ❌ 对权重无效 | 权重必须走 `rknn3_set_weight_mem`（RK3572 限定），无路可走 |
| 第 2 份实例只用核 4-7 | ❌ 被 runtime 拒绝 | `core_mask f0 is not match with npu core number 8` |
| `user_mem_internal` + 共享 arena | ❌ 不减总量 | 用户自管的 internal 仍从**同一个**节点池分配；ASR 那套共享是「**同一 context 内**两个模型共用一块」，省的是重复，不是跨实例 |

---

## 9. 可行的适配方案

### 9.1 方案 A（**推荐落地**）：`text_projection` 逐实例换核

**做法**：把 `TEXT_PROJECTION_CORE_MASK` 从硬编码常量改成**逐实例可配**，并让两个实例用**不同的非 0 核**。

- 第 1 份（replica 0）→ `0x40`（核 6）
- 第 2 份（replica 1）→ `0x08`（核 3）

**为什么能成立**：text_projection 的模型 `core_number=1`，掩码可以是任意单核（实测 `0x01/0x08/0x10` 均可）；它只占 22.03 MiB，而核 6/3 的池子分别空着 440.78 / 434.10 MiB。

**余量**：核 0 上第 2 份实例需要 312.81 MiB，可用从 300.26 变成 **322.44** ⇒ **+9.6 MiB**。

**改动点**（约 20 行，**未动**）：

1. `wdnai/src/wdnai/backends/tts.py:104`
   ```python
   TEXT_PROJECTION_CORE_MASK = 0x01        # 保留：单实例默认行为不变

   class Qwen3TTSDriver:
       def __init__(self, model_dir, target="rk1820", core_mask=0xff,
                    device_id=None,
                    text_projection_core_mask=TEXT_PROJECTION_CORE_MASK):
           ...
           self.text_projection_core_mask = text_projection_core_mask
   ```
   `init_text_projection()`（`tts.py:1014-1017`）改用 `self.text_projection_core_mask`。
2. `wdnai/src/wdnai/backends/tts.py:1904` 的 `TTSBackend` → 把该值透传给驱动（建议走 `LLMSession` 的 options / spec options，与仓库既有 `ref_speaker`/`language` 覆盖同一条通道）。
3. `app/core/compute/workers/_base.py::_build_session()`：从环境变量（如 `WDNAI_TTS_TP_CORE_MASK`，十进制/十六进制均可）读取并传给 `LLMSession`。
4. `app/core/compute/registry.py::_spawn_compute_worker(..., replica=N)`：按 replica 注入不同的值（0 → `0x40`，1 → `0x08`）。
5. `wdnapps-audio-chat/src/wdnapps_audio_chat/cards/qwen3_asr/dub.py:1441` 的 `_replica2_state` 熔断：**修好后必须重新武装**（现在是「试一次失败就永不再试」）。

⚠️ **副作用**：replica 0 已经在跑、且它的 text_projection 钉在核 0 ⇒ **改完必须重启 TTS 实例**（重启后 replica 0 才会用新核）。重启会顺带杀掉 worker（systemd `KillMode=control-group`），需确认 `compute.autostart` 里有 `qwen3-tts`。

⚠️ **争用风险**：text_projection 会和 talker/speech_decoder 共享同一个核。它按「文本分块」调用（每段文本一次，不是每帧），量很小；但它现在不再是「独占核 0」，需要实测一下首窗延迟有没有变化（现有基线：首窗 ≈ 2.03 s）。

### 9.2 方案 B：单 context 双 session（**省内存，不给算力**）

SDK 原生支持（`rknn3_session_init` 可在同一个 context 上建多个 session；官方 demo `rknn3_session_test_multi_session` 就是这么做的）。

**实测**：
- 两个 session **可以共存**（实测创建成功）；
- 第 2 个 session 的**每核增量只有 28.50 MiB**（纯 KV cache），对比「独立第 2 份实例」的 ~312.81 MiB/核 ⇒ **便宜 11 倍**；
- 两个 session **同时跑**互不串扰（各自产出 15 个有效且不同的 token）；
- ⚠️ **但卡端把同一 context 的两个 session 串行化了**：40 次推理的 并发/串行 = **1.04**（≈1.0 ⇒ 完全串行）。

⇒ **结论：方案 B 能把「第 2 份实例装不下」变成「装得下」，但不带来并行算力。**
只有在「想同时跑两条 TTS 流、但算力不是瓶颈」的场景才有意义（例如：让导出任务和实时播报共用一份权重）。
实现代价也不小：仓库的 `registry` 是「1 replica = 1 worker 进程 = 1 context」，要支持「1 worker 进程 = 2 session」需要改 worker 的 RPC 层与 `cards/tts/service.py` 的会话池绑定。

### 9.3 方案 C：模型侧重排 speech_decoder 的 task→核分配（不可行，但值得记录）

speech_decoder 的核 0 工作区 104.87 MiB（核 7 只要 7.77 MiB）。若能把 370.95 MiB 的工作区**摊平到 8 核**（每核 ~46 MiB），核 0 能腾出 ~58 MiB —— 比方案 A 的 9.6 MiB 余量宽裕得多。

**但**：task→核分配是 `.rknn` 里烘死的，要改必须**重新转换模型**；板上只有 `.rknn/.weight`（没有原始 HF 权重），**本板不可行**。除非拿到原始 Qwen3-TTS 权重并用 `rknn3-toolkit` 重新转一遍。

### 9.4 配套：错误文案要说人话

现在第 2 份实例失败只给一句 `AssertionError: init talker runtime failed` + `MODEL_SETUP fail, ack = ACK_FAIL`，用户无从判断。

建议在 `registry`/`cards/tts` 的失败路径里加一次 `rknn3_query(DEVICE_MEM_INFO)`，把真话说出来（仓库已有 `registry._disabled_reason()` 这个先例）：

> 第 2 份 Qwen3-TTS 起不来：1828#1 的 **0 号 NPU 核**显存池只剩 **107.99 MiB**，
> 而 talker 需要 **113.30 MiB**（差 5.31 MiB）；其余 7 个核还空着 208~389 MiB。
> 根因：text_projection 固定占用 0 号核 + speech_decoder 工作区集中在核 0-2。

### 9.5 不推荐：把第 2 份实例放到 npu0

npu0 现在剩 805 MiB（ASR 2048 + 翻译 2267 已占），**装不下 TTS（需要 ~1904 MiB）**。而且按「远端设备纪律」，也不该把活甩给对端。

### 9.6 RTF 是什么、怎么压（**为什么第 2 份实例不该用来压 RTF**）

**RTF（实时率）= NPU 墙钟时间 ÷ 产出音频时长。** 仓库口径（`docs/DUB_EXPORT_PERFORMANCE_REPORT.md` §2.2）：

| 口径 | 数值 | 含义 |
|---|---:|---|
| TTS 阶段 RTF | **1.12** | 190.35 s 模型推理 ÷ 170.70 s 音频 ⇒ **比实时慢 12%** |
| 单跑 TTS 的经验式 | `1.05 × 音频时长 + 2.1 s`（出声）/ `+ 0.2 s`（不出声） | 含每次开推理的固定成本 |
| 配音导出端到端 RTF | 串行 **1.48×** → 流水线后 **1.25×** | 源片 180 s ⇒ 266 s → 225 s |

**用逐句样本反推，RTF 1.12 的构成是：**

```
190.35 s（模型推理） = 170.70 s × r（模型边际速率） + 20.47 s（每句固定开销 0.44 s × 47 句）
⇒ r = (190.35 − 20.47) / 170.70 ≈ 1.00
```

逐句样本佐证（`chars= / wall= / audio=`）：
长句 `135 字：8.28 / 8.21`（RTF 1.009）、`71 字：5.53 / 5.49`（1.007）、
短句 `1 字：1.31 / 0.55`（**2.38**）、`35 字：2.96 / 2.28`（1.30）。

⇒ **「TTS 模型慢」是个误判：模型的边际速率已经是 1.00（正好实时）**，
RTF 1.12 里的 0.12 全部来自**每句 0.44 s 的固定开销**（句数税）。

⚠️ **RTF 是「单流速度」，不是「吞吐」**：同卡加第 2 份实例 ⇒ 每条流的 RTF 变成 ~2.2，
但总产出时间**不变**（算力总量没变）⇒ **第 2 份实例压不了 RTF**，
它最多让「句 A 的 prefill」和「句 B 的 decode」重叠，把句数税藏起来（~10~20%）。

---

### 9.7 ✅ 分段计时**已实跑**（2026-12-01）：**瓶颈是 code_predictor，不是 decoder**

在 `wdnai/src/wdnai/backends/tts.py` 加了分段计时（`_prof` 计数器 + 每句打印一行
`[tts-profile]`），走**真实生产链路**（`POST /api/tts/start`，`play_to=browser` 静音）实跑 4 次：

| 文本 | 字数 | 音频 | 帧 | wall | **RTF** | talker 流 | talker 自身 | **code_predictor** | **decoder** | decoder 等帧 | 句级固定开销 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| C | 15 | 3.12 s | 39 | 3.138 s | 1.006 | 2.710 s | 0.743 s（19.0 ms/tok） | **1.967 s / 39 = 50.4 ms/帧** | 0.643 s / 2 窗 | 2.495 s | **0.43 s** |
| B | 50 | 11.96 s | 151 | 11.398 s | 0.953 | 10.974 s | 1.511 s（10.0 ms/tok） | **9.463 s / 151 = 62.7 ms/帧** | 2.275 s / 7 窗 | 9.122 s | **0.42 s** |
| A | 120 | 21.93 s | 277 | 20.623 s | 0.940 | 20.195 s | 4.322 s（15.6 ms/tok） | **15.873 s / 277 = 57.3 ms/帧** | 3.883 s / 12 窗 | 16.739 s | **0.43 s** |
| D | 120（重复 A） | 21.31 s | 269 | 19.699 s | 0.924 | 19.257 s | 4.852 s（18.0 ms/tok） | **14.405 s / 269 = 53.5 ms/帧** | 3.542 s / 11 窗 | 16.156 s | **0.44 s** |

**四条结论（都推翻了一部分此前的猜测）：**

1. **speech_decoder 根本不在关键路径上** —— 它跑在**独立线程**，与 talker 流**并行**
   （`decoder 等帧` 高达 **16.7 s**！）⇒ 它那 3.88 s（占 wall 的 19%）**对 RTF 零贡献**
   ⇒ **「压 decoder」这条杠杆作废**（把它算力砍半，RTF 一分不降）。
2. **关键路径 = talker 流 = talker 自身 + code_predictor**，且两者**串行**
   （code_predictor 跑在 talker 的 embed 回调里 ⇒ 数据依赖，无法并行）。
3. **code_predictor 占关键路径的 73~86%** ⇒ **主战场是 code_predictor，不是 decoder**。
4. **句级固定开销实测 0.42~0.44 s** —— 与仓库既有记录的「0.44 s/句」**独立吻合** ✓✓
   ⚠️ **但当时的归因是错的**：「这一段是 talker 的 prefill（+ text_projection），
   **不是** decoder 的首窗浪费」❌ ⇒ **2026-12-02 已订正**：0.43 s 里真正的
   prefill 只有 **0.13 s**，剩下 **0.30 s 是 decoder 排空最后一窗**（详见 §9.9）。
5. **单句边际速率实测 0.91~0.94（快于实时）** ⇒ 导出场景的 RTF 1.12 = 0.94（长句边际）
   + 47 句 × 0.43 s 的 prefill 税。

**code_predictor 的 52~62 ms 花在哪？**（成本曲线实测，`max_new_tokens` 扫描）

| max_new_tokens | 1 | 2 | 5 | **15** | 30 | 45 |
|---|---:|---:|---:|---:|---:|---:|
| 每次调用 | 5.23 ms | 9.83 ms | 19.25 ms | **52.35 ms** | 55.73 ms | 54.97 ms |

⇒ 边际 **3.3~3.4 ms/token**，前 15 个 token 线性增长；30/45 变平是因为**会话的
`max_new_tokens=15` 把它截断了**（不是「固定开销」）。
⇒ **所以这 52 ms 是 15 步真实的自回归 decode，不是可摊薄的调用开销**
⇒ **「一次 session_run 跑多帧」这条路走不通**（会话会截断；而且依赖链也不允许 ——
talker 的下一步 embedding 需要 cp 当前帧的 15 个 token）。

---

### 9.8 压 RTF 的路（**按 9.7 的实测修正**）

| # | 做法 | 本板可行性 | 预期 |
|---|---|---|---|
| 1 | **压句级固定开销 0.43 s/句**（= 导出场景 RTF 的 0.12） | ✅ **已做 2 项，省 0.19 s/句** | §9.9：**0.43 s ≠ prefill** ⇒ 拆成「prefill 0.13 + decoder 排空 0.30」⇒ 合并 text_projection（−0.09）+ 干掉 decoder 的 0.1 s 空等（−0.10）⇒ **0.56 → 0.37 s/句**。剩下 0.32 s 是 decoder 最后一窗推理，**结构性压不动** |
| 2 | **量化 code_predictor + talker**（关键路径的 77% + 21%） | ❌ **本板不可行**：要用 `rknn3-toolkit` + **原始 Qwen3-TTS 权重**重新转换，板上只有 `.rknn/.weight` | **唯一**能把 RTF 打到 0.6 以下的路径 ⇒ 写进「拿到权重时的 checklist」 |
| 3 | ~~压 speech_decoder（2× 计算冗余）~~ | ❌ **作废** | decoder 与 talker **并行** ⇒ 砍它对 RTF **零贡献** |
| 4 | ~~code_predictor 一次跑多帧~~ | ❌ **作废** | 会话 `max_new_tokens=15` 截断 + talker↔cp 依赖链不允许 |
| 5 | ~~加第 2 份 TTS 实例压 RTF~~ | ❌ **作废** | RTF 是单流速度；总算力不变 ⇒ 总时长不变 |

⚠️ 另注：**O3（合并小句）降的是绝对时长，不是 RTF 比值** —— 47→42 句省了 4.33 s 句数税，
但合并后语速变快，**语音本身也短了 7.09 s** ⇒ 比值几乎没动（1.12 → ~1.12）。

### 9.9 句级固定开销的**二次拆分**（2026-12-02 实跑）：**0.43 s 里只有 0.13 s 是 prefill**

> 起因：§9.7 把 0.42~0.44 s 的句级固定开销归因为「talker 的 prefill」⇒
> **这个归因是错的**。本节把它**拆到段**、**压掉能压的**、并给出 A/B 实测。

#### 9.9.1 先把 tail 拆开：0.43 s 到底是什么

在 SDK 里加了 5 个更细的计时点（`w`/`d`/`p`/`q`/`s`，见 §9.10），走真实生产链路实跑 6 句：

```
[tts-profile] sent=3.434s embed=0.132s(tp=0.126s/4) pre=0.001s
  talker=2.868s(own=0.446s) cp=2.422s/42 decoder=0.646s/2win (wait=2.655s)
  tail=0.433s [w=0.012 d=0.321 p=0.101 q=0.000 s=0.000] audio=3.36s rtf=0.983 frames=42
```

| 段 | 含义 | 实测（6 句） | 能不能压 |
|---|---|---:|---|
| `w` tail_wait | talker 报终态 → decoder **最后一窗开跑** | 0.009~0.020 s | 已很小 |
| `d` tail_dec | **最后一窗的 speech_decoder 推理**（固定 50 帧窗口） | **0.321~0.323 s** | ❌ **结构性**：窗口长度由模型定死，且它必须等最后的帧 |
| `p` tail_post | 最后一窗结束 → decoder 线程收尾 | **0.101 s** | ✅ **纯浪费 ⇒ 已砍掉**（§9.9.4） |
| `q` queue_lat | 帧「入队」→「decoder 收到」 | 0.000 s | 已经是最优 |
| `s` sentinel_lat | 主线程发结束哨兵 → decoder 收到 | 0.000 s | 已经是最优 |

⇒ **0.43 s = 0.32 s（decoder 最后一窗，结构性）+ 0.10 s（空等，可压）+ 0.01 s**
⇒ **prefill 根本不在这里**；真正的 prefill 是下一段的 `embed`。

#### 9.9.2 prefill（`embed`）里是什么：**4 次 text_projection**

`build_prefill_embedding` 过去要对 **4 组** token 分别投影
（base 控制 token 3 个 / role 头 3 个 / 首个内容 token 1 个 / 尾部内容 token N−9 个），
而 `text_projection` 的输入是**定长 512 行**的缓冲 ⇒ **哪怕这组只有 1 个 token，
跑的也是一整趟 512 行前向**（实测 ~31 ms）⇒ 每句白花 **4 × 31 = 124 ms**。

> 上游 demo（`talker.cc:695-728` / `:733-741`）也是**分开调 4 次** ⇒ 这是
> **上游同款**的低效，不是移植引入的。

#### 9.9.3 优化 ①：`text_projection` 4 → 1（省 0.09 s/句）

`text_projection` 是**普通模型**（非 LLM、无状态），上游用法是「按 512 补零 →
推理 → 只取有效行」⇒ **输出第 i 行只依赖输入第 i 行** ⇒ 把 4 组拼成**一次**
512 行前向再切回来，**数值上应当完全一致**。

新增 `Qwen3TTSDriver.text_projection_multi()`（一次前向投影任意多组），
`build_prefill_embedding` 改成「先收集所有组 → 一次投影 → 切片取用」
（streaming / non-streaming 两个分支都覆盖）。

**真机验证（`scripts/probe_tp_merge.py`）**：

```
[groups] [('base', 3), ('role', 3), ('first', 1), ('trailing', 12)] total=19
[equivalence] merged vs separate
  base      n=   3 max_abs_diff=0.000000e+00  max|ref|=0.7578
  role      n=   3 max_abs_diff=0.000000e+00  max|ref|=1.0713
  first     n=   1 max_abs_diff=0.000000e+00  max|ref|=0.6675
  trailing  n=  12 max_abs_diff=0.000000e+00  max|ref|=0.8779
  order-shuffle max_abs_diff=0.000000e+00        ← 连乱序重排都一模一样 ⇒ 逐行独立
[timing] median of 5
  separate (4 forwards): 122.1 ms (min 121.3 / max 124.4)
  merged   (1 forward)  :  31.0 ms (min  30.6 / max  31.3)
  saved per sentence    :  91.1 ms (3.94x)
```

⇒ **位精确**（diff = 0），省 **91 ms/句**。

#### 9.9.4 优化 ②：decoder 线程的 **0.1 s 空等**（省 0.10 s/句）

`p = 0.101 s` 恒定出现 ⇒ 是**空等**，不是计算。原因：

> decoder 线程用 `frame_queue.get(timeout=0.1)` 取帧，**超时**和**结束哨兵
> （队列里的 `None`）都返回 `None`** ⇒ 哨兵被消费掉之后，内层循环**又白等一次
> 完整的 0.1 s 超时**才发现没东西可取 ⇒ 每句白付 0.1 s。

改法：让 `_get()` **区分「超时」与「结束哨兵」**（返回不同的哨兵对象），
并用一个共享的 `saw_end` 标志 ⇒ 收到结束哨兵后**立刻收工**，不再等超时。

⇒ 实测 `p` 从 **0.101 s → 0.000~0.002 s**，`tail` 从 0.43 → **0.324~0.341 s**。

#### 9.9.5 A/B 实测（同一台板、同一批文本、每档 2 次）

`scripts/probe_tts_sentence_overhead.py`（`play_to=browser` + `no_play` + `volume=0.01` ⇒ **静音**）。

| 文本 | 旧代码 `embed` | 旧代码 `tail` | 优化后 `embed` | 优化后 `tail` | 优化后 `sent` |
|---|---:|---:|---:|---:|---:|
| C15（15 字） | 0.132 / 0.131 s | 0.433 / 0.426 s | **0.035 / 0.035 s** | **0.324 / 0.336 s** | 3.078 / 3.341 s |
| B50（60 字） | 0.126 / 0.128 s | 0.425 / 0.435 s | **0.032 / 0.034 s** | **0.337 / 0.341 s** | 10.001 / 9.606 s |
| A120（187 字） | 0.129 / 0.124 s | 0.428 / 0.430 s | **0.037 / 0.039 s** | **0.326 / 0.330 s** | 29.465 / 30.009 s |

| 指标 | 旧 | 新 | 变化 |
|---|---:|---:|---:|
| `embed`（真 prefill） | 0.124~0.132 s | **0.032~0.039 s** | **−0.092 s/句** |
| `tail` | 0.425~0.435 s | **0.324~0.341 s** | **−0.102 s/句** |
| **句级固定开销合计** | ~0.558 s | **~0.365 s** | **−0.194 s/句（−35%）** |
| `tp` 前向次数 | 4 | **1** | 4× → 1× |

⇒ **配音导出场景折算**：42 句 × 0.194 s ≈ **省 8.1 s**（213 s → ~205 s，≈ −3.8%）。
⇒ ⚠️ `sent` 逐句有 ±0.3 s 抖动 —— 因为**采样是随机的**（`temperature=0.9`），
每句的帧数会变 ⇒ **对比要看 `embed` / `tail` 这两个固定开销段**，不要看 `sent`。

#### 9.9.6 正确性：端到端**位精确**

* 隔离层：`text_projection` 合并 vs 分组 ⇒ `max_abs_diff = 0.000000e+00`（§9.9.3）。
* 端到端：把 SDK 文件 `git checkout` 回**原版** → 重启 worker → 跑第 1 句；
  再换回**优化版** → 重启 worker → 跑第 1 句 ⇒ **WAV 的 sha256 完全相同**：

  | 产物 | sha256（前 16 位） | 大小 |
  |---|---|---:|
  | `old_git_C15_0.wav`（**git 原版**） | `01994162d75b4a0c` | 307244 |
  | `opt2_C15_0.wav`（合并 + tail 修复） | `01994162d75b4a0c` | 307244 |
  | `final_C15_0.wav`（优化版，新 worker） | `01994162d75b4a0c` | 307244 |

⇒ **两处改动都不改变音频，一个 bit 都不差。**

> ⚠️ 顺带查明的一件事：**TTS 的采样是「每进程固定种子 + 每次调用推进状态」**
> ⇒ 同一 worker 进程里跑两次同一文本，音频**不同**（RNG 状态推进了）；
> 而**换一个新 worker 进程跑同一条的第 1 句，音频逐字节相同**。
> ⇒ 做 A/B 时**必须让两次跑在「同一调用序号」上**（都从新 worker 起），
> 否则哈希不可比。

#### 9.9.7 还剩什么（压不动的那部分）

| 剩余固定开销 | 实测 | 为什么压不动 |
|---|---:|---|
| decoder **最后一窗**推理 | **0.321 s** | ① 窗口长度 50 帧由模型定死；② 它**必须等 talker 的最后一批帧**才能开跑 ⇒ 结构性的串行尾巴 |
| `w` tail_wait | 0.001~0.020 s | 已经接近 0 |
| `q` / `s` 排队延迟 | 0.000 s | 已经是 0 |

⇒ **想再压这 0.32 s，只有两条路**（都不是本板现在能做的）：
① **跨句流水**：让 decoder 线程在句 N 排空最后一窗的同时，句 N+1 的 talker 已经在跑
   （**架构级改动**：decoder 线程跨句常驻 + 句边界打标记）；
② **让最后一窗更小**：需要改 speech_decoder 的窗口/hop 定义（= 改模型导出）。

### 9.10 本次为测量而做的插桩（**未提交**）

* `wdnai/src/wdnai/backends/tts.py`：
  * `_prof` 计数器 + 每句一行 `[tts-profile]`
    （wall / sent / embed(+tp 次数) / pre / talker(+own) / cp / decoder(+wait) /
    **tail(+w/d/p/q/s 三分解)** / frames / rtf）。
  * `text_projection_multi()` —— 多组 token **一次**前向（§9.9.3），
    `WDNAI_TTS_TP_CHECK=1` 可打开数值等价自检。
  * decoder 线程的**结束哨兵 / 超时区分** + `saw_end` 标志（§9.9.4）。
* 宿主仓新增探针（均**未提交**）：
  * `scripts/probe_tp_merge.py` —— text_projection 合并的等价性 + 耗时对比。
  * `scripts/probe_tts_sentence_overhead.py` —— 句级固定开销 A/B（静音）。
  * `scripts/probe_rk1828_node_mem.py` / `scripts/probe_rk1828_two_instances.py`
    —— §3/§5 的每核内存探针。
* 测量方式：宿主 `POST /api/compute/restart {"model":"qwen3-tts"}` 热重启 worker（换新代码）
  → ⚠️ **必须再** `POST /api/compute/instances {"model":"qwen3-tts","npu_index":1}`
  把实例**显式绑回卡**（否则卡片报「本机没有正在运行的该模型」）
  → `POST /api/tts/start {"play_to":"browser","no_play":true,"volume":0.01}` 静音合成
  → 从 `/tmp/wdnwebui-worker/qwen3-tts.log` 读 profile 行。
* ⚠️ worker 的 stdout **不进 journal**，写在 `/tmp/wdnwebui-worker/<model>.log`。
* ⚠️ **git 原版根本没有 `[tts-profile]` 这一行** ⇒ 做 A/B 时
  「读最后一条 profile」会读到**上一个 worker** 的旧行 ⇒ 以 WAV 哈希为准。

---

## 10. ROI 现实检查（**这一节决定「要不要做」**）

1. **1 份实例已经把 8 核吃到 RTF ≈ 1.13**（仓库既有实测：TTS 是「准实时」的）⇒ 卡上 NPU 已经 ~90% 占满。
2. **两个独立 context（两个 worker）能真并行**（卡上有 2 条独立执行队列），但**算力总量不变** ⇒ 两条流各自变慢 ≈ 2×，总吞吐 ≈ 1×，只有**流水线重叠**的收益（一条在 prefill、另一条在 decode）⇒ 仓库原先估的 **~1.21×** 是合理的上限。
3. **方案 B（同 context 双 session）实测 1.04×** ⇒ 共享权重这条路**换不来算力**。
4. 真正的收益点在别处，仓库已经做了：
   - **O2 流水线**（翻译一句立刻送 TTS）⇒ 零资源代价省 41~44 s；
   - **O3 合并小句**（<10 字并入下一句）⇒ 端到端 225.15 s → 213.27 s。

⇒ **建议**：把「同卡双 TTS」当成**尾部延迟/并发场景**的保险（例如导出任务与实时播报抢同一张卡、或需要一条备用流），而不是提速手段。真正该继续压的是 §10.4 的 O2/O3 方向，以及 **RTF 本身**（talker 的 KV cache 28.5 MiB/核、speech_decoder 的 371 MiB 工作区是否还能压）。

---

## 11. 落地改动点清单（**均未实施，等审核**）

### 11.1 第 2 份实例相关（§9.1 方案 A，**未实施**）

| # | 文件 | 改动 | 风险 |
|---|---|---|---|
| 1 | `wdnai/src/wdnai/backends/tts.py:104` | `TEXT_PROJECTION_CORE_MASK` → 驱动级可配参数 | 低（默认不变） |
| 2 | `wdnai/src/wdnai/backends/tts.py:1014` | `init_text_projection` 用实例参数 | 低 |
| 3 | `wdnai/src/wdnai/backends/tts.py:1904` | `TTSBackend` 透传 | 低 |
| 4 | `app/core/compute/workers/_base.py::_build_session` | 读环境变量 → 传给 `LLMSession` | 低 |
| 5 | `app/core/compute/registry.py::_spawn_compute_worker` | 按 replica 注入不同核掩码 | 中（需重启实例） |
| 6 | `wdnapps-audio-chat/.../qwen3_asr/dub.py:1441` | 熔断重新武装 / 去掉「永不重试」 | 中（导出路径） |
| 7 | 宿主 `AGENTS.md`、`wdnapps-audio-chat/AGENTS.md`、`dub.py` 注释 | 订正「862 MB / 碎片」结论 | 低（文档） |

**回归建议**：新增 `scripts/verify_tts_two_instances.py` —— 用 §12 的探针在真机上断言「第 2 份实例 4 个模型全部 `model_init` 成功」，并断言每核剩余 > 0。

### 11.2 句级固定开销优化（§9.9，**已在工作区实现，未提交**）

| # | 文件 | 改动 | 实测收益 | 风险 |
|---|---|---|---|---|
| 8 | `wdnai/src/wdnai/backends/tts.py`（新增 `text_projection_multi`） | prefill 的 4 组 token **一次**前向投影 | **−0.092 s/句** | 低（数值**位精确**，diff = 0） |
| 9 | `wdnai/src/wdnai/backends/tts.py`（`_decoder_worker_with_stop`） | 区分「队列超时」与「结束哨兵」+ `saw_end` 标志 | **−0.102 s/句** | 低（只改调度，**音频逐字节相同**） |
| 10 | `wdnai/src/wdnai/backends/tts.py`（`_prof` + profile 行） | 分段计时插桩（`embed`/`tp`/`tail` 的 w/d/p/q/s） | 无（纯观测） | 低 |

⇒ 合计**句级固定开销 0.558 s → 0.365 s（−35%）**；
配音导出 42 句 ≈ **省 8.1 s**。
⚠️ 改的是 **SDK 仓**（`wdnai`），不是宿主仓 ⇒ 提交时要**分两个仓**，
且按 AGENTS.md 的规矩，**新功能未验收不推**。

---

## 12. 复现方法（本报告全部实测的可重跑脚本）

| 脚本 | 作用 | 代价 |
|---|---|---|
| `scripts/probe_rk1828_node_mem.py` | 只读打印 8 个节点池的 total/free/used | 秒级，无副作用 |
| `scripts/probe_rk1828_two_instances.py` | 按驱动顺序加载 4 个模型（streaming 模式，不传 weight）⇒ 复现第 2 份实例的失败点 | ~10 s，占用后自动释放 |
| `scripts/probe_tp_merge.py` | `text_projection` 合并 vs 分组：**数值等价 + 耗时** | ~30 s，临时加载 1 个 text_projection（22 MiB） |
| `scripts/probe_tts_sentence_overhead.py` | 句级固定开销 A/B（走生产链路，**静音**） | 每句 4~30 s |

用法：

```bash
cd /userdata/wdnwebui
.venv/bin/python scripts/probe_rk1828_node_mem.py            # 看 8 个池
.venv/bin/python scripts/probe_rk1828_two_instances.py        # 复现失败（默认掩码）
.venv/bin/python scripts/probe_rk1828_two_instances.py 0x08,0xff,0xff,0xff   # 换核后能装下

# §9.9 的两处优化
.venv/bin/python scripts/probe_tp_merge.py                   # 合并等价性（diff 应为 0）
.venv/bin/python scripts/probe_tts_sentence_overhead.py --tag base   # 跑一批并打印 profile
```

> ⚠️ 前两个脚本都会**临时占用**卡上显存（streaming 模式），跑完即释放；生产环境跑之前请确认当前没有 TTS 任务在跑。
> ⚠️ `probe_tts_sentence_overhead.py` 走的是 **TTS 卡的真实接口**
> （`play_to=browser` + `no_play=true` + `volume=0.01` ⇒ **不碰声卡、不出声**），
> 但它会**占用本机 TTS 实例** ⇒ 别和真任务并发。

---

## 13. 未验证 / 已知风险

1. **方案 A 的 +9.6 MiB 余量很薄**（核 0 池的 1.5%）。speech_decoder 的 internal 若因输入形状变化而变大，会再次翻车。上线前必须做 §11 的回归断言，并考虑加「起第 2 份之前先查每核余量」的前置检查。
2. **text_projection 换核后的性能影响未实测**（首窗延迟、端到端 RTF）。它与 talker 共享核，理论上影响很小，但没测过就是没测过。
3. **方案 B 的并发语义**：两个 session 虽能同时发起，但实测被串行化；跨进程（两个 worker）是否真并行、以及并发后的实际加速比，**未做端到端测量**。
4. **`rknn3_set_weight_mem` 在 RK1828 上是否真的完全不可用**，本次只依据官方文档（RK3572 限定），**未在真机上试过**（可以试，成本低：传 `user_mem_weight=1` 看 ack）。
5. 本报告所有数字均来自 **npu1（`0003:31:00.0`）在「ASR+翻译在 npu0、1 份 TTS 在 npu1」这个当前布局下**；换布局数字会变。
6. 探针脚本用 streaming 模式（不传 weight 文件）以节省时间；**真实加载路径**（带 weight）多一步 PCIe 上传，但**分配行为一致**（已用 talker 真实 weight 交叉验证：model_init 逐核增量与 `ALLOCATION_INFO` 完全吻合）。
