import argparse
import json
import os
from pathlib import Path

from vec_memory.retrieval import build_index, search

from .archive import audit, stage, trace
from .legacy import migrate
from .profiles import import_profiles
from .projection import capture_mapping, rebuild
from .storage import connect, doctor


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "init",
            "init-service",
            "migrate-service",
            "serve-service",
            "import",
            "doctor",
            "serve",
            "search",
            "audit",
            "index",
            "graph-index",
            "trace",
            "project",
            "vectors",
            "backup",
            "convert",
            "validate-import",
            "import-document",
            "export-records",
            "restore-records",
            "inspect",
            "restore",
        ],
    )
    parser.add_argument("database", type=Path)
    parser.add_argument("space", nargs="?")
    parser.add_argument("--enable-models", action="store_true")
    parser.add_argument("--no-background", action="store_true")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--search", nargs=3, metavar=("KIND", "ID", "TEXT"))
    parser.add_argument("--port", type=int, default=18091)
    parser.add_argument("--record", nargs=2, metavar=("STREAM", "ID"))
    parser.add_argument("--embedding-config", type=Path)
    parser.add_argument("--scene-culture", action="store_true")
    parser.add_argument("--model-config", type=Path)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--expected-checksum")
    parser.add_argument("--namespace")
    parser.add_argument("--include-observations", action="store_true")
    parser.add_argument("--include-role-notes", action="store_true")
    a = parser.parse_args()
    if a.action in ("init-service", "migrate-service", "serve-service"):
        from . import registry

        if a.space:
            parser.error(
                "Service commands take a root directory without a space argument"
            )
        if a.action == "init-service":
            registry.initialize(a.database, os.environ.get("VEC_ADMIN_TOKEN"))
        elif a.action == "migrate-service":
            if not a.destination:
                parser.error("--destination required")
            print(json.dumps(registry.migrate_service(a.database, a.destination)))
        else:
            import uvicorn

            from .service import create_service

            uvicorn.run(
                create_service(
                    a.database, models=a.enable_models, background=not a.no_background
                ),
                host="127.0.0.1",
                port=a.port,
            )
        return
    if not a.space:
        parser.error("space required")
    if a.action in ("validate-import", "import-document"):
        from .historical import ingest_document, validate

        if not a.source:
            parser.error("--source required")
        try:
            doc = json.loads(a.source.read_text(encoding="utf-8-sig"))
            result = validate(doc)
            if result["ok"] and doc["spaceId"] != a.space:
                parser.error("wrong document space")
            if result["ok"] and a.action == "import-document":
                with connect(a.database, a.space) as db:
                    result = ingest_document(db, doc)
        except (ValueError, OSError, OverflowError) as exc:
            parser.error(str(exc))
        print(json.dumps(result))
        if not result["ok"]:
            raise SystemExit(1)
        return
    if a.action in ("export-records", "restore-records"):
        from .portable import export_bundle, restore_bundle

        if not a.destination:
            parser.error("--destination required")
        if a.action == "export-records":
            if not a.namespace or (a.include_role_notes and not a.include_observations):
                parser.error(
                    "--namespace required, role notes require --include-observations"
                )
            result = export_bundle(
                a.database,
                a.space,
                a.destination,
                a.namespace,
                a.include_observations,
                a.include_role_notes,
            )
        else:
            result = restore_bundle(a.database, a.space, a.destination)
        print(json.dumps(result))
        return
    if a.action == "convert":
        from .convert import convert

        if not a.destination:
            parser.error("--destination required")
        print(
            json.dumps(
                convert(
                    a.database,
                    a.space,
                    a.destination,
                    os.environ.get("VEC_BACKUP_PASSWORD"),
                    a.expected_checksum,
                )
            )
        )
        return
    if a.action in ("backup", "inspect", "restore"):
        from .backup import backup, read_archive, restore

        password = os.environ.get("VEC_BACKUP_PASSWORD")
        if a.action == "inspect":
            info = read_archive(a.database, password)
            if info["space"] != (None if a.space == "@service" else a.space):
                parser.error("wrong space")
        else:
            if not a.destination:
                parser.error("--destination required")
            if a.action == "restore":
                info = restore(
                    a.database,
                    a.destination,
                    None if a.space == "@service" else a.space,
                    password,
                    a.expected_checksum,
                )
            else:
                info = backup(a.database, a.space, a.destination, password)
        print(json.dumps(info))
        return
    if a.action == "vectors":
        from .vectors import publish

        if not a.source or a.source.name != a.space:
            parser.error("source directory name must match space")
        print(json.dumps(publish(a.source, a.database)))
        return
    if a.action == "project":
        if not a.source or a.source.name != a.space:
            parser.error("source directory name must match space")
        mapping_file = a.source / "mapping.json"
        mapping = (
            json.loads(mapping_file.read_bytes())
            if mapping_file.is_file()
            else capture_mapping(a.source, a.database)
        )
        if mapping["space"] != a.space:
            parser.error("wrong mapping space")
        print(json.dumps(rebuild(a.database, mapping)))
        return
    if a.action == "trace":
        if not a.record:
            parser.error("--record STREAM ID required")
        with connect(a.database, a.space, readonly=True) as db:
            print(json.dumps(trace(db, *a.record), ensure_ascii=True))
        return
    if a.action == "import":
        if not a.source or a.source.name != a.space:
            parser.error("source directory name must match space")
        migrate(a.source, a.database)
        stage(a.source, a.database)
        print(import_profiles(a.source, a.database))
    elif a.action == "graph-index":
        from .graph_index import build

        with connect(a.database, a.space) as db:
            print(json.dumps(build(db)))
    elif a.action == "index":
        with connect(a.database, a.space) as db:
            build_index(db)
    elif a.action == "audit":
        with connect(a.database, a.space, readonly=True) as db:
            print(json.dumps(audit(db)))
    elif a.action == "serve":
        import uvicorn

        from .api import create_app
        from .embedding import QueryEncoder
        from .reflection import Provider

        encoder = None
        if a.embedding_config:
            from .local_vl import LocalEncoder

            config = json.loads(a.embedding_config.read_bytes())
            encoder = (
                LocalEncoder(config)
                if config.get("localVL") is True
                else QueryEncoder(config)
            )
        uvicorn.run(
            create_app(
                a.database,
                a.space,
                os.environ["VEC_TOKEN"],
                encoder,
                admin_token=os.environ.get("VEC_ADMIN_TOKEN"),
                scene_culture=a.scene_culture,
                background=not a.no_background,
                provider=Provider(json.loads(a.model_config.read_bytes()))
                if a.model_config
                else None,
            ),
            host="127.0.0.1",
            port=a.port,
        )
    else:
        with connect(
            a.database, a.space, init=a.action == "init", readonly=a.action != "init"
        ) as db:
            if a.action == "search" and not a.search:
                parser.error("--search KIND ID TEXT required")
            print(
                json.dumps(
                    search(db, *a.search) if a.action == "search" else doctor(db),
                    ensure_ascii=False,
                )
            )


if __name__ == "__main__":
    main()
