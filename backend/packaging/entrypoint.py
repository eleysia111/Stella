"""PyInstaller console entrypoint; stdio is the host protocol transport."""
import sys

if __name__ == "__main__":
    from app.wechat_sender import WORKER_ARGUMENT, worker_main
    if sys.argv[1:] == [WORKER_ARGUMENT]:
        raise SystemExit(worker_main())
    from app.sidecar import main
    raise SystemExit(main())
