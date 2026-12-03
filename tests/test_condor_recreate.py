import json
import subprocess

from scripts.condor_recreate import build_run_args, health_check, is_live_deployment, main, write_environment


def make_inspect():
    return {
        "Name": "/demo",
        "Config": {
            "Image": "hummingbot/hummingbot:latest",
            "Env": ["CONFIG_PASSWORD=secret"],
            "Entrypoint": ["/entry"],
            "Cmd": ["run"],
            "WorkingDir": "/home/hummingbot",
            "Labels": {"a": "b"},
        },
        "HostConfig": {"RestartPolicy": {"Name": "no"}, "NetworkMode": "host"},
        "Mounts": [{"Source": "/a", "Destination": "/b", "Mode": "rw"}],
    }


def test_args_preserve_runtime_and_force_headless():
    inspect = make_inspect()
    args = build_run_args(inspect, "/tmp/env", "custom:image")
    assert "custom:image" in args
    assert "/a:/b:rw" in args
    assert "run" in args
    assert is_live_deployment(inspect)


def test_secret_not_in_arguments():
    args = build_run_args(make_inspect(), "/tmp/env", "custom:image")
    assert "CONFIG_PASSWORD=secret" not in args
    assert "/tmp/env" in args


def test_dry_run_does_not_mutate_container(monkeypatch):
    calls = []

    class Result:
        stdout = json.dumps([make_inspect()])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args) or Result())
    assert main(["--container", "demo"]) == 0
    assert all(call[0][1] == "inspect" for call in calls)


def test_custom_image_failure_restores_original(monkeypatch):
    calls = []

    class Result:
        def __init__(self, stdout="", stderr=""):
            self.stdout = stdout
            self.stderr = stderr

    inspect = make_inspect()
    responses = [
        Result(stdout=json.dumps([inspect])),
        Result(stdout=""),
        subprocess.CalledProcessError(1, ["docker", "run"], stderr="failed"),
        Result(stdout="original-id"),
    ]
    def fake_run(*args, **kwargs):
        calls.append(args)
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert main(["--container", "demo", "--image", "custom:image", "--yes", "--live"]) != 0
    run_images = [call[0][-2] for call in calls if call[0][1] == "run"]
    assert run_images == ["custom:image", "hummingbot/hummingbot:latest"]


def test_paper_trade_is_not_live(tmp_path):
    controllers = tmp_path / "controllers"
    controllers.mkdir()
    (controllers / "sample.yml").write_text("connector_name: binance_paper_trade\n")
    inspect = make_inspect()
    inspect["Mounts"] = [{"Source": str(controllers), "Destination": "/home/hummingbot/conf/controllers", "Mode": "rw"}]
    assert not is_live_deployment(inspect)


def test_environment_adds_headless_without_overwriting(tmp_path):
    env_file = tmp_path / "bot.env"
    inspect = make_inspect()
    write_environment(inspect, env_file)
    assert "HEADLESS_MODE=true" in env_file.read_text()
    inspect["Config"]["Env"] = ["HEADLESS_MODE=false"]
    write_environment(inspect, env_file)
    assert "HEADLESS_MODE=true" not in env_file.read_text()


def test_health_check_rejects_failed_strategy(monkeypatch, tmp_path):
    (tmp_path / "logs_bot_demo.log").write_text("Failed to start strategy\n")
    inspect = make_inspect()
    inspect["Mounts"] = [{"Source": str(tmp_path), "Destination": "/home/hummingbot/logs", "Mode": "rw"}]

    class Result:
        stdout = json.dumps([{"State": {"Running": True, "ExitCode": 0}}])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: Result())
    healthy, _ = health_check(inspect)
    assert not healthy



def test_environment_keep_open_orders_is_opt_in_and_removed_by_default(tmp_path):
    from scripts.condor_recreate import write_environment
    env_file = tmp_path / "bot.env"
    inspect = make_inspect()
    inspect["Config"]["Env"] = ["HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN=true"]
    write_environment(inspect, env_file, keep_open_orders=False)
    assert "HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN" not in env_file.read_text()
    write_environment(inspect, env_file, keep_open_orders=True)
    assert "HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN=true" in env_file.read_text()


def test_keep_open_orders_refuses_incompatible_original(monkeypatch):
    from scripts import condor_recreate
    calls = []

    class Result:
        stdout = json.dumps([make_inspect()])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args) or Result())
    monkeypatch.setattr(condor_recreate, "recovery_supported", lambda _: False)
    assert main([
        "--container", "demo", "--keep-open-orders", "--yes", "--live",
    ]) == 2
    assert all(call[0][1] != "rm" for call in calls)



