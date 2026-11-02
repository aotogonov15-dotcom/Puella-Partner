"""S3 offline HTTP GUI entry. The live entry is unconditionally CLOSED."""
import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description="Puella Partner S3 / Offline HTTP接続検証")
    parser.add_argument("--sandbox", required=True, help="合成データ専用のS1/S2/S3試験保存先")
    parser.add_argument("--create", action="store_true")
    parser.add_argument("--provider", choices=("fake", "openai-offline", "http-offline", "openai"), default="http-offline")
    parser.add_argument("--model", default="offline-test-model")
    parser.add_argument("--max-output-tokens", type=int, default=4096)
    parser.add_argument("--read-timeout", type=float, default=30)
    parser.add_argument("--total-timeout", type=float, default=120)
    parser.add_argument("--reasoning", choices=("none", "minimal", "low", "medium", "high", "xhigh"))
    args = parser.parse_args(argv)
    if args.provider == "openai":
        parser.exit(2, "実OpenAI API入口はCLOSEDです。資格情報の取得・保存先作成・通信は行いません。\n")
    from app.models.llm_settings import LLMSettings
    from app.s1.storage import Sandbox
    try:
        settings = LLMSettings(model=args.model, max_output_tokens=args.max_output_tokens,
            read_timeout_seconds=args.read_timeout, total_timeout_seconds=args.total_timeout,
            reasoning_effort=args.reasoning)
        if args.provider != "fake":
            settings.validate()
        target = Sandbox.prepare(args.sandbox, create=args.create)
    except Exception:
        parser.exit(2, "要求設定または試験保存先を確認できません。既存データは置換しません。\n")
    from PySide6.QtWidgets import QApplication
    from app.s1.window import SleepFilter
    from .composition import create_controller
    from .window import HttpConversationWindow
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    controller = create_controller(target, provider=args.provider, settings=settings, parent=app)
    window = HttpConversationWindow(controller)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    window.show()
    result = app.exec()
    app.removeNativeEventFilter(sleep_filter)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
