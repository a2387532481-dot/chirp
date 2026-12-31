"""小鸡 · CHIRP 命令行入口（run / tray / chat / report）。"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import sys
import threading
from pathlib import Path

from .channels import FeishuChannel, WeChatPushChannel
from .config import BotConfig, load_config
from .llm_brain import LLMBrain
from .memory_reader import MemoryVaultReader
from .router import MessageRouter
from .scheduler import ReminderScheduler
from .storage import BotStorage
from .tribody_client import TriBodyClient, TriBodyUnavailableError
from .watcher import TriBodyWatcher


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _setup_logging(level_name: str, log_file: Path | None = None) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    handlers: list[logging.Handler] = []
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                str(log_file),
                maxBytes=2 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
        )
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers or None,
        force=True,
    )


def _build_runtime(config: BotConfig, env_file: Path | None = None):
    storage = BotStorage(config.db_path)
    tribody_client = TriBodyClient(base_url=config.tribody_base_url)
    memory_reader = MemoryVaultReader(vault_dir=config.memory_vault_dir)
    feishu = FeishuChannel(config=config, storage=storage)
    wechat = WeChatPushChannel(config=config)
    brain = LLMBrain(
        config=config,
        storage=storage,
        tribody_client=tribody_client,
        memory_reader=memory_reader,
        feishu_channel=feishu,
    )
    feishu.set_group_judge(brain.judge_group_message)
    watcher = TriBodyWatcher(
        config=config,
        storage=storage,
        tribody_client=tribody_client,
        channels=[feishu, wechat],
        brain=brain,
    )
    scheduler = ReminderScheduler(
        storage=storage,
        feishu_channel=feishu,
        wechat_channel=wechat,
    )

    def _reload_config() -> BotConfig:
        new_cfg = load_config(env_file=env_file, override_env=True)
        tribody_client.base_url = new_cfg.tribody_base_url
        memory_reader.vault_dir = Path(new_cfg.memory_vault_dir).resolve()
        feishu.config = new_cfg
        wechat.config = new_cfg
        watcher.config = new_cfg
        brain.reload_config(new_cfg)
        return new_cfg

    router = MessageRouter(
        config=config,
        storage=storage,
        tribody_client=tribody_client,
        memory_reader=memory_reader,
        brain=brain,
        feishu_channel=feishu,
        reload_callback=_reload_config,
    )
    return storage, router, feishu, wechat, watcher, scheduler


def cmd_run(config: BotConfig, env_file: Path | None = None) -> int:
    storage, router, feishu, wechat, watcher, scheduler = _build_runtime(config, env_file=env_file)
    summary_text = json.dumps(config.safe_summary(), ensure_ascii=False, indent=2)
    logging.getLogger("chirp").info("小鸡 · CHIRP v2.2.1（免 @ 群友 + 深度中文联网 + 真交付 Skill-Agent）启动配置摘要（已脱敏）：\n%s", summary_text)

    if not feishu.enabled and not wechat.enabled:
        logging.getLogger("chirp").warning(
            "飞书与微信推送均尚未配置凭据。请先复制 .env.example 为 .env 并填入至少一个通道配置。"
        )
        storage.close()
        return 1

    stop_event = threading.Event()
    watcher_thread = threading.Thread(
        target=watcher.run_forever,
        args=(stop_event,),
        name="tribody-watcher",
        daemon=True,
    )
    watcher_thread.start()

    scheduler_thread = threading.Thread(
        target=scheduler.run_forever,
        args=(stop_event,),
        name="tribody-scheduler",
        daemon=True,
    )
    scheduler_thread.start()

    try:
        if feishu.enabled:
            feishu.start(on_message=router.handle_incoming)
        else:
            logging.getLogger("chirp").info("当前仅启用微信单向推送与定时提醒，按 Ctrl+C 退出...")
            while not stop_event.is_set():
                stop_event.wait(1.0)
    except KeyboardInterrupt:
        logging.getLogger("chirp").info("收到退出信号，正在优雅关闭 小鸡 · CHIRP...")
    finally:
        stop_event.set()
        feishu.stop()
        storage.close()
    return 0


def cmd_chat(config: BotConfig) -> int:
    storage, router, _, _, _, _ = _build_runtime(config)
    print("=== 小鸡 · CHIRP v2.2.1（DeepSeek / 通义千问 / Gemini 多模型本地终端）===")
    print("支持：/风格 /技能列表 /记住 /问知识库 /看图 /转文字 /读文件 /早报 /周报 /统计 /帮助，输入 exit 退出。\n")
    session_id = "local:cli"
    try:
        while True:
            try:
                user_text = input("你 > ").strip()
            except EOFError:
                break
            if not user_text:
                continue
            if user_text.lower() in ("exit", "quit", "q"):
                break
            reply = router.handle_message(session_id=session_id, user_text=user_text, sender_id="local_user")
            print(f"\n小鸡 >\n{reply}\n")
    except KeyboardInterrupt:
        print("\n已退出本地对话模式。")
    finally:
        storage.close()
    return 0


def cmd_report(config: BotConfig, dry_run: bool) -> int:
    storage, _, _, _, watcher, _ = _build_runtime(config)
    try:
        msg = watcher.send_manual_report(dry_run=dry_run)
        print(f"=== {msg.title} ===\n")
        print(msg.content)
        if dry_run:
            print("\n（dry-run 模式：仅预览，未推送到外部通道）")
        else:
            print("\n（已触发所有已启用通道推送）")
        return 0
    except TriBodyUnavailableError as exc:
        print(f"[错误] {exc}")
        return 1
    finally:
        storage.close()


def main(argv: list[str] | None = None) -> int:
    _configure_console_utf8()
    parser = argparse.ArgumentParser(
        prog="chirp",
        description="小鸡 · CHIRP — Gemini 驱动的多模态飞书/微信随身智能助手",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=None,
        help="自定义 .env 配置文件路径（默认读取项目根目录 .env）",
    )
    subparsers = parser.add_subparsers(dest="command", required=False)

    run_parser = subparsers.add_parser("run", help="启动机器人（TriBody 播报 + 定时提醒 + 飞书长连接）")
    run_parser.add_argument("--log-file", type=Path, default=None, help="同时将滚动日志写入指定文件")

    subparsers.add_parser("tray", help="以 Windows 无黑框系统托盘模式启动（支持一键开机自启）")
    subparsers.add_parser("chat", help="本地终端模拟聊天（无需飞书/微信配置即可联调全链路）")

    report_parser = subparsers.add_parser("report", help="立即生成并推送一次 TriBody 成果汇报")
    report_parser.add_argument("--dry-run", action="store_true", help="仅在终端预览，不实际推送")

    args = parser.parse_args(argv)
    # 双击 .exe 无参数启动时默认进入无黑框托盘模式
    command = args.command or "tray"
    config = load_config(env_file=args.env)

    if command == "tray":
        from .tray import run_tray

        return run_tray(config)

    log_file = getattr(args, "log_file", None)
    _setup_logging(config.log_level, log_file=log_file)

    if command == "run":
        return cmd_run(config, env_file=args.env)
    if command == "chat":
        return cmd_chat(config)
    if command == "report":
        return cmd_report(config, dry_run=bool(args.dry_run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
