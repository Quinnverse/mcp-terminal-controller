# MCP Terminal Controller — Phase 1–7 验收报告

验收日期：2026-10-22。版本：0.1.0。

## 1. 最终结论

```text
ENGINEERING_GATE = PASS
SUBMISSION_COMPLIANCE = UNKNOWN
OWNER_REQUESTED_ARTIFACTS = COMPLETE
FINAL_ACCEPTANCE_CLIENT = OFFICIAL_MCP_STDIO_CLIENT
MANUS_INITIAL_INTEGRATION = VERIFIED_SUBSET
MANUS_FINAL_RELOAD = FAILED
```

工程 Gate 的 PASS 限定于已授权的 **Python 官方 MCP SDK、stdio、POSIX 管道交互、受限固定命令配置**。最终源码完成真实会话闭环；本机全量测试 83 项通过，解压到另一目录并新建虚拟环境后同样 83 项通过，安装后的 console entry 也完成真实 MCP 协议验证。这里没有把单元测试通过等同于客户端验收。

正式考试的提交渠道、命名、格式、指定平台和额外材料没有提供，因此 `SUBMISSION_COMPLIANCE` 保持 `UNKNOWN`。本次 Owner 明确要求的完整源码压缩包、README、验收报告和测试证据均已准备；这不等于官方接收或评审已经通过。

## 2. 已交付的实现

独立入口为 `python -m mcp_terminal stdio` 或安装后的 `mcp-terminal-controller stdio`。官方包锁定 `mcp==2.3.0`，要求 Python >=3.11；实际验收平台为 macOS 15.5 arm64、Python 3.13.9。

五个 MCP 工具为 `terminal_start`、`terminal_read`、`terminal_write`、`terminal_status`、`terminal_terminate`。start 通过 Owner 批准的 `command_id` 映射完整固定 argv，不接受客户端提交任意 shell/argv。工具参数、示例和错误语义见 README。

每个会话对应真实异步 OS 子进程，并拥有独立 stdin/stdout/stderr。start 不等待命令全部结束才返回；同一个 session_id 可持续读取、写入、查询和终止。默认 demo profiles 是实际运行的无害进程 fixture，不是 Server 硬编码输出或模拟会话。

输出使用绝对记录游标、UTF-8 增量解码和字节/记录双上限。每页最多返回 1,024 条记录。过期游标返回 `CURSOR_EXPIRED` 及恢复位置，不静默丢失历史。退出记录在 TTL 内保留，尾部输出排空与进程退出分别追踪。

生命周期实现包括有限并发、运行超时、幂等终止、TERM→KILL 升级、同进程组后代清理、自然退出后清理以及正常 stdio EOF / SIGTERM 关闭。取消 start 不遗留未追踪进程；取消等待 read 不杀会话；写入排队后被取消会关闭 stdin 并标记 `input_uncertain=true`，不声称可以撤回字节或安全重试。

## 3. 源码位置与职责

```text
src/mcp_terminal/
  __init__.py         包版本
  __main__.py         独立 CLI、信号和停机
  server.py           官方 MCP 注册、原始 Schema 验证、结构化错误
  config.py           Owner 固定 argv、cwd/环境/资源策略
  sessions.py         真实异步会话、读写、状态、超时与清理
  output_buffer.py    有界、非消费式、可重试输出游标
  transport.py        可取消 stdio 文件适配器，保留官方协议处理
  demo_process.py     无害真实进程 fixture
scripts/
  make_config.py      生成本机绝对路径的受限配置
  verify_mcp.py       独立真实 stdio 客户端及证据生成
```

此外包含完整 tests、README、SECURITY、MIT LICENSE、pyproject.toml、uv.lock、带哈希的 requirements.lock / requirements-test.lock，以及 evidence。

## 4. 分层测试结果

**主开发环境：83 passed，0 failures，0 errors，0 skipped，26.16 秒。**证据为 `evidence/pytest.log` 和 `evidence/pytest-results.xml`。

测试分层如下：

