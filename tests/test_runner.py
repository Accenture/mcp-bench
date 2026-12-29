import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import benchmark.runner as runner_module
from benchmark.runner import BenchmarkRunner, ConnectionManager


class _FakeServerManager:
    def __init__(
        self,
        tools: dict[str, Any] | None = None,
        connect_event: asyncio.Event | None = None,
        block_connect: bool = False,
        close_error: BaseException | None = None,
        close_event: asyncio.Event | None = None,
        block_close: bool = False,
        counters: dict[str, int] | None = None,
    ) -> None:
        self._tools = {"Unit Converter:convert": {"server": "Unit Converter"}} if tools is None else tools
        self._connect_event = connect_event
        self._block_connect = block_connect
        self._close_error = close_error
        self._close_event = close_event
        self._block_close = block_close
        self._counters = counters if counters is not None else {"connect": 0, "close": 0}

    async def connect_all_servers(self) -> dict[str, Any]:
        self._counters["connect"] += 1
        if self._connect_event is not None:
            self._connect_event.set()
        if self._block_connect:
            if self._counters["connect"] == 1:
                await asyncio.Future()
            raise asyncio.CancelledError()
        return self._tools

    async def close_all_connections(self) -> None:
        self._counters["close"] += 1
        if self._close_event is not None:
            self._close_event.set()
        if self._block_close:
            await asyncio.Future()
        if self._close_error is not None:
            raise self._close_error


class TestDistractionCountZero:
    def test_initialize_and_prepare_server_configs_with_distractions_disabled(self, monkeypatch):
        monkeypatch.chdir(REPO_ROOT)

        async def _run():
            runner = BenchmarkRunner(
                tasks_file="./tasks/mcpbench_tasks_single_runner_format.json",
                enable_distraction_servers=False,
                distraction_count=0,
                judge_provider=object(),
            )
            runner.model_configs = {"test-model": object()}

            init_result = await runner._initialize_benchmark(task_limit=1)
            assert init_result["status"] == "success"
            assert isinstance(runner.commands_config, dict)
            assert "Time MCP" in runner.commands_config

            first_task = init_result["tasks"][0]
            prep = await runner._prepare_server_configs(
                first_task["server_name"],
                init_result["servers_info"],
                first_task["task"],
            )
            assert prep["status"] == "success"
            names = [cfg["name"] for cfg in prep["all_server_configs"]]
            assert first_task["server_name"] in names
            assert "Time MCP" in names
            expected_count = 1 if first_task["server_name"] == "Time MCP" else 2
            assert len(names) == expected_count

        asyncio.run(_run())

    def test_prepare_server_configs_without_initialize_does_not_crash(self, monkeypatch):
        monkeypatch.chdir(REPO_ROOT)

        async def _run():
            runner = BenchmarkRunner(
                tasks_file="./tasks/mcpbench_tasks_single_runner_format.json",
                enable_distraction_servers=False,
                distraction_count=0,
                judge_provider=object(),
            )
            servers_info = await runner.load_server_configs()
            prep = await runner._prepare_server_configs("Unit Converter", servers_info, {})
            assert prep["status"] == "success"
            assert [cfg["name"] for cfg in prep["all_server_configs"]] == ["Unit Converter"]

            # Even if commands_config is explicitly set to None, preparation should not raise TypeError
            runner.commands_config = None
            prep_none = await runner._prepare_server_configs("Unit Converter", servers_info, {})
            assert prep_none["status"] == "success"
            assert [cfg["name"] for cfg in prep_none["all_server_configs"]] == ["Unit Converter"]

        asyncio.run(_run())

    def test_distractions_enabled_still_adds_distraction_servers(self, monkeypatch):
        monkeypatch.chdir(REPO_ROOT)

        async def _run():
            runner = BenchmarkRunner(
                tasks_file="./tasks/mcpbench_tasks_single_runner_format.json",
                enable_distraction_servers=True,
                distraction_count=2,
                judge_provider=object(),
            )
            runner.model_configs = {"test-model": object()}

            init_result = await runner._initialize_benchmark(task_limit=1)
            assert init_result["status"] == "success"

            prep = await runner._prepare_server_configs(
                "Unit Converter",
                init_result["servers_info"],
                {},
            )
            assert prep["status"] == "success"
            names = [cfg["name"] for cfg in prep["all_server_configs"]]
            # Unit Converter (required) + Time MCP (resident) + 2 random distraction servers
            assert "Unit Converter" in names
            assert "Time MCP" in names
            assert len(names) == 4

        asyncio.run(_run())