def test_paper_trade_single_file_mount_is_not_live(tmp_path):
    config = tmp_path / "sample.yml"
    config.write_text("connector_name: binance_paper_trade\n")
    inspect = make_inspect()
    inspect["Mounts"] = [{
        "Source": str(config),
        "Destination": "/home/hummingbot/conf/controllers/sample.yml",
        "Mode": "rw",
    }]
    assert not is_live_deployment(inspect)



def test_keep_stop_accepts_137_only_when_container_stopped(monkeypatch):
    from scripts import condor_recreate
    calls = []

    states = iter([True, False])

    class Result:
        def __init__(self, running):
            self.stdout = json.dumps([{"State": {"Running": running}}])
            self.stderr = ""

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "exec":
            raise subprocess.CalledProcessError(137, args, stderr="container exited")
        return Result(next(states)).stdout

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    condor_recreate.stop_keep_open_orders("demo")
    assert calls[-1] == ("inspect", "demo")


def test_keep_stop_rejects_137_while_container_is_running(monkeypatch):
    from scripts import condor_recreate

    class Result:
        stdout = json.dumps([{"State": {"Running": True}}])
        stderr = ""

    def fake_docker(*args):
        if args[0] == "exec":
            raise subprocess.CalledProcessError(137, args, stderr="container exited")
        return Result().stdout

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    try:
        condor_recreate.stop_keep_open_orders("demo")
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("running container was accepted as stopped")



def test_recovery_support_check_uses_docker_cp_for_stopped_container(monkeypatch):
    from scripts import condor_recreate
    calls = []

    def fake_docker(*args):
        calls.append(args)
        source = args[1].split(":", 1)[1]
        from pathlib import Path
        target = Path(args[-1])
        (target / source.rsplit("/", 1)[-1]).touch()
        return ""

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    assert condor_recreate.recovery_supported("demo")
    assert all(call[0] == "cp" for call in calls)
    assert all(call[1].startswith("demo:") for call in calls)



def test_keep_stop_is_noop_when_container_already_stopped(monkeypatch):
    from scripts import condor_recreate
    calls = []

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps([{"State": {"Running": False}}])
        raise AssertionError("stop must not be executed for a stopped container")

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    condor_recreate.stop_keep_open_orders("demo")
    assert calls == [("inspect", "demo")]



def test_health_check_accepts_pmm_strategy_log(monkeypatch, tmp_path):
    (tmp_path / "logs_pmm_mister_loss_exit_sample.log").write_text(
        "strategy execution started\n"
    )
    inspect = make_inspect()
    inspect["Mounts"] = [{
        "Source": str(tmp_path), "Destination": "/home/hummingbot/logs", "Mode": "rw",
    }]

    class Result:
        stdout = json.dumps([{"State": {"Running": True, "ExitCode": 0}}])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: Result())
    healthy, detail = health_check(inspect)
    assert healthy, detail



def test_health_check_finds_startup_before_busy_order_logs(monkeypatch, tmp_path):
    lines = ["strategy execution started\n"]
    lines.extend(f"order filled {index}\n" for index in range(150))
    (tmp_path / "logs_bot_demo.log").write_text("".join(lines))
    inspect = make_inspect()
    inspect["Mounts"] = [{
        "Source": str(tmp_path), "Destination": "/home/hummingbot/logs", "Mode": "rw",
    }]

    class Result:
        stdout = json.dumps([{"State": {"Running": True, "ExitCode": 0}}])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: Result())
    healthy, detail = health_check(inspect)
    assert healthy, detail



def test_health_check_accepts_current_container_stdout(monkeypatch):
    from scripts import condor_recreate
    inspect = make_inspect()
    calls = []

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps([{
                "State": {"Running": True, "ExitCode": 0, "StartedAt": "2026-11-27T09:00:00Z"},
            }])
        if args[0] == "logs":
            return "'v2_with_controllers' strategy execution started."
        raise AssertionError("health check must not require a log mount")

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    healthy, detail = condor_recreate.health_check(inspect)
    assert healthy, detail
    assert calls[1][0] == "logs"


def test_health_check_rejects_recovery_blocked_in_container_stdout(monkeypatch):
    from scripts import condor_recreate
    inspect = make_inspect()

    def fake_docker(*args):
        if args[0] == "inspect":
            return json.dumps([{
                "State": {"Running": True, "ExitCode": 0, "StartedAt": "2026-11-28T09:00:00Z"},
            }])
        if args[0] == "logs":
            return "strategy execution started\nExecutor recovery blocked for executor-1: duplicate order id"
        raise AssertionError(args)

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    healthy, detail = condor_recreate.health_check(inspect)
    assert not healthy
    assert detail == "order recovery blocked"


