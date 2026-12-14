"""Point d'entrée serveur web QA humain (Step 11CJ)."""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.feature_integration import (  # noqa: E402
    load_published_feature_result_by_storage_id,
    parse_feature_result_storage_id,
)
from factory_core.guided_qa import GuidedQaError  # noqa: E402
from factory_core.guided_qa_web import (  # noqa: E402
    GuidedQaWebConfig,
    GuidedQaWebError,
    create_web_state,
    make_handler,
)


def _factory_root_from_arg(value: Path | None) -> Path:
    if value is not None:
        return value.resolve()
    candidate = _SCRIPTS.parent
    if (candidate / "schemas").is_dir():
        return candidate
    raise GuidedQaWebError("factory root introuvable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cockpit web QA humain local (127.0.0.1 uniquement)."
    )
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--descriptor", type=Path, required=True)
    parser.add_argument(
        "--qa-plan",
        type=Path,
        default=None,
        help="Plan QA autoritaire. Obligatoire si le descripteur est une baseline guidée",
    )
    parser.add_argument(
        "--operator-guide",
        type=Path,
        default=None,
        help=(
            "Guide d'actions manuelles lié au plan. Affichage seul : "
            "aucune commande n'est exécutée."
        ),
    )
    parser.add_argument("--artifact-storage-id", required=True)
    parser.add_argument("--factory-root", type=Path, default=None)
    parser.add_argument("--patch-sha256", default=None)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--operator-label", default=None)
    parser.add_argument(
        "--no-native-qa",
        action="store_true",
        help="Mode démo : verdicts non persistés dans human-qa-sessions",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Ouvrir le navigateur par défaut au démarrage",
    )
    args = parser.parse_args(argv)

    try:
        factory_root = _factory_root_from_arg(args.factory_root)
        artifact_id = parse_feature_result_storage_id(args.artifact_storage_id)
        patch = args.patch_sha256
        if not patch:
            loaded = load_published_feature_result_by_storage_id(factory_root, artifact_id)
            if loaded is None:
                raise GuidedQaWebError("artefact introuvable")
            patch = loaded.patch_sha256

        config = GuidedQaWebConfig(
            factory_root=factory_root,
            workspace_path=args.workspace.resolve(),
            descriptor_path=args.descriptor.resolve(),
            artifact_storage_id=artifact_id,
            qa_plan_path=args.qa_plan.resolve() if args.qa_plan else None,
            operator_guide_path=(
                args.operator_guide.resolve() if args.operator_guide else None
            ),
            patch_sha256=str(patch),
            demo_mode=args.no_native_qa,
            operator_label=args.operator_label,
            host="127.0.0.1",
            port=args.port,
        )
        state = create_web_state(config)
        server_holder: list[ThreadingHTTPServer] = []

        def shutdown_server() -> None:
            if server_holder:
                server_holder[0].shutdown()

        handler = make_handler(state, on_shutdown=shutdown_server)
        server = ThreadingHTTPServer(("127.0.0.1", config.port), handler)
        server_holder.append(server)
        host, port = server.server_address
        url = f"http://{host}:{port}/"
        print(f"guided_qa_web_url={url}")
        print("Appuyez sur Ctrl+C pour arrêter le serveur.")
        if args.open_browser:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()
        server.serve_forever()
        return 0
    except (GuidedQaWebError, GuidedQaError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nServeur arrêté.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