class TestCancelledErrorPropagation:
    def test_connection_manager_aexit_propagates_cancelled_error_and_resets_state(self):
        async def _run():
            close_started = asyncio.Event()
            counters = {"connect": 0, "close": 0}
            fake_mgr = _FakeServerManager(
                close_event=close_started,
                block_close=True,
                counters=counters,
            )
            conn_mgr = ConnectionManager([], server_manager=fake_mgr)

            async def _use_conn():
                async with conn_mgr:
                    pass

            task = asyncio.create_task(_use_conn())
            await close_started.wait()
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            assert counters["connect"] == 1
            assert counters["close"] == 1
            assert conn_mgr.server_manager is None
            assert conn_mgr.all_tools is None

        asyncio.run(_run())

    def test_connection_manager_aexit_still_suppresses_cleanup_exception(self):
        async def _run():
            counters = {"connect": 0, "close": 0}
            fake_mgr = _FakeServerManager(
                close_error=RuntimeError("teardown failed"),
                counters=counters,
            )
            conn_mgr = ConnectionManager([], server_manager=fake_mgr)

            async with conn_mgr:
                assert conn_mgr.all_tools is not None

            assert counters["close"] == 1
            assert conn_mgr.server_manager is None
            assert conn_mgr.all_tools is None

        asyncio.run(_run())

    def test_execute_single_task_propagates_cancellation_during_execution_after_cleanup(self, monkeypatch):
        monkeypatch.chdir(REPO_ROOT)

        async def _run():
            exec_started = asyncio.Event()
            counters = {"connect": 0, "close": 0}

            def _make_conn_mgr(server_configs: list[dict[str, Any]], filter_problematic_tools: bool = False):
                return ConnectionManager(
                    server_configs,
                    filter_problematic_tools=filter_problematic_tools,
                    server_manager=_FakeServerManager(counters=counters),
                )

            class _BlockingExecutor:
                def __init__(self, llm_provider, server_manager, concurrent_summarization):
                    pass

                async def execute(self, task_description: str):
                    if counters["connect"] == 1:
                        exec_started.set()
                        await asyncio.Future()
                    raise asyncio.CancelledError()

            monkeypatch.setattr(runner_module, "ConnectionManager", _make_conn_mgr)
            monkeypatch.setattr(runner_module, "TaskExecutor", _BlockingExecutor)
            monkeypatch.setattr(runner_module.config_loader, "get_retry_delay", lambda: 0)

            runner = BenchmarkRunner(
                tasks_file="./tasks/mcpbench_tasks_single_runner_format.json",
                enable_distraction_servers=False,
                distraction_count=0,
                judge_provider=object(),
            )
            runner.commands_config = {}
            servers_info = await runner.load_server_configs()
            task_info = {
                "server_name": "Unit Converter",
                "task": {"task_id": "task-cancel-exec", "task_description": "Convert 1 km to m"},
            }

            task = asyncio.create_task(
                runner.execute_single_task_with_model(
                    task_info,
                    servers_info,
                    "test-model",
                    llm_provider=object(),
                    max_retries=3,
                    timeout_seconds=30,
                )
            )
            await exec_started.wait()
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            assert counters["connect"] == 1
            assert counters["close"] == 1

        asyncio.run(_run())

    def test_execute_single_task_propagates_cancellation_during_connect(self, monkeypatch):
        monkeypatch.chdir(REPO_ROOT)

        async def _run():
            connect_started = asyncio.Event()
            counters = {"connect": 0, "close": 0}

            def _make_conn_mgr(server_configs: list[dict[str, Any]], filter_problematic_tools: bool = False):
                return ConnectionManager(
                    server_configs,
                    filter_problematic_tools=filter_problematic_tools,
                    server_manager=_FakeServerManager(
                        connect_event=connect_started,
                        block_connect=True,
                        counters=counters,
                    ),
                )

            monkeypatch.setattr(runner_module, "ConnectionManager", _make_conn_mgr)
            monkeypatch.setattr(runner_module.config_loader, "get_retry_delay", lambda: 0)

            runner = BenchmarkRunner(
                tasks_file="./tasks/mcpbench_tasks_single_runner_format.json",
                enable_distraction_servers=False,
                distraction_count=0,
                judge_provider=object(),
            )
            runner.commands_config = {}
            servers_info = await runner.load_server_configs()
            task_info = {
                "server_name": "Unit Converter",
                "task": {"task_id": "task-cancel-connect", "task_description": "Convert 1 km to m"},
            }

            task = asyncio.create_task(
                runner.execute_single_task_with_model(
                    task_info,
                    servers_info,
                    "test-model",
                    llm_provider=object(),
                    max_retries=3,
                    timeout_seconds=30,
                )
            )
            await connect_started.wait()
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            assert counters["connect"] == 1

        asyncio.run(_run())

    def test_execute_single_task_still_retries_regular_exceptions(self, monkeypatch):
        monkeypatch.chdir(REPO_ROOT)

        async def _run():
            counters = {"connect": 0, "close": 0}

            def _make_conn_mgr(server_configs: list[dict[str, Any]], filter_problematic_tools: bool = False):
                return ConnectionManager(
                    server_configs,
                    filter_problematic_tools=filter_problematic_tools,
                    server_manager=_FakeServerManager(counters=counters),
                )

            class _FailingExecutor:
                def __init__(self, llm_provider, server_manager, concurrent_summarization):
                    pass

                async def execute(self, task_description: str):
                    raise RuntimeError("transient tool error")

            monkeypatch.setattr(runner_module, "ConnectionManager", _make_conn_mgr)
            monkeypatch.setattr(runner_module, "TaskExecutor", _FailingExecutor)
            monkeypatch.setattr(runner_module.config_loader, "get_retry_delay", lambda: 0)

            runner = BenchmarkRunner(
                tasks_file="./tasks/mcpbench_tasks_single_runner_format.json",
                enable_distraction_servers=False,
                distraction_count=0,
                judge_provider=object(),
            )
            runner.commands_config = {}
            servers_info = await runner.load_server_configs()
            task_info = {
                "server_name": "Unit Converter",
                "task": {"task_id": "task-retry-err", "task_description": "Convert 1 km to m"},
            }

            result = await runner.execute_single_task_with_model(
                task_info,
                servers_info,
                "test-model",
                llm_provider=object(),
                max_retries=2,
                timeout_seconds=30,
            )
            assert result["status"] == "failed"
            assert "transient tool error" in result["error"]
            assert counters["connect"] == 2
            assert counters["close"] == 2

        asyncio.run(_run())