def test_health_check_rejects_recovery_blocked_after_latest_file_startup(monkeypatch, tmp_path):
    (tmp_path / "logs_bot_demo.log").write_text(
        "strategy execution started\n"
        "Order recovery blocked: duplicate order id: tp-1\n"
    )
    inspect = make_inspect()
    inspect["Mounts"] = [{
        "Source": str(tmp_path), "Destination": "/home/hummingbot/logs", "Mode": "rw",
    }]

    class Result:
        stdout = json.dumps([{"State": {"Running": True, "ExitCode": 0}}])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: Result())
    healthy, detail = health_check(inspect)
    assert not healthy
    assert detail == "order recovery blocked"


def test_health_check_ignores_recovery_block_before_latest_file_startup(monkeypatch, tmp_path):
    (tmp_path / "logs_bot_demo.log").write_text(
        "strategy execution started\n"
        "Order recovery blocked: old incident\n"
        "strategy execution started\n"
        "order filled\n"
    )
    inspect = make_inspect()
    inspect["Mounts"] = [{
        "Source": str(tmp_path), "Destination": "/home/hummingbot/logs", "Mode": "rw",
    }]

    class Result:
        stdout = json.dumps([{"State": {"Running": True, "ExitCode": 0}}])
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: Result())
    healthy, detail = health_check(inspect)
    assert healthy, detail



def test_bootstrap_streams_worker_before_any_stop(monkeypatch):
    from unittest.mock import MagicMock
    from scripts import condor_recreate

    class Result:
        returncode = 0
        stdout = '{"adopted": 2, "total_executors": 2}'
        stderr = ""

    runner = MagicMock(return_value=Result())
    monkeypatch.setattr(subprocess, "run", runner)
    condor_recreate.bootstrap_open_orders("demo", "pmm_mister_loss_exit_sample", "ZEC-USDT")
    command = runner.call_args.args[0]
    assert command[:4] == ["docker", "exec", "-i", "demo"]
    assert "stop" not in command
    assert "rm" not in command
    assert "def build_adoption_record" in runner.call_args.kwargs["input"]



def test_keep_stop_falls_back_to_sigkill_for_legacy_quickstart(monkeypatch):
    from scripts import condor_recreate
    calls = []
    states = iter([True, True, False])

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps([{"State": {"Running": next(states)}}])
        if args[0] == "exec":
            raise subprocess.CalledProcessError(2, args, stderr="no bot has been started")
        return ""

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    condor_recreate.stop_keep_open_orders("demo")
    assert ("kill", "--signal", "KILL", "demo") in calls
    assert ("kill", "--signal=SIGUSR2", "demo") not in calls
    assert calls[-1] == ("inspect", "demo")


def test_legacy_quickstart_sigkill_still_running_blocks_recreate(monkeypatch):
    import pytest
    from scripts import condor_recreate

    calls = []
    bootstraps = []
    inspect = make_inspect()
    inspect["State"] = {"Running": True}
    times = iter([0.0, 0.0, 61.0])

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps([inspect])
        if args[0] == "exec":
            raise subprocess.CalledProcessError(2, args, stderr="no bot has been started")
        return ""

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    monkeypatch.setattr(condor_recreate, "recovery_supported", lambda _: True)
    monkeypatch.setattr(condor_recreate, "image_supports_recovery", lambda _: True)
    monkeypatch.setattr(
        condor_recreate, "bootstrap_open_orders",
        lambda *args: bootstraps.append(args),
    )
    monkeypatch.setattr(condor_recreate.time, "time", lambda: next(times))
    monkeypatch.setattr(condor_recreate.time, "sleep", lambda _: None)

    with pytest.raises(subprocess.CalledProcessError) as error:
        main(["--container", "demo", "--keep-open-orders", "--yes", "--live"])

    assert error.value.returncode == 2
    assert bootstraps == [("demo", None, None)]
    assert ("kill", "--signal", "KILL", "demo") in calls
    assert all(call[0] not in {"rm", "run"} for call in calls)


def test_image_controllers_mode_skips_only_normalized_controller_mount():
    inspect = make_inspect()
    inspect["Mounts"] = [{
        "Source": f"/host/{name}", "Destination": destination, "Mode": "rw",
    } for name, destination in [
        ("controllers", "/home/hummingbot/controllers/../controllers/"),
        ("conf-controllers", "/home/hummingbot/conf/controllers"),
        ("conf", "/home/hummingbot/conf"),
        ("data", "/home/hummingbot/data"),
        ("logs", "/home/hummingbot/logs"),
        ("scripts", "/home/hummingbot/scripts"),
        ("certs", "/home/hummingbot/certs"),
        ("connectors", "/home/hummingbot/connectors"),
        ("controllers-extra", "/home/hummingbot/controllers-extra"),
    ]]

    default_args = build_run_args(inspect, "/tmp/env", "target:image")
    image_args = build_run_args(
        inspect, "/tmp/env", "target:image", use_image_controllers=True
    )

    controller_mount = "/host/controllers:/home/hummingbot/controllers/../controllers/:rw"
    assert controller_mount in default_args
    assert controller_mount not in image_args
    for name, destination in [
        ("conf-controllers", "/home/hummingbot/conf/controllers"),
        ("conf", "/home/hummingbot/conf"),
        ("data", "/home/hummingbot/data"),
        ("logs", "/home/hummingbot/logs"),
        ("scripts", "/home/hummingbot/scripts"),
        ("certs", "/home/hummingbot/certs"),
        ("connectors", "/home/hummingbot/connectors"),
        ("controllers-extra", "/home/hummingbot/controllers-extra"),
    ]:
        mount = f"/host/{name}:{destination}:rw"
        assert mount in default_args
        assert mount in image_args
    assert default_args.count("-v") == 9
    assert image_args.count("-v") == 8