- 49 项配置/输出缓冲测试：33 项配置，16 项缓冲。
- 12 项真实 Session Manager 集成测试，涵盖真实子进程、尾部、限额、超时、环境过滤、cwd、取消、背压和后代持管道。
- 17 项官方 ClientSession / stdio 客户端测试：16 个独立场景，每个启动独立 Server，另有从无关 cwd 运行验证脚本的测试。
- 2 项当前官方 v2 `Client(StdioServerParameters)` 测试，包含真实子进程、output_schema 校验和原始类型/未知字段拒绝。
- 3 项原始 JSON-RPC stdio 测试：EOF、SIGTERM 的 leader/child 清理及解析前超大帧拒绝。

22 项 wire-level 测试不直接调用 SessionManager 来冒充协议验收。输入和进程清理的部分竞态测试使用受控 drain 阻塞注入，以可重复触发时序；对应 Session 和子进程仍是真实创建的。它们不是所有操作系统调度的穷举证明。

`ruff check` 和 `ruff format --check` 均通过，证据在 `evidence/ruff.log`。

## 5. 独立标准客户端验收

独立运行：

```bash
python scripts/verify_mcp.py --output evidence/mcp-client-e2e.json
```

实测结果：`success=true`；协商协议版本 `2025-11-25`；16 个场景；135 次记录的协议/工具调用；811 条通过的断言。JSON 保存实际工具定义、调用参数、响应与断言，非预设结果。

覆盖真实持续 stdout/stderr、分段游标读取、Unicode 输入回显、状态、用户终止、重复终止、非零退出尾部、空输出、严格非法参数、并发隔离、超时、截断恢复、关闭 stdin、跨块与无效 UTF-8、同组子进程清理、EOF 和忽略 TERM 后的 KILL。

当前官方 v2 Client 也完成独立真实 stdio 测试。安装入口的独立证据协商 `2026-07-28`，见下一节；不能把较新的协议版本伪写到采用 legacy initialize 的脚本证据里。

## 6. 打包与新环境复现

wheel 与 sdist 构建成功，证据为 `evidence/build.log`。它们用于工程安装验证；Owner 请求的交付主体是完整源码 ZIP。

将源码候选压缩包解压至不同目录，新建不继承全局 site-packages 的虚拟环境，按 `requirements-test.lock` 的 SHA-256 哈希安装依赖，再安装项目。没有使用开发环境的 editable install 替代这个步骤。

**新环境全量结果：83 passed，0 failures，0 errors，0 skipped，24.93 秒。**证据为 `evidence/clean-environment.log` 和 `evidence/clean-pytest-results.xml`。

随后从无关 cwd、空 PYTHONPATH 启动安装后的 console entry，通过官方 v2 Client 验证五工具发现、真实输入回显、自然退出、读取尾部及主动终止。确认导入模块位于新环境 `site-packages`，不是原开发源码目录；协商协议为 `2026-07-28`。证据为 `evidence/installed-wheel-mcp.json`。

`evidence/source-tested-sha256.json` 记录 18 个 Python 文件摘要；主源码与新环境解压副本逐文件一致。最终打包时再次校验源码摘要及 ZIP 完整性。

这属于新目录、新虚拟环境的复现，不是容器/VM 安全隔离，也不是在 Linux、Windows 或所有 Python 版本上的验证。依赖下载仍需要网络；没有承诺离线包。

## 7. Manus 接入的真实结果与限制

已在本任务创建并启用本地 stdio 连接器 `mcp-terminal-controller`。初始连接确实发现五工具，并通过 Manus 执行以下实测：创建交互和持续输出会话，写入 `Manus真实交互验证\n`，读取真实回显，按游标 0→16→82 续读，创建长进程后主动终止并查询实际 SIGTERM 退出信息，以及无效会话错误。

初始交互进程在读回显时已达到 30 秒运行时限；回显和尾部仍可读取。该结果如实记录，未冒充它是用户主动结束。

随后为加载停机与稳定性修复而更新连接器启动参数，Manus 最终重连持续返回：

```text
failed to create STDIO client ... transport error: transport closed
```

一次重试及恢复原先显式 stdio 参数后仍失败。同一最终启动命令、配置和 Python 环境由官方客户端成功连接。因此最终版本 **不标记为 Manus 验收通过**，重载失败原因保持 `UNKNOWN`；最终验收采用已成功的标准 MCP 客户端，不为绕过问题新增 HTTP/云端服务。

