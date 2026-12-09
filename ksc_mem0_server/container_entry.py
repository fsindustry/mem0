"""容器 PID 1 进程管理器:拉起主 app 与旁路 health app 两个 uvicorn 子进程。

为什么需要它:Docker CMD 直接跑 uvicorn 时是单进程。引入旁路 health 进程后,
容器内需要同时跑两个 uvicorn。本模块作为 PID 1,负责:

1. 拉起两个 uvicorn 子进程:
   - 主 app: ksc_mem0_server.app:create_app,端口 MEM0_PORT(默认 8000)
   - 旁路 app: ksc_mem0_server.health_app:app,端口 MEM0_HEALTH_PORT(默认 8001)
2. 转发 SIGTERM/SIGINT 给两个子进程(优雅退出,K8s 删除 Pod 时发 SIGTERM)。
3. 监听子进程退出:任一子进程意外退出 → 终止另一个 → 本进程退出非 0,
   让 K8s 重启整个容器,避免半残状态(主进程挂了但 health 还活着,探活无感知)。
4. 回收僵尸子进程(os.waitpid 循环)。

为什么不用 supervisord:增加镜像依赖与配置文件,改变日志格式。本模块复用已有
Python 运行时,零新依赖,且能精确控制"任一退出则全退"的联动语义。

可独立运行:python -m ksc_mem0_server.container_entry
"""

import os
import signal
import subprocess
import sys
import threading
import time

# 主 app 与旁路 app 的 uvicorn 启动参数。
MAIN_APP = "ksc_mem0_server.app:create_app"
HEALTH_APP = "ksc_mem0_server.health_app:app"

# 退出码:子进程意外退出导致的容器退出,用非 0 让 K8s 重启。
EXIT_CHILD_FAILURE = 1


def _env_port(name: str, default: str) -> str:
    """读取端口环境变量。空字符串视为未设置,回退默认值(与 manual.sh 一致)。"""
    value = os.environ.get(name, "").strip()
    return value or default


def _spawn(app: str, host: str, port: str, *, factory: bool = False) -> subprocess.Popen:
    """以 uvicorn 子进程启动指定 app。日志继承本进程 stdout/stderr。"""
    print(f"[container_entry] starting {app} on {host}:{port}", flush=True)
    cmd = [
        sys.executable, "-m", "uvicorn", app,
        "--host", host,
        "--port", port,
        "--workers", "1",
    ]
    if factory:
        cmd.append("--factory")
    return subprocess.Popen(
        cmd,
        stdout=sys.stdout,
        stderr=sys.stderr,
    )


class _ProcessSupervisor:
    """管理两个子进程的生命周期与信号联动。"""

    def __init__(self, main_proc: subprocess.Popen, health_proc: subprocess.Popen):
        self._procs = {"main": main_proc, "health": health_proc}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._notified = False  # 避免重复打印联动退出日志
        # 区分停止来源:外部信号(正常停止)vs 子进程退出联动(异常)。
        # 决定容器退出码:外部信号停止 → 0;子进程自己崩溃 → 非 0 让 K8s 重启。
        self._stopped_by_signal = False

    def _terminate_all(self, reason: str):
        """向所有仍存活的子进程发 SIGTERM。"""
        with self._lock:
            if not self._notified:
                print(f"[container_entry] {reason}; terminating children", flush=True)
                self._notified = True
        for name, proc in self._procs.items():
            if proc.poll() is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass  # 已退出

    def _reap_loop(self):
        """后台线程:轮询子进程退出,任一退出则联动终止全部。

        用 poll() 而非阻塞 wait(),以便同时观察两个子进程。轮询间隔 0.2s
        足够及时(探活/退出场景秒级),CPU 开销可忽略。
        """
        while not self._stop.is_set():
            for name, proc in self._procs.items():
                if proc.poll() is not None:
                    # 任一子进程退出:可能是正常退出(被 SIGTERM 后)或意外崩溃。
                    # 若是收到外部停止信号后的正常退出,handle_signal 已先置
                    # _stopped_by_signal=True;否则属子进程自己退出 → 联动终止。
                    if not self._stop.is_set():
                        self._terminate_all(
                            f"child '{name}' exited (code={proc.returncode})"
                        )
                        self._stop.set()
                        return
            time.sleep(0.2)

    def serve(self) -> int:
        """阻塞直到收到停止信号或任一子进程退出。返回容器退出码。"""
        reap_thread = threading.Thread(target=self._reap_loop, daemon=True)
        reap_thread.start()

        # 阻塞等待停止信号(reap_loop 联动 / 外部 SIGTERM / SIGINT)。
        self._stop.wait()

        # 等待两个子进程退出,给 grace period。
        deadline = time.monotonic() + 30
        for name, proc in self._procs.items():
            remaining = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                print(f"[container_entry] child '{name}' did not exit; SIGKILL", flush=True)
                proc.kill()
                # 显式回收被 SIGKILL 的子进程,避免僵尸(PID 1 不被 init 兜底回收)。
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass  # 已无能为力,记录后继续

        # 退出码判定:
        # - 外部信号停止(_stopped_by_signal)→ 容器退出 0,K8s 视为正常终止。
        # - 子进程自己退出/崩溃(_reap_loop 联动)→ 容器退出非 0,K8s 重启。
        #   无论 returncode 是正(显式 sys.exit 非 0)还是负(信号:段错误 -11、
        #   被外部 SIGKILL -9 等),只要不是外部信号触发的正常停止,都判故障。
        codes = {name: proc.returncode for name, proc in self._procs.items()}
        print(f"[container_entry] child exit codes: {codes} "
              f"(stopped_by_signal={self._stopped_by_signal})", flush=True)
        if self._stopped_by_signal:
            return 0
        # 子进程联动退出:任一非 0(含负数信号终止)都视为故障,让 K8s 重启。
        # 唯一例外:两个子进程都 returncode==0(均正常退出,如自身主动退出),
        # 此时也判故障——因为设计要求任一子进程退出就重启容器,避免半残。
        return EXIT_CHILD_FAILURE

    def handle_signal(self, signum, _frame):
        """信号处理:外部 SIGTERM/SIGINT 触发的正常停止。

        标记 _stopped_by_signal,使 serve() 返回 0(K8s 视为正常终止不重启)。
        """
        self._stopped_by_signal = True
        self._stop.set()


def main() -> int:
    host = os.environ.get("MEM0_HOST", "0.0.0.0").strip() or "0.0.0.0"
    main_port = _env_port("MEM0_PORT", "8000")
    health_port = _env_port("MEM0_HEALTH_PORT", "8001")

    main_proc = _spawn(MAIN_APP, host, main_port, factory=True)
    health_proc = _spawn(HEALTH_APP, host, health_port)

    supervisor = _ProcessSupervisor(main_proc, health_proc)

    # PID 1 必须显式注册信号处理:默认 SIGTERM 会被忽略(Python PID 1 的已知行为),
    # 导致 K8s 删除 Pod 时容器不响应 SIGTERM、等超时后被 SIGKILL。
    signal.signal(signal.SIGTERM, supervisor.handle_signal)
    signal.signal(signal.SIGINT, supervisor.handle_signal)

    return supervisor.serve()


if __name__ == "__main__":
    sys.exit(main())
