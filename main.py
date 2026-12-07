import os
import sys


def selftest():
    """Used by the build: prove the speech libraries really load inside the packaged app."""
    try:
        import av, ctranslate2, faster_whisper, huggingface_hub, onnxruntime, tokenizers  # noqa: F401
        msg, code = "OK speech libraries load", 0
    except Exception as e:
        msg, code = f"FAIL {type(e).__name__}: {e}", 1
    with open(os.path.join(os.getcwd(), "selftest.txt"), "w", encoding="utf-8") as fh:
        fh.write(msg + "\n")
    sys.exit(code)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    from stream_cutter.app import main
    main()