`evidence/manus-tool-observations.json` 是从本任务工具返回人工整理的观测摘要，不是原始 JSON-RPC 抓包。初始成功与最终失败不可混为一个“Manus 完全通过”。当前连接器配置保留为本次受限工程的显式 stdio 启动方式；它不应被作为当前可靠连接的证明。

## 8. 稳定性修复记录

首轮真实客户端场景通过，集成测试有一处误把活动时间戳要求为幂等不变的断言；修正为只比较状态和实际退出字段。

新增 SIGTERM 测试发现官方默认 stdio 文件 readline 在 stdin 保持打开时阻止停机。改用 asyncio fd readiness 的可取消文件适配器，但 MCP 解析、序列化和协议调度仍由官方 SDK 负责；修复后真实 EOF/SIGTERM 测试通过。

定向代码审查后增加：取消写入的 stdin 关闭及不确定状态、每页记录数限制、全实例缓冲记录/文本配额、已知运行时注入变量拒绝、解析前 1 MiB 帧上限和输出不完整时控制器侧句柄关闭。每项有对应回归测试或明确边界说明。

## 9. 安全边界与未实现项

默认仅运行固定无害配置。Owner 可用本地 JSON 批准其他完整固定 argv，但客户端不能在线改变执行策略。目录规范化、最小环境、已知注入变量拒绝、参数验证、运行时间和缓冲配额由 Server 执行。

它不是沙箱。cwd 限制不禁止获批程序访问目录外文件，环境黑名单不证明所有业务变量安全，也没有 OS 级 CPU/RSS/网络/文件系统隔离。危险 profile 不会因为 argv 固定就安全；没有真实审批机制的危险命令不应配置为允许。

不支持完整 PTY / TTY 终端程序、窗口调整、远程多租户、多 Transport、UI、云端服务或跨重启恢复。PTY 不在本次范围，不承诺 PTY 中分离 stdout/stderr。

同组后代清理已实测；主动 setsid/daemonize 逃逸及 Server 被 SIGKILL 的无残留保证没有实现。升级 SDK/Python 必须重跑测试：为修复可取消停机，transport.py 集中使用固定 SDK 的 `_lowlevel_server`；异常管道清理使用 asyncio Process 私有 transport 关闭接口。这些兼容风险已在 README/SECURITY 公开。

## 10. 覆盖率证据的正确解读

当前 coverage XML 的行覆盖为 **450/808 = 55.69%**，终端四舍五入显示 56%。本次统计没有合并独立 MCP Server 子进程的 coverage，因而入口、Server、stdio 适配器和 demo 在该父进程统计中显示 0%；它们另有真实 wire-level 验收证据。

不将真实 E2E 通过伪换算成 100% 覆盖率，不声称分支覆盖、隐藏测试或所有异常路径均已验证。覆盖率文件原样交付。

## 11. 交付与提交合规

完整源码 ZIP 包含源码、测试、脚本、依赖锁、README、SECURITY、LICENSE、本报告及 evidence；不含虚拟环境、开发缓存、真实凭据或其他题目工程。附有文件摘要用于完整性核对。

未执行 Git commit、push、部署、系统 Python 修改、其他工程修改或真实敏感数据操作。没有将演示视频、截图、Docker 或额外 UI 擅自列为考试必交项。

```text
SOURCE_REPOSITORY = CREATED_IN_AUTHORIZED_TASK
MVP_CLOSED_LOOP = YES
REAL_MCP_CLIENT_ACCEPTANCE = PASS
AUTOMATED_TESTS = 83_PASS_0_FAIL_0_SKIP
CLEAN_ENVIRONMENT_TESTS = 83_PASS_0_FAIL_0_SKIP
INSTALLED_ENTRY_ACCEPTANCE = PASS
MANUS_INITIAL_INTEGRATION = VERIFIED_SUBSET
MANUS_FINAL_RELOAD = FAILED
ENGINEERING_GATE = PASS
OWNER_REQUESTED_ARTIFACTS = COMPLETE
SUBMISSION_COMPLIANCE = UNKNOWN
DEPLOYED = NO
GIT_PUSHED = NO
```

正式提交合规仍需 Owner 补充官方交付说明才能判定；没有官方接收证据，也不作考试分数或评审结果承诺。