def test_image_controller_validation_uses_target_image_python(monkeypatch):
    from scripts import condor_recreate

    calls = []
    monkeypatch.setattr(
        condor_recreate, "docker", lambda *args: calls.append(args) or "",
        raising=False,
    )

    assert condor_recreate.image_controllers_supported("target:image")

    command = calls[0]
    assert command[:5] == (
        "run", "--rm", "--entrypoint", "/opt/conda/envs/hummingbot/bin/python",
        "target:image",
    )
    assert command[5] == "-c"
    assert "PMMister" in command[6]
    assert "PMMisterLossExit" in command[6]
    assert "PMMisterLossExitConfig.model_fields" in command[6]
    assert "tiny_enabled" in command[6]
    assert "-v" not in command
    assert "--mount" not in command

    def failed_target_validation(*args):
        raise subprocess.CalledProcessError(1, args, stderr="tiny_enabled missing")

    monkeypatch.setattr(condor_recreate, "docker", failed_target_validation)
    assert not condor_recreate.image_controllers_supported("target:image")


def test_image_controller_validation_failure_blocks_all_mutation(monkeypatch):
    from scripts import condor_recreate

    calls = []
    actions = []

    def fake_docker(*args):
        calls.append(args)
        if args[0] == "inspect":
            return json.dumps([make_inspect()])
        raise AssertionError(f"unexpected Docker mutation: {args}")

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    monkeypatch.setattr(
        condor_recreate, "image_controllers_supported", lambda _: False, raising=False
    )
    for name in (
        "recovery_supported", "image_supports_recovery",
        "bootstrap_open_orders", "stop_keep_open_orders",
    ):
        monkeypatch.setattr(
            condor_recreate, name, lambda *args: actions.append((name, args)),
            raising=False,
        )

    assert main([
        "--container", "demo", "--use-image-controllers", "--keep-open-orders",
        "--yes", "--live",
    ]) == 2
    assert calls == [("inspect", "demo")]
    assert actions == []


def test_image_controllers_dry_run_reports_mode_without_target_validation(
        monkeypatch, capsys):
    from scripts import condor_recreate

    calls = []
    monkeypatch.setattr(
        condor_recreate, "docker",
        lambda *args: calls.append(args) or json.dumps([make_inspect()]),
    )
    monkeypatch.setattr(
        condor_recreate, "image_controllers_supported",
        lambda _: (_ for _ in ()).throw(AssertionError("dry-run ran target image")),
        raising=False,
    )

    assert main(["--container", "demo", "--use-image-controllers"]) == 0
    assert "USE_IMAGE_CONTROLLERS=True" in capsys.readouterr().out
    assert calls == [("inspect", "demo")]


def test_image_controllers_mode_is_forwarded_to_target_run(monkeypatch, tmp_path):
    from scripts import condor_recreate

    inspect = make_inspect()
    modes = []
    original_builder = condor_recreate.build_run_args

    def tracked_builder(inspect, env_file, image, use_image_controllers=False):
        modes.append(use_image_controllers)
        return original_builder(
            inspect, env_file, image, use_image_controllers=use_image_controllers
        )

    def fake_docker(*args):
        if args[0] == "inspect":
            return json.dumps([inspect])
        if args[0] == "run":
            return "new-container-id"
        return ""

    monkeypatch.setattr(condor_recreate, "docker", fake_docker)
    monkeypatch.setattr(condor_recreate, "build_run_args", tracked_builder)
    monkeypatch.setattr(
        condor_recreate, "image_controllers_supported", lambda _: True, raising=False
    )
    monkeypatch.setattr(condor_recreate, "health_check", lambda _: (True, "healthy"))
    monkeypatch.setattr(condor_recreate.time, "sleep", lambda _: None)
    monkeypatch.setattr(condor_recreate, "BACKUP_ROOT", tmp_path / "backups")
    monkeypatch.setattr(condor_recreate, "ENV_ROOT", tmp_path / "env")

    assert main([
        "--container", "demo", "--image", "target:image",
        "--use-image-controllers", "--yes", "--live",
    ]) == 0
    assert modes == [True]
