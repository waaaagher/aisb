# 贡献指南（Contributing）

欢迎修 bug、补后端、加格式、写文档。`aisb` 刻意保持**零第三方依赖**（Python 标准库 + SQLite），提交前请确认没有引入运行时依赖。

## 开发环境

```bash
git clone https://github.com/<your-account>/aisb.git
cd aisb
python3 -m pip install -e .          # 仅安装项目本身；运行测试不需要 pytest
python3 -m aisb version
aisb doctor
```

Python ≥ 3.10。宿主需要 Linux；测试中大部分用标准库即可跑，涉及 Wine GUI 的用例在没有 Wine/Xvfb 的环境会自动跳过（见 `tests/test_wine_gui.py`）。

## 运行测试

```bash
python3 -m unittest discover -s tests -t .        # 全部（约 30 秒）
python3 -m unittest tests.test_sandbox -v         # 单个模块
python3 -m unittest tests.test_memory.TestMemory.test_ttl_and_consolidate -v
```

- 每个用例在临时 `AISB_HOME` 中运行（`tests/base.py::TempHomeCase`），不会污染 `~/.aisb`。
- 需要真实宿主能力的用例（Wine、rootfs 的 busybox、Xvfb）在缺少工具时会 `skipTest`，而不是失败。
- 提交前至少跑通全量测试；改动运行时/包管理时请同时跑 `aisb demo`（`python3 -m aisb demo`，可用 `--no-wine` 跳过 Wine 部分）。

## 代码约定

- **只用标准库**。新增依赖需要在 PR 里说明理由，并默认保持可选（`try: import … except ImportError`）。
- 所有对外错误抛 `AisbError` 子类（`aisb/core/errors.py`），带可执行的 `hint`；不要直接把 traceback 抛给调用方。
- 新增/修改工具必须写清 `description`（面向模型：什么时候用、参数怎么填、返回什么），它同时进入 MCP、OpenAPI、manifest。
- Schema 用 `aisb/api/tools.py` 的 `obj()` / `S()` 构造；数值范围、枚举、`oneOf` 都写进 Schema，让校验器替你挡错。
- 文件读写用 `aisb/core/util.py` 的 `safe_join`、`atomic_write`、`sha256_file`；子进程用 `runtimes/proc.py::run_process`（进程组、超时、输出截断、日志）。
- 路径、命令拼接一律 `shlex.quote` / 列表参数，不拼 shell 字符串。
- 写中文注释/文档即可；代码标识符用英文。

## 新增一个工具

1. 在 `aisb/api/tools.py` 加：

   ```python
   @tool(
       "sandbox.example", title="Example", group="sandbox", mutating=False,
       description="What it does, when an AI should call it, what it returns.",
       schema=obj({"sandbox_id": SANDBOX_ID, "flag": S("boolean")}, required=["sandbox_id"]),
       examples=[{"arguments": {"sandbox_id": "sb_xxxxxxx"}}],
       returns="field1,field2",
   )
   def _sandbox_example(ctx, a):
       return ctx.sandboxes.example(a["sandbox_id"], flag=bool(a.get("flag")))
   ```

2. 需要 CLI 时在 `aisb/cli.py` 加子命令并调用同名工具（参考 `mem`/`display` 的写法）。
3. 在 `tests/` 加用例（用 `self.call("sandbox.example", {...})` 与 `self.err(...)`）。
4. MCP / HTTP / OpenAPI / manifest / `system.tools` 会自动包含它，无需额外注册。

## 新增一个后端或运行时

1. 在 `aisb/runtimes/<runtime>.py` 的 `backends(ctx)` 返回条目：`{name, available, version, detail, hint}`。**不可用时也要返回**，并给出可执行的 `hint`（AI 靠它决定下一步）。
2. 实现 `install / launch / uninstall / exec_command`，按能力实现 `start / stop / screenshot / input`。返回值遵循现有字段（`install` 返回 `install_path/entry/entry_type/runnable/meta`）。
3. 若为全新运行时：在 `runtimes/__init__.py` 注册，更新 `sandbox.create` 的 `runtime` 枚举与 `policy.allowed_runtimes` 默认值；工具/后端计数由 `tests/test_interfaces.py` 动态对比 `TOOLS`，无需手改常量。
4. 在 `docs/` 写清宿主前置、排障与已知限制，并在 `README.md` 能力矩阵中如实标注“已验证 / 未实测”。

## 新增一种安装包格式

1. `aisb/packages/analyzers/`：在 `sniff_format` 识别魔数/扩展名，在 `analyze_package` 返回统一的分析字典，把格式加入 `FORMAT_HINTS` 与 `RUNTIME_FORMATS`。
2. 目标 runtime 的 `install` 增加分支（参考 `linux.py` 的 deb/tar.gz、`windows.py` 的 exe/msi/zip）。
3. `policy.allowed_package_formats` 默认值与 `tests/` 的夹具（`tests/fixtures.py`）。

## 提交规范

- 分支：`feat/…`、`fix/…`、`docs/…`。
- 提交信息用祈使句，说明“做了什么、为什么”，例如：
  - `fix(memory): require two shared buckets for sparse vector queries`
  - `feat(android): add waydroid screenshot and input`
- 一个 PR 聚焦一件事；涉及行为变化请更新测试与文档。
- PR 描述里写：动机、变更点、如何验证（命令与结果）、对既有行为的影响。

## 报告问题

- Bug：附 `aisb version`、`aisb doctor` 输出（去掉敏感信息）、最小复现命令与完整错误信封。
- 功能请求：说明使用场景（AI 要完成什么任务）、期望的工具/返回结构。
- 安全漏洞：不要开公开 Issue，见 [`docs/SECURITY.md`](docs/SECURITY.md#报告漏洞)。

## 许可

贡献即表示你同意以 [MIT License](LICENSE) 发布你的贡献。

## Running the Wine GUI test

`tests/test_wine_gui.py` launches a real Win64 GUI app under Wine on Xvfb; it is opt-in because headless GitHub-hosted runners do not map Wine dialog windows:

```bash
AISB_TEST_WINE_GUI=1 python -m unittest tests.test_wine_gui -v
```
